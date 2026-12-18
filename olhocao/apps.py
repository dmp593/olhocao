from django.apps import AppConfig
from django.contrib.admin.apps import AdminConfig
from django.core.exceptions import ImproperlyConfigured
from django.db.backends.signals import connection_created

from scripts.demo_environment import DEMO_APPLICATION_ID, require_isolated_demo


class DeveloperAdminConfig(AdminConfig):
    default_site = "olhocao.admin.DeveloperAdminSite"


class OlhocaoConfig(AppConfig):
    name = "olhocao"

    def ready(self):
        connection_created.connect(
            protect_marked_demo_database,
            dispatch_uid="olhocao.protect_marked_demo_database",
        )


def protect_marked_demo_database(sender, connection, **kwargs):
    if connection.vendor != "sqlite":
        return
    marker = connection.connection.execute("PRAGMA application_id").fetchone()
    if marker != (DEMO_APPLICATION_ID,):
        return
    try:
        require_isolated_demo(allow_installed_database=True)
    except (RuntimeError, ValueError, OSError) as error:
        connection.close()
        raise ImproperlyConfigured(
            "This SQLite database contains offline demo data. Start it with "
            "python -m scripts.refresh_demo_database --serve, or restore your development backup."
        ) from error
