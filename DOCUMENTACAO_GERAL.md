# Documentacao Geral - Control

## Visao geral
Aplicacao Django para cobranca mensal de clientes, integracao com InfinitePay, fila de mensagens (WAHA) e fechamento financeiro por contrato.

Objetivo principal:
- 1 invoice mensal por cliente
- valor total = soma dos contratos ativos
- receita por contrato via InvoiceContrato
- fechamento financeiro calcula lucro por contrato

## Telas (app `painel`, raiz do site, login de staff em /login/)
- Início: recebido/a receber/vencido do mês, atrasadas, próximos 15 dias, saúde (links, telefones, fila), últimos 6 meses.
- Cobranças (?mes=AAAA-MM): faturas do mês com ações (Recebi com data, lembrar no WhatsApp,
  refazer link, cancelar), contratos ainda sem mensalidade (Gerar agora), em aberto de outros meses.
- Clientes / ficha: contratos com valor vigente, reajustes, encerrar (desvincula recursos), faturas, recursos, margem.
- Agenda: faturas, renovações, reajustes e fim de contrato num lugar só; "Renovei" avança o vencimento.
- Recursos: infra com custo/mês, quem paga, renovação; ficha com histórico de custos e contratos vinculados.
- Financeiro: períodos, detalhe por contrato, despesas extras, fechar mês.
- O admin do Django continua em /admin/ como reserva.

## Modelos principais
- Cliente: dados do cliente e `vencimento_padrao` (1-28).
- Contrato: contrato mensal com `valor_mensal`, `data_inicio`, `data_fim`.
- Invoice: cobranca mensal do cliente.
- InvoiceContrato: vinculo invoice x contrato (receita por contrato).
- MessageQueue: fila de mensagens de cobranca e confirmacao.
- PeriodoFinanceiro / ContratoSnapshot: controle e fechamento financeiro por contrato.
- ContratoReajuste: valor do contrato a partir de um mês.
- Recurso / CustoRecurso / RecursoContrato (`infra.recursos`): toda a infra (domínio, VPS, hosting,
  backup, e-mail, outro). Vínculo com contrato tem datas; recurso sem vínculo próprio (backup) segue o `pai`.
  Os apps `infra.dominios/hosting/vps/backups/emails` são legado: dados copiados na migração
  `recursos.0002`, fora do admin e do código. Remover numa versão futura (drop das tabelas).

## Regras de faturamento
- Mensalidade (`Invoice.tipo='mensal'`): 1 fatura por cliente agrupando os contratos do mes.
- Contrato entra no mes se comecou ate o dia 1 (inicio no meio do mes: cobra a partir do seguinte).
- Cliente inativo nao e cobrado.
- Valor do contrato no mes = ultimo `ContratoReajuste` vigente, senao `valor_mensal` (escalonamento/reajuste).
- Vencimento baseado em `cliente.vencimento_padrao` (limite 1-28).
- Idempotente por contrato: o job roda todo dia e so fatura contrato ainda sem mensalidade no mes
  (cancelada conta como faturada, para nao voltar).
- Fatura avulsa (`tipo='avulsa'`, criada no admin) nao bloqueia a mensalidade.
- No admin o valor da fatura e a soma dos contratos vinculados; se mudar com a fatura em aberto, o checkout e refeito.
- Pagamento manual: status "Pago" no admin (ou acao "Marcar como pago") preenche `pago_em`, limpa cobrancas e envia confirmacao.
- Link curto `/p/<ref>/`: fatura paga leva ao recibo, cancelada mostra aviso (link antigo nao cobra mais).

## Integracao InfinitePay
- Service: `invoices/services/infinitepay_service.py`.
- Endpoint: `POST https://api.checkout.infinitepay.io/links`.
- Payload:
  - `handle`
  - `items` (quantity=1, price em centavos, description generica)
  - `order_nsu` = `invoice.id`
  - `webhook_url`
  - `customer` (name, email, phone_number) quando existir
- Resposta esperada: `url` (checkout) e opcionalmente `invoice_slug`.
- Falha no checkout nao bloqueia criacao da invoice (retry via task).

## Webhook InfinitePay
- URL: `/webhooks/infinitepay/`
- Busca invoice por `invoice_slug` ou `order_nsu`.
- O webhook nao e assinado. Da baixa direto (como sempre) e depois confere na API
  (`payment_check`, `INFINITEPAY_PAYMENT_CHECK_URL` opcional): se a InfinitePay nao confirmar,
  nao responder ou o valor vier menor, avisa no Telegram. Nao bloqueia a baixa.
- Marca como pago e salva `transaction_nsu`, `receipt_url`, `capture_method`.
- Agenda mensagem de confirmacao na fila.
- Responde rapido (logica leve).

## Fila de mensagens (WAHA)
- Modelo: `MessageQueue` com `tipo` (5_dias, 2_dias, no_dia, confirmacao).
- Constraint unica: `(invoice, tipo)` para evitar duplicidade.
- Mensagens:
  - 5 dias antes
  - 2 dias antes
  - no dia
  - confirmacao de pagamento

