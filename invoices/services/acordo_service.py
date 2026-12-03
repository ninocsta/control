"""Acordo de horas com o app tasks (saldo devedor vive lá).

API do tasks (Bearer TASKS_API_TOKEN, token é do projeto):
  GET    {TASKS_API_URL}/api/billing/                 -> {"balance": "21936.25", ...}
  PUT    {TASKS_API_URL}/api/billing/payments/<ref>/  {"amount", "received_at", "notes"} (idempotente; 409 = amount > saldo)
  DELETE {TASKS_API_URL}/api/billing/payments/<ref>/  (404 = já não existe)
ref = `control-invoice:<invoice.id>`.

- `gerar_parcelas_acordo` (job diário): 1 avulsa por acordo ativo no mês, valor = min(parcela, saldo).
- Parcela paga -> PUT; saiu de pago -> DELETE. Via TasksOutbox após o commit; o job `processar_fila_tasks`
  reenvia; 409/4xx ou MAX_TENTATIVAS falhas -> desiste e avisa no Telegram.
Sem TASKS_API_URL/TASKS_API_TOKEN tudo é no-op.
"""
import logging
import os
from decimal import Decimal
from urllib.parse import quote

import requests
from django.db import transaction
from django.db.models import Sum
from django.utils import timezone

from app.notify import notify
from invoices.models import AcordoParcelamento, Invoice, TasksOutbox

log = logging.getLogger(__name__)

MAX_TENTATIVAS = 5
TIMEOUT = (3, 10)
PREFIXO_REF = 'control-invoice:'


class TasksErro(Exception):
    def __init__(self, status, corpo):
        self.status = status
        super().__init__(f'HTTP {status}: {corpo}')


def configurado():
    return bool(os.environ.get('TASKS_API_URL') and os.environ.get('TASKS_API_TOKEN'))


def _url(caminho):
    return os.environ['TASKS_API_URL'].rstrip('/') + caminho


def _headers():
    return {'Authorization': f"Bearer {os.environ['TASKS_API_TOKEN']}", 'Accept': 'application/json'}


def buscar_saldo(timeout=TIMEOUT):
    """Saldo devedor atual no tasks (Decimal). Levanta em erro de rede/HTTP."""
    r = requests.get(_url('/api/billing/'), headers=_headers(), timeout=timeout)
    if r.status_code != 200:
        raise TasksErro(r.status_code, r.text[:300])
    return Decimal(str(r.json()['balance']))


def saldo_ou_none(timeout=(1, 2)):
    """Para tela: saldo ou None (sem env, fora do ar, resposta estranha). Nunca levanta."""
    if not configurado():
        return None
    try:
        return buscar_saldo(timeout=timeout)
    except Exception as e:
        log.info('tasks: saldo indisponível: %s', e)
        return None


# ---------------------------------------------------------------- pagamento -> tasks (outbox)

def ref(invoice_id):
    return f'{PREFIXO_REF}{invoice_id}'


def _payload(invoice):
    """Estado que o tasks deve ter para a fatura: payload do PUT, ou None (não deve existir lá)."""
    if not (invoice and invoice.acordo_id and invoice.status == 'pago' and invoice.valor_total > 0):
        return None
    data = timezone.localdate(invoice.pago_em) if invoice.pago_em else timezone.localdate()
    return {
        'amount': str(invoice.valor_total.quantize(Decimal('0.01'))),
        'received_at': data.isoformat(),
        'notes': f'Control fatura #{invoice.id} - {invoice.descricao_efetiva}'[:255],
    }


def registrar(invoice_id):
    """Grava no outbox o estado atual da fatura. Retorna o item, ou None se não há nada a mandar."""
    invoice = Invoice.objects.filter(pk=invoice_id).select_related('cliente').first()
    payload = _payload(invoice)
    acao = TasksOutbox.ACAO_UPSERT if payload else TasksOutbox.ACAO_DELETE
    item = TasksOutbox.objects.filter(ref=ref(invoice_id)).first()
    if item is None:
        if not payload:
            return None  # nunca foi ao tasks: nada a apagar
        return TasksOutbox.objects.create(ref=ref(invoice_id), acao=acao, payload=payload)
    if item.acao == acao and item.payload == payload and item.status == TasksOutbox.STATUS_ENVIADO:
        return None  # já está assim lá
    item.acao, item.payload = acao, payload
    item.status, item.tentativas, item.ultimo_erro = TasksOutbox.STATUS_PENDENTE, 0, ''
    item.save()
    return item


def agendar(invoice_id):
    """Depois do commit: grava o estado no outbox e tenta enviar (nunca levanta)."""
    if not configurado():
        return

    def _enviar():
        try:
            item = registrar(invoice_id)
            if item:
                processar_pendentes(ids=[item.id])
        except Exception:
            log.exception('tasks: falha ao agendar envio')

    transaction.on_commit(_enviar, robust=True)


