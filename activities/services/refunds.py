import logging
from decimal import Decimal, InvalidOperation
from uuid import NAMESPACE_URL, uuid4, uuid5

from django.db import transaction
from django.db.models import Q, Sum
from django.utils import timezone
from django.utils.translation import gettext as _

from activities.models import (
    ActivityReservation,
    ActivityReservationEvent,
    ActivitySession,
    CreditLedgerEntry,
    EntitlementRefund,
    EntitlementStatus,
    LedgerReason,
    OfferingMode,
    RefundStatus,
    ReservationStatus,
    ServiceEntitlement,
    ServiceFulfilment,
    ServiceFulfilmentEvent,
    ServiceFulfilmentStatus,
    SubscriptionManagementAction,
    SubscriptionManagementEvent,
)
from activities.services.invoicing import issue_entitlement_refund_credit_note
from hotel.services.invoicing import fiscal_document_error
from hotel.services.payments import (
    REFUND_REQUEST_REJECTED,
    EasypayClient,
    PaymentGatewayError,
    PaymentGatewayRejected,
    PaymentGatewayUnavailable,
)

logger = logging.getLogger(__name__)

FAILED_REFUND_STATUSES = {"failed", "failure", "declined", "error", "cancelled"}


class _RevocationSessionsChanged(Exception):
    """The provisional session locks do not cover every reservation being revoked."""


class ActivityRefundPreflightError(PaymentGatewayError):
    """The capture could not be verified before sending a refund."""


def refundable_entitlement_balance(entitlement):
    reserved = entitlement.refunds.filter(
        status__in=(RefundStatus.PENDING, RefundStatus.REFUNDED, RefundStatus.FAILED)
    ).aggregate(total=Sum("amount_eur"))["total"] or Decimal("0.00")
    return max(entitlement.total_price_eur - reserved, Decimal("0.00"))


def refund_requires_manual_retry(status, error, provider_refund_id, submission_started_at):
    return (
        status == RefundStatus.FAILED
        and not submission_started_at
        and (error == REFUND_REQUEST_REJECTED or not provider_refund_id)
    )


def refund_submission_version(record):
    detail = (
        "details__purchase_refund_id"
        if isinstance(record, EntitlementRefund)
        else "details__cycle_id"
    )
    return (
        record.entitlement.management_events.filter(
            action=SubscriptionManagementAction.REFUND_REQUESTED, **{detail: record.pk}
        )
        .order_by("-pk")
        .values_list("pk", flat=True)
        .first()
        or 0
    )


def future_refund_reservations(entitlement):
    return entitlement.reservations.filter(
        status=ReservationStatus.BOOKED,
        session__starts_at__gt=timezone.now(),
    )


def request_entitlement_refund(
    entitlement,
    *,
    amount,
    actor,
    reason,
    revoke_remaining_access=False,
    request_token=None,
    client=None,
):
    """Request a total or partial refund without rewriting the original sale."""

    client = client or EasypayClient()
    amount = _money(amount)
    reason = str(reason or "").strip()
    if not reason:
        raise PaymentGatewayError(_("A reason is required for the refund audit history."))

    with transaction.atomic():
        locked = ServiceEntitlement.objects.select_for_update().get(pk=entitlement.pk)
        if locked.offering_mode_snapshot not in {OfferingMode.ONE_OFF, OfferingMode.PACK}:
            raise PaymentGatewayError(
                _("Recurring payments are refunded from their billing cycle.")
            )
        if not locked.paid_at or not locked.provider_capture_id:
            raise PaymentGatewayError(_("This purchase has no confirmed payment capture."))
        if request_token is not None:
            identifier = uuid5(
                NAMESPACE_URL, f"olhocao:activity-refund:{locked.pk}:{request_token}"
            )
            reference = f"activity-purchase-refund-{identifier.hex}"
            duplicate = locked.refunds.filter(refund_reference=reference).first()
            if duplicate:
                if (
                    duplicate.amount_eur != amount
                    or duplicate.reason != reason
                    or duplicate.revoke_remaining_access != revoke_remaining_access
                    or duplicate.requested_by_id != getattr(actor, "pk", None)
                ):
                    raise PaymentGatewayError(_("Open a new form to request a different refund."))
                return duplicate
        else:
            reference = f"activity-purchase-refund-{locked.pk}-{uuid4().hex[:12]}"
            duplicate = locked.refunds.filter(
                status__in=(RefundStatus.PENDING, RefundStatus.FAILED),
                amount_eur=amount,
                reason=reason,
                revoke_remaining_access=revoke_remaining_access,
                requested_by=actor,
            ).first()
        if duplicate is None:
            refund = _reserve_entitlement_refund(
                locked,
                amount=amount,
                actor=actor,
                reason=reason,
                revoke_remaining_access=revoke_remaining_access,
                reference=reference,
            )
        else:
            refund = duplicate

    return _submit_entitlement_refund(refund, client=client, actor=actor)


