from django.db import migrations


def seed_account_email_locks(apps, schema_editor):
    AccountEmailLock = apps.get_model("accounts", "AccountEmailLock")
    AccountEmailLock.objects.using(schema_editor.connection.alias).bulk_create(
        [AccountEmailLock(pk=key) for key in range(64)],
        ignore_conflicts=True,
    )


class Migration(migrations.Migration):
    dependencies = [("accounts", "0006_notification_delivery")]

    operations = [migrations.RunPython(seed_account_email_locks, migrations.RunPython.noop)]
