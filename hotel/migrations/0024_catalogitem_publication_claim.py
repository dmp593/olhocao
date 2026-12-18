from django.db import migrations, models
from django.db.models import F, Q


def preserve_unresolved_publications(apps, schema_editor):
    item = apps.get_model("hotel", "CatalogItem")
    unresolved = (
        item.objects.using(schema_editor.connection.alias)
        .filter(origin="website", sync_attempted_at__isnull=False)
        .filter(Q(toconline_id__isnull=True) | Q(toconline_id=""))
    )
    unresolved.update(publication_started_at=F("sync_attempted_at"))
    unresolved.filter(sync_status__in=("pending", "failed")).update(sync_status="uncertain")


def restore_legacy_status(apps, schema_editor):
    item = apps.get_model("hotel", "CatalogItem")
    item.objects.using(schema_editor.connection.alias).filter(sync_status="uncertain").update(
        sync_status="failed"
    )


class Migration(migrations.Migration):
    dependencies = [("hotel", "0023_booking_refund_retry")]

    operations = [
        migrations.AddField(
            model_name="catalogitem",
            name="publication_started_at",
            field=models.DateTimeField(blank=True, editable=False, null=True),
        ),
        migrations.AlterField(
            model_name="catalogitem",
            name="sync_status",
            field=models.CharField(
                choices=[
                    ("pending", "Waiting to publish"),
                    ("uncertain", "Publication awaiting confirmation"),
                    ("synced", "Synchronized"),
                    ("diverged", "TOConline differs"),
                    ("failed", "Synchronization failed"),
                ],
                db_index=True,
                default="synced",
                max_length=20,
            ),
        ),
        migrations.RunPython(preserve_unresolved_publications, restore_legacy_status),
    ]
