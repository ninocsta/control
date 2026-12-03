import os
from datetime import date, datetime
from decimal import Decimal
from unittest.mock import MagicMock, patch

import requests
from django.contrib.auth import get_user_model
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from clientes.models import Cliente
from contratos.models import Contrato
from invoices.models import AcordoParcelamento, Invoice, TasksOutbox
from invoices.services import acordo_service
from invoices.services.invoice_service import cancelar_fatura, registrar_pagamento

ENV = {'TASKS_API_URL': 'https://tasks.test/', 'TASKS_API_TOKEN': 'tk'}
HOJE = date(2026, 12, 3)
REF_URL = 'https://tasks.test/api/billing/payments/control-invoice:{}/'


def resposta(status=200, json=None):
    r = MagicMock()
    r.status_code = status
    r.text = '{}'
    r.json.return_value = json or {}
    return r


class Base(TestCase):
    def setUp(self):
        env = patch.dict(os.environ, ENV)
        env.start()
        self.addCleanup(env.stop)
        self.get = patch('invoices.services.acordo_service.requests.get',
                         return_value=resposta(json={'project': 'capta', 'balance': '21936.25'})).start()
        self.put = patch('invoices.services.acordo_service.requests.put', return_value=resposta()).start()
        self.delete = patch('invoices.services.acordo_service.requests.delete', return_value=resposta()).start()
        self.notify = patch('invoices.services.acordo_service.notify').start()
        patch('invoices.services.invoice_service.InfinitePayService.try_create_checkout', return_value=False).start()
        self.addCleanup(patch.stopall)
        self.cliente = Cliente.objects.create(nome='Capta', tipo='pessoa_juridica', email='c@x.com',
                                              vencimento_padrao=10)
        self.contrato = Contrato.objects.create(cliente=self.cliente, nome='Sistema', valor_mensal=Decimal('800'),
                                                data_inicio=date(2025, 1, 1))
        self.acordo = AcordoParcelamento.objects.create(contrato=self.contrato, valor_parcela=Decimal('1500.00'))

    def saldo(self, valor):
        self.get.return_value = resposta(json={'balance': valor})

    def gerar(self, hoje=HOJE):
        with self.captureOnCommitCallbacks(execute=True):
            return acordo_service.gerar_parcelas_acordo(hoje=hoje)

    def parcela(self, **kw):
        dados = dict(cliente=self.cliente, tipo='avulsa', mes_referencia=11, ano_referencia=2026,
                     valor_total=Decimal('1500.00'), vencimento=date(2026, 11, 10), acordo=self.acordo)
        dados.update(kw)
        return Invoice.objects.create(**dados)


class GeracaoTests(Base):
    def test_gera_parcela_cheia_com_vencimento_do_cliente(self):
        self.gerar()
        inv = self.acordo.parcelas.get()
        self.assertEqual((inv.valor_total, inv.vencimento, inv.descricao, inv.tipo),
                         (Decimal('1500.00'), date(2026, 12, 10), 'Acordo horas 12/2026', 'avulsa'))
        self.assertEqual(inv.itens_contrato.get().contrato, self.contrato)
        self.assertEqual(self.get.call_args.args[0], 'https://tasks.test/api/billing/')
        self.assertEqual(self.get.call_args.kwargs['headers']['Authorization'], 'Bearer tk')

    def test_saldo_menor_que_parcela_cobra_o_saldo(self):
        self.saldo('320.50')
        self.gerar()
        self.assertEqual(self.acordo.parcelas.get().valor_total, Decimal('320.50'))

    def test_nao_duplica_no_mes_nem_com_cancelada(self):
        self.gerar()
        cancelar_fatura(self.acordo.parcelas.get())
        self.gerar()
        self.assertEqual(self.acordo.parcelas.count(), 1)
        self.assertEqual(self.get.call_count, 1)  # nem consulta o tasks

    def test_desconta_parcela_em_aberto(self):
        self.parcela(status='atrasado')  # novembro, em aberto
        self.saldo('2000.00')
        self.gerar()
        self.assertEqual(self.acordo.parcelas.get(mes_referencia=12).valor_total, Decimal('500.00'))

    def test_aberto_cobre_o_saldo_nao_gera(self):
        self.parcela(status='pendente')
        self.saldo('1500.00')
        self.gerar()
        self.assertFalse(self.acordo.parcelas.filter(mes_referencia=12).exists())
        self.notify.assert_not_called()

    def test_saldo_zero_nao_gera_e_avisa_uma_vez_no_mes(self):
        self.saldo('0.00')
        self.gerar()
        self.gerar(hoje=date(2026, 12, 4))
        self.assertFalse(self.acordo.parcelas.exists())
        self.assertEqual(self.notify.call_count, 1)
        self.assertIn('zerou', self.notify.call_args.args[0])

    def test_tasks_fora_nao_gera_e_avisa(self):
        self.get.side_effect = requests.ConnectionError('down')
        self.gerar()
        self.assertFalse(self.acordo.parcelas.exists())
        self.assertIn('fora do ar', self.notify.call_args.args[0])
        self.get.side_effect = None
        self.gerar(hoje=date(2026, 12, 4))  # dia seguinte
        self.assertEqual(self.acordo.parcelas.count(), 1)

    def test_acordo_inativo_ou_sem_env_nao_gera(self):
        with patch.dict(os.environ, {'TASKS_API_URL': ''}):
            self.assertEqual(self.gerar(), 'tasks: não configurado')
        self.acordo.ativo = False
        self.acordo.save()
        self.gerar()
        self.assertFalse(Invoice.objects.exists())
        self.get.assert_not_called()


