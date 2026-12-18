from django.apps import AppConfig
from django.db import connections, router
from django.db.models.signals import post_migrate


def restore_account_email_locks(sender, *, using, apps=None, **kwargs):
    """Restore the fixed set of guard rows after Django flushes a database."""
    try:
        registry = apps if apps is not None else sender.apps
        model = registry.get_model(sender.label, "AccountEmailLock")
    except LookupError:
        return
    if not router.allow_migrate_model(using, model):
        return
    if apps is None and model._meta.db_table not in connections[using].introspection.table_names():
        return
    model.objects.using(using).bulk_create(
        [model(pk=key) for key in range(64)],
        ignore_conflicts=True,
    )


class AccountsConfig(AppConfig):
    default_auto_field = "django.db.models.BigAutoField"
    name = "accounts"

    def ready(self):
        post_migrate.connect(
            restore_account_email_locks,
            sender=self,
            dispatch_uid="accounts.restore_account_email_locks",
        )
