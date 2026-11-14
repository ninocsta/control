from django.db import models


class FinancasOutbox(models.Model):
    """Último estado a enviar para o Finanças, um por external_id.

    Cada mudança sobrescreve a linha (o evento mais novo vence): o Finanças é
    idempotente por external_id, então só importa o estado final.
    """

    ACAO_UPSERT = 'upsert'
    ACAO_DELETE = 'delete'
    ACAO_CHOICES = [(ACAO_UPSERT, 'Enviar/atualizar'), (ACAO_DELETE, 'Apagar')]

    STATUS_PENDENTE = 'pendente'
    STATUS_ENVIADO = 'enviado'
    STATUS_ERRO = 'erro'
    STATUS_CHOICES = [
        (STATUS_PENDENTE, 'Pendente'),
        (STATUS_ENVIADO, 'Enviado'),
        (STATUS_ERRO, 'Erro (desistiu)'),
    ]

    external_id = models.CharField(max_length=80, unique=True)
    acao = models.CharField(max_length=10, choices=ACAO_CHOICES)
    payload = models.JSONField(null=True, blank=True)
    status = models.CharField(max_length=10, choices=STATUS_CHOICES, default=STATUS_PENDENTE, db_index=True)
    tentativas = models.PositiveSmallIntegerField(default=0)
    ultimo_erro = models.TextField(blank=True)
    criado_em = models.DateTimeField(auto_now_add=True)
    atualizado_em = models.DateTimeField(auto_now=True)
    enviado_em = models.DateTimeField(null=True, blank=True)

    class Meta:
        verbose_name = 'Envio para o Finanças'
        verbose_name_plural = 'Envios para o Finanças'
        ordering = ['-atualizado_em']

    def __str__(self):
        return f'{self.external_id} ({self.acao}, {self.status})'
