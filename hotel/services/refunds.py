import logging
from decimal import Decimal, InvalidOperation
from uuid import NAMESPACE_URL, uuid4, uuid5

from django.core import signing
from django.db import transaction
from django.db.models import Sum
from django.utils import timezone
from django.utils.translation import gettext as _

from hotel.models import (
    Booking,
    BookingEvent,
    BookingEventType,
    BookingRefund,
    BookingRefundStatus,
    BookingStatus,
    PaymentAttempt,
    PaymentStatus,
)
from hotel.services.invoicing import fiscal_document_error, issue_booking_refund_credit_note
from hotel.services.payment_lifecycle import booking_sale_attempts
from hotel.services.payments import (
    REFUND_REQUEST_REJECTED,
    EasypayClient,
    PaymentGatewayError,
    PaymentGatewayRejected,
    PaymentGatewayUnavailable,
    _provider_id,
    _submitted_refund_id,
    recover_provider_refund_id,
    verified_capture_refunds,
    verify_provider_refund,
)

logger = logging.getLogger(__name__)

REFUND_RETRY_REVIEW = "booking-refund-retry-review"
REFUND_RETRY_UNCERTAIN = "booking-refund-retry-awaiting-verification"
REFUND_RETRY_SIGNING_SALT = "hotel.booking_refund_retry"
REFUND_ACTIVE_PROVIDER_STATES = {"pending", "waiting", "success"}
REFUND_FAILED_PROVIDER_STATES = {"failed", "failure", "error", "cancelled", "rejected"}


class BookingRefundRetryConflict(PaymentGatewayError):
    def __init__(self):
        super().__init__(
            _("The provider refund records conflict. Review them before sending another refund.")
        )


def refundable_booking_balance(payment_attempt, *, include_legacy=True, exclude_refund_id=None):
    """Calculate what can be refunded against one capture across both ledgers."""
    refunds = payment_attempt.booking_refunds.all()
    if exclude_refund_id is not None:
        refunds = refunds.exclude(pk=exclude_refund_id)
    reserved = refunds.aggregate(total=Sum("amount_eur"))["total"] or Decimal("0.00")
    if include_legacy and payment_attempt.refund_reference and payment_attempt.refund_amount_eur:
        reserved += payment_attempt.refund_amount_eur
    return max(payment_attempt.amount_eur - reserved, Decimal("0.00"))


def request_booking_refund(
    payment_attempt,
    *,
    amount,
    actor,
    reason,
    request_token=None,
    defer_submission=False,
    client=None,
):
    """Reserve and submit one auditable total or partial booking refund."""

    client = client or EasypayClient()
    amount = _money(amount)
    reason = str(reason or "").strip()
    if not reason:
        raise PaymentGatewayError(_("A reason is required for the refund audit history."))
    reference_key = uuid5(
        NAMESPACE_URL, f"olhocao:booking-refund:{payment_attempt.pk}:{request_token or uuid4()}"
    )
    reference = f"booking-refund-{reference_key.hex}"

    with transaction.atomic():
        locked_payment = PaymentAttempt.objects.select_for_update().get(pk=payment_attempt.pk)
        existing = locked_payment.booking_refunds.filter(refund_reference=reference).first()
        if existing:
            if (existing.amount_eur, existing.reason) != (amount, reason):
                raise PaymentGatewayError(_("Open a new form to request a different refund."))
            return existing
        if locked_payment.status != PaymentStatus.PAID:
            raise PaymentGatewayError(_("Only a confirmed payment can be refunded."))
        if not locked_payment.provider_capture_id:
            raise PaymentGatewayError(
                _("The provider capture identifier is unavailable; reconcile the payment first.")
            )
        if list(booking_sale_attempts(locked_payment.booking).values_list("pk", flat=True)[:2]) != [
            locked_payment.pk
        ]:
            raise PaymentGatewayError(_("The refund requires financial review."))
        if amount <= Decimal("0.00") or amount > refundable_booking_balance(locked_payment):
            raise PaymentGatewayError(_("The refund amount exceeds the refundable balance."))

        refund = BookingRefund.objects.create(
            payment_attempt=locked_payment,
            amount_eur=amount,
            status=BookingRefundStatus.PENDING,
            reason=reason,
            refund_reference=reference,
            requested_by=actor,
            submission_started_at=None if defer_submission else timezone.now(),
        )
        _record_refund_event(refund, BookingEventType.REFUND_REQUESTED, actor=actor)

    if defer_submission:
        return refund
    return _submit_booking_refund(refund, client=client)


