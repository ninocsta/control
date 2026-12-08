"""
Jobs do módulo de invoices. Rodam por `manage.py run_job` (Scheduled Task do Coolify)
ou direto de uma view (confirmação de pagamento).
"""
from datetime import datetime, time as dtime, timedelta

from django.utils import timezone
from django.db import models
import logging
import random
import time

from app.notify import notify
from invoices.models import Invoice, MessageQueue
from invoices.services.invoice_service import gerar_invoices_mensais
from invoices.services.infinitepay_service import InfinitePayService
from invoices.services.message_queue_service import (
    agendar_mensagens_cobranca,
    agendar_mensagens_atraso,
    montar_mensagem_cobranca,
    montar_mensagem_atraso,
    TIPOS_COBRANCA,
    remover_mensagens_cobranca_pendentes,
    registrar_falha_envio,
    marcar_mensagem_enviada,
)
from invoices.services.waha_service import WahaService, ContactNotFoundError
logger = logging.getLogger(__name__)

# Pausa entre envios da fila (segundos): espalha as mensagens pro WhatsApp não bloquear o número.
PAUSA_ENTRE_ENVIOS = (5 * 60, 7 * 60)


def task_gerar_invoices_mes_atual():
    """
    Gera invoices de cobrança para todos os clientes com contratos ativos.
    
    Regras:
    - 1 mensalidade por contrato por mês (agrupada por cliente)
    - Valor = soma dos contratos ativos no mês
    - Vencimento = cliente.vencimento_padrao (1-28)
    - Idempotente: não gera duplicatas
    
    Executar: Diariamente (idempotente por contrato; pega contrato cadastrado depois do dia 1).
    """
    resultado = gerar_invoices_mensais()

    logger.info(
        "Task concluida - %s invoices criados, %s ja existiam, %s sem contrato, %s erros",
        resultado['invoices_criados'],
        resultado['invoices_existentes'],
        resultado['clientes_sem_contrato'],
        resultado['erros'],
    )

    return resultado


def task_marcar_invoices_atrasados():
    """
    Marca invoices como 'atrasado' quando passam do vencimento.
    
    Regras:
    - Somente invoices com status 'pendente'
    - Vencimento < hoje
    
    Executar: Diariamente às 09:00.
    """
    hoje = timezone.localdate()
    
    # Buscar invoices pendentes e vencidos
    invoices_vencidos = Invoice.objects.filter(
        status='pendente',
        vencimento__lt=hoje
    ).select_related('cliente')
    
    total_atualizados = 0
    detalhes = []
    
    for invoice in invoices_vencidos:
        dias_atraso = (hoje - invoice.vencimento).days
        
        invoice.status = 'atrasado'
        invoice.save(update_fields=['status'])
        
        total_atualizados += 1
        detalhes.append({
            'invoice_id': invoice.id,
            'cliente': invoice.cliente.nome,
            'periodo': f"{invoice.mes_referencia:02d}/{invoice.ano_referencia}",
            'vencimento': invoice.vencimento.isoformat(),
            'dias_atraso': dias_atraso,
            'valor': float(invoice.valor_total)
        })
        
        logger.warning(
            f"Invoice {invoice.id} marcado como atrasado - "
            f"{invoice.cliente.nome} - {dias_atraso} dias"
        )
    
    resultado = {
        'data_execucao': hoje.isoformat(),
        'total_atualizados': total_atualizados,
        'detalhes': detalhes
    }
    
    if total_atualizados > 0:
        logger.warning(f"{total_atualizados} invoices marcados como atrasados")
        itens = "\n".join(f"- {d['cliente']} {d['periodo']}: R$ {d['valor']:.2f}" for d in detalhes)
        notify(f"🔴 {total_atualizados} fatura(s) venceram sem pagamento:\n{itens}")
    else:
        logger.info("Nenhum invoice atrasado encontrado")
    
    return resultado