## Jobs periódicos (Scheduled Tasks do Coolify)
Sem Celery/Redis: cada job é uma função em `invoices/tasks.py` ou
`infra/financeiro/tasks.py`, rodada por `python manage.py run_job <nome>`.
No Coolify: recurso > Scheduled Tasks > Add, container `web`, cron abaixo.
O cron do Coolify segue o timezone do servidor (Servers > <servidor> > General >
Timezone): deixar `America/Sao_Paulo`, senão converter os horários para UTC (+3h).

| Nome | Comando | Cron (America/Sao_Paulo) |
|---|---|---|
| gerar-periodo-mes-atual | `python manage.py run_job gerar_periodo_mes_atual` | `5 0 1 * *` |
| gerar-invoices-mes-atual | `python manage.py run_job gerar_invoices_mes_atual` | `10 0 * * *` (diario) |
| fechar-periodo-mes-anterior | `python manage.py run_job fechar_periodo_mes_anterior` | `0 2 1 * *` |
| gerar-checkouts-infinitepay | `python manage.py run_job processar_checkouts_infinitepay` | `40 7,15 * * *` |
| alertar-vencimentos | `python manage.py run_job alertar_vencimentos` | `0 8 * * *` |
| marcar-invoices-atrasados | `python manage.py run_job marcar_invoices_atrasados` | `0 9 * * *` |
| agendar-mensagens-cobranca | `python manage.py run_job agendar_mensagens_cobranca` | `10 9 * * *` |
| agendar-mensagens-atraso | `python manage.py run_job agendar_mensagens_atraso` | `20 9 * * *` |
| processar-fila-waha | `python manage.py run_job processar_fila_waha` | `0 9,11,13,15,17 * * 1-5` |
| processar-fila-financas | `python manage.py run_job processar_fila_financas` | `*/30 * * * *` |
| gerar-parcelas-acordo | `python manage.py run_job gerar_parcelas_acordo` | `15 0 * * *` (diario) |
| processar-fila-tasks | `python manage.py run_job processar_fila_tasks` | `*/30 * * * *` |

A confirmação de pagamento (`task_enviar_confirmacao_imediata`) sai na própria
requisição do webhook da InfinitePay, depois do commit; se o WAHA falhar, a
mensagem fica `pendente` e o `processar_fila_waha` reenvia.

## Fila de mensagens: regras de envio
- Ate 10 por execucao, confirmacoes primeiro. Texto montado na hora do envio.
- Lembrete de 5/2 dias que perdeu a hora (fatura ja vencida) e descartado.
- Atraso: a cada 3 dias ate 30 dias; depois so voce acompanha. Fatura que vence vira aviso no Telegram.

## Datas monitoradas (resumo diario no Telegram, `alertar_vencimentos`)
- Infra: 30/15/7/3/1/0 dias antes; vencido e nao renovado, a cada 3 dias.
  Renovou? acao "Renovar" no admin do custo avanca o vencimento em `periodo_meses`.
- `pago_pelo_cliente`: custo que o cliente paga direto; so controla vencimento, fora de custo/margem.
- Contratos terminando e reajustes entrando em vigor: 30/7/0 dias.

## Fechamento financeiro por contrato
- Receita por contrato vem de `InvoiceContrato` (competencia; faturas canceladas ficam fora).
- Custo usado em periodo fechado nao muda valor; para trocar, encerrar (`data_fim`) e criar outro.
- Custos de `CustoRecurso` (exceto `pago_pelo_cliente`) divididos igualmente entre os contratos
  vinculados no mês (infra/financeiro/services).
- Gera `ContratoSnapshot` com receita, custo e margem por contrato.

## Integração com o Finanças (app `integracao_financas`)
- Envia ao Finanças (`POST /api/v1/external-entries`, upsert por `external_id`; estorno = `DELETE`):
  - Invoice paga → INCOME `mensalidades` (nicolas), `invoice:<id>`, data = `pago_em` (senão vencimento). Saiu de pago → DELETE.
  - LancamentoSalao conferido e não permuta → INCOME `salario-salao` (geisla), valor = `valor_cobrado` (líquido da taxa) + `fee` = `valor_taxa` (só quando > 0; o Finanças soma ao faturamento bruto e lança como despesa "Taxas de pagamento"), `salao-lancamento:<id>`.
  - Venda de produto conferida → INCOME `salario-salao` (geisla), `valor_liquido_venda` + `fee` = `valor_taxa` (quando > 0), `salao-venda:<id>`.
  - Comissão da Geisla por competência → EXPENSE `salao-comissao` (person `salao`), data = dia 1 do mês, `salao-comissao:AAAA-MM`; valor = `valor_pago_override` ou percentual (`ComissaoMensalSalao`, padrão 20%) × Σ `valor_cobrado` dos lançamentos sem permuta e sem "sem comissão" do mês (mesma regra do dashboard). Reenvia quando um lançamento do mês muda (signal/conferência) ou a comissão é editada; valor 0 = DELETE. O Finanças concilia com o Pix pago no mês seguinte.
  - DespesaSalao de origem `control` (inclui as parcelas de compra de estoque) → EXPENSE `salao-auxiliar`/`salao-produtos`/`salao-outros` (person `salao`; categoria Auxiliar / produtos do mapa ou categoria criada pelo Finanças / resto, `services.categoria_financas`), com parcela n/total e total da compra, `salao-despesa:<id>`.
