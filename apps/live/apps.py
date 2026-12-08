from django.apps import AppConfig


class LiveConfig(AppConfig):
    default_auto_field = 'django.db.models.BigAutoField'
    name = 'apps.live'

    def ready(self):
        import apps.live.signals  # noqa: F401
