import json
import os
import uuid
from datetime import date, datetime
from decimal import Decimal
from io import StringIO
from unittest.mock import MagicMock, patch

import requests
from django.contrib.auth import get_user_model
from django.core.management import call_command
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from clientes.models import Cliente
from invoices.models import Invoice
from invoices.services.invoice_service import registrar_pagamento
from salao.models import (
    CategoriaDespesaSalao,
    DespesaSalao,
    FormaPagamentoSalao,
    LancamentoSalao,
    ServicoSalao,
)

from . import services
from .models import FinancasOutbox

ENV = {'FINANCAS_API_URL': 'https://fin.test/', 'FINANCAS_API_TOKEN': 'tok'}


def resposta(status=200):
    r = MagicMock()
    r.status_code = status
    r.text = '{}'
    return r


class Base(TestCase):
    def setUp(self):
        services._indisponivel_ate = 0.0
        env = patch.dict(os.environ, ENV)
        env.start()
        self.addCleanup(env.stop)
        self.post = patch('integracao_financas.services.requests.post', return_value=resposta()).start()
        self.delete = patch('integracao_financas.services.requests.delete', return_value=resposta(204)).start()
        self.addCleanup(patch.stopall)

        self.cliente = Cliente.objects.create(nome='ACME', tipo='pessoa_juridica', email='a@x.com')
        self.servico = ServicoSalao.objects.create(nome='Corte', valor_padrao=Decimal('80'))
        self.pix = FormaPagamentoSalao.objects.create(codigo='PX', nome='Pix')
        self.categoria = CategoriaDespesaSalao.objects.create(nome='Aluguel')

    def enviados(self):
        return [item for call in self.post.call_args_list for item in call.kwargs['json']]

    def invoice(self, **kw):
        dados = dict(cliente=self.cliente, mes_referencia=3, ano_referencia=2026, tipo='mensal',
                     valor_total=Decimal('199.90'), vencimento=date(2026, 3, 10))
        dados.update(kw)
        return Invoice.objects.create(**dados)

    def lancamento(self, **kw):
        dados = dict(data=date(2026, 3, 15), servico=self.servico, forma_pagamento=self.pix,
                     valor_bruto=Decimal('100'), valor_taxa=Decimal('1.50'), valor_cobrado=Decimal('98.50'))
        dados.update(kw)
        return LancamentoSalao.objects.create(**dados)


class InvoiceTests(Base):
    def test_pagar_envia_income_mensalidades(self):
        inv = self.invoice()
        self.post.assert_not_called()  # pendente não vai
        pago_em = timezone.make_aware(datetime(2026, 3, 12, 10, 0))
        with self.captureOnCommitCallbacks(execute=True):
            registrar_pagamento(inv, pago_em=pago_em)

        self.assertEqual(self.enviados(), [{
            'external_id': f'invoice:{inv.id}', 'kind': 'INCOME', 'date': '2026-03-12', 'amount': '199.90',
            'description': 'Mensalidade 03/2026 - ACME', 'category': 'mensalidades', 'person': 'nicolas',
        }])
        call = self.post.call_args
        self.assertEqual(call.args[0], 'https://fin.test/api/v1/external-entries')
        self.assertEqual(call.kwargs['headers']['Authorization'], 'Bearer tok')
        self.assertEqual(FinancasOutbox.objects.get().status, FinancasOutbox.STATUS_ENVIADO)

    def test_voltar_de_pago_manda_delete_e_pendente_nao(self):
        inv = self.invoice(status='pago', pago_em=timezone.now())
        inv.status = 'pendente'
        with self.captureOnCommitCallbacks(execute=True):
            inv.save()
        self.delete.assert_called_once()
        self.assertEqual(self.delete.call_args.args[0], f'https://fin.test/api/v1/external-entries/invoice:{inv.id}')

        self.delete.reset_mock()
        inv.vencimento = date(2026, 3, 20)
        with self.captureOnCommitCallbacks(execute=True):
            inv.save()
        self.delete.assert_not_called()

    def test_sem_configuracao_e_noop(self):
        with patch.dict(os.environ, {'FINANCAS_API_URL': '', 'FINANCAS_API_TOKEN': ''}):
            with self.captureOnCommitCallbacks(execute=True):
                self.invoice(status='pago', pago_em=timezone.now())
        self.post.assert_not_called()
        self.assertFalse(FinancasOutbox.objects.exists())