def retry_booking_refund_request(refund, *, actor=None, client=None):
    """Retry a failed/interrupted provider request with the original key."""

    client = client or EasypayClient()
    with transaction.atomic():
        payment_attempt = PaymentAttempt.objects.select_for_update().get(
            pk=refund.payment_attempt_id
        )
        locked = BookingRefund.objects.select_for_update().get(pk=refund.pk)
        locked.payment_attempt = payment_attempt

        if locked.status == BookingRefundStatus.REFUNDED:
            return locked
        if locked.provider_error == REFUND_RETRY_REVIEW:
            raise BookingRefundRetryConflict()
        retry = locked.retries.order_by("-pk").first()
        if (
            not payment_attempt.provider_capture_id
            or payment_attempt.status == PaymentStatus.DISPUTED
        ):
            raise PaymentGatewayError(_("The provider capture is unavailable for refund."))
        if locked.amount_eur > refundable_booking_balance(
            payment_attempt, exclude_refund_id=locked.pk
        ):
            raise PaymentGatewayError(_("The refund amount exceeds the refundable balance."))
        recover = bool(locked.submission_started_at)
        if retry is None and not recover and not locked.provider_refund_id:
            locked.status = BookingRefundStatus.PENDING
            locked.provider_error = ""
            locked.submission_started_at = timezone.now()
            locked.save(update_fields=("status", "provider_error", "submission_started_at"))
            _record_refund_event(
                locked, BookingEventType.REFUND_REQUESTED, actor=actor, extra={"retry": True}
            )

    if retry:
        return _reconcile_booking_refund_retry(locked, retry, client=client)
    if locked.provider_refund_id:
        return confirm_booking_refund(
            locked, provider_refund_id=locked.provider_refund_id, client=client
        )
    if recover:
        provider_refund_id = recover_provider_refund_id(
            client, payment_attempt, locked.refund_reference, locked.amount_eur
        )
        return confirm_booking_refund(locked, provider_refund_id=provider_refund_id, client=client)
    return _submit_booking_refund(locked, client=client)


def confirm_booking_refund(refund, *, provider_refund_id, reference=None, client=None):
    """Verify provider state before recording refund and fiscal side effects."""
    client = client or EasypayClient()
    provider_refund_id = _provider_id(provider_refund_id)
    provider_refund = client.get_refund(provider_refund_id)
    return _confirm_verified_booking_refund(
        refund, provider_refund_id, reference or refund.refund_reference, provider_refund
    )


def _confirm_verified_booking_refund(refund, provider_refund_id, reference, provider_refund):
    with transaction.atomic():
        payment_attempt = PaymentAttempt.objects.select_for_update().get(
            pk=refund.payment_attempt_id
        )
        locked = BookingRefund.objects.select_for_update().get(pk=refund.pk)
        locked.payment_attempt = payment_attempt
        latest_retry = locked.retries.order_by("-pk").first()
        retry = None
        if reference != locked.refund_reference:
            retry = locked.retries.filter(reference=reference).first()
            if retry is None:
                raise PaymentGatewayError("The provider refund retry reference does not match.")
        if latest_retry and (
            not isinstance(provider_refund, dict)
            or provider_refund.get("id") != provider_refund_id
            or not isinstance(provider_refund.get("capture"), dict)
        ):
            raise PaymentGatewayError("The provider refund retry identity is missing.")
        provider_status = verify_provider_refund(
            provider_refund,
            provider_refund_id=provider_refund_id,
            expected_refund_id=retry.provider_refund_id if retry else locked.provider_refund_id,
            reference=reference,
            amount=locked.amount_eur,
            payment_attempt=locked.payment_attempt,
        )
        if latest_retry and latest_retry != retry:
            if provider_status in REFUND_ACTIVE_PROVIDER_STATES:
                _record_retry_conflict(locked, provider_refund_id, reference, provider_status)
            return locked
        if locked.status == BookingRefundStatus.REFUNDED:
            return locked

        if provider_status in {"pending", "waiting"}:
            confirmed_status = BookingRefundStatus.PENDING
        elif provider_status == "success":
            confirmed_status = BookingRefundStatus.REFUNDED
        else:
            confirmed_status = BookingRefundStatus.FAILED
        if retry and retry.status != BookingRefundStatus.REFUNDED:
            retry.provider_refund_id = provider_refund_id
            retry.status = confirmed_status
            retry.save(update_fields=("provider_refund_id", "status"))
        if locked.provider_error == REFUND_RETRY_REVIEW:
            return locked

        previous_status = locked.status
        if retry is None:
            locked.provider_refund_id = provider_refund_id
        locked.submission_started_at = None
        locked.status = confirmed_status
        if confirmed_status == BookingRefundStatus.PENDING:
            locked.provider_error = REFUND_RETRY_UNCERTAIN if retry else ""
        elif confirmed_status == BookingRefundStatus.REFUNDED:
            locked.provider_error = ""
            locked.refunded_at = locked.refunded_at or timezone.now()
        else:
            locked.provider_error = "Easypay reported a failed refund."

        locked.save(
            update_fields=(
                "status",
                "provider_refund_id",
                "submission_started_at",
                "provider_error",
                "refunded_at",
            )
        )
        if locked.status == BookingRefundStatus.REFUNDED:
            _record_refund_event(locked, BookingEventType.REFUND_CONFIRMED)
        elif (
            locked.status == BookingRefundStatus.FAILED
            and previous_status != BookingRefundStatus.FAILED
        ):
            _record_refund_event(locked, BookingEventType.REFUND_FAILED)

    if locked.status == BookingRefundStatus.REFUNDED:
        try:
            issue_booking_refund_credit_note(locked)
        except Exception as exc:
            logger.warning(
                "TOConline credit note failed after confirmed booking refund",
                extra={
                    "booking_id": locked.payment_attempt.booking_id,
                    "booking_refund_id": locked.pk,
                    "error_type": type(exc).__name__,
                },
            )
            BookingRefund.objects.filter(
                pk=locked.pk, toconline_amend_document_id="", document_error=""
            ).update(document_error=fiscal_document_error("", exc))
        locked.refresh_from_db(fields=("toconline_amend_document_id", "document_error"))
    return locked