def _reserve_entitlement_refund(
    locked, *, amount, actor, reason, revoke_remaining_access, reference
):
    if amount <= Decimal("0.00") or amount > refundable_entitlement_balance(locked):
        raise PaymentGatewayError(_("The refund amount exceeds the refundable balance."))

    refund = EntitlementRefund.objects.create(
        entitlement=locked,
        amount_eur=amount,
        status=RefundStatus.PENDING,
        reason=reason,
        revoke_remaining_access=revoke_remaining_access,
        refund_reference=reference,
        requested_by=actor,
    )
    _record_refund_request(refund, actor=actor, retry=False)
    return refund


def retry_entitlement_refund_request(refund, *, actor=None, client=None, review_version=None):
    """Retry a definite rejection or find the original refund after an uncertain submission."""
    return _submit_entitlement_refund(
        refund, actor=actor, client=client or EasypayClient(), review_version=review_version
    )


def confirm_entitlement_refund(refund, *, provider_refund_id, client=None):
    """Verify provider state, then apply local access and fiscal side effects."""

    client = client or EasypayClient()
    provider_refund = client.get_refund(provider_refund_id)
    for _attempt in range(3):
        try:
            locked_refund, newly_confirmed = _confirm_local_purchase_refund(
                refund, provider_refund_id, provider_refund
            )
        except _RevocationSessionsChanged:
            continue
        break
    else:
        raise PaymentGatewayUnavailable(
            _("The reservations changed while applying the refund. Please try again.")
        )
    if not newly_confirmed:
        return locked_refund

    try:
        issue_entitlement_refund_credit_note(locked_refund)
    except Exception as exc:
        logger.warning(
            "TOConline credit note failed after confirmed activity purchase refund",
            extra={
                "entitlement_id": locked_refund.entitlement_id,
                "refund_id": locked_refund.pk,
                "error_type": type(exc).__name__,
            },
        )
        EntitlementRefund.objects.filter(
            pk=locked_refund.pk, toconline_amend_document_id="", document_error=""
        ).update(document_error=fiscal_document_error("", exc))
    locked_refund.refresh_from_db(fields=("toconline_amend_document_id", "document_error"))
    return locked_refund


def _confirm_local_purchase_refund(refund, provider_refund_id, provider_refund):
    session_ids = set()
    if (
        str(provider_refund.get("status") or "").lower() == "success"
        and EntitlementRefund.objects.filter(pk=refund.pk, revoke_remaining_access=True)
        .exclude(status=RefundStatus.REFUNDED)
        .exists()
    ):
        session_ids = _revocation_session_ids(refund)
    with transaction.atomic():
        # A reservation UPDATE can lock its session's foreign key on InnoDB. Take these
        # locks before the entitlement, in the same order as booking and cancellation.
        list(ActivitySession.objects.select_for_update().filter(pk__in=session_ids).order_by("pk"))
        locked_refund = _lock_purchase_refund(refund)
        provider_status = verify_provider_refund(
            provider_refund,
            provider_refund_id=provider_refund_id,
            expected_refund_id=locked_refund.provider_refund_id,
            reference=locked_refund.refund_reference,
            amount=locked_refund.amount_eur,
            capture_id=locked_refund.entitlement.provider_capture_id,
            currency=locked_refund.entitlement.currency_snapshot,
        )
        if locked_refund.status == RefundStatus.REFUNDED:
            return locked_refund, False
        if locked_refund.provider_refund_id == provider_refund_id and (
            locked_refund.provider_error == REFUND_REQUEST_REJECTED
            and provider_status != "success"
            or locked_refund.provider_submission_started_at
            and provider_status in FAILED_REFUND_STATUSES
        ):
            return locked_refund, False
        reservation_ids = []
        if provider_status == "success" and locked_refund.revoke_remaining_access:
            reservations = list(
                future_refund_reservations(locked_refund.entitlement)
                .order_by("pk")
                .values_list("pk", "session_id")
            )
            if any(session_id not in session_ids for _, session_id in reservations):
                raise _RevocationSessionsChanged
            reservation_ids = [reservation_id for reservation_id, _ in reservations]
        locked_refund.provider_refund_id = provider_refund_id
        locked_refund.provider_submission_started_at = None
        if provider_status in {"pending", "waiting"}:
            locked_refund.status = RefundStatus.PENDING
            locked_refund.provider_error = ""
            locked_refund.save(
                update_fields=(
                    "provider_refund_id",
                    "status",
                    "provider_error",
                    "provider_submission_started_at",
                )
            )
            return locked_refund, False
        if provider_status != "success":
            locked_refund.status = RefundStatus.FAILED
            locked_refund.provider_error = "Easypay reported a failed refund."
            locked_refund.save(
                update_fields=(
                    "provider_refund_id",
                    "status",
                    "provider_error",
                    "provider_submission_started_at",
                )
            )
            return locked_refund, False
        locked_refund.status = RefundStatus.REFUNDED
        locked_refund.provider_error = ""
        locked_refund.refunded_at = locked_refund.refunded_at or timezone.now()
        locked_refund.save(
            update_fields=(
                "status",
                "provider_refund_id",
                "provider_error",
                "refunded_at",
                "provider_submission_started_at",
            )
        )
        if locked_refund.revoke_remaining_access:
            _revoke_remaining_access(locked_refund, reservation_ids=reservation_ids)
    return locked_refund, True