class SalaoTests(Base):
    def test_lancamento_vai_ao_lancar_marcando_conferencia_e_permuta_nao(self):
        with self.captureOnCommitCallbacks(execute=True):
            lanc = self.lancamento()
            self.lancamento(permuta=True, forma_pagamento=None, conferido=True, valor_cobrado=Decimal('80'))
        esperado = {
            'external_id': f'salao-lancamento:{lanc.id}', 'kind': 'INCOME', 'date': '2026-03-15',
            'amount': '98.50', 'description': 'Salão: Corte (Pix)', 'category': 'salario-salao',
            'person': 'geisla', 'pending_check': True,
        }
        self.assertEqual(self.enviados(), [esperado])

        lanc.conferido = True
        with self.captureOnCommitCallbacks(execute=True):
            lanc.save()
        self.assertEqual(self.enviados()[-1], {**esperado, 'pending_check': False})

        with self.captureOnCommitCallbacks(execute=True):
            lanc.delete()
        self.delete.assert_called_once()

    def test_lancamento_em_dinheiro_vai_para_caixa_salao(self):
        dinheiro = FormaPagamentoSalao.objects.create(codigo='DN', nome='Dinheiro', concilia_extrato=False)
        with self.captureOnCommitCallbacks(execute=True):
            lanc = self.lancamento(forma_pagamento=dinheiro, conferido=True)
        payload = self.enviados()[0]
        self.assertEqual(payload['external_id'], f'salao-lancamento:{lanc.id}')
        self.assertEqual(payload['account'], 'caixa-salao')

    def test_conferir_dia_em_massa_reenvia_e_desconferir_volta_pendente(self):
        user = get_user_model().objects.create_superuser('adm', 'adm@x.com', 'x')
        self.client.force_login(user)
        with self.captureOnCommitCallbacks(execute=True):
            a, b = self.lancamento(), self.lancamento(valor_cobrado=Decimal('10'))
        self.post.reset_mock()
        with self.captureOnCommitCallbacks(execute=True):
            self.client.post(reverse('salao:conferencia'), {'action': 'conferir_dia', 'ano': 2026, 'mes': 3, 'dia': 15})
        enviados = self.enviados()
        self.assertEqual(sorted(p['external_id'] for p in enviados),
                         sorted([f'salao-lancamento:{a.id}', f'salao-lancamento:{b.id}']))
        self.assertTrue(all(p['pending_check'] is False for p in enviados))
        self.assertEqual(self.post.call_count, 1)  # um lote só

        self.post.reset_mock()
        with self.captureOnCommitCallbacks(execute=True):
            self.client.post(reverse('salao:conferencia'), {'action': 'desconferir_mes', 'ano': 2026, 'mes': 3})
        self.delete.assert_not_called()
        self.assertTrue(all(p['pending_check'] is True for p in self.enviados()))

    def test_despesa_parcelada_leva_parcelas(self):
        grupo = uuid.uuid4()
        with self.captureOnCommitCallbacks(execute=True):
            for n in (1, 2):
                DespesaSalao.objects.create(
                    data=date(2026, 3 + n - 1, 5), categoria=self.categoria, valor=Decimal('150'),
                    grupo_parcelamento_id=grupo, parcela_numero=n, parcelas_total=2, observacao='Março',
                )
        ultimo = self.enviados()[-1]
        self.assertEqual(ultimo['kind'], 'EXPENSE')
        self.assertEqual(ultimo['category'], 'salao')
        self.assertEqual(ultimo['description'], 'Salão: Aluguel - Março')
        self.assertEqual((ultimo['installment_number'], ultimo['installment_total'], ultimo['purchase_total']),
                         (2, 2, '300.00'))

    def test_despesa_pela_tela_bulk_create_envia(self):
        user = get_user_model().objects.create_superuser('adm', 'adm@x.com', 'x')
        self.client.force_login(user)
        with self.captureOnCommitCallbacks(execute=True):
            self.client.post(reverse('salao:despesas'), {
                'action': 'create_despesa', 'ano': 2026, 'mes': 3, 'data': '2026-03-05',
                'categoria_id': self.categoria.id, 'valor': '90,00', 'parcelas': 3,
            })
        self.assertEqual(DespesaSalao.objects.count(), 3)
        self.assertEqual([p['installment_number'] for p in self.enviados()], [1, 2, 3])


