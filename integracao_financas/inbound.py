"""Despesas do salão que o Finanças achou no banco (D34): upsert/exclusão por `ref` (id da transação lá).

Contrato: PUT /api/financas/despesas/<ref> {ref, kind: auxiliar|produtos|outros, category (salao-*), date, amount,
description, merchant, counterparty_name, note, account, installment_number, installment_total, purchase_total,
group, updated_at} · DELETE /api/financas/despesas/<ref> {updated_at}. Token: FINANCAS_INBOUND_TOKEN.

Categoria: auxiliar → "Auxiliar" + subcategoria pelo primeiro nome do recebedor ("Mari" serve para Mariana, senão
cria); produtos → categoria cujo nome aparece no estabelecimento (Rigolim, Tout lissie…), senão cria com o nome
curto dele; outros → "Outros". Despesa já existente com a mesma subcategoria do Finanças mantém a categoria que
foi escolhida aqui. Salva com `_via_financas` (o signal não reenvia) e descarta edição local pendente mais velha.
Conflito: edição local ainda não enviada e mais nova que `updated_at` → "stale" (409; ela vai ao Finanças).
"""
import re
import uuid
from decimal import Decimal, InvalidOperation

from django.db import transaction
from django.utils.dateparse import parse_date, parse_datetime

from salao.models import CategoriaDespesaSalao, DespesaSalao, SubcategoriaDespesaSalao

from . import services

KINDS = {'auxiliar': 'salao-auxiliar', 'produtos': 'salao-produtos', 'outros': 'salao-outros'}
NAMESPACE_GRUPO = uuid.UUID('6f1c1e7a-4c0b-4d55-9a57-2f6d1d3c9b10')
STOP = {
    'ltda', 'me', 'epp', 'eireli', 'sa', 's', 'a', 'cia', 'comercio', 'comercial', 'de', 'da', 'do', 'das', 'dos',
    'e', 'mei', 'pag', 'pagseguro', 'mp', 'mercadopago', 'pix', 'ec', 'jim', 'com', 'br', 'www', 'pro',
}


class Invalido(Exception):
    pass


def _norm(texto):
    return ' '.join(re.sub(r'[^a-z0-9]+', ' ', services._normalizar(texto)).split())


def parse(d):
    if not isinstance(d, dict):
        raise Invalido('objeto esperado')
    kind = d.get('kind')
    if kind not in KINDS:
        raise Invalido('kind deve ser auxiliar, produtos ou outros')
    data = parse_date(str(d.get('date') or '')[:10])
    if not data:
        raise Invalido('date inválida (YYYY-MM-DD)')
    try:
        valor = Decimal(str(d.get('amount'))).quantize(Decimal('0.01'))
    except (InvalidOperation, TypeError, ValueError):
        raise Invalido('amount inválido')
    if not valor.is_finite() or valor <= 0:
        raise Invalido('amount deve ser positivo')
    atualizado = parse_datetime(str(d.get('updated_at') or '')) if d.get('updated_at') else None
    return kind, data, valor, atualizado


# ---------------------------------------------------------------- categoria

def _categoria(nome):
    cat = CategoriaDespesaSalao.objects.filter(nome__iexact=nome).first()
    if cat:
        if not cat.ativo:
            cat.ativo = True
            cat.save(update_fields=['ativo'])
        return cat
    return CategoriaDespesaSalao.objects.create(nome=nome)


# prefixos de extrato que não são nome de gente ("PIX ENVIADOS - Alana Ribeiro", "Transferência enviada pelo Pix|...")
PREFIXOS_EXTRATO = {'pix', 'enviados', 'enviado', 'enviada', 'transferencia', 'pelo', 'ted', 'doc', 'pagamento',
                    'efetuado', 'para', 'recebido'}
# nome no extrato/cartão → categoria do Control (fornecedor com razão social diferente da marca)
APELIDOS_PRODUTO = {'l r cosmeticos': 'Rigolim', 'lr cosmeticos': 'Rigolim', 'tout pro lis': 'Tout lissie'}


def primeiro_nome(d):
    for campo in ('counterparty_name', 'merchant', 'description'):
        palavras = [p for p in _norm(d.get(campo)).split() if not p.isdigit() and p not in PREFIXOS_EXTRATO]
        if palavras:
            return palavras[0]
    return ''