def _revocation_session_ids(refund):
    return set(
        future_refund_reservations(refund.entitlement)
        .order_by()
        .values_list("session_id", flat=True)
    )


def reconcile_entitlement_refund(refund, *, client=None):
    refund = EntitlementRefund.objects.get(pk=refund.pk)
    if refund.status != RefundStatus.PENDING:
        return refund
    if not refund.provider_refund_id:
        raise PaymentGatewayError(_("The provider refund identifier is unavailable."))
    return confirm_entitlement_refund(
        refund,
        provider_refund_id=refund.provider_refund_id,
        client=client,
    )


def _submit_entitlement_refund(refund, *, client, actor=None, review_version=None):
    from activities.services.billing import _submission_wait

    with transaction.atomic():
        locked = _lock_purchase_refund(refund)
        if locked.status == RefundStatus.REFUNDED or (
            locked.status == RefundStatus.PENDING
            and locked.provider_refund_id
            and not locked.provider_submission_started_at
        ):
            return locked
        if locked.status not in {RefundStatus.PENDING, RefundStatus.FAILED}:
            raise PaymentGatewayError(_("This refund cannot be retried in its current state."))
        if locked.refund_requires_manual_retry and not (actor and actor.is_staff):
            return locked
        if review_version is not None and review_version != refund_submission_version(locked):
            raise PaymentGatewayError(_("This refund requires manual review."))
        if not locked.entitlement.provider_capture_id:
            raise PaymentGatewayError(_("The provider capture identifier is unavailable."))
        started_at = locked.provider_submission_started_at
        recovering = started_at is not None
        now = timezone.now()
        if (
            recovering
            and locked.status == RefundStatus.PENDING
            and started_at + _submission_wait() > now
        ):
            return locked
        if not recovering:
            if locked.status == RefundStatus.FAILED:
                _record_refund_request(locked, actor=actor, retry=True)
            started_at = now
            locked.status = RefundStatus.PENDING
            locked.provider_submission_started_at = started_at
            locked.save(update_fields=("status", "provider_submission_started_at"))

    submitting = EntitlementRefund.objects.filter(
        pk=locked.pk,
        provider_submission_started_at=started_at,
        provider_refund_id=locked.provider_refund_id,
        status__in=(RefundStatus.PENDING, RefundStatus.FAILED),
    )
    try:
        provider_refund_id = resolve_activity_refund_submission(
            client,
            entitlement=locked.entitlement,
            capture_id=locked.entitlement.provider_capture_id,
            amount=locked.amount_eur,
            reference=locked.refund_reference,
            recovering=recovering,
            previous_refund_id=locked.provider_refund_id,
        )
    except PaymentGatewayError as exc:
        failure = {"status": RefundStatus.FAILED, "provider_error": str(exc)}
        if isinstance(exc, ActivityRefundPreflightError):
            failure["provider_submission_started_at"] = None
        elif isinstance(exc, PaymentGatewayRejected) and not recovering:
            failure["provider_error"] = REFUND_REQUEST_REJECTED
            failure["provider_submission_started_at"] = None
        if not submitting.update(**failure):
            locked.refresh_from_db()
            if locked.provider_refund_id and locked.status in {
                RefundStatus.PENDING,
                RefundStatus.REFUNDED,
            }:
                return locked
        raise

    submitting.update(
        status=RefundStatus.PENDING,
        provider_refund_id=provider_refund_id,
        provider_error="",
        provider_submission_started_at=None,
    )
    locked.refresh_from_db()
    return locked


