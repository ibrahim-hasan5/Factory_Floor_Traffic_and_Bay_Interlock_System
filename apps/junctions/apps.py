from django.apps import AppConfig


class JunctionsConfig(AppConfig):
    default_auto_field = "django.db.models.BigAutoField"
    name = "apps.junctions"
    verbose_name = "Junctions & Signals"

    def ready(self):
        # Importing registers the SQLite PRAGMA signal.
        from apps.common import db  # noqa: F401
