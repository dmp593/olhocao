from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("accounts", "0004_customer_toconline_sync_state")]

    operations = [
        migrations.CreateModel(
            name="AccountEmailLock",
            fields=[("key", models.PositiveSmallIntegerField(primary_key=True, serialize=False))],
            options={
                "constraints": [
                    models.CheckConstraint(
                        condition=models.Q(key__lt=64),
                        name="account_email_lock_key_in_range",
                    ),
                ],
            },
        ),
    ]
