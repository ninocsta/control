from django.db import models
from clientes.models import Cliente
from contratos.models import Contrato
from django.core.validators import MinValueValidator
from decimal import Decimal
from django.core.exceptions import ValidationError

# Create your models here.
class Invoice(models.Model):
    """
    Representa a cobrança mensal do cliente.
    
    Regras:
    - 1 invoice por cliente por mês (constraint)
    - Valor = soma dos contratos ativos no mês
    - Despesas NÃO entram aqui (são custos do sistema)
    - Webhook da InfinitePay altera status para pago
    """
    
    STATUS_CHOICES = [
        ('pendente', 'Pendente'),
        ('pago', 'Pago'),
        ('atrasado', 'Atrasado'),
        ('cancelado', 'Cancelado'),
    ]

    TIPO_CHOICES = [
        ('mensal', 'Mensalidade'),
        ('avulsa', 'Avulsa'),
    ]
    
    cliente = models.ForeignKey(
        Cliente,
        on_delete=models.PROTECT,
        related_name='invoices'
    )
    
    # Referência temporal
    mes_referencia = models.IntegerField(help_text="Mês (1-12)")
    ano_referencia = models.IntegerField(help_text="Ano (ex: 2025)")
    
    tipo = models.CharField(
        max_length=10, choices=TIPO_CHOICES, default='avulsa',
        help_text='Mensalidade é gerada pelo sistema (1 por contrato/mês); avulsa é lançada à mão.'
    )

    # Valores
    valor_total = models.DecimalField(
        max_digits=10,
        decimal_places=2,
        default=Decimal('0.00'),
        validators=[MinValueValidator(Decimal('0.00'))],
        help_text='Soma dos contratos vinculados (calculado ao salvar).'
    )
    
    # Descrição do serviço cobrado
    descricao = models.CharField(
        max_length=128,
        blank=True,
        help_text=(
            'Descrição específica desta cobrança (ex: "Desenvolvimento de feature X"). '
            'Quando preenchida, substitui a descrição padrão do cliente nas mensagens e no checkout. '
            'Deixe em branco para usar a descrição padrão do cliente. Máximo de 128 caracteres (limite do InfinitePay).'
        )
    )

    # Status e vencimento
    status = models.CharField(max_length=20, choices=STATUS_CHOICES, default='pendente')
    vencimento = models.DateField()
    
    # InfinitePay Integration
    order_nsu = models.CharField(max_length=100, blank=True, help_text="NSU do pedido InfinitePay")
    invoice_slug = models.CharField(max_length=100, blank=True, unique=True, null=True)
    checkout_url = models.URLField(max_length=500, blank=True, help_text="URL do checkout InfinitePay")
    transaction_nsu = models.CharField(max_length=100, blank=True, help_text="NSU da transação")
    capture_method = models.CharField(max_length=50, blank=True)
    receipt_url = models.URLField(blank=True, help_text="URL do recibo de pagamento")
    
    # Controle temporal
    criado_em = models.DateTimeField(auto_now_add=True)
    pago_em = models.DateTimeField(null=True, blank=True)

    acordo = models.ForeignKey(
        'AcordoParcelamento', on_delete=models.PROTECT, null=True, blank=True, related_name='parcelas',
        help_text='Parcela de acordo de horas (saldo no app tasks). Não vai ao Finanças; paga = baixa no tasks.'
    )

    @property
    def em_aberto(self):
        return self.status in ('pendente', 'atrasado')
    
    class Meta:
        verbose_name = 'Invoice'
        verbose_name_plural = 'Invoices'
        ordering = ['-ano_referencia', '-mes_referencia', '-criado_em']
        # Removida constraint única - permite múltiplos invoices por cliente/mês
        # (invoice mensal + invoices adicionais de horas extras, implementação, etc)
        indexes = [
            models.Index(fields=['mes_referencia', 'ano_referencia']),
            models.Index(fields=['status']),
            models.Index(fields=['vencimento']),
            models.Index(fields=['cliente', 'mes_referencia', 'ano_referencia']),
        ]
    
    def __str__(self):
        return f"Invoice {self.cliente.nome} - {self.mes_referencia:02d}/{self.ano_referencia} - R$ {self.valor_total}"
    
    @property
    def descricao_efetiva(self) -> str:
        """
        Descrição resolvida com fallback em três níveis:
          1. invoice.descricao  (manual, específico desta cobrança)
          2. cliente.descricao_cobranca  (padrão do cliente)
          3. INFINITEPAY_ITEM_DESCRIPTION env var  (padrão do sistema)
        """
        import os
        return (
            self.descricao.strip()
            or getattr(self.cliente, 'descricao_cobranca', '').strip()
            or os.getenv('INFINITEPAY_ITEM_DESCRIPTION') or 'Mensalidade de serviços contratados'
        )

    def clean(self):
        if not 1 <= self.mes_referencia <= 12:
            raise ValidationError('Mês deve estar entre 1 e 12')
    

