from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("activities", "0020_portable_unique_constraints"),
    ]

    operations = [
        migrations.AddField(
            model_name="serviceentitlement",
            name="provider_submission_started_at",
            field=models.DateTimeField(blank=True, null=True),
        ),
        migrations.AddField(
            model_name="entitlementrefund",
            name="provider_submission_started_at",
            field=models.DateTimeField(blank=True, null=True),
        ),
        migrations.AddField(
            model_name="subscriptioncycle",
            name="provider_submission_started_at",
            field=models.DateTimeField(blank=True, null=True),
        ),
    ]
