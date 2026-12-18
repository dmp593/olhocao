from django.db import migrations


class Migration(migrations.Migration):
    dependencies = [
        ("catalog", "0005_catalogoffer_extra_creation_token"),
    ]

    operations = [
        migrations.RenameField(
            model_name="catalogoffer",
            old_name="extra_creation_token",
            new_name="creation_token",
        ),
    ]
