import django.db.models.deletion
from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("hotel", "0025_easypay_webhook"),
        ("toconline", "0001_initial"),
    ]

    operations = [
        migrations.CreateModel(
            name="TocOnlineOAuthBinding",
            fields=[
                (
                    "fingerprint",
                    models.CharField(
                        editable=False, max_length=64, primary_key=True, serialize=False
                    ),
                ),
                (
                    "token",
                    models.OneToOneField(
                        on_delete=django.db.models.deletion.CASCADE,
                        related_name="olhocao_oauth_binding",
                        to="toconline.toconlinetoken",
                    ),
                ),
            ],
        ),
    ]
