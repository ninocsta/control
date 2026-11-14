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
    ComissaoMensalSalao,
    DespesaSalao,
    FormaPagamentoSalao,
    LancamentoSalao,
    MovimentoEstoqueSalao,
    ProdutoSalao,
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

    def enviados(self, comissao=False):
        # comissão do mês vai junto com cada lançamento: testada à parte (ComissaoTests)
        itens = [item for call in self.post.call_args_list for item in call.kwargs['json']]
        return [i for i in itens if i['external_id'].startswith('salao-comissao:') == comissao]

    def comissoes(self):
        return self.enviados(comissao=True)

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
            'person': 'geisla', 'pending_check': True, 'fee': '1.50',
        }
        self.assertEqual(self.enviados(), [esperado])

        lanc.conferido = True
        with self.captureOnCommitCallbacks(execute=True):
            lanc.save()
        self.assertEqual(self.enviados()[-1], {**esperado, 'pending_check': False})

        lanc_id = lanc.id
        with self.captureOnCommitCallbacks(execute=True):
            lanc.delete()
        apagados = sorted(c.args[0].rsplit('/', 1)[1] for c in self.delete.call_args_list)
        self.assertEqual(apagados, ['salao-comissao:2026-03', f'salao-lancamento:{lanc_id}'])

    def test_fee_so_quando_tem_taxa(self):
        lanc = self.lancamento(valor_taxa=Decimal('0'), valor_cobrado=Decimal('100'))
        self.assertNotIn('fee', services.montar_payload(lanc))
        venda = MovimentoEstoqueSalao(
            data=date(2026, 3, 15), produto=ProdutoSalao(nome='Shampoo'), tipo='SAIDA', motivo='VENDA',
            quantidade=Decimal('2'), valor_bruto_venda=Decimal('60'), valor_taxa=Decimal('2.40'),
            valor_liquido_venda=Decimal('57.60'),
        )
        payload = services._venda_payload(venda)
        self.assertEqual((payload['amount'], payload['fee']), ('57.60', '2.40'))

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
        self.assertEqual((ultimo['category'], ultimo['person']), ('salao-outros', 'salao'))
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


class ComissaoTests(Base):
    def test_comissao_do_mes_segue_o_dashboard_e_reenvia(self):
        with self.captureOnCommitCallbacks(execute=True):
            lanc = self.lancamento()  # 98,50 líquido
            self.lancamento(sem_comissao=True, valor_cobrado=Decimal('50'))
            self.lancamento(permuta=True, forma_pagamento=None, valor_cobrado=Decimal('80'))
            self.lancamento(data=date(2026, 3, 31), valor_cobrado=Decimal('101.50'))
        ultimo = self.comissoes()[-1]
        self.assertEqual(ultimo, {
            'external_id': 'salao-comissao:2026-03', 'kind': 'EXPENSE', 'date': '2026-03-01', 'amount': '40.00',
            'description': 'Salão: comissão Geisla 03/2026 (20% de R$ 200.00)', 'category': 'salao-comissao',
            'person': 'salao',
        })

        lanc.data = date(2026, 4, 2)  # mudou de mês: recalcula os dois
        with self.captureOnCommitCallbacks(execute=True):
            lanc.save()
        por_mes = {p['external_id']: p['amount'] for p in self.comissoes()}
        self.assertEqual(por_mes['salao-comissao:2026-03'], '20.30')
        self.assertEqual(por_mes['salao-comissao:2026-04'], '19.70')

        with self.captureOnCommitCallbacks(execute=True):
            ComissaoMensalSalao.objects.create(ano=2026, mes=4, percentual=Decimal('20'),
                                               valor_pago_override=Decimal('25'))
        self.assertEqual(self.comissoes()[-1]['amount'], '25.00')

        with self.captureOnCommitCallbacks(execute=True):
            lanc.delete()
            ComissaoMensalSalao.objects.filter(ano=2026, mes=4).delete()
        self.assertIn('salao-comissao:2026-04', [c.args[0].rsplit('/', 1)[1] for c in self.delete.call_args_list])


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
        self.assertEqual(len(linhas), 5)  # invoice de março + 2 lançamentos + comissão de março + resumo
        self.assertEqual(json.loads(linhas[0])['category'], 'mensalidades')
        self.assertEqual(json.loads(linhas[3])['external_id'], 'salao-comissao:2026-03')

        call_command('financas_sync', '--since', '2026-03-01', stdout=StringIO())
        self.assertEqual((len(self.enviados()), len(self.comissoes())), (3, 1))
        self.assertEqual(FinancasOutbox.objects.filter(status='enviado').count(), 4)