class PagamentoTests(Base):
    def test_pago_manda_put_e_estorno_manda_delete(self):
        inv = self.parcela()
        self.put.assert_not_called()  # pendente não vai
        with self.captureOnCommitCallbacks(execute=True):
            registrar_pagamento(inv, pago_em=timezone.make_aware(datetime(2026, 11, 12, 10)))
        self.assertEqual(self.put.call_args.args[0], REF_URL.format(inv.id))
        json = self.put.call_args.kwargs['json']
        self.assertEqual((json['amount'], json['received_at']), ('1500.00', '2026-11-12'))
        item = TasksOutbox.objects.get()
        self.assertEqual((item.ref, item.status), (f'control-invoice:{inv.id}', TasksOutbox.STATUS_ENVIADO))

        # salvar de novo sem mudar nada não reenvia
        with self.captureOnCommitCallbacks(execute=True):
            inv.save()
        self.assertEqual(self.put.call_count, 1)

        inv.status = 'pendente'
        inv.pago_em = None
        with self.captureOnCommitCallbacks(execute=True):
            inv.save()
        self.assertEqual(self.delete.call_args.args[0], REF_URL.format(inv.id))
        self.assertEqual(TasksOutbox.objects.get().acao, TasksOutbox.ACAO_DELETE)

    def test_fatura_sem_acordo_e_nao_paga_nao_vai(self):
        with self.captureOnCommitCallbacks(execute=True):
            inv = self.parcela(acordo=None)
            registrar_pagamento(inv)
            self.parcela(status='cancelado')
        self.put.assert_not_called()
        self.delete.assert_not_called()
        self.assertFalse(TasksOutbox.objects.exists())

    def test_falha_fica_pendente_e_job_reenvia(self):
        self.put.side_effect = requests.ConnectionError('down')
        inv = self.parcela()
        with self.captureOnCommitCallbacks(execute=True):
            registrar_pagamento(inv)
        item = TasksOutbox.objects.get()
        self.assertEqual((item.status, item.tentativas), (TasksOutbox.STATUS_PENDENTE, 1))
        self.put.side_effect = None
        self.assertEqual(acordo_service.task_processar_fila_tasks(), 'enviados=1 falhas=0')
        item.refresh_from_db()
        self.assertEqual(item.status, TasksOutbox.STATUS_ENVIADO)

    def test_409_para_e_avisa(self):
        self.put.return_value = resposta(409)
        with self.captureOnCommitCallbacks(execute=True):
            registrar_pagamento(self.parcela())
        self.assertEqual(TasksOutbox.objects.get().status, TasksOutbox.STATUS_ERRO)
        self.assertIn('HTTP 409', self.notify.call_args.args[0])

    def test_delete_404_e_ok(self):
        inv = self.parcela()
        with self.captureOnCommitCallbacks(execute=True):
            registrar_pagamento(inv)
        self.delete.return_value = resposta(404)
        inv.status = 'cancelado'
        with self.captureOnCommitCallbacks(execute=True):
            inv.save()
        self.assertEqual(TasksOutbox.objects.get().status, TasksOutbox.STATUS_ENVIADO)

    def test_paga_ainda_nao_confirmada_no_tasks_desconta_na_geracao(self):
        self.put.side_effect = requests.ConnectionError('down')
        with self.captureOnCommitCallbacks(execute=True):
            registrar_pagamento(self.parcela())
        self.saldo('2000.00')  # tasks ainda não abateu os 1500
        self.gerar()
        self.assertEqual(self.acordo.parcelas.get(mes_referencia=12).valor_total, Decimal('500.00'))


class FinancasTests(Base):
    def test_parcela_do_acordo_nao_vai_ao_financas_e_ja_enviada_vira_delete(self):
        from integracao_financas import services as fin
        fin._indisponivel_ate = 0.0
        post = patch('integracao_financas.services.requests.post', return_value=resposta()).start()
        delete = patch('integracao_financas.services.requests.delete', return_value=resposta(204)).start()
        with patch.dict(os.environ, {'FINANCAS_API_URL': 'https://fin.test', 'FINANCAS_API_TOKEN': 't'}):
            with self.captureOnCommitCallbacks(execute=True):
                registrar_pagamento(self.parcela())
            post.assert_not_called()

            avulsa = self.parcela(acordo=None)
            with self.captureOnCommitCallbacks(execute=True):
                registrar_pagamento(avulsa)
            post.assert_called_once()  # avulsa normal vai

            avulsa.acordo = self.acordo  # ligou ao acordo depois de enviada
            with self.captureOnCommitCallbacks(execute=True):
                avulsa.save()
            delete.assert_called_once()
            self.assertTrue(delete.call_args.args[0].endswith(f'invoice:{avulsa.id}'))


class PainelTests(Base):
    def test_ficha_mostra_acordo_saldo_e_badge(self):
        self.parcela()
        user = get_user_model().objects.create_user('a', password='x', is_staff=True)
        self.client.force_login(user)
        r = self.client.get(reverse('painel:cliente', args=[self.cliente.pk]))
        self.assertContains(r, 'Acordo de horas')
        self.assertContains(r, '21.936,25')
        self.assertContains(r, '<span class="tag">acordo</span>')
        r = self.client.get(reverse('painel:cobrancas') + '?mes=2026-11')
        self.assertContains(r, '<span class="tag">acordo</span>')

    def test_ficha_sem_tasks_nao_quebra(self):
        self.get.side_effect = requests.Timeout()
        self.client.force_login(get_user_model().objects.create_user('a', password='x', is_staff=True))
        r = self.client.get(reverse('painel:cliente', args=[self.cliente.pk]))
        self.assertContains(r, 'Acordo de horas')
        self.assertNotContains(r, 'Saldo devedor')
