from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("catalog", "0004_portable_unique_constraints"),
    ]

    operations = [
        migrations.AddField(
            model_name="catalogoffer",
            name="extra_creation_token",
            field=models.UUIDField(blank=True, editable=False, null=True, unique=True),
        ),
    ]
