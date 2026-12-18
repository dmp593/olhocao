from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("activities", "0023_activity_checkout_intent"),
    ]

    operations = [
        migrations.AddField(
            model_name="serviceentitlement",
            name="billing_customer_snapshot",
            field=models.JSONField(blank=True, default=dict, editable=False),
        ),
        migrations.AddField(
            model_name="subscriptioncycle",
            name="billing_customer_snapshot",
            field=models.JSONField(blank=True, default=dict, editable=False),
        ),
    ]
