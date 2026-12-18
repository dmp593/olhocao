from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("activities", "0025_payment_language"),
    ]

    operations = [
        migrations.AddField(
            model_name="servicefulfilment",
            name="request_token",
            field=models.UUIDField(blank=True, editable=False, null=True, unique=True),
        ),
        migrations.AddField(
            model_name="servicefulfilment",
            name="request_fingerprint",
            field=models.CharField(blank=True, editable=False, max_length=64),
        ),
    ]