INBOUND = {'FINANCAS_INBOUND_TOKEN': 'in-tok'}


def despesa_fin(ref='501', **kw):
    d = {'ref': ref, 'kind': 'produtos', 'category': 'salao-produtos', 'date': '2026-11-10', 'amount': '50.00',
         'description': 'RIGOLIM COSMETICOS', 'merchant': 'Rigolim Cosmeticos Ltda', 'counterparty_name': '',
         'note': '', 'account': 'Nu', 'installment_number': None, 'installment_total': None,
         'purchase_total': None, 'group': None, 'updated_at': '2026-11-10T12:00:00+00:00'}
    d.update(kw)
    return d


class InboundTests(Base):
    """D34: Finanças → Control (despesa achada no banco) e edição/exclusão aqui voltando ao Finanças."""

    def setUp(self):
        super().setUp()
        env = patch.dict(os.environ, INBOUND)
        env.start()
        self.addCleanup(env.stop)
        self.put = patch('integracao_financas.services.requests.put', return_value=resposta()).start()

    def chamar(self, metodo, ref, dados=None, token='in-tok'):
        with self.captureOnCommitCallbacks(execute=True):
            return getattr(self.client, metodo)(
                f'/api/financas/despesas/{ref}', data=json.dumps(dados or {}), content_type='application/json',
                HTTP_AUTHORIZATION=f'Bearer {token}',
            )

    def test_auth(self):
        self.assertEqual(self.chamar('put', '1', despesa_fin(), token='x').status_code, 401)
        with patch.dict(os.environ, {'FINANCAS_INBOUND_TOKEN': ''}):
            self.assertEqual(self.chamar('put', '1', despesa_fin()).status_code, 503)
        self.assertEqual(self.chamar('put', '1', despesa_fin(kind='obra')).status_code, 400)

    def test_produtos_usa_categoria_do_estabelecimento_ou_cria_e_nao_volta(self):
        rigolim = CategoriaDespesaSalao.objects.create(nome='Rigolim')
        r = self.chamar('put', '501', despesa_fin())
        self.assertEqual(r.status_code, 201, r.content)
        d = DespesaSalao.objects.get(ref_externa='501')
        self.assertEqual((d.categoria, d.origem, d.valor, d.observacao), (rigolim, 'financas', Decimal('50.00'),
                                                                          'RIGOLIM COSMETICOS'))
        self.post.assert_not_called()  # não volta como external-entry
        self.put.assert_not_called()  # nem como retorno

        self.chamar('put', '502', despesa_fin(ref='502', merchant='DROGASIL S/A 123', description='DROGASIL'))
        self.assertEqual(DespesaSalao.objects.get(ref_externa='502').categoria.nome, 'Drogasil')

        r = self.chamar('put', '501', despesa_fin(amount='55.00'))  # atualiza
        self.assertEqual(r.status_code, 200)
        self.assertEqual(DespesaSalao.objects.get(ref_externa='501').valor, Decimal('55.00'))
        self.assertEqual(DespesaSalao.objects.filter(origem='financas').count(), 2)

    def test_auxiliar_subcategoria_pelo_primeiro_nome(self):
        aux = CategoriaDespesaSalao.objects.create(nome='Auxiliar')
        mari = aux.subcategorias.create(nome='Mari')
        self.chamar('put', '1', despesa_fin(ref='1', kind='auxiliar', category='salao-auxiliar',
                                             counterparty_name='MARIANA DA SILVA'))
        self.chamar('put', '2', despesa_fin(ref='2', kind='auxiliar', category='salao-auxiliar',
                                             counterparty_name='Joana Souza'))
        self.chamar('put', '3', despesa_fin(ref='3', kind='outros', category='salao-outros'))
        a, b, c = (DespesaSalao.objects.get(ref_externa=r) for r in '123')
        self.assertEqual((a.categoria, a.subcategoria), (aux, mari))
        self.assertEqual(b.subcategoria.nome, 'Joana')
        self.assertEqual(c.categoria.nome, 'Outros')

    def test_parcelas_no_mesmo_grupo(self):
        for n in (1, 2):
            self.chamar('put', str(n), despesa_fin(ref=str(n), installment_number=n, installment_total=3,
                                                   group='abc', purchase_total='150.00'))
        a, b = DespesaSalao.objects.filter(origem='financas').order_by('parcela_numero')
        self.assertIsNotNone(a.grupo_parcelamento_id)
        self.assertEqual(a.grupo_parcelamento_id, b.grupo_parcelamento_id)
        self.assertEqual((b.parcela_numero, b.parcelas_total), (2, 3))

    def test_editar_e_apagar_aqui_avisa_financas_e_delete_de_la_nao(self):
        self.chamar('put', '501', despesa_fin())
        d = DespesaSalao.objects.get(ref_externa='501')
        d.valor, d.observacao = Decimal('40'), 'parte'
        with self.captureOnCommitCallbacks(execute=True):
            d.save()
        self.post.assert_not_called()
        call = self.put.call_args
        self.assertEqual(call.args[0], 'https://fin.test/api/v1/salao-expenses/501')
        self.assertEqual({k: call.kwargs['json'][k] for k in ('amount', 'note', 'category')},
                         {'amount': '40.00', 'note': 'parte', 'category': 'salao-produtos'})
        with self.captureOnCommitCallbacks(execute=True):
            d.delete()
        self.assertEqual(self.delete.call_args.args[0], 'https://fin.test/api/v1/salao-expenses/501')

        self.chamar('put', '502', despesa_fin(ref='502'))
        self.delete.reset_mock()
        self.assertEqual(self.chamar('delete', '502').status_code, 200)
        self.assertFalse(DespesaSalao.objects.filter(ref_externa='502').exists())
        self.delete.assert_not_called()
        self.assertEqual(self.chamar('delete', '502').status_code, 404)

    def test_conflito_edicao_local_pendente_mais_nova_vence(self):
        self.chamar('put', '501', despesa_fin())
        self.put.side_effect = requests.ConnectionError()
        d = DespesaSalao.objects.get(ref_externa='501')
        d.valor = Decimal('40')
        with self.captureOnCommitCallbacks(execute=True):
            d.save()
        self.assertEqual(FinancasOutbox.objects.get(external_id='financas-despesa:501').status, 'pendente')
        r = self.chamar('put', '501', despesa_fin(amount='99', updated_at='2000-01-01T00:00:00+00:00'))
        self.assertEqual(r.status_code, 409)
        r = self.chamar('put', '501', despesa_fin(amount='99', updated_at='2099-01-01T00:00:00+00:00'))
        self.assertEqual(r.status_code, 200)
        self.assertEqual(FinancasOutbox.objects.get(external_id='financas-despesa:501').status, 'enviado')

    def test_categoria_criada_pelo_financas_vai_como_produtos_no_fluxo_normal(self):
        self.chamar('put', '502', despesa_fin(ref='502', merchant='Drogasil'))
        drogasil = CategoriaDespesaSalao.objects.get(nome='Drogasil')
        with self.captureOnCommitCallbacks(execute=True):
            DespesaSalao.objects.create(data=date(2026, 11, 12), categoria=drogasil, valor=Decimal('10'))
        self.assertEqual(self.enviados()[-1]['category'], 'salao-produtos')


class InboundNomesTests(TestCase):
    def test_nome_ignora_prefixo_do_extrato_e_apelido_de_fornecedor(self):
        from integracao_financas import inbound
        self.assertEqual(inbound.primeiro_nome({'description': 'PIX ENVIADOS - Alana Ribeiro'}), 'alana')
        self.assertEqual(inbound.categoria_produto({'description': 'L R COSMETICOS 3/3'}).nome, 'Rigolim')
