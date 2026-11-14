"""Envio de lançamentos do Control para o app Finanças.

Contrato: POST {FINANCAS_API_URL}/api/v1/external-entries (lista, idempotente por
external_id) e DELETE .../external-entries/<external_id> para estorno.

Env opcionais FINANCAS_API_URL + FINANCAS_API_TOKEN: sem eles tudo vira no-op.
Fluxo: mudança no modelo -> após o commit grava o estado em FinancasOutbox e
tenta enviar na hora. Falhou: fica pendente e o job `processar_fila_financas`
reenvia; depois de MAX_TENTATIVAS desiste e avisa no Telegram.
"""
import logging
import os
import time
import unicodedata
from decimal import Decimal
from urllib.parse import quote

import requests
from django.db import transaction
from django.db.models import Sum
from django.utils import timezone

from app.notify import notify

from .models import FinancasOutbox

log = logging.getLogger(__name__)

MAX_TENTATIVAS = 5
TIMEOUT = (3, 10)
PAUSA_APOS_FALHA_CONEXAO = 60  # s sem tentar envio imediato (não travar requests seguidas)
CATEGORIA_MENSALIDADES = 'mensalidades'
CATEGORIA_SALARIO_SALAO = 'salario-salao'
CATEGORIA_SALAO = 'salao'
CONTA_CAIXA_SALAO = 'caixa-salao'
FORMAS_DINHEIRO = {'dinheiro', 'especie'}

_indisponivel_ate = 0.0


def configurado():
    return bool(os.environ.get('FINANCAS_API_URL') and os.environ.get('FINANCAS_API_TOKEN'))


def _base_url():
    return os.environ['FINANCAS_API_URL'].rstrip('/') + '/api/v1/external-entries'


def _headers():
    return {'Authorization': f"Bearer {os.environ['FINANCAS_API_TOKEN']}", 'Accept': 'application/json'}


def _money(valor):
    return str(Decimal(valor).quantize(Decimal('0.01')))


# ---------------------------------------------------------------- mapeamento

def _invoice_enviavel(invoice):
    return invoice.status == 'pago' and invoice.valor_total > 0


def _invoice_payload(invoice):
    data = timezone.localdate(invoice.pago_em) if invoice.pago_em else invoice.vencimento
    ref = f'{invoice.mes_referencia:02d}/{invoice.ano_referencia}'
    if invoice.tipo == 'mensal':
        descricao = f'Mensalidade {ref} - {invoice.cliente.nome}'
    else:
        descricao = f'{invoice.descricao_efetiva} - {invoice.cliente.nome}'
    return {
        'kind': 'INCOME', 'date': data.isoformat(), 'amount': _money(invoice.valor_total),
        'description': descricao[:255], 'category': CATEGORIA_MENSALIDADES, 'person': 'nicolas',
    }


def _lancamento_enviavel(lancamento):
    # Permuta não tem dinheiro. Vai assim que lançado; `pending_check` diz se ainda falta conferir.
    return not lancamento.permuta and lancamento.valor_cobrado > 0


def _normalizar(texto):
    texto = unicodedata.normalize('NFKD', (texto or '').strip().lower())
    return ''.join(ch for ch in texto if not unicodedata.combining(ch))


def _pago_em_dinheiro(lancamento):
    forma = lancamento.forma_pagamento
    return bool(forma and _normalizar(forma.nome) in FORMAS_DINHEIRO)


def _lancamento_payload(lancamento):
    descricao = f'Salão: {lancamento.servico.nome}'
    if lancamento.forma_pagamento:
        descricao += f' ({lancamento.forma_pagamento.nome}'
        descricao += f' {lancamento.parcelas}x)' if lancamento.parcelas > 1 else ')'
    if lancamento.sem_comissao:
        descricao += ' - sem comissão'
    payload = {
        'kind': 'INCOME', 'date': lancamento.data.isoformat(), 'amount': _money(lancamento.valor_cobrado),
        'description': descricao[:255], 'category': CATEGORIA_SALARIO_SALAO, 'person': 'geisla',
        'pending_check': not lancamento.conferido,
    }
    if _pago_em_dinheiro(lancamento):
        payload['account'] = CONTA_CAIXA_SALAO  # Finanças credita o caixa em espécie
    return payload


def _venda_enviavel(movimento):
    return (
        movimento.tipo == 'SAIDA' and movimento.motivo == 'VENDA'
        and movimento.valor_liquido_venda > 0
    )


