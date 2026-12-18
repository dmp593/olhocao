from django.db import migrations
from django.db.models import Exists, F, OuterRef, Q


def preserve_unresolved_submissions(apps, schema_editor):
    database = schema_editor.connection.alias
    attempts = apps.get_model("hotel", "PaymentAttempt").objects.using(database)
    events = apps.get_model("hotel", "PaymentEvent").objects.using(database)
    refunds = apps.get_model("hotel", "BookingRefund").objects.using(database)
    cancelled_bookings = (
        apps.get_model("hotel", "Booking").objects.using(database).filter(status="cancelled")
    )

    confirmed_closures = events.filter(
        payment_attempt_id=OuterRef("pk"), event_type="provider_checkout_closed"
    )
    unresolved_checkouts = attempts.filter(
        provider="easypay",
        status__in=("pending", "failed", "expired", "cancelled"),
        merchant_reference__gt="",
        provider_link_id="",
        provider_payment_id="",
        provider_capture_id="",
        payment_url="",
        paid_at__isnull=True,
        link_creation_started_at__isnull=True,
    ).exclude(Exists(confirmed_closures))
    # These messages came from the local guard before any HTTP request.
    local_errors = (
        "Easypay credentials are not configured.",
        "As credenciais Easypay não estão configuradas.",
    )
    cancelled_before_submission = unresolved_checkouts.filter(
        Q(status="cancelled") | Q(status="failed", booking_id__in=cancelled_bookings.values("pk")),
        last_error__in=local_errors,
    )
    # Match the messages literally regardless of the database collation.
    known_unsubmitted = [
        pk
        for pk, error in cancelled_before_submission.values_list("pk", "last_error").iterator()
        if error in local_errors
    ]
    unresolved_checkouts.exclude(pk__in=known_unsubmitted).update(
        link_creation_started_at=F("created_at")
    )

    attempts.filter(
        provider="easypay",
        status__in=("refund_pending", "refund_failed"),
        provider_refund_id="",
        refund_reference__gt="",
        refund_amount_eur__isnull=False,
        refunded_at__isnull=True,
        refund_submission_started_at__isnull=True,
    ).update(refund_submission_started_at=F("updated_at"))
    refunds.filter(
        payment_attempt_id__in=attempts.filter(provider="easypay").values("pk"),
        status__in=("pending", "failed"),
        provider_refund_id="",
        refund_reference__gt="",
        refunded_at__isnull=True,
        submission_started_at__isnull=True,
    ).update(submission_started_at=F("requested_at"))


class Migration(migrations.Migration):
    dependencies = [
        ("hotel", "0020_payment_language"),
    ]

    operations = [
        migrations.RunPython(preserve_unresolved_submissions, migrations.RunPython.noop),
    ]
