from datetime import timedelta

from django.conf import settings
from django.db import migrations
from django.db.models import F


def preserve_unresolved_submissions(apps, schema_editor):
    database = schema_editor.connection.alias
    Entitlement = apps.get_model("activities", "ServiceEntitlement")
    pending = Entitlement.objects.using(database).filter(
        status="pending",
        provider_link_id="",
        provider_subscription_id="",
        payment_url="",
        provider_submission_started_at__isnull=True,
    )
    pending.filter(offering_mode_snapshot__in=("pack", "one_off")).update(
        provider_submission_started_at=F("updated_at"),
        payment_expires_at=F("updated_at")
        + timedelta(hours=settings.EASYPAY_PAYMENT_LINK_TTL_HOURS),
    )
    pending.filter(offering_mode_snapshot="subscription").update(
        provider_submission_started_at=F("updated_at"),
    )
    Refund = apps.get_model("activities", "EntitlementRefund")
    Refund.objects.using(database).filter(
        status__in=("pending", "failed"),
        provider_refund_id="",
        provider_submission_started_at__isnull=True,
    ).update(provider_submission_started_at=F("requested_at"))
    Cycle = apps.get_model("activities", "SubscriptionCycle")
    Cycle.objects.using(database).filter(
        refund_status__in=("pending", "failed"),
        provider_refund_id="",
        provider_submission_started_at__isnull=True,
    ).update(provider_submission_started_at=F("created_at"))


class Migration(migrations.Migration):
    dependencies = [
        ("activities", "0021_payment_submission_claims"),
    ]

    operations = [
        migrations.RunPython(preserve_unresolved_submissions, migrations.RunPython.noop),
    ]
