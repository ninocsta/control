"""(Re)envia para o Finanças tudo o que deve existir lá a partir de uma data.

    python manage.py financas_sync                      # mês atual
    python manage.py financas_sync --since 2026-01-01   # carga inicial
    python manage.py financas_sync --dry-run            # só mostra

Idempotente (upsert por external_id). Não descobre exclusões: essas saem na hora
pelo signal e ficam no outbox até o Finanças aceitar.
"""
import json
from datetime import date

from django.core.management.base import BaseCommand, CommandError
from django.utils import timezone

from integracao_financas import services


class Command(BaseCommand):
    help = 'Reenvia ao Finanças invoices pagas e lançamentos/despesas do salão do período.'

    def add_arguments(self, parser):
        parser.add_argument('--since', help='YYYY-MM-DD (padrão: dia 1 do mês atual)')
        parser.add_argument('--dry-run', action='store_true', help='Lista os payloads sem gravar nem enviar.')

    def handle(self, *args, since=None, dry_run=False, **options):
        try:
            desde = date.fromisoformat(since) if since else timezone.localdate().replace(day=1)
        except ValueError:
            raise CommandError('--since deve ser YYYY-MM-DD')

        payloads = [p for p in map(services.montar_payload, services.objetos_do_periodo(desde)) if p]
        if dry_run:
            for p in payloads:
                self.stdout.write(json.dumps(p, ensure_ascii=False))
            self.stdout.write(f'{len(payloads)} lançamento(s) desde {desde} (dry-run, nada enviado).')
            return

        if not services.configurado():
            self.stdout.write('FINANCAS_API_URL/FINANCAS_API_TOKEN não configurados: nada a fazer.')
            return
        for p in payloads:
            services.gravar(p['external_id'], p)
        enviados, falhas = services.processar_pendentes(limite=None)
        self.stdout.write(f'{len(payloads)} desde {desde}; enviados={enviados} falhas={falhas}')
