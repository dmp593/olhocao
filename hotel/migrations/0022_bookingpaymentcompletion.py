import django.db.models.deletion
from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("hotel", "0021_backfill_easypay_submission_claims"),
    ]

    operations = [
        migrations.CreateModel(
            name="BookingPaymentCompletion",
            fields=[
                (
                    "payment_attempt",
                    models.OneToOneField(
                        on_delete=django.db.models.deletion.PROTECT,
                        primary_key=True,
                        related_name="completion_work",
                        serialize=False,
                        to="hotel.paymentattempt",
                    ),
                ),
                ("outcome", models.CharField(max_length=40)),
                ("claimed_until", models.DateTimeField(blank=True, null=True)),
                ("completed_at", models.DateTimeField(blank=True, null=True)),
                ("updated_at", models.DateTimeField(auto_now=True)),
            ],
            options={
                "indexes": [
                    models.Index(
                        fields=["completed_at", "claimed_until", "updated_at"],
                        name="hotel_payment_completion_due",
                    )
                ]
            },
        ),
    ]