def reconcile_booking_refund(refund, *, client=None):
    """Recover a verified provider refund whose webhook was not delivered."""
    refund.refresh_from_db()
    if refund.status not in {BookingRefundStatus.PENDING, BookingRefundStatus.FAILED}:
        return refund
    if refund.provider_error == REFUND_RETRY_REVIEW:
        raise BookingRefundRetryConflict()
    retry = refund.retries.order_by("-pk").first()
    if retry:
        return _reconcile_booking_refund_retry(refund, retry, client=client or EasypayClient())
    if not refund.provider_refund_id:
        raise PaymentGatewayError(_("The provider refund identifier is unavailable."))
    return confirm_booking_refund(
        refund, provider_refund_id=refund.provider_refund_id, client=client
    )


def booking_refund_retry_review(refund, actor):
    latest = refund.retries.order_by("-pk").first()
    reviewed = refund.retries.exclude(provider_refund_id="").order_by("-pk").first()
    values = {
        "refund": refund.pk,
        "actor": actor.pk,
        "amount": str(refund.amount_eur),
        "capture_id": refund.payment_attempt.provider_capture_id,
        "original_reference": refund.refund_reference,
        "reference": reviewed.reference if reviewed else refund.refund_reference,
        "provider_id": reviewed.provider_refund_id if reviewed else refund.provider_refund_id,
        "version": latest.pk if latest else None,
    }
    if (
        refund.status != BookingRefundStatus.FAILED
        or refund.provider_error == REFUND_RETRY_REVIEW
        or not values["provider_id"]
        or not values["capture_id"]
    ):
        return None
    return values


def sign_booking_refund_retry_review(review):
    return signing.dumps(review, salt=REFUND_RETRY_SIGNING_SALT)