def task_agendar_mensagens_cobranca():
    """
    Agenda mensagens de cobrança para invoices pendentes.

    Regras:
    - 5 dias antes
    - 2 dias antes
    - No dia do vencimento

    Executar: Diariamente.
    """
    hoje = timezone.localdate()
    invoices_pendentes = Invoice.objects.filter(
        status='pendente',
        vencimento__gte=hoje,
    ).select_related('cliente')

    resultado = agendar_mensagens_cobranca(invoices_pendentes, hoje=hoje)

    logger.info(
        "Mensagens agendadas: %s criadas, %s ignoradas",
        resultado['criados'],
        resultado['ignorados'],
    )
    return resultado


def task_enviar_confirmacao_imediata(messagequeue_id):
    """
    Envia imediatamente a mensagem de confirmacao de pagamento via WAHA.

    Chamada pelo webhook da InfinitePay depois do commit do pagamento, na
    própria requisição (uma tentativa, timeout do WahaService = 10s). Se falhar,
    a mensagem continua 'pendente' e o task_processar_fila_waha reenvia.
    """
    try:
        mensagem = MessageQueue.objects.select_related('invoice', 'invoice__cliente').get(
            pk=messagequeue_id,
            tipo='confirmacao',
        )
    except MessageQueue.DoesNotExist:
        logger.error('task_enviar_confirmacao_imediata: MessageQueue %s nao encontrada', messagequeue_id)
        return

    if mensagem.status == 'enviado':
        logger.info('Confirmacao %s ja enviada, ignorando', messagequeue_id)
        return

    if not mensagem.telefone:
        logger.warning('Confirmacao %s sem telefone, marcando erro', messagequeue_id)
        registrar_falha_envio(mensagem)
        return

    try:
        WahaService().send_message(mensagem.telefone, mensagem.mensagem)
        marcar_mensagem_enviada(mensagem)
        logger.info('Confirmacao %s enviada com sucesso', messagequeue_id)
    except ContactNotFoundError as exc:
        # Numero nao existe no WhatsApp: falha definitiva, sem retry
        logger.error('Confirmacao %s: numero nao encontrado no WhatsApp (%s)', messagequeue_id, exc)
        registrar_falha_envio(mensagem, max_tentativas=1)
    except Exception as exc:
        # Fica 'pendente' (até 3 tentativas): task_processar_fila_waha reenvia.
        logger.warning('Falha ao enviar confirmacao %s: %s', messagequeue_id, exc)
        registrar_falha_envio(mensagem)


def _texto_atual(mensagem, hoje):
    """Texto montado na hora do envio (valor, link e data sempre atuais)."""
    if mensagem.tipo == 'atraso':
        return montar_mensagem_atraso(mensagem.invoice)
    return montar_mensagem_cobranca(mensagem.invoice, mensagem.tipo, data_referencia=hoje)


def _cobranca_enviada_recente(mensagem, hoje):
    """Outra cobrança da mesma fatura saiu hoje ou ontem."""
    inicio = timezone.make_aware(datetime.combine(hoje - timedelta(days=1), dtime.min))
    return MessageQueue.objects.filter(
        invoice_id=mensagem.invoice_id,
        tipo__in=TIPOS_COBRANCA,
        status='enviado',
        enviado_em__gte=inicio,
    ).exclude(pk=mensagem.pk).exists()