def _venda_payload(movimento):
    return {
        'kind': 'INCOME', 'date': movimento.data.isoformat(), 'amount': _money(movimento.valor_liquido_venda),
        'description': f'Salão: venda {movimento.produto.nome} ({movimento.quantidade.normalize()}x)'[:255],
        'category': CATEGORIA_SALARIO_SALAO, 'person': 'geisla',
        'pending_check': not movimento.conferido,
    }


def _despesa_enviavel(despesa):
    return despesa.valor > 0


def _despesa_payload(despesa):
    descricao = f'Salão: {despesa.categoria.nome}'
    if despesa.subcategoria_id:
        descricao += f' / {despesa.subcategoria.nome}'
    if despesa.observacao.strip():
        descricao += f' - {despesa.observacao.strip()}'
    payload = {
        'kind': 'EXPENSE', 'date': despesa.data.isoformat(), 'amount': _money(despesa.valor),
        'description': descricao[:255], 'category': CATEGORIA_SALAO, 'person': 'geisla',
    }
    if despesa.parcelas_total > 1:
        total = despesa.valor
        if despesa.grupo_parcelamento_id:
            total = type(despesa).objects.filter(
                grupo_parcelamento_id=despesa.grupo_parcelamento_id,
            ).aggregate(t=Sum('valor'))['t'] or despesa.valor
        payload.update({
            'installment_number': despesa.parcela_numero,
            'installment_total': despesa.parcelas_total,
            'purchase_total': _money(total),
        })
    return payload


def _mapeamentos():
    from invoices.models import Invoice
    from salao.models import DespesaSalao, LancamentoSalao, MovimentoEstoqueSalao
    return {
        Invoice: ('invoice', _invoice_enviavel, _invoice_payload),
        LancamentoSalao: ('salao-lancamento', _lancamento_enviavel, _lancamento_payload),
        MovimentoEstoqueSalao: ('salao-venda', _venda_enviavel, _venda_payload),
        DespesaSalao: ('salao-despesa', _despesa_enviavel, _despesa_payload),
    }


def external_id(obj):
    return f'{_mapeamentos()[type(obj)][0]}:{obj.pk}'


def enviavel(obj):
    return _mapeamentos()[type(obj)][1](obj)


def montar_payload(obj):
    """Payload do contrato, ou None se o objeto não deve existir no Finanças."""
    _, pode, montar = _mapeamentos()[type(obj)]
    if not pode(obj):
        return None
    return {'external_id': external_id(obj), **montar(obj)}


# ---------------------------------------------------------------- outbox

def gravar(ext_id, payload):
    item, _ = FinancasOutbox.objects.update_or_create(
        external_id=ext_id,
        defaults={
            'acao': FinancasOutbox.ACAO_UPSERT if payload else FinancasOutbox.ACAO_DELETE,
            'payload': payload, 'status': FinancasOutbox.STATUS_PENDENTE,
            'tentativas': 0, 'ultimo_erro': '',
        },
    )
    return item


def registrar(obj):
    """Grava no outbox o estado atual do objeto (upsert ou delete)."""
    return gravar(external_id(obj), montar_payload(obj))


def registrar_exclusao(ext_id):
    return gravar(ext_id, None)


def agendar(modelo, pks, excluidos=()):
    """Depois do commit: relê os objetos, grava no outbox e tenta enviar (nunca levanta)."""
    if not configurado():
        return
    pks, excluidos = list(pks), list(excluidos)
    if not pks and not excluidos:
        return

    def _enviar():
        try:
            ids = [registrar_exclusao(e).id for e in excluidos]
            for obj in modelo.objects.filter(pk__in=pks).order_by('pk'):
                ids.append(registrar(obj).id)
            processar_pendentes(ids=ids, imediato=True)
        except Exception:
            log.exception('financas: falha ao agendar envio')

    transaction.on_commit(_enviar, robust=True)


# ---------------------------------------------------------------- HTTP

def _post(payloads):
    r = requests.post(_base_url(), json=payloads, headers=_headers(), timeout=TIMEOUT)
    if not 200 <= r.status_code < 300:
        raise EnvioErro(r.status_code, r.text[:500])


def _delete(ext_id):
    r = requests.delete(f'{_base_url()}/{quote(ext_id, safe=":")}', headers=_headers(), timeout=TIMEOUT)
    if r.status_code == 404:  # nunca chegou lá: já está como queremos
        return
    if not 200 <= r.status_code < 300:
        raise EnvioErro(r.status_code, r.text[:500])