def resolve_activity_refund_submission(
    client, *, entitlement, capture_id, amount, reference, recovering, previous_refund_id
):
    """Find an uncertain refund on its capture before considering a new provider submission."""
    if recovering:
        capture = verified_activity_capture(client, entitlement, capture_id)
        refunds = capture.get("refunds")
        if refunds is None:
            refunds = []
        if not isinstance(refunds, list) or any(not isinstance(item, dict) for item in refunds):
            raise PaymentGatewayUnavailable(_("Easypay returned an incomplete refund response."))
        matching = [item for item in refunds if str(item.get("transaction_key") or "") == reference]
        if any(not item.get("id") or _money(item.get("value")) != amount for item in matching):
            raise PaymentGatewayUnavailable(
                _("Easypay returned a refund that does not match this request.")
            )
        live = [
            item
            for item in matching
            if str(item.get("status") or "").lower() in {"pending", "waiting", "success"}
        ]
        if len(live) == 1:
            return str(live[0]["id"])
        if (
            not live
            and len(matching) == 1
            and str(matching[0]["id"]) != previous_refund_id
            and str(matching[0].get("status") or "").lower() in FAILED_REFUND_STATUSES
        ):
            # Bind the explicit failure and let the normal confirmation path clear the claim.
            return str(matching[0]["id"])
        raise PaymentGatewayUnavailable(
            _(
                "Easypay has not identified a unique refund. "
                "The original request needs confirmation before another can be sent."
            )
        )

    try:
        capture = verified_activity_capture(client, entitlement, capture_id)
        _require_known_activity_refunds(entitlement, capture)
    except PaymentGatewayError as exc:
        raise ActivityRefundPreflightError(str(exc)) from exc

    response = client.create_refund(capture_id, amount=amount, reference=reference)
    if isinstance(response, dict):
        provider_refund_id = str(response.get("id") or "")
        response_reference = str(response.get("transaction_key") or reference)
        response_amount = response.get("value")
        if (
            provider_refund_id
            and response_reference == reference
            and (response_amount is None or _money(response_amount) == amount)
        ):
            return provider_refund_id
    raise PaymentGatewayUnavailable(_("Easypay returned an incomplete refund response."))


def verified_activity_capture(client, entitlement, capture_id, *, payment_id=None):
    capture = client.get_capture(capture_id)
    payment_type = (
        "subscription"
        if entitlement.offering_mode_snapshot == OfferingMode.SUBSCRIPTION
        else "single"
    )
    payment_id = payment_id or entitlement.provider_payment_id
    if (
        not isinstance(capture, dict)
        or str(capture.get("id") or "") != capture_id
        or str(capture.get("transaction_key") or "") != entitlement.merchant_reference
        or str(capture.get("payment_type") or "").lower() != payment_type
        or _money(capture.get("value")) != entitlement.total_price_eur
        or str(capture.get("status") or "").lower() not in {"success", "refunded"}
        or (payment_id and str(capture.get("payment_id") or "") != payment_id)
        or (
            capture.get("currency")
            and str(capture["currency"]).upper() != entitlement.currency_snapshot
        )
    ):
        raise PaymentGatewayUnavailable(
            _("Easypay returned a capture that does not match this payment.")
        )
    return capture


