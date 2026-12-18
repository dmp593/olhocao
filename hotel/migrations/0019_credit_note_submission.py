import django.db.models.deletion
from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("hotel", "0018_audit_promotion_checkout_lifecycle"),
    ]

    operations = [
        migrations.CreateModel(
            name="CreditNoteSubmission",
            fields=[
                ("reference", models.CharField(max_length=100, primary_key=True, serialize=False)),
                ("original_document_id", models.CharField(max_length=100)),
                ("amount_eur", models.DecimalField(decimal_places=2, max_digits=12)),
                ("line_credits_cents", models.JSONField(blank=True, default=dict)),
                ("submitted_at", models.DateTimeField(auto_now_add=True)),
                (
                    "booking",
                    models.ForeignKey(
                        blank=True,
                        null=True,
                        on_delete=django.db.models.deletion.PROTECT,
                        related_name="credit_note_submissions",
                        to="hotel.booking",
                    ),
                ),
            ],
        ),
    ]