- Recebe do Finanças (D34) as despesas do salão achadas no banco/cartão/InfinitePay (categorizadas lá como salão auxiliar/produtos/outros e não conciliadas com lançamento daqui): `PUT /api/financas/despesas/<ref>` (upsert; `ref` = id da transação no Finanças) e `DELETE /api/financas/despesas/<ref>`, Bearer `FINANCAS_INBOUND_TOKEN` (`integracao_financas/views.py` + `inbound.py`; contrato em `financas/docs/api.md`). Vira `DespesaSalao` com `origem=financas`, `ref_externa`, `categoria_financas`: auxiliar → categoria "Auxiliar" + subcategoria pelo primeiro nome do recebedor ("Mari" serve para Mariana; senão cria); produtos → categoria cujo nome está no estabelecimento (Rigolim, Tout lissie…), senão cria com o nome curto; outros → "Outros". Parcelas do cartão → mesmo `grupo_parcelamento_id` (uuid5 do `group`).
  - Origem `financas` NÃO volta como external-entry. Editar/apagar aqui avisa o Finanças pelo mesmo outbox (`financas-despesa:<ref>` → `PUT/DELETE {FINANCAS_API_URL}/api/v1/salao-expenses/<ref>`; apagar aqui = a transação volta para a fila lá). O que chega do Finanças não é reenviado (`_via_financas`). Conflito: só quando os dois lados têm alteração não enviada; vence o `updated_at` mais novo (409 para o mais velho).
- Disparo: signals (pre/post_save, post_delete) + os `.update()`/`bulk_create` da conferência e das despesas, sempre após o commit.
- Falha: fica em `FinancasOutbox` (admin) e o job `processar_fila_financas` reenvia; após 5 tentativas para e avisa no Telegram.
- Carga/reparo: `python manage.py financas_sync [--since AAAA-MM-DD] [--dry-run]` (padrão: mês atual).
- Sem `FINANCAS_API_URL`/`FINANCAS_API_TOKEN` tudo é no-op.

## Acordo de horas com o app tasks (`AcordoParcelamento`, `invoices/services/acordo_service.py`)
- Cliente deve horas registradas no tasks (o saldo devedor vive lá) e paga parcela fixa por mês junto com a mensalidade.
  Acordo = contrato + `valor_parcela` + `ativo` (admin). Faturas do acordo: avulsas com `Invoice.acordo` (badge "acordo" no painel).
- `gerar_parcelas_acordo` (diário): por acordo ativo sem fatura no mês (cancelada conta), saldo = `balance` do tasks
  (`GET /api/billing/`) − parcelas do acordo em aberto (e pagas com PUT ainda não confirmado); valor = min(parcela, saldo);
  ≤ 0 não gera. `balance` 0 → aviso no Telegram (1 por mês). Tasks fora do ar → não gera, avisa e tenta no dia seguinte.
  O token do tasks é do projeto: um acordo ativo por instalação (todos usariam o mesmo saldo).
- Parcela paga (webhook, admin, painel) → `PUT /api/billing/payments/control-invoice:<id>/` (amount = `valor_total`,
  received_at = data de `pago_em`); saiu de pago → `DELETE` (404 = ok). Signal pós-commit → `TasksOutbox` (admin) →
  `processar_fila_tasks` reenvia; 409/4xx ou 5 falhas param e avisam no Telegram.
- Parcela de acordo NÃO vai ao Finanças como INCOME (quem lança lá é o tasks); se já tinha ido, vira DELETE.
- Ficha do cliente mostra o acordo e o saldo atual do tasks (timeout 2 s; falhou, não mostra).
- Sem `TASKS_API_URL`/`TASKS_API_TOKEN` tudo é no-op.

## Variaveis de ambiente principais
InfinitePay:
- `INFINITEPAY_HANDLE`
- `INFINITEPAY_WEBHOOK_URL`
- `INFINITEPAY_ITEM_DESCRIPTION`

Finanças (opcionais):
- `FINANCAS_API_URL`
- `FINANCAS_API_TOKEN`
- `FINANCAS_INBOUND_TOKEN` (token que o Finanças usa em `/api/financas/despesas/`; vazio = endpoint desligado, 503)

Tasks (opcionais, acordo de horas):
- `TASKS_API_URL`
- `TASKS_API_TOKEN` (Bearer do projeto no tasks)

WAHA:
- `WAHA_BASE_URL`
- `WAHA_API_KEY`
- `WAHA_SESSION`

## Observacoes
- Logica de negocio permanece fora dos models.
- Services concentram integracoes externas e calculos.
- Tasks pequenas e idempotentes.