def _require_known_activity_refunds(entitlement, capture):
    from activities.services.billing import (
        _provider_capture_refund,
        _record_external_capture_refund,
    )

    refund_state, refund_ids, refunded_amount = _provider_capture_refund(
        capture, entitlement.total_price_eur
    )
    if not refund_state:
        return

    valid_statuses = (RefundStatus.PENDING, RefundStatus.REFUNDED)
    subscription = entitlement.offering_mode_snapshot == OfferingMode.SUBSCRIPTION
    if subscription:
        known = entitlement.subscription_cycles.filter(
            provider_capture_id=capture["id"],
            refund_status__in=valid_statuses,
            provider_refund_id__gt="",
        ).values_list("provider_refund_id", "refund_reference", "refund_amount_eur")
    else:
        known = entitlement.refunds.filter(
            status__in=valid_statuses,
            provider_refund_id__gt="",
        ).values_list("provider_refund_id", "refund_reference", "amount_eur")
    verified = set(known)
    if (
        refund_ids
        and (refund_state != "ambiguous" or refunded_amount is not None)
        and all(
            str(refund.get("status") or "").lower() in FAILED_REFUND_STATUSES
            or (
                str(refund.get("id") or ""),
                str(refund.get("transaction_key") or ""),
                _money(refund.get("value")),
            )
            in verified
            for refund in capture["refunds"]
        )
    ):
        return

    _record_external_capture_refund(
        entitlement,
        {
            "id": capture.get("payment_id"),
            "type": "subscription_capture" if subscription else "capture",
            "status": "success",
        },
        capture,
        str(capture.get("payment_id") or ""),
        refund_state,
        refund_ids,
        refunded_amount,
    )
    raise PaymentGatewayError(
        _("Easypay reports a refund that needs review before another refund can be requested.")
    )


def _record_refund_request(refund, *, actor, retry):
    entitlement = refund.entitlement
    SubscriptionManagementEvent.objects.create(
        entitlement=entitlement,
        action=SubscriptionManagementAction.REFUND_REQUESTED,
        actor=actor,
        from_status=entitlement.status,
        to_status=entitlement.status,
        reason=refund.reason,
        details={
            "purchase_refund_id": refund.pk,
            "amount_eur": str(refund.amount_eur),
            "revoke_remaining_access": refund.revoke_remaining_access,
            "retry": retry,
        },
    )


def _revoke_remaining_access(refund, *, reservation_ids):
    entitlement = refund.entitlement
    previous_status = entitlement.status
    now = timezone.now()
    entitlement.status = EntitlementStatus.CANCELLED
    entitlement.cancelled_at = entitlement.cancelled_at or now
    entitlement.access_blocked_at = entitlement.access_blocked_at or now
    entitlement.access_blocked_reason = _("Remaining access revoked with refund #%(id)s.") % {
        "id": refund.pk
    }
    entitlement.save(
        update_fields=(
            "status",
            "cancelled_at",
            "access_blocked_at",
            "access_blocked_reason",
            "updated_at",
        )
    )
    balance = entitlement.credit_entries.aggregate(total=Sum("delta"))["total"] or 0
    if balance > 0:
        CreditLedgerEntry.objects.get_or_create(
            idempotency_key=f"purchase-refund-revoke-{refund.pk}",
            defaults={
                "entitlement": entitlement,
                "delta": -balance,
                "reason": LedgerReason.ADJUSTMENT,
                "note": refund.reason,
                "created_by": refund.requested_by,
            },
        )
    cancelled_reservations = _cancel_refunded_reservations(
        reservation_ids, actor_id=refund.requested_by_id
    )
    follow_up_ids = _add_ons_requiring_follow_up(cancelled_reservations)
    open_fulfilments = ServiceFulfilment.objects.select_for_update().filter(
        entitlement=entitlement,
        status__in=(
            ServiceFulfilmentStatus.REQUESTED,
            ServiceFulfilmentStatus.SCHEDULED,
        ),
    )
    for fulfilment in open_fulfilments:
        from_status = fulfilment.status
        fulfilment.status = ServiceFulfilmentStatus.CANCELLED
        fulfilment.cancelled_at = now
        fulfilment.cancellation_reason = _("Remaining service cancelled after a confirmed refund.")
        fulfilment.cancellation_policy_overridden = True
        fulfilment.save(
            update_fields=(
                "status",
                "cancelled_at",
                "cancellation_reason",
                "cancellation_policy_overridden",
                "updated_at",
            )
        )
        ServiceFulfilmentEvent.objects.create(
            fulfilment=fulfilment,
            actor=refund.requested_by,
            from_status=from_status,
            to_status=fulfilment.status,
            reason=fulfilment.cancellation_reason,
            details={"purchase_refund_id": refund.pk},
        )
    SubscriptionManagementEvent.objects.create(
        entitlement=entitlement,
        action=SubscriptionManagementAction.ACCESS_BLOCKED,
        actor=refund.requested_by,
        from_status=previous_status,
        to_status=entitlement.status,
        reason=refund.reason,
        details={
            "purchase_refund_id": refund.pk,
            "cancelled_reservation_ids": cancelled_reservations,
            "add_on_follow_up_ids": follow_up_ids,
        },
    )
    if follow_up_ids:
        transaction.on_commit(
            lambda: logger.warning(
                "Separate activity add-ons require follow-up after refund revocation",
                extra={
                    "entitlement_id": entitlement.pk,
                    "refund_id": refund.pk,
                    "add_on_entitlement_ids": follow_up_ids,
                },
            )
        )


