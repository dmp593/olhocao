from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("accounts", "0008_payment_notification_retry")]

    operations = [
        migrations.AddField(
            model_name="customerprofile",
            name="toconline_creation_identity",
            field=models.CharField(blank=True, editable=False, max_length=64),
        ),
    ]
