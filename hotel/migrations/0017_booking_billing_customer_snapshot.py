from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("hotel", "0016_booking_intent_token"),
    ]

    operations = [
        migrations.AddField(
            model_name="booking",
            name="billing_customer_snapshot",
            field=models.JSONField(blank=True, default=dict, editable=False),
        ),
    ]