def subcategoria_auxiliar(categoria, nome):
    """Subcategoria pelo primeiro nome: igual > prefixo/abreviação ("mari" ⊂ "mariana") > cria."""
    if not nome:
        return None
    melhor = None
    for sub in SubcategoriaDespesaSalao.objects.filter(categoria=categoria, ativo=True):
        s = _norm(sub.nome).split()
        s = s[0] if s else ''
        if not s:
            continue
        if s == nome:
            return sub
        if nome.startswith(s) or s.startswith(nome):
            if melhor is None or len(s) > len(_norm(melhor.nome)):
                melhor = sub
    if melhor:
        return melhor
    sub, _ = SubcategoriaDespesaSalao.objects.get_or_create(categoria=categoria, nome=nome.title())
    return sub


def nome_curto(texto):
    palavras = [p for p in _norm(texto).split() if p not in STOP and not any(c.isdigit() for c in p) and len(p) > 1]
    return ' '.join(palavras[:2]).title() or 'Produtos'


def categoria_produto(d):
    texto = _norm(d.get('merchant') or d.get('counterparty_name') or d.get('description'))
    for apelido, nome in APELIDOS_PRODUTO.items():
        if apelido in texto:
            return _categoria(nome)
    compacto = texto.replace(' ', '')
    melhor = None
    for cat in CategoriaDespesaSalao.objects.filter(ativo=True).exclude(nome__iexact='auxiliar').exclude(
            nome__iexact='outros'):
        c = _norm(cat.nome)
        if c and (f' {c} ' in f' {texto} ' or (len(c) >= 5 and c.replace(' ', '') in compacto)):
            if melhor is None or len(c) > len(_norm(melhor.nome)):
                melhor = cat
    return melhor or _categoria(nome_curto(texto))


def resolver_categoria(kind, d):
    if kind == 'auxiliar':
        cat = _categoria('Auxiliar')
        return cat, subcategoria_auxiliar(cat, primeiro_nome(d))
    if kind == 'produtos':
        return categoria_produto(d), None
    return _categoria('Outros'), None


# ---------------------------------------------------------------- upsert / exclusão

@transaction.atomic
def upsert(ref, d):
    """Retorna (despesa, 'created'|'updated'|'stale')."""
    kind, data, valor, atualizado = parse(d)
    despesa = DespesaSalao.objects.select_for_update().filter(ref_externa=ref).first()
    if despesa and services.retorno_pendente_mais_novo(ref, atualizado):
        return despesa, 'stale'
    criada = despesa is None
    if criada:
        despesa = DespesaSalao(origem=DespesaSalao.ORIGEM_FINANCAS, ref_externa=ref)
    if criada or despesa.categoria_financas != KINDS[kind]:
        despesa.categoria, despesa.subcategoria = resolver_categoria(kind, d)
    despesa.categoria_financas = KINDS[kind]
    despesa.data, despesa.valor = data, valor
    despesa.observacao = (d.get('note') or '').strip() or (d.get('description') or '').strip()
    total = int(d.get('installment_total') or 1)
    if total > 1 and d.get('group'):
        despesa.grupo_parcelamento_id = uuid.uuid5(NAMESPACE_GRUPO, f"financas:{d['group']}")
        despesa.parcela_numero, despesa.parcelas_total = int(d.get('installment_number') or 1), total
    else:
        despesa.grupo_parcelamento_id, despesa.parcela_numero, despesa.parcelas_total = None, 1, 1
    despesa._via_financas = True
    despesa.save()
    services.descartar_retorno(ref)
    return despesa, 'created' if criada else 'updated'


@transaction.atomic
def apagar(ref, d):
    """Retorna 'deleted' | 'stale' | None (não existe)."""
    despesa = DespesaSalao.objects.select_for_update().filter(ref_externa=ref).first()
    if not despesa:
        return None
    atualizado = parse_datetime(str((d or {}).get('updated_at') or '')) if (d or {}).get('updated_at') else None
    if services.retorno_pendente_mais_novo(ref, atualizado):
        return 'stale'
    despesa._via_financas = True
    despesa.delete()
    services.descartar_retorno(ref)
    return 'deleted'