class EnvioErro(Exception):
    def __init__(self, status, corpo):
        self.status = status
        super().__init__(f'HTTP {status}: {corpo}')


def _ok(itens):
    agora = timezone.now()
    FinancasOutbox.objects.filter(id__in=[i.id for i in itens]).update(
        status=FinancasOutbox.STATUS_ENVIADO, enviado_em=agora, ultimo_erro='', atualizado_em=agora,
    )


def _falha(itens, erro, desistiu):
    for item in itens:
        item.tentativas += 1
        item.ultimo_erro = str(erro)[:1000]
        if item.tentativas >= MAX_TENTATIVAS:
            item.status = FinancasOutbox.STATUS_ERRO
            desistiu.append(item)
        item.save(update_fields=['tentativas', 'ultimo_erro', 'status', 'atualizado_em'])


def processar_pendentes(ids=None, limite=500, imediato=False):
    """Envia o que está pendente no outbox. Retorna (enviados, falhas)."""
    global _indisponivel_ate
    if not configurado():
        return 0, 0
    if imediato and time.monotonic() < _indisponivel_ate:
        return 0, 0  # Finanças fora há pouco: o job de retry manda depois

    qs = FinancasOutbox.objects.filter(status=FinancasOutbox.STATUS_PENDENTE)
    if ids is not None:
        qs = qs.filter(id__in=ids)
    itens = list(qs.order_by('id')[:limite])
    upserts = [i for i in itens if i.acao == FinancasOutbox.ACAO_UPSERT]
    deletes = [i for i in itens if i.acao == FinancasOutbox.ACAO_DELETE]
    enviados, falhas, desistiu = 0, 0, []

    def tentar(lote, enviar):
        global _indisponivel_ate
        nonlocal enviados, falhas
        try:
            enviar()
        except requests.RequestException as e:
            _indisponivel_ate = time.monotonic() + PAUSA_APOS_FALHA_CONEXAO
            _falha(lote, f'conexão: {type(e).__name__}', desistiu)
            falhas += len(lote)
            return False
        except EnvioErro as e:
            if 400 <= e.status < 500 and len(lote) > 1:
                # Um item ruim não pode segurar o lote: manda um a um.
                for item in lote:
                    tentar([item], lambda item=item: _post([item.payload]))
                return True
            _falha(lote, e, desistiu)
            falhas += len(lote)
            return False
        _ok(lote)
        enviados += len(lote)
        return True

    for inicio in range(0, len(upserts), 100):
        lote = upserts[inicio:inicio + 100]
        if not tentar(lote, lambda lote=lote: _post([i.payload for i in lote])) and imediato:
            break
    for item in deletes:
        tentar([item], lambda item=item: _delete(item.external_id))

    if desistiu:
        nomes = ', '.join(i.external_id for i in desistiu[:10])
        notify(
            f'⚠️ Finanças: {len(desistiu)} envio(s) falharam {MAX_TENTATIVAS}x e pararam: {nomes}. '
            f'Último erro: {desistiu[-1].ultimo_erro[:300]}. '
            'Corrigir e rodar `manage.py financas_sync` (ou "Reenviar agora" no admin).'
        )
    return enviados, falhas


def task_processar_fila_financas():
    """Job do Coolify (run_job processar_fila_financas): reenvia o que ficou pendente."""
    if not configurado():
        return 'financas: não configurado'
    enviados, falhas = processar_pendentes()
    return f'enviados={enviados} falhas={falhas}'


# ---------------------------------------------------------------- carga / reparo

def objetos_do_periodo(desde):
    """Tudo que deve existir no Finanças a partir de `desde` (inclusive)."""
    from invoices.models import Invoice
    from salao.models import DespesaSalao, LancamentoSalao, MovimentoEstoqueSalao
    from django.db.models import Q

    yield from Invoice.objects.filter(status='pago').filter(
        Q(pago_em__date__gte=desde) | Q(pago_em__isnull=True, vencimento__gte=desde)
    ).select_related('cliente').order_by('id')
    yield from LancamentoSalao.objects.filter(
        data__gte=desde, permuta=False,
    ).select_related('servico', 'forma_pagamento').order_by('id')
    yield from MovimentoEstoqueSalao.objects.filter(
        data__gte=desde, tipo='SAIDA', motivo='VENDA',
    ).select_related('produto').order_by('id')
    yield from DespesaSalao.objects.filter(data__gte=desde).select_related(
        'categoria', 'subcategoria',
    ).order_by('id')