class FilaTests(Base):
    def test_falha_fica_pendente_e_retry_envia(self):
        self.post.side_effect = requests.ConnectionError('down')
        with self.captureOnCommitCallbacks(execute=True):
            self.invoice(status='pago', pago_em=timezone.now())
        item = FinancasOutbox.objects.get()
        self.assertEqual((item.status, item.tentativas), (FinancasOutbox.STATUS_PENDENTE, 1))

        self.post.side_effect = None
        self.post.return_value = resposta()
        services._indisponivel_ate = 0.0
        self.assertEqual(services.task_processar_fila_financas(), 'enviados=1 falhas=0')
        item.refresh_from_db()
        self.assertEqual(item.status, FinancasOutbox.STATUS_ENVIADO)

    @patch('integracao_financas.services.notify')
    def test_falha_persistente_avisa_telegram(self, notify):
        self.post.return_value = resposta(500)
        with self.captureOnCommitCallbacks(execute=True):
            self.invoice(status='pago', pago_em=timezone.now())
        for _ in range(services.MAX_TENTATIVAS):
            services.processar_pendentes()
        item = FinancasOutbox.objects.get()
        self.assertEqual(item.status, FinancasOutbox.STATUS_ERRO)
        notify.assert_called_once()
        self.assertIn(item.external_id, notify.call_args.args[0])

    def test_delete_404_conta_como_ok(self):
        self.delete.return_value = resposta(404)
        services.registrar_exclusao('invoice:999')
        self.assertEqual(services.processar_pendentes(), (1, 0))

    def test_erro_4xx_no_lote_isola_item_ruim(self):
        def post(url, json, **kw):
            return resposta(400 if len(json) > 1 or json[0]['amount'] == '1.00' else 200)
        self.post.side_effect = post
        services.gravar('a', {'external_id': 'a', 'amount': '1.00'})
        services.gravar('b', {'external_id': 'b', 'amount': '2.00'})
        self.assertEqual(services.processar_pendentes(), (1, 1))
        self.assertEqual(FinancasOutbox.objects.get(external_id='b').status, FinancasOutbox.STATUS_ENVIADO)


class SyncCommandTests(Base):
    def test_sync_envia_periodo_e_dry_run_nao(self):
        with patch.dict(os.environ, {'FINANCAS_API_URL': ''}):  # cria sem disparar signal
            self.invoice(status='pago', pago_em=timezone.make_aware(datetime(2026, 3, 12)))
            self.invoice(status='pago', pago_em=timezone.make_aware(datetime(2026, 1, 12)))
            self.lancamento(conferido=True)
            self.lancamento()  # não conferido também vai (pending_check)

        out = StringIO()
        call_command('financas_sync', '--since', '2026-03-01', '--dry-run', stdout=out)
        self.post.assert_not_called()
        linhas = out.getvalue().splitlines()
        self.assertEqual(len(linhas), 4)
        self.assertEqual(json.loads(linhas[0])['category'], 'mensalidades')

        call_command('financas_sync', '--since', '2026-03-01', stdout=StringIO())
        self.assertEqual(len(self.enviados()), 3)
        self.assertEqual(FinancasOutbox.objects.filter(status='enviado').count(), 3)
