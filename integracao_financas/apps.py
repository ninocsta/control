from django.apps import AppConfig


class IntegracaoFinancasConfig(AppConfig):
    default_auto_field = 'django.db.models.BigAutoField'
    name = 'integracao_financas'
    verbose_name = 'Integração Finanças'

    def ready(self):
        from . import signals  # noqa: F401