def task_processar_fila_waha(limite=6):
    """
    Processa a fila de mensagens pendentes e envia via WAHA. Confirmações primeiro.

    Executar: Algumas vezes por dia (dias úteis).
    """
    agora = timezone.now()
    hoje = timezone.localdate()
    mensagens = MessageQueue.objects.filter(
        status='pendente',
        agendado_para__lte=agora
    ).filter(
        models.Q(tipo='confirmacao') |
        (
            models.Q(tipo__in=TIPOS_COBRANCA) &
            models.Q(invoice__checkout_url__isnull=False) &
            ~models.Q(invoice__checkout_url='')
        )
    ).select_related('invoice', 'invoice__cliente').order_by(
        models.Case(models.When(tipo='confirmacao', then=0), default=1),
        'agendado_para',
    )[:limite]

    service = WahaService()
    enviados = 0
    falhas = 0
    descartadas = 0

    for mensagem in mensagens:
        if enviados:
            time.sleep(random.uniform(*PAUSA_ENTRE_ENVIOS))
        try:
            if mensagem.tipo in TIPOS_COBRANCA:
                if not mensagem.invoice.em_aberto:
                    remover_mensagens_cobranca_pendentes(mensagem.invoice)
                    descartadas += 1
                    continue
                if mensagem.tipo in ('5_dias', '2_dias') and mensagem.invoice.vencimento < hoje:
                    # Lembrete "vai vencer" que perdeu a hora: o de atraso cobre.
                    mensagem.delete()
                    descartadas += 1
                    continue
                if mensagem.tipo in ('5_dias', '2_dias') and _cobranca_enviada_recente(mensagem, hoje):
                    # Lembrete atrasado (fim de semana, WAHA fora) colaria no anterior: não manda 2 dias seguidos.
                    mensagem.delete()
                    descartadas += 1
                    continue
                texto = _texto_atual(mensagem, hoje)
                if mensagem.mensagem != texto:
                    mensagem.mensagem = texto
                    mensagem.save(update_fields=['mensagem'])

            if not mensagem.telefone:
                logger.warning('Mensagem %s sem telefone, marcando erro', mensagem.id)
                registrar_falha_envio(mensagem)
                falhas += 1
                continue
            service.send_message(mensagem.telefone, mensagem.mensagem)
            marcar_mensagem_enviada(mensagem)
            enviados += 1
        except ContactNotFoundError as exc:
            # Numero nao existe no WhatsApp: falha definitiva, sem retry
            logger.error('Mensagem %s: numero nao encontrado no WhatsApp (%s)', mensagem.id, exc)
            registrar_falha_envio(mensagem, max_tentativas=1)
            falhas += 1
        except Exception as exc:
            logger.error('Falha ao enviar mensagem %s: %s', mensagem.id, exc)
            registrar_falha_envio(mensagem)
            falhas += 1

    if falhas:
        notify(f"⚠️ Fila WAHA: {falhas} falha(s) de envio de cobrança ({enviados} enviada(s))")

    return {
        'processadas': len(mensagens),
        'enviadas': enviados,
        'descartadas': descartadas,
        'falhas': falhas,
    }


def task_agendar_mensagens_atraso():
    """
    Agenda mensagens de atraso a cada 3 dias apos o vencimento.

    Executar: Diariamente.
    """
    hoje = timezone.localdate()
    invoices_atrasadas = Invoice.objects.filter(
        vencimento__lt=hoje,
        status__in=['pendente', 'atrasado'],
    ).select_related('cliente')

    resultado = agendar_mensagens_atraso(invoices_atrasadas, hoje=hoje)

    logger.info(
        "Mensagens de atraso: %s criadas, %s ignoradas",
        resultado['criados'],
        resultado['ignorados'],
    )
    return resultado


def task_processar_checkouts_infinitepay(limite=100):
    """
    Reprocessa invoices pendentes sem checkout InfinitePay (retry seguro).

    Executar: Periodicamente.
    """
    invoices = Invoice.objects.filter(
        status__in=['pendente', 'atrasado'],
    ).filter(
        models.Q(checkout_url='') | models.Q(checkout_url__isnull=True) |
        models.Q(invoice_slug='') | models.Q(invoice_slug__isnull=True)
    ).select_related('cliente')[:limite]

    service = InfinitePayService()
    processadas = 0
    sucessos = 0
    falhas = 0

    for invoice in invoices:
        processadas += 1
        result = service.try_create_checkout(invoice)
        if result:
            sucessos += 1
        else:
            falhas += 1

    return {
        'processadas': processadas,
        'sucessos': sucessos,
        'falhas': falhas,
    }
