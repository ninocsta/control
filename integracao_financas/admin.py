from django.contrib import admin

from .models import FinancasOutbox
from .services import processar_pendentes


@admin.register(FinancasOutbox)
class FinancasOutboxAdmin(admin.ModelAdmin):
    list_display = ('external_id', 'acao', 'status', 'tentativas', 'atualizado_em', 'enviado_em')
    list_filter = ('status', 'acao')
    search_fields = ('external_id', 'ultimo_erro')
    readonly_fields = [f.name for f in FinancasOutbox._meta.fields]
    actions = ['reenviar']

    @admin.action(description='Reenviar agora')
    def reenviar(self, request, queryset):
        queryset.update(status=FinancasOutbox.STATUS_PENDENTE, tentativas=0)
        enviados, falhas = processar_pendentes(ids=list(queryset.values_list('id', flat=True)))
        self.message_user(request, f'{enviados} enviado(s), {falhas} falha(s).')