def retry_failed_booking_refund(refund, *, actor, reason, review_token, client=None):
    """Replace a verified failed PSP operation while retaining the original ledger entry."""
    stale = _("This refund review has changed. Open it again before confirming.")
    try:
        reviewed = signing.loads(review_token, salt=REFUND_RETRY_SIGNING_SALT, max_age=3600)
    except signing.BadSignature:
        raise PaymentGatewayError(stale) from None
    reason = (reason or "").strip()
    if not actor.is_staff or not 5 <= len(reason) <= 500:
        raise PaymentGatewayError(_("A staff member must provide a reason for retrying."))

    refund.refresh_from_db()
    if not reviewed or reviewed != booking_refund_retry_review(refund, actor):
        raise PaymentGatewayError(stale)
    client = client or EasypayClient()
    provider_id = reviewed["provider_id"]
    reference = reviewed["reference"]
    try:
        response = client.get_refund(provider_id)
        if not isinstance(response, dict) or response.get("id") != provider_id:
            raise BookingRefundRetryConflict()
        if not isinstance(response.get("capture"), dict):
            raise BookingRefundRetryConflict()
        state = verify_provider_refund(
            response,
            provider_refund_id=provider_id,
            expected_refund_id=provider_id,
            reference=reference,
            amount=refund.amount_eur,
            payment_attempt=refund.payment_attempt,
        )
        if state in REFUND_ACTIVE_PROVIDER_STATES:
            return _confirm_verified_booking_refund(refund, provider_id, reference, response)
        if state != "failed":
            raise BookingRefundRetryConflict()
        _verify_refund_retry_capture(refund, reviewed, client=client)
    except PaymentGatewayRejected as exc:
        raise PaymentGatewayUnavailable(
            _("The refund could not be verified. Check its status before trying again.")
        ) from exc
    except PaymentGatewayUnavailable:
        raise
    except PaymentGatewayError as exc:
        with transaction.atomic():
            payment = PaymentAttempt.objects.select_for_update().get(pk=refund.payment_attempt_id)
            locked = BookingRefund.objects.select_for_update().get(pk=refund.pk)
            locked.payment_attempt = payment
            if reviewed == booking_refund_retry_review(locked, actor):
                _record_retry_conflict(locked, provider_id, reference)
        raise BookingRefundRetryConflict() from exc

    with transaction.atomic(durable=True):
        payment = PaymentAttempt.objects.select_for_update().get(pk=refund.payment_attempt_id)
        locked = BookingRefund.objects.select_for_update().get(pk=refund.pk)
        locked.payment_attempt = payment
        if reviewed != booking_refund_retry_review(locked, actor):
            raise PaymentGatewayError(stale)
        if (
            payment.status != PaymentStatus.PAID
            or payment.booking.status == BookingStatus.PAYMENT_DISPUTED
            or list(booking_sale_attempts(payment.booking).values_list("pk", flat=True)[:2])
            != [payment.pk]
        ):
            raise PaymentGatewayError(_("The provider capture is unavailable for refund."))
        if locked.amount_eur > refundable_booking_balance(payment, exclude_refund_id=locked.pk):
            raise PaymentGatewayError(_("The refund amount exceeds the refundable balance."))
        retry = locked.retries.create(
            reference=f"booking-refund-retry-{uuid4().hex}",
            reviewed_provider_refund_id=provider_id,
            reason=reason,
            actor=actor,
        )
        locked.status = BookingRefundStatus.PENDING
        locked.provider_error = REFUND_RETRY_UNCERTAIN
        locked.save(update_fields=("status", "provider_error"))
        _record_refund_event(
            locked,
            BookingEventType.REFUND_REQUESTED,
            actor=actor,
            extra={
                "retry_reference": retry.reference,
                "reviewed_provider_refund_id": provider_id,
                "retry_reason": reason,
            },
        )
    return _submit_verified_booking_refund_retry(locked, retry, client=client)


def _verify_refund_retry_capture(refund, reviewed, *, client):
    verify_capture_refund_balance(
        refund.payment_attempt,
        refund.amount_eur,
        client=client,
        exclude_refund_id=refund.pk,
        reviewed=reviewed,
    )