class InvoiceContrato(models.Model):
    """
    Vínculo entre Invoice e Contrato, permitindo alocar receita por contrato.
    
    Observações:
    - Incremental: não altera Invoice existente
    - Permite coexistência com lógica antiga (fallback)
    """
    invoice = models.ForeignKey(
        Invoice,
        on_delete=models.PROTECT,
        related_name='itens_contrato'
    )
    contrato = models.ForeignKey(
        Contrato,
        on_delete=models.PROTECT,
        related_name='itens_invoice'
    )
    valor = models.DecimalField(
        max_digits=10,
        decimal_places=2,
        validators=[MinValueValidator(Decimal('0.00'))]
    )
    criado_em = models.DateTimeField(auto_now_add=True)
    
    class Meta:
        verbose_name = 'Invoice x Contrato'
        verbose_name_plural = 'Invoices x Contratos'
        ordering = ['-criado_em']
        constraints = [
            models.UniqueConstraint(
                fields=['invoice', 'contrato'],
                name='unique_invoice_contrato'
            ),
        ]
        indexes = [
            models.Index(fields=['invoice']),
            models.Index(fields=['contrato']),
        ]
    
    def __str__(self):
        return f"Invoice {self.invoice.id} → {self.contrato} (R$ {self.valor})"


class MessageQueue(models.Model):
    """
    Fila de mensagens para cobrança e confirmação de pagamento.
    """
    TIPO_CHOICES = [
        ('5_dias', '5 dias antes'),
        ('2_dias', '2 dias antes'),
        ('no_dia', 'No dia'),
        ('atraso', 'Atraso'),
        ('confirmacao', 'Confirmação'),
    ]

    STATUS_CHOICES = [
        ('pendente', 'Pendente'),
        ('enviado', 'Enviado'),
        ('erro', 'Erro'),
    ]

    invoice = models.ForeignKey(
        Invoice,
        on_delete=models.PROTECT,
        related_name='mensagens'
    )
    telefone = models.CharField(max_length=20, blank=True, null=True)
    mensagem = models.TextField()
    tipo = models.CharField(max_length=20, choices=TIPO_CHOICES)
    agendado_para = models.DateTimeField()
    status = models.CharField(max_length=20, choices=STATUS_CHOICES, default='pendente')
    tentativas = models.PositiveSmallIntegerField(default=0)
    enviado_em = models.DateTimeField(null=True, blank=True)

    class Meta:
        verbose_name = 'Fila de Mensagens'
        verbose_name_plural = 'Fila de Mensagens'
        ordering = ['agendado_para']
        constraints = [
            models.UniqueConstraint(
                fields=['invoice', 'tipo'],
                name='unique_messagequeue_invoice_tipo'
            ),
        ]
        indexes = [
            models.Index(fields=['status', 'agendado_para'], name='msgqueue_status_agendado_idx'),
            models.Index(fields=['invoice'], name='msgqueue_invoice_idx'),
        ]

    def __str__(self):
        return f"{self.get_tipo_display()} - Invoice {self.invoice_id} ({self.get_status_display()})"


class AcordoParcelamento(models.Model):
    """Dívida de horas (saldo vive no app tasks) paga em parcela fixa mensal junto com a mensalidade.

    O job `gerar_parcelas_acordo` cria 1 avulsa por mês: min(valor_parcela, saldo do tasks − parcelas em aberto).
    """
    contrato = models.ForeignKey(Contrato, on_delete=models.PROTECT, related_name='acordos')
    valor_parcela = models.DecimalField(max_digits=10, decimal_places=2, validators=[MinValueValidator(Decimal('0.01'))])
    ativo = models.BooleanField(default=True)
    observacao = models.TextField(blank=True)
    criado_em = models.DateTimeField(auto_now_add=True)
    aviso_saldo_zero_em = models.DateField(
        null=True, blank=True, editable=False, help_text='Último aviso de dívida zerada (1 por mês).'
    )

    class Meta:
        verbose_name = 'Acordo de parcelamento'
        verbose_name_plural = 'Acordos de parcelamento'
        ordering = ['-criado_em']

    def __str__(self):
        return f'Acordo {self.contrato} - R$ {self.valor_parcela}/mês'


class TasksOutbox(models.Model):
    """Último estado do pagamento de uma parcela de acordo a enviar ao app tasks, um por ref."""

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

    ref = models.CharField(max_length=80, unique=True)
    acao = models.CharField(max_length=10, choices=ACAO_CHOICES)
    payload = models.JSONField(null=True, blank=True)
    status = models.CharField(max_length=10, choices=STATUS_CHOICES, default=STATUS_PENDENTE, db_index=True)
    tentativas = models.PositiveSmallIntegerField(default=0)
    ultimo_erro = models.TextField(blank=True)
    criado_em = models.DateTimeField(auto_now_add=True)
    atualizado_em = models.DateTimeField(auto_now=True)
    enviado_em = models.DateTimeField(null=True, blank=True)

    class Meta:
        verbose_name = 'Envio para o tasks'
        verbose_name_plural = 'Envios para o tasks'
        ordering = ['-atualizado_em']

    def __str__(self):
        return f'{self.ref} ({self.acao}, {self.status})'
