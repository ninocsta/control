"""Dispara o envio para o Finanças quando invoice/salão mudam de estado.

pre_save guarda se o registro já estava no Finanças; post_save manda upsert se
continua enviável ou DELETE se deixou de ser. Updates em massa (`.update()`)
não passam por aqui: quem faz chama `services.agendar` (ver salao/views.py).
"""
import logging

from django.db.models.signals import post_delete, post_save, pre_save

from invoices.models import Invoice
from salao.models import DespesaSalao, LancamentoSalao, MovimentoEstoqueSalao

from . import services

log = logging.getLogger(__name__)
MODELOS = (Invoice, LancamentoSalao, MovimentoEstoqueSalao, DespesaSalao)


def _antes(sender, instance, **kwargs):
    instance._financas_antes = False
    if not services.configurado() or not instance.pk:
        return
    try:
        anterior = sender.objects.filter(pk=instance.pk).first()
        instance._financas_antes = bool(anterior and services.enviavel(anterior))
    except Exception:
        log.exception('financas: pre_save')


def _depois(sender, instance, raw=False, **kwargs):
    if raw or not services.configurado():
        return
    try:
        if services.enviavel(instance) or getattr(instance, '_financas_antes', False):
            services.agendar(sender, [instance.pk])
    except Exception:
        log.exception('financas: post_save')


def _apagado(sender, instance, **kwargs):
    if not services.configurado():
        return
    try:
        if services.enviavel(instance):
            services.agendar(sender, [], excluidos=[services.external_id(instance)])
    except Exception:
        log.exception('financas: post_delete')


for _modelo in MODELOS:
    pre_save.connect(_antes, sender=_modelo, dispatch_uid=f'financas_pre_{_modelo.__name__}')
    post_save.connect(_depois, sender=_modelo, dispatch_uid=f'financas_post_{_modelo.__name__}')
    post_delete.connect(_apagado, sender=_modelo, dispatch_uid=f'financas_del_{_modelo.__name__}')
