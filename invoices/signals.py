"""Parcela de acordo paga/estornada -> outbox do tasks (acordo_service.agendar), após o commit.

Todos os caminhos de baixa (webhook, registrar_pagamento, admin, painel) salvam a Invoice com .save().
"""
import logging

from django.db.models.signals import post_delete, post_save

from .models import Invoice, TasksOutbox

log = logging.getLogger(__name__)


def _mudou(sender, instance, raw=False, **kwargs):
    from .services import acordo_service
    if raw or not acordo_service.configurado():
        return
    try:
        if instance.acordo_id or TasksOutbox.objects.filter(ref=acordo_service.ref(instance.pk)).exists():
            acordo_service.agendar(instance.pk)
    except Exception:
        log.exception('tasks: signal')


post_save.connect(_mudou, sender=Invoice, dispatch_uid='tasks_post_invoice')
post_delete.connect(_mudou, sender=Invoice, dispatch_uid='tasks_del_invoice')