def verify_capture_refund_balance(
    payment, requested_amount, *, client, exclude_refund_id=None, reviewed=None
):
    """Check that provider refunds account for the money reserved in the local ledger."""
    try:
        capture_status, refunds = verified_capture_refunds(client, payment)
    except PaymentGatewayRejected as exc:
        raise PaymentGatewayUnavailable(
            _("The refund could not be verified. Check its status before trying again.")
        ) from exc
    if capture_status != "success":
        raise BookingRefundRetryConflict()
    other_refunds = payment.booking_refunds.exclude(pk=exclude_refund_id).prefetch_related(
        "retries"
    )
    known_refunds = {}
    for other in other_refunds:
        latest = max(other.retries.all(), key=lambda attempt: attempt.pk, default=None)
        if latest:
            if latest.provider_refund_id or latest.status == BookingRefundStatus.PENDING:
                known_refunds[latest.reference] = (latest.provider_refund_id, other.amount_eur)
        elif other.provider_refund_id or other.submission_started_at:
            known_refunds[other.refund_reference] = (other.provider_refund_id, other.amount_eur)
    if payment.refund_reference and (
        payment.provider_refund_id
        or (exclude_refund_id is not None and payment.refund_submission_started_at)
    ):
        known_refunds[payment.refund_reference] = (
            payment.provider_refund_id,
            payment.refund_amount_eur,
        )
    remote_reserved = Decimal("0.00")
    reviewed_key = (reviewed["reference"], reviewed["provider_id"]) if reviewed else None
    seen_references = set()
    seen_ids = set()
    reviewed_found = False
    for row in refunds:
        if not isinstance(row, dict):
            raise BookingRefundRetryConflict()
        reference = row.get("transaction_key")
        status = str(row.get("status") or "").lower()
        if status in REFUND_FAILED_PROVIDER_STATES and (reference, row.get("id")) != reviewed_key:
            continue
        provider_id = _provider_id(row.get("id"))
        if (
            not isinstance(reference, str)
            or not reference
            or reference in seen_references
            or provider_id in seen_ids
        ):
            raise BookingRefundRetryConflict()
        key = (reference, provider_id)
        seen_references.add(reference)
        seen_ids.add(provider_id)
        amount = _money(row.get("value"))
        if amount <= 0:
            raise BookingRefundRetryConflict()
        if key == reviewed_key:
            if amount != requested_amount or status != "failed":
                raise BookingRefundRetryConflict()
            reviewed_found = True
            continue
        expected_id, local_amount = known_refunds.get(reference, (None, None))
        if (
            status not in REFUND_ACTIVE_PROVIDER_STATES
            or expected_id not in {"", provider_id}
            or local_amount != amount
        ):
            raise BookingRefundRetryConflict()
        remote_reserved += amount
    if (reviewed is not None and not reviewed_found) or (
        remote_reserved + requested_amount > payment.amount_eur
    ):
        raise BookingRefundRetryConflict()


def _record_retry_conflict(refund, provider_refund_id, reference, provider_status=""):
    if refund.provider_error == REFUND_RETRY_REVIEW:
        return
    refund.provider_error = REFUND_RETRY_REVIEW
    refund.save(update_fields=("provider_error",))
    _record_refund_event(
        refund,
        BookingEventType.REFUND_FAILED,
        extra={
            "requires_financial_review": True,
            "provider_refund_id": provider_refund_id,
            "provider_reference": reference,
            "provider_status": provider_status,
        },
    )


def _submit_verified_booking_refund_retry(refund, retry, *, client):
    if not BookingRefund.objects.filter(
        pk=refund.pk, status=BookingRefundStatus.PENDING, provider_error=REFUND_RETRY_UNCERTAIN
    ).exists():
        raise BookingRefundRetryConflict()
    try:
        response = client.create_refund(
            refund.payment_attempt.provider_capture_id,
            amount=refund.amount_eur,
            reference=retry.reference,
        )
        provider_id = _submitted_refund_id(response)
    except PaymentGatewayRejected:
        with transaction.atomic():
            payment = PaymentAttempt.objects.select_for_update().get(pk=refund.payment_attempt_id)
            locked = BookingRefund.objects.select_for_update().get(pk=refund.pk)
            locked.payment_attempt = payment
            retry.refresh_from_db()
            if (
                locked.provider_error == REFUND_RETRY_UNCERTAIN
                and retry.pk == locked.retries.order_by("-pk").values_list("pk", flat=True).first()
                and retry.provider_refund_id == ""
            ):
                retry.status = BookingRefundStatus.FAILED
                retry.save(update_fields=("status",))
                locked.status = BookingRefundStatus.FAILED
                locked.provider_error = REFUND_REQUEST_REJECTED
                locked.save(update_fields=("status", "provider_error"))
                _record_refund_event(
                    locked,
                    BookingEventType.REFUND_FAILED,
                    extra={"retry_reference": retry.reference},
                )
        raise
    except PaymentGatewayError as exc:
        raise PaymentGatewayUnavailable(
            _("The refund was recorded and is awaiting verification by the payment service.")
        ) from exc

    with transaction.atomic():
        payment = PaymentAttempt.objects.select_for_update().get(pk=refund.payment_attempt_id)
        locked = BookingRefund.objects.select_for_update().get(pk=refund.pk)
        locked.payment_attempt = payment
        retry.refresh_from_db()
        if retry.provider_refund_id and retry.provider_refund_id != provider_id:
            _record_retry_conflict(locked, provider_id, retry.reference)
        elif not retry.provider_refund_id:
            retry.provider_refund_id = provider_id
            retry.save(update_fields=("provider_refund_id",))
    return locked


