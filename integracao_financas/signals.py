"""Dispara o envio para o Finanças quando invoice/salão mudam de estado.

pre_save guarda se o registro já estava no Finanças; post_save manda upsert se
continua enviável ou DELETE se deixou de ser. Updates em massa (`.update()`)
não passam por aqui: quem faz chama `services.agendar` (ver salao/views.py).
DespesaSalao de origem financas: não vira external-entry; edição/exclusão feita aqui avisa o Finanças
(`services.agendar_retorno`), exceto a que veio do próprio Finanças (`_via_financas`, inbound.py).
"""
import logging

from django.db.models.signals import post_delete, post_save, pre_save

from invoices.models import Invoice
from salao.models import ComissaoMensalSalao, DespesaSalao, LancamentoSalao, MovimentoEstoqueSalao

from . import services

log = logging.getLogger(__name__)
MODELOS = (Invoice, LancamentoSalao, MovimentoEstoqueSalao, DespesaSalao, ComissaoMensalSalao)


def _mes(instance):
    """(ano, mes) da comissão afetada por um LancamentoSalao."""
    return (instance.data.year, instance.data.month)


def _origem_financas(sender, instance):
    return sender is DespesaSalao and instance.origem == DespesaSalao.ORIGEM_FINANCAS


def _retorno(instance):
    if not getattr(instance, '_via_financas', False):
        services.agendar_retorno(instance.pk, instance.ref_externa)


def _antes(sender, instance, **kwargs):
    instance._financas_antes = False
    instance._financas_meses = ()
    if not services.configurado() or not instance.pk:
        return
    try:
        anterior = sender.objects.filter(pk=instance.pk).first()
        instance._financas_antes = bool(anterior and services.enviavel(anterior))
        if anterior and sender is LancamentoSalao:
            instance._financas_meses = (_mes(anterior),)  # mudou de mês: recalcula o antigo também
    except Exception:
        log.exception('financas: pre_save')


def _depois(sender, instance, raw=False, **kwargs):
    if raw or not services.configurado():
        return
    try:
        if _origem_financas(sender, instance):
            return _retorno(instance)
        meses = getattr(instance, '_financas_meses', ())
        if services.enviavel(instance) or getattr(instance, '_financas_antes', False):
            services.agendar(sender, [instance.pk], meses=meses)
        elif sender is LancamentoSalao:  # permuta: não vai, mas a comissão do mês pode ter mudado
            services.agendar(sender, [], meses={_mes(instance), *meses})
    except Exception:
        log.exception('financas: post_save')


def _apagado(sender, instance, **kwargs):
    if not services.configurado():
        return
    try:
        if _origem_financas(sender, instance):
            return _retorno(instance)
        meses = {_mes(instance)} if sender is LancamentoSalao else ()
        if services.enviavel(instance):
            services.agendar(sender, [], excluidos=[services.external_id(instance)], meses=meses)
        elif meses:
            services.agendar(sender, [], meses=meses)
    except Exception:
        log.exception('financas: post_delete')


for _modelo in MODELOS:
    pre_save.connect(_antes, sender=_modelo, dispatch_uid=f'financas_pre_{_modelo.__name__}')
    post_save.connect(_depois, sender=_modelo, dispatch_uid=f'financas_post_{_modelo.__name__}')
    post_delete.connect(_apagado, sender=_modelo, dispatch_uid=f'financas_del_{_modelo.__name__}')
