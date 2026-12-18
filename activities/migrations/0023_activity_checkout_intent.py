import django.db.models.deletion
from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("activities", "0022_backfill_payment_submission_claims"),
    ]

    operations = [
        migrations.CreateModel(
            name="ActivityCheckoutIntent",
            fields=[
                ("token", models.UUIDField(editable=False, primary_key=True, serialize=False)),
                ("created_at", models.DateTimeField(auto_now_add=True)),
                (
                    "entitlement",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.PROTECT,
                        related_name="checkout_intents",
                        to="activities.serviceentitlement",
                    ),
                ),
            ],
        ),
    ]