def _enviar(item):
    url = _url(f'/api/billing/payments/{quote(item.ref, safe=":")}/')
    if item.acao == TasksOutbox.ACAO_UPSERT:
        r = requests.put(url, json=item.payload, headers=_headers(), timeout=TIMEOUT)
    else:
        r = requests.delete(url, headers=_headers(), timeout=TIMEOUT)
        if r.status_code == 404:
            return
    if not 200 <= r.status_code < 300:
        raise TasksErro(r.status_code, r.text[:500])


def processar_pendentes(ids=None, limite=200):
    """Envia o que está pendente. Retorna (enviados, falhas)."""
    if not configurado():
        return 0, 0
    qs = TasksOutbox.objects.filter(status=TasksOutbox.STATUS_PENDENTE)
    if ids is not None:
        qs = qs.filter(id__in=ids)
    enviados, falhas, desistiu = 0, 0, []
    for item in qs.order_by('id')[:limite]:
        try:
            _enviar(item)
        except (requests.RequestException, TasksErro) as e:
            falhas += 1
            item.tentativas += 1
            item.ultimo_erro = str(e)[:1000]
            definitivo = isinstance(e, TasksErro) and 400 <= e.status < 500 and e.status not in (408, 429)
            if definitivo or item.tentativas >= MAX_TENTATIVAS:
                item.status = TasksOutbox.STATUS_ERRO
                desistiu.append(item)
            item.save(update_fields=['tentativas', 'ultimo_erro', 'status', 'atualizado_em'])
            continue
        agora = timezone.now()
        TasksOutbox.objects.filter(id=item.id).update(
            status=TasksOutbox.STATUS_ENVIADO, enviado_em=agora, ultimo_erro='', atualizado_em=agora)
        enviados += 1
    for item in desistiu:
        notify(f'⚠️ tasks: {item.acao} de {item.ref} parou ({item.ultimo_erro[:300]}). '
               'Ver admin "Envios para o tasks" e "Reenviar agora".')
    return enviados, falhas


def task_processar_fila_tasks():
    """Job (run_job processar_fila_tasks): reenvia o que ficou pendente."""
    if not configurado():
        return 'tasks: não configurado'
    enviados, falhas = processar_pendentes()
    return f'enviados={enviados} falhas={falhas}'


# ---------------------------------------------------------------- geração mensal

def _em_aberto_nao_descontado(acordo):
    """Parcelas que o saldo do tasks ainda não abateu: em aberto + pagas com PUT ainda não confirmado."""
    em_aberto = acordo.parcelas.filter(status__in=['pendente', 'atrasado']).aggregate(t=Sum('valor_total'))['t']
    pagas = acordo.parcelas.filter(status='pago').values_list('id', 'valor_total')
    confirmadas = set(TasksOutbox.objects.filter(
        ref__in=[ref(i) for i, _ in pagas], acao=TasksOutbox.ACAO_UPSERT, status=TasksOutbox.STATUS_ENVIADO,
    ).values_list('ref', flat=True))
    nao_confirmadas = sum((v for i, v in pagas if ref(i) not in confirmadas), Decimal('0'))
    return (em_aberto or Decimal('0')) + nao_confirmadas


def gerar_parcelas_acordo(hoje=None):
    """Job diário (run_job gerar_parcelas_acordo). Idempotente por acordo/mês (cancelada conta)."""
    from .invoice_service import calcular_vencimento, criar_avulsa

    if not configurado():
        return 'tasks: não configurado'
    hoje = hoje or timezone.localdate()
    mes, ano = hoje.month, hoje.year
    acordos = [
        a for a in AcordoParcelamento.objects.filter(ativo=True).select_related('contrato__cliente')
        if not a.parcelas.filter(mes_referencia=mes, ano_referencia=ano).exists()
    ]
    if not acordos:
        return 'nada a gerar'
    try:
        balance = buscar_saldo()
    except Exception as e:
        log.warning('tasks: saldo indisponível: %s', e)
        notify(f'⚠️ Acordo de horas: tasks fora do ar ({str(e)[:200]}). Parcela de {mes:02d}/{ano} não gerada; '
               'tento de novo amanhã.')
        return f'tasks indisponível: {e}'

    criadas = []
    for acordo in acordos:
        cliente = acordo.contrato.cliente
        if balance <= 0:
            if not (acordo.aviso_saldo_zero_em and (acordo.aviso_saldo_zero_em.year, acordo.aviso_saldo_zero_em.month) == (ano, mes)):
                notify(f'✅ Acordo de horas {cliente.nome}: dívida zerou no tasks. Sem parcela em {mes:02d}/{ano}; '
                       'desativar o acordo se acabou.')
                acordo.aviso_saldo_zero_em = hoje
                acordo.save(update_fields=['aviso_saldo_zero_em'])
            continue
        saldo = balance - _em_aberto_nao_descontado(acordo)
        valor = min(acordo.valor_parcela, saldo).quantize(Decimal('0.01'))
        if valor <= 0:
            continue
        fatura = criar_avulsa(acordo.contrato, f'Acordo horas {mes:02d}/{ano}', valor,
                              calcular_vencimento(cliente, mes, ano), acordo=acordo)
        criadas.append(f'{cliente.nome} R$ {valor} (#{fatura.id})')
    return f'balance={balance} criadas={criadas}'