def _reconcile_booking_refund_retry(refund, retry, *, client):
    provider_id = retry.provider_refund_id
    if not provider_id:
        if retry.status == BookingRefundStatus.FAILED:
            return refund
        try:
            provider_id = recover_provider_refund_id(
                client, refund.payment_attempt, retry.reference, refund.amount_eur
            )
        except PaymentGatewayRejected as exc:
            raise PaymentGatewayUnavailable(
                _("The refund could not be verified. Check its status before trying again.")
            ) from exc
        except PaymentGatewayUnavailable:
            raise
        except PaymentGatewayError as exc:
            with transaction.atomic():
                payment = PaymentAttempt.objects.select_for_update().get(
                    pk=refund.payment_attempt_id
                )
                locked = BookingRefund.objects.select_for_update().get(pk=refund.pk)
                locked.payment_attempt = payment
                current = locked.retries.order_by("-pk").first()
                if current == retry and not current.provider_refund_id:
                    _record_retry_conflict(locked, "", retry.reference)
            raise BookingRefundRetryConflict() from exc
    return confirm_booking_refund(
        refund, provider_refund_id=provider_id, reference=retry.reference, client=client
    )


def _submit_booking_refund(refund, *, client):
    submitting = BookingRefund.objects.filter(
        pk=refund.pk,
        status=BookingRefundStatus.PENDING,
        provider_refund_id="",
        submission_started_at=refund.submission_started_at,
    )
    try:
        verify_capture_refund_balance(
            refund.payment_attempt, refund.amount_eur, client=client, exclude_refund_id=refund.pk
        )
    except PaymentGatewayUnavailable:
        submitting.update(submission_started_at=None)
        raise
    except PaymentGatewayError as exc:
        with transaction.atomic():
            Booking.objects.select_for_update().get(pk=refund.payment_attempt.booking_id)
            if submitting.update(
                status=BookingRefundStatus.FAILED,
                provider_error=REFUND_RETRY_REVIEW,
                submission_started_at=None,
            ):
                _record_refund_event(
                    refund,
                    BookingEventType.REFUND_FAILED,
                    extra={"requires_financial_review": True},
                )
        raise BookingRefundRetryConflict() from exc
    if not submitting.filter(payment_attempt__status=PaymentStatus.PAID).exists():
        submitting.update(submission_started_at=None)
        raise PaymentGatewayError(_("The provider capture is unavailable for refund."))
    try:
        response = client.create_refund(
            refund.payment_attempt.provider_capture_id,
            amount=refund.amount_eur,
            reference=refund.refund_reference,
        )
        provider_refund_id = _submitted_refund_id(response)
    except PaymentGatewayError as exc:
        fields = {
            "provider_error": REFUND_REQUEST_REJECTED
            if isinstance(exc, PaymentGatewayRejected)
            else str(exc)
        }
        if not isinstance(exc, PaymentGatewayUnavailable):
            fields.update(status=BookingRefundStatus.FAILED, submission_started_at=None)
        updated = submitting.update(**fields)
        if updated and not isinstance(exc, PaymentGatewayUnavailable):
            _record_refund_event(refund, BookingEventType.REFUND_FAILED)
        raise

    submitting.update(
        provider_refund_id=provider_refund_id,
        submission_started_at=None,
        provider_error="",
    )
    refund.refresh_from_db()
    if refund.provider_refund_id and refund.provider_refund_id != provider_refund_id:
        logger.error(
            "Easypay returned a second refund id for one booking refund",
            extra={"booking_refund_id": refund.pk},
        )
    return refund


def _record_refund_event(refund, event_type, *, actor=None, extra=None):
    details = {
        "booking_refund_id": refund.pk,
        "payment_attempt_id": refund.payment_attempt_id,
        "amount_eur": str(refund.amount_eur),
        "reason": refund.reason,
    }
    details.update(extra or {})
    BookingEvent.objects.create(
        booking_id=refund.payment_attempt.booking_id,
        event_type=event_type,
        actor=actor,
        details=details,
    )


def _money(value):
    try:
        amount = Decimal(str(value))
        rounded = amount.quantize(Decimal("0.01"))
        if not amount.is_finite() or amount != rounded:
            raise InvalidOperation
        return rounded
    except (InvalidOperation, TypeError, ValueError):
        raise PaymentGatewayError(_("The refund amount is invalid.")) from None