def _lock_purchase_refund(refund):
    entitlement = ServiceEntitlement.objects.select_for_update().get(pk=refund.entitlement_id)
    locked = EntitlementRefund.objects.select_for_update().get(
        pk=refund.pk, entitlement=entitlement
    )
    locked.entitlement = entitlement
    return locked


def _cancel_refunded_reservations(reservation_ids, *, actor_id):
    if not reservation_ids:
        return []
    reservations = list(
        ActivityReservation.objects.select_for_update()
        .filter(pk__in=reservation_ids, status=ReservationStatus.BOOKED)
        .order_by("pk")
    )
    now = timezone.now()
    future_sessions = set(
        ActivitySession.objects.filter(
            pk__in=[reservation.session_id for reservation in reservations],
            starts_at__gt=now,
        ).values_list("pk", flat=True)
    )
    cancelled_ids = [
        reservation.pk for reservation in reservations if reservation.session_id in future_sessions
    ]
    reason = _(
        "Reservation cancelled because the purchase was refunded and its access was revoked."
    )
    ActivityReservation.objects.filter(pk__in=cancelled_ids).update(
        status=ReservationStatus.CANCELLED,
        cancelled_at=now,
        cancellation_reason=reason,
        cancellation_policy_overridden=True,
    )
    ActivityReservationEvent.objects.bulk_create(
        [
            ActivityReservationEvent(
                reservation_id=reservation_id,
                actor_id=actor_id,
                from_status=ReservationStatus.BOOKED,
                to_status=ReservationStatus.CANCELLED,
                note=reason,
            )
            for reservation_id in cancelled_ids
        ]
    )
    return cancelled_ids


def _add_ons_requiring_follow_up(cancelled_reservations):
    return list(
        ServiceEntitlement.objects.filter(source_activity_reservation_id__in=cancelled_reservations)
        .filter(
            Q(status=EntitlementStatus.PENDING)
            | (
                Q(paid_at__isnull=False)
                & (
                    Q(fulfilments__isnull=True)
                    | Q(
                        fulfilments__status__in=(
                            ServiceFulfilmentStatus.AWAITING_PAYMENT,
                            ServiceFulfilmentStatus.REQUESTED,
                            ServiceFulfilmentStatus.SCHEDULED,
                        ),
                    )
                )
            )
        )
        .order_by("pk")
        .values_list("pk", flat=True)
        .distinct()
    )


def _money(value):
    try:
        amount = Decimal(str(value))
        if not amount.is_finite() or amount != amount.quantize(Decimal("0.01")):
            raise InvalidOperation
        return amount
    except (InvalidOperation, TypeError) as exc:
        raise PaymentGatewayError(_("The refund amount is invalid.")) from exc


def verify_provider_refund(
    refund, *, provider_refund_id, expected_refund_id, reference, amount, capture_id, currency
):
    """Validate a refund lookup against the original request and capture."""
    if (
        not provider_refund_id
        or (expected_refund_id and expected_refund_id != provider_refund_id)
        or str(refund.get("id") or provider_refund_id) != provider_refund_id
    ):
        raise PaymentGatewayError("The refund provider identifier does not match.")
    if not reference or str(refund.get("transaction_key") or "") != reference:
        raise PaymentGatewayError("The refund reference does not match.")
    if _money(refund.get("value")) != amount:
        raise PaymentGatewayError("The refund amount does not match.")
    capture = refund.get("capture") or {}
    provider_capture_id = refund.get("capture_id") or capture.get("id")
    if not capture_id or (provider_capture_id and str(provider_capture_id) != capture_id):
        raise PaymentGatewayError("The refund capture identifier does not match.")
    if refund.get("currency") and str(refund["currency"]).upper() != currency:
        raise PaymentGatewayError("The refund currency does not match.")
    status = str(refund.get("status") or "").lower()
    if status not in {"pending", "waiting", "success"} | FAILED_REFUND_STATUSES:
        raise PaymentGatewayUnavailable(_("Easypay has not confirmed the refund status."))
    return status
