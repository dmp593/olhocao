import logging
from datetime import timedelta
from decimal import Decimal, InvalidOperation
from uuid import uuid4

from django.conf import settings
from django.core.mail import send_mail
from django.db import transaction
from django.utils import timezone
from django.utils.dateparse import parse_datetime
from django.utils.translation import gettext as _
from django.utils.translation import gettext_noop, override

from activities.models import (
    ActivityReservation,
    ActivityReservationEvent,
    ActivitySession,
    EntitlementStatus,
    OfferingMode,
    RefundStatus,
    ReservationStatus,
    ServiceEntitlement,
    SubscriptionCycle,
    SubscriptionManagementAction,
    SubscriptionManagementEvent,
    SubscriptionProviderOperation,
)
from activities.services.invoicing import issue_activity_credit_note, issue_activity_document
from activities.services.refunds import (
    FAILED_REFUND_STATUSES,
    ActivityRefundPreflightError,
    _add_ons_requiring_follow_up,
    refund_submission_version,
    resolve_activity_refund_submission,
    verify_provider_refund,
)
from hotel.services.payments import (
    REFUND_REQUEST_REJECTED,
    EasypayClient,
    PaymentGatewayError,
    PaymentGatewayRejected,
    PaymentGatewayUnavailable,
    subscription_details,
)
from olhocao.notifications import (
    NotificationDisposition,
    deliver_notification,
    notification_recipient,
    queue_notification,
)
from olhocao.payment_language import notification_payment_language

logger = logging.getLogger(__name__)

MANAGEABLE_SUBSCRIPTION_STATUSES = (
    EntitlementStatus.PENDING,
    EntitlementStatus.ACTIVE,
    EntitlementStatus.PAST_DUE,
    EntitlementStatus.CANCEL_AT_PERIOD_END,
    EntitlementStatus.SUSPENDED,
)


ProviderAction = SubscriptionProviderOperation.Action
SUBSCRIPTION_TERMINATION_EMAIL = "activity-subscription-termination"
PROVIDER_OPERATION_PENDING = gettext_noop(
    "The subscription change is awaiting Easypay verification."
)
PROVIDER_RUNNING_STATUSES = {"active", "authorised", "authorized"}
PROVIDER_AUTHORISATION_STATUSES = {"pending", "waiting", "created"}
PROVIDER_STOPPED_STATUSES = {
    "inactive",
    "cancelled",
    "canceled",
    "deleted",
    "terminated",
    "expired",
}


def suspend_subscription(entitlement, *, actor, reason, client=None):
    return _request_provider_operation(
        entitlement, ProviderAction.SUSPEND, actor=actor, reason=reason, client=client
    )


def schedule_subscription_resume(entitlement, *, actor, reason, resume_at, client=None):
    resume_at = resume_at.replace(second=0, microsecond=0)
    if resume_at <= timezone.now():
        raise PaymentGatewayError(_("The resume date must be in the future."))
    return _request_provider_operation(
        entitlement,
        ProviderAction.RESUME,
        actor=actor,
        reason=reason,
        resume_at=resume_at,
        client=client,
    )


def cancel_subscription_at_period_end(entitlement, *, actor, reason, client=None):
    return _request_provider_operation(
        entitlement, ProviderAction.CANCEL, actor=actor, reason=reason, client=client
    )


def terminate_subscription(entitlement, *, actor, reason, client=None):
    return _request_provider_operation(
        entitlement, ProviderAction.TERMINATE, actor=actor, reason=reason, client=client
    )


def _request_provider_operation(entitlement, action, *, actor, reason, resume_at=None, client=None):
    with transaction.atomic(durable=True):
        locked = _locked_subscription(entitlement)
        operation = SubscriptionProviderOperation.objects.filter(entitlement=locked).first()
        if operation is not None:
            if operation.action != action or operation.resume_at != resume_at:
                raise PaymentGatewayUnavailable(_(PROVIDER_OPERATION_PENDING))
        elif action == ProviderAction.RESUME:
            if locked.status != EntitlementStatus.SUSPENDED:
                raise PaymentGatewayError(_("Only a suspended subscription can be resumed."))
            if not locked.provider_subscription_id:
                raise PaymentGatewayError(_("The provider subscription identifier is unavailable."))
            if locked.resume_scheduled_at == resume_at:
                return locked
            if locked.resume_scheduled_at:
                raise PaymentGatewayError(_("A resume is already scheduled for this subscription."))
        elif action == ProviderAction.SUSPEND:
            if locked.status == EntitlementStatus.SUSPENDED and not locked.resume_scheduled_at:
                return locked
            if locked.status not in {
                EntitlementStatus.ACTIVE,
                EntitlementStatus.PAST_DUE,
                EntitlementStatus.CANCEL_AT_PERIOD_END,
                EntitlementStatus.SUSPENDED,
            }:
                raise PaymentGatewayError(
                    _("This subscription cannot be suspended in its current state.")
                )
        elif locked.status not in MANAGEABLE_SUBSCRIPTION_STATUSES or (
            action == ProviderAction.CANCEL
            and locked.status == EntitlementStatus.CANCEL_AT_PERIOD_END
        ):
            return locked
        if operation is None:
            SubscriptionProviderOperation.objects.create(
                entitlement=locked, action=action, actor=actor, reason=reason, resume_at=resume_at
            )
    return reconcile_subscription_provider_operation(locked, client=client)


def provider_operation_retry_interval():
    from activities.services.billing import _submission_wait

    return max(timedelta(minutes=1), _submission_wait() * 3)


def reconcile_subscription_provider_operation(entitlement, *, client=None, retry_rejected=False):
    """Verify provider state before sending or recovering a durable billing change."""
    with transaction.atomic(durable=True):
        locked = _locked_subscription(entitlement)
        operation = SubscriptionProviderOperation.objects.filter(entitlement=locked).first()
        if operation is None:
            return locked
        now = timezone.now()
        if (
            operation.checked_at
            and operation.checked_at + provider_operation_retry_interval() > now
        ):
            raise PaymentGatewayUnavailable(_(PROVIDER_OPERATION_PENDING))
        operation.checked_at = now
        operation.save(update_fields=("checked_at",))

    client = client or EasypayClient()
    provider_id, provider_data = _provider_operation_target(locked, client)
    if _provider_operation_matches(locked, operation, provider_data, provider_id=provider_id):
        return _finish_provider_operation(operation, provider_id, provider_data)
    provider_status = _subscription_provider_status(provider_data)
    if operation.requires_review:
        if not retry_rejected:
            raise PaymentGatewayUnavailable(_(PROVIDER_OPERATION_PENDING))
        if operation.action == ProviderAction.RESUME:
            if provider_status == "inactive":
                return _close_unapplied_resume(operation)
            raise PaymentGatewayUnavailable(_(PROVIDER_OPERATION_PENDING))

    try:
        if operation.action == ProviderAction.RESUME:
            if (
                retry_rejected
                and provider_status == "inactive"
                and operation.resume_at <= timezone.now()
            ):
                return _close_unapplied_resume(operation)
            if provider_status != "inactive" or operation.resume_at <= timezone.now():
                _require_provider_operation_review(operation)
                raise PaymentGatewayUnavailable(_(PROVIDER_OPERATION_PENDING))
            client.resume_subscription(
                provider_id,
                frequency=locked.billing_frequency_snapshot,
                start_at=operation.resume_at,
                operation_id=operation.pk,
            )
        elif provider_status in PROVIDER_RUNNING_STATUSES:
            client.stop_subscription(provider_id, operation_id=operation.pk)
        elif (
            provider_status in PROVIDER_AUTHORISATION_STATUSES
            and locked.status == EntitlementStatus.PENDING
            and not provider_data.get("transactions")
        ):
            operation.delete_requested = True
            operation.save(update_fields=("delete_requested",))
            client.cancel_subscription_authorisation(provider_id)
        else:
            _require_provider_operation_review(operation)
            raise PaymentGatewayUnavailable(_(PROVIDER_OPERATION_PENDING))
    except PaymentGatewayRejected:
        _require_provider_operation_review(operation)
        raise
    provider_id, provider_data = _provider_operation_target(locked, client, provider_id=provider_id)
    if not _provider_operation_matches(locked, operation, provider_data, provider_id=provider_id):
        raise PaymentGatewayUnavailable(_(PROVIDER_OPERATION_PENDING))
    return _finish_provider_operation(operation, provider_id, provider_data)


def _provider_operation_target(entitlement, client, *, provider_id=None):
    provider_id = provider_id or entitlement.provider_subscription_id
    if not provider_id:
        if not entitlement.provider_submission_started_at:
            return "", None
        from activities.services.billing import (
            _checkout_submission_in_progress,
            _find_checkout_subscription,
        )

        if _checkout_submission_in_progress(entitlement):
            raise PaymentGatewayUnavailable(_(PROVIDER_OPERATION_PENDING))
        provider_id, _url, provider_data = _find_checkout_subscription(entitlement, client=client)
        if not provider_id:
            raise PaymentGatewayUnavailable(_(PROVIDER_OPERATION_PENDING))
        return provider_id, provider_data

    response = client.get_subscription(provider_id, allow_not_found=True)
    if response is None:
        return provider_id, None
    provider_data = subscription_details(response)
    if not _provider_operation_identity_matches(entitlement, provider_id, provider_data):
        raise PaymentGatewayUnavailable(_(PROVIDER_OPERATION_PENDING))
    return provider_id, provider_data


def _provider_operation_identity_matches(entitlement, provider_id, data):
    try:
        amount = Decimal(str(data.get("value")))
    except InvalidOperation:
        return False
    return (
        data.get("id") == provider_id
        and data.get("key") == entitlement.merchant_reference
        and str(data.get("currency") or "").upper() == entitlement.currency_snapshot
        and amount.is_finite()
        and amount == entitlement.total_price_eur
    )


def _subscription_provider_status(data):
    if not data:
        return ""
    method = data.get("method")
    method_status = method.get("status") if isinstance(method, dict) else ""
    status = str(data.get("status") or "").lower()
    if status in PROVIDER_STOPPED_STATUSES:
        return status
    return str(method_status or status).lower()


def _provider_operation_matches(entitlement, operation, data, *, provider_id):
    if operation.action != ProviderAction.RESUME:
        if data is None:
            return not provider_id or (
                operation.delete_requested
                and entitlement.status == EntitlementStatus.PENDING
                and not entitlement.paid_at
            )
        return _subscription_provider_status(data) in PROVIDER_STOPPED_STATUSES
    if data is None or _subscription_provider_status(data) != "active":
        return False
    from activities.services.billing import _provider_datetime

    provider_start = _provider_datetime(data.get("start_time"))
    return (
        provider_start == operation.resume_at
        and data.get("frequency") == entitlement.billing_frequency_snapshot
    )


def _require_provider_operation_review(operation):
    SubscriptionProviderOperation.objects.filter(pk=operation.pk).update(requires_review=True)


def _finish_provider_operation(operation, provider_id, provider_data):
    if operation.action == ProviderAction.TERMINATE:
        return _finish_confirmed_termination(operation, provider_id, provider_data)
    with transaction.atomic():
        locked = _locked_subscription(operation.entitlement)
        operation = SubscriptionProviderOperation.objects.filter(pk=operation.pk).first()
        if operation is None:
            return locked
        if not _provider_operation_matches(
            locked, operation, provider_data, provider_id=provider_id
        ):
            raise PaymentGatewayUnavailable(_(PROVIDER_OPERATION_PENDING))
        return _finish_provider_operation_locked(locked, operation, provider_id)


def future_termination_reservations(entitlement, *, now=None):
    return entitlement.reservations.filter(
        status=ReservationStatus.BOOKED,
        session__starts_at__gt=now or timezone.now(),
    )


class _TerminationSessionsChanged(Exception):
    """A reservation for an unlocked session became visible during termination."""


def _finish_confirmed_termination(operation, provider_id, provider_data):
    entitlement = operation.entitlement
    for _attempt in range(3):
        sessions = set(
            future_termination_reservations(entitlement)
            .order_by()
            .values_list("session_id", flat=True)
        )
        try:
            with transaction.atomic():
                # Reservation and refund paths lock sessions before entitlements and bookings.
                locked_sessions = {
                    session.pk: session
                    for session in (
                        ActivitySession.objects.select_for_update()
                        .filter(pk__in=sessions)
                        .order_by("pk")
                    )
                }
                locked = _locked_subscription(entitlement)
                current = SubscriptionProviderOperation.objects.filter(pk=operation.pk).first()
                if current is None:
                    return locked
                if not _provider_operation_matches(
                    locked, current, provider_data, provider_id=provider_id
                ):
                    raise PaymentGatewayUnavailable(_(PROVIDER_OPERATION_PENDING))
                now = timezone.now()
                reservations = list(
                    future_termination_reservations(locked, now=now)
                    .order_by("pk")
                    .values_list("pk", "session_id")
                )
                if any(session_id not in locked_sessions for _, session_id in reservations):
                    raise _TerminationSessionsChanged
                cancelled = _cancel_terminated_reservations(current, reservations, now)
                return _finish_provider_operation_locked(
                    locked,
                    current,
                    provider_id,
                    termination_details={
                        "cancelled_reservation_ids": cancelled,
                        "cancelled_sessions": [
                            {
                                "title": locked_sessions[session_id].title,
                                "starts_at": locked_sessions[session_id].starts_at.isoformat(),
                            }
                            for _, session_id in reservations
                        ],
                        "add_on_follow_up_ids": _add_ons_requiring_follow_up(cancelled),
                    },
                )
        except _TerminationSessionsChanged:
            continue
    raise PaymentGatewayUnavailable(_(PROVIDER_OPERATION_PENDING))


def _cancel_terminated_reservations(operation, reservations, now):
    reservation_ids = [pk for pk, _session_id in reservations]
    if not reservation_ids:
        return reservation_ids
    reason = _("Reservation cancelled because the subscription ended immediately.")
    ActivityReservation.objects.filter(pk__in=reservation_ids).update(
        status=ReservationStatus.CANCELLED,
        cancelled_at=now,
        cancellation_reason=reason,
        cancellation_policy_overridden=True,
    )
    ActivityReservationEvent.objects.bulk_create(
        [
            ActivityReservationEvent(
                reservation_id=pk,
                actor_id=operation.actor_id,
                from_status=ReservationStatus.BOOKED,
                to_status=ReservationStatus.CANCELLED,
                note=reason,
            )
            for pk in reservation_ids
        ]
    )
    return reservation_ids


def _close_unapplied_resume(operation):
    with transaction.atomic():
        locked = _locked_subscription(operation.entitlement)
        operation = SubscriptionProviderOperation.objects.filter(pk=operation.pk).first()
        if operation is None:
            return locked
        if not locked.last_payment_error:
            locked.last_payment_error = _(
                "The requested resume was not applied. Easypay confirms billing is inactive."
            )
            locked.save(update_fields=("last_payment_error", "updated_at"))
        _record_event(
            locked,
            action=SubscriptionManagementAction.PROVIDER_SYNCED,
            actor=operation.actor,
            from_status=locked.status,
            reason=operation.reason,
            details={"operation_id": str(operation.pk), "outcome": "resume_not_applied"},
        )
        operation.delete()
    return locked


def _finish_provider_operation_locked(locked, operation, provider_id, *, termination_details=None):
    if locked.provider_subscription_id not in {"", provider_id}:
        raise PaymentGatewayUnavailable(_(PROVIDER_OPERATION_PENDING))
    previous_status = locked.status
    cutoff = operation.requested_at
    details = {"operation_id": str(operation.pk), "requested_at": cutoff.isoformat()}
    if provider_id and not locked.provider_subscription_id:
        locked.provider_subscription_id = provider_id
        locked.provider_submission_started_at = None
    if operation.action == ProviderAction.RESUME:
        if locked.status != EntitlementStatus.SUSPENDED:
            raise PaymentGatewayUnavailable(_(PROVIDER_OPERATION_PENDING))
        locked.resume_scheduled_at = operation.resume_at
        details["resume_at"] = operation.resume_at.isoformat()
        action = SubscriptionManagementAction.RESUME_SCHEDULED
    else:
        locked.resume_scheduled_at = None
        if operation.action == ProviderAction.SUSPEND:
            locked.status = EntitlementStatus.SUSPENDED
            locked.suspended_at = locked.suspended_at or cutoff
            action = SubscriptionManagementAction.SUSPENDED
        elif operation.action == ProviderAction.TERMINATE:
            locked.status = EntitlementStatus.CANCELLED
            locked.cancelled_at = locked.cancelled_at or cutoff
            locked.current_period_end = min(locked.current_period_end or cutoff, cutoff)
            action = SubscriptionManagementAction.TERMINATED
            details.update(termination_details or {})
        else:
            locked.cancelled_at = locked.cancelled_at or cutoff
            locked.status = (
                EntitlementStatus.CANCEL_AT_PERIOD_END
                if locked.current_period_end and locked.current_period_end > timezone.now()
                else EntitlementStatus.CANCELLED
            )
            if previous_status == EntitlementStatus.SUSPENDED and not locked.access_blocked_at:
                locked.access_blocked_at = locked.suspended_at or cutoff
                locked.access_blocked_reason = _(
                    "Access remained blocked because the subscription was suspended "
                    "before cancellation."
                )
            action = SubscriptionManagementAction.CANCELLATION_SCHEDULED
    locked.save()
    event = _record_event(
        locked,
        action=action,
        actor=operation.actor,
        from_status=previous_status,
        reason=operation.reason,
        details=details,
    )
    if action == SubscriptionManagementAction.TERMINATED and details.get(
        "cancelled_reservation_ids"
    ):
        queue_notification(event, SUBSCRIPTION_TERMINATION_EMAIL)
        transaction.on_commit(lambda: send_subscription_termination_notice(event))
    if previous_status == EntitlementStatus.PENDING and operation.action != ProviderAction.RESUME:
        _release_unpaid_promotion(locked)
    operation.delete()
    return locked


def send_subscription_termination_notice(event, *, only_due=False):
    def send():
        if event.action != SubscriptionManagementAction.TERMINATED:
            return NotificationDisposition.DISCARD
        entitlement = event.entitlement
        user = entitlement.customer.user
        recipient = notification_recipient(user.email) if user.is_active else None
        if recipient is None:
            return NotificationDisposition.WAIT
        reservations = event.details.get("cancelled_sessions")
        if not reservations:
            return NotificationDisposition.DISCARD
        with override(notification_payment_language(entitlement.payment_language)):
            sessions = "\n".join(
                f"• {reservation['title']} · "
                f"{timezone.localtime(parse_datetime(reservation['starts_at'])):%d/%m/%Y %H:%M}"
                for reservation in reservations
            )
            message = _(
                "Your subscription for %(pet)s has ended. The following reservations "
                "were cancelled:\n\n%(sessions)s"
            ) % {"pet": entitlement.pet.name, "sessions": sessions}
            if event.details.get("add_on_follow_up_ids"):
                message += "\n\n" + _(
                    "Separately purchased extras remain on your account. "
                    "Contact the team to arrange what happens next."
                )
            return send_mail(
                _("Reservations cancelled after subscription termination"),
                message,
                settings.DEFAULT_FROM_EMAIL,
                [recipient],
            )

    try:
        return deliver_notification(event, SUBSCRIPTION_TERMINATION_EMAIL, send, only_due=only_due)
    except Exception as exc:
        logger.warning(
            "Could not send activity subscription termination notice",
            extra={"management_event_id": event.pk, "error_type": type(exc).__name__},
        )
        return False


def confirm_subscription_resume_from_capture(entitlement, provider_data):
    operation = SubscriptionProviderOperation.objects.filter(
        entitlement=entitlement, action=ProviderAction.RESUME
    ).first()
    if (
        operation
        and _provider_operation_identity_matches(
            entitlement, entitlement.provider_subscription_id, provider_data
        )
        and _provider_operation_matches(
            entitlement, operation, provider_data, provider_id=entitlement.provider_subscription_id
        )
    ):
        _finish_provider_operation_locked(
            entitlement, operation, entitlement.provider_subscription_id
        )


def flag_subscription_provider_divergence(entitlement, provider_data):
    local_billing_stopped = entitlement.status in {
        EntitlementStatus.CANCEL_AT_PERIOD_END,
        EntitlementStatus.CANCELLED,
        EntitlementStatus.EXPIRED,
    } or (entitlement.status == EntitlementStatus.SUSPENDED and not entitlement.resume_scheduled_at)
    if (
        local_billing_stopped
        and _subscription_provider_status(provider_data) in PROVIDER_RUNNING_STATUSES
        and _provider_operation_identity_matches(
            entitlement, entitlement.provider_subscription_id, provider_data
        )
        and not SubscriptionProviderOperation.objects.filter(entitlement=entitlement).exists()
    ):
        ServiceEntitlement.objects.filter(
            pk=entitlement.pk,
            status=entitlement.status,
            resume_scheduled_at=entitlement.resume_scheduled_at,
            last_payment_error="",
        ).update(
            last_payment_error=_(
                "Easypay still shows billing active. Review and stop the subscription in Easypay."
            )
        )


def set_entitlement_access_block(entitlement, *, actor, reason, blocked):
    """Apply an audited operational hold to a pack or subscription."""
    with transaction.atomic():
        locked = ServiceEntitlement.objects.select_for_update().get(pk=entitlement.pk)
        previous_status = locked.status
        if blocked:
            if locked.access_blocked_at:
                return locked
            locked.access_blocked_at = timezone.now()
            locked.access_blocked_reason = reason
            action = SubscriptionManagementAction.ACCESS_BLOCKED
        else:
            if not locked.access_blocked_at:
                return locked
            locked.access_blocked_at = None
            locked.access_blocked_reason = ""
            action = SubscriptionManagementAction.ACCESS_RESTORED
        locked.save(
            update_fields=(
                "access_blocked_at",
                "access_blocked_reason",
                "updated_at",
            )
        )
        _record_event(
            locked,
            action=action,
            actor=actor,
            from_status=previous_status,
            reason=reason,
        )
    return locked


def set_subscription_access_block(entitlement, *, actor, reason, blocked):
    """Backward-compatible, intention-revealing entry point for subscription views."""
    if entitlement.offering_mode_snapshot != OfferingMode.SUBSCRIPTION:
        raise PaymentGatewayError(_("Only subscriptions can be managed this way."))
    return set_entitlement_access_block(
        entitlement,
        actor=actor,
        reason=reason,
        blocked=blocked,
    )


def synchronize_subscription(entitlement, *, actor, reason, client=None):
    client = client or EasypayClient()
    if SubscriptionProviderOperation.objects.filter(entitlement=entitlement).exists():
        return reconcile_subscription_provider_operation(
            entitlement, client=client, retry_rejected=True
        )
    with transaction.atomic():
        locked = _locked_subscription(entitlement)
        if not locked.provider_subscription_id:
            raise PaymentGatewayError(_("The provider subscription identifier is unavailable."))
        response = client.get_subscription(locked.provider_subscription_id)
        provider_data = subscription_details(response)
        _verify_subscription_identity(locked, provider_data)
        flag_subscription_provider_divergence(locked, provider_data)
        provider_status = str(
            (provider_data.get("method") or {}).get("status") or provider_data.get("status") or ""
        ).lower()
        previous_status = locked.status
        now = timezone.now()
        if provider_status == "inactive" and locked.status not in {
            EntitlementStatus.SUSPENDED,
            EntitlementStatus.CANCEL_AT_PERIOD_END,
            EntitlementStatus.CANCELLED,
            EntitlementStatus.EXPIRED,
        }:
            locked.status = (
                EntitlementStatus.CANCEL_AT_PERIOD_END
                if locked.current_period_end and locked.current_period_end > now
                else EntitlementStatus.CANCELLED
            )
        locked.provider_synced_at = now
        locked.save(update_fields=("status", "provider_synced_at", "updated_at"))
        _record_event(
            locked,
            action=SubscriptionManagementAction.PROVIDER_SYNCED,
            actor=actor,
            from_status=previous_status,
            reason=reason,
            details={"provider_status": provider_status or "unknown"},
        )
        if (
            previous_status == EntitlementStatus.PENDING
            and locked.status == EntitlementStatus.CANCELLED
        ):
            _release_unpaid_promotion(locked)
    return locked


def request_subscription_cycle_refund(
    cycle,
    *,
    amount,
    actor,
    reason,
    client=None,
    review_version=None,
):
    """Request a provider refund without modifying the original paid cycle."""
    client = client or EasypayClient()
    try:
        amount = Decimal(str(amount)).quantize(Decimal("0.01"))
        if not amount.is_finite():
            raise InvalidOperation
    except (InvalidOperation, TypeError) as exc:
        raise PaymentGatewayError(_("The refund amount is invalid.")) from exc
    if not Decimal("0.00") < amount <= cycle.amount_eur:
        raise PaymentGatewayError(_("The refund amount is invalid."))
    if not cycle.provider_capture_id:
        raise PaymentGatewayError(
            _("The provider capture identifier is unavailable. Synchronize the subscription first.")
        )

    from activities.services.billing import _submission_wait

    with transaction.atomic():
        locked = (
            SubscriptionCycle.objects.select_for_update()
            .select_related("entitlement")
            .get(pk=cycle.pk)
        )
        if locked.refund_amount_eur is not None and locked.refund_amount_eur != amount:
            raise PaymentGatewayError(_("A refund retry must use the originally requested amount."))
        if locked.refund_status == RefundStatus.REFUNDED or (
            locked.refund_status == RefundStatus.PENDING
            and locked.provider_refund_id
            and not locked.provider_submission_started_at
        ):
            return locked
        if locked.refund_status not in {
            RefundStatus.NOT_REQUESTED,
            RefundStatus.PENDING,
            RefundStatus.FAILED,
        }:
            raise PaymentGatewayError(_("This billing cycle cannot be refunded."))
        if locked.refund_requires_manual_retry and not (actor and actor.is_staff):
            return locked
        if review_version is not None and review_version != refund_submission_version(locked):
            raise PaymentGatewayError(_("This refund requires manual review."))
        started_at = locked.provider_submission_started_at
        recovering = started_at is not None
        now = timezone.now()
        if (
            recovering
            and locked.refund_status == RefundStatus.PENDING
            and started_at + _submission_wait() > now
        ):
            return locked
        if not recovering:
            started_at = now
            locked.refund_status = RefundStatus.PENDING
            locked.refund_amount_eur = amount
            locked.refund_reference = locked.refund_reference or (
                f"activity-refund-{locked.pk}-{uuid4().hex[:12]}"
            )
            locked.provider_submission_started_at = started_at
            locked.save(
                update_fields=(
                    "refund_status",
                    "refund_amount_eur",
                    "refund_reference",
                    "provider_submission_started_at",
                )
            )
            _record_event(
                locked.entitlement,
                action=SubscriptionManagementAction.REFUND_REQUESTED,
                actor=actor,
                from_status=locked.entitlement.status,
                reason=reason,
                details={"cycle_id": locked.pk, "amount_eur": str(amount)},
            )

    submitting = SubscriptionCycle.objects.filter(
        pk=locked.pk,
        refund_status__in=(RefundStatus.PENDING, RefundStatus.FAILED),
        provider_refund_id=locked.provider_refund_id,
        provider_submission_started_at=started_at,
    )
    try:
        provider_refund_id = resolve_activity_refund_submission(
            client,
            entitlement=locked.entitlement,
            capture_id=locked.provider_capture_id,
            amount=amount,
            reference=locked.refund_reference,
            recovering=recovering,
            previous_refund_id=locked.provider_refund_id,
        )
    except PaymentGatewayError as exc:
        failure = {"refund_status": RefundStatus.FAILED, "refund_error": str(exc)}
        if isinstance(exc, ActivityRefundPreflightError):
            failure["provider_submission_started_at"] = None
        elif isinstance(exc, PaymentGatewayRejected) and not recovering:
            failure["refund_error"] = REFUND_REQUEST_REJECTED
            failure["provider_submission_started_at"] = None
        if not submitting.update(**failure):
            locked.refresh_from_db()
            if locked.provider_refund_id and locked.refund_status in {
                RefundStatus.PENDING,
                RefundStatus.REFUNDED,
            }:
                return locked
        raise

    submitting.update(
        refund_status=RefundStatus.PENDING,
        provider_refund_id=provider_refund_id,
        refund_error="",
        provider_submission_started_at=None,
    )
    locked.refresh_from_db()
    return locked


def confirm_subscription_cycle_refund(cycle, *, provider_refund_id, client=None):
    client = client or EasypayClient()
    refund = client.get_refund(provider_refund_id)
    with transaction.atomic():
        locked = (
            SubscriptionCycle.objects.select_for_update()
            .select_related("entitlement")
            .get(pk=cycle.pk)
        )
        provider_status = verify_provider_refund(
            refund,
            provider_refund_id=provider_refund_id,
            expected_refund_id=locked.provider_refund_id,
            reference=locked.refund_reference,
            amount=locked.refund_amount_eur,
            capture_id=locked.provider_capture_id,
            currency=locked.entitlement.currency_snapshot,
        )
        if locked.refund_status != RefundStatus.REFUNDED:
            if locked.provider_refund_id == provider_refund_id and (
                locked.refund_error == REFUND_REQUEST_REJECTED
                and provider_status != "success"
                or locked.provider_submission_started_at
                and provider_status in FAILED_REFUND_STATUSES
            ):
                return locked
            locked.provider_refund_id = provider_refund_id
            locked.provider_submission_started_at = None
            if provider_status in {"pending", "waiting"}:
                locked.refund_status = RefundStatus.PENDING
                locked.refund_error = ""
                locked.save(
                    update_fields=(
                        "provider_refund_id",
                        "refund_status",
                        "refund_error",
                        "provider_submission_started_at",
                    )
                )
                return locked
            if provider_status != "success":
                locked.refund_status = RefundStatus.FAILED
                locked.refund_error = "Easypay reported a failed refund."
                locked.save(
                    update_fields=(
                        "provider_refund_id",
                        "refund_status",
                        "refund_error",
                        "provider_submission_started_at",
                    )
                )
                return locked
            locked.refund_status = RefundStatus.REFUNDED
            locked.refunded_at = locked.refunded_at or timezone.now()
            locked.refund_error = ""
            locked.save(
                update_fields=(
                    "refund_status",
                    "provider_refund_id",
                    "refunded_at",
                    "refund_error",
                    "provider_submission_started_at",
                )
            )
    if provider_status == "success" and not locked.toconline_amend_document_id:
        issue_activity_credit_note(locked)
    return locked


def reconcile_subscription_cycle_refund(cycle, *, client=None):
    """Recover a confirmed refund when the final provider webhook is missing."""
    cycle = SubscriptionCycle.objects.get(pk=cycle.pk)
    if cycle.refund_status != RefundStatus.PENDING:
        return cycle
    if not cycle.provider_refund_id:
        raise PaymentGatewayError(_("The provider refund identifier is unavailable."))
    return confirm_subscription_cycle_refund(
        cycle,
        provider_refund_id=cycle.provider_refund_id,
        client=client,
    )


def retry_subscription_documents(entitlement, *, actor, reason):
    """Retry only missing documents; TOConline external references keep this idempotent."""
    entitlement = ServiceEntitlement.objects.select_related("offering").get(pk=entitlement.pk)
    issued_count = 0
    if (
        entitlement.offering_mode_snapshot == OfferingMode.PACK
        and not entitlement.toconline_sale_document_id
        and entitlement.paid_at is not None
        and bool(entitlement.provider_capture_id)
    ):
        issue_activity_document(entitlement)
        issued_count += 1
    for cycle in entitlement.subscription_cycles.filter(
        status="paid",
        toconline_sale_document_id="",
        provider_capture_id__gt="",
    ):
        issue_activity_document(entitlement, cycle=cycle)
        issued_count += 1
    _record_event(
        entitlement,
        action=SubscriptionManagementAction.DOCUMENT_RETRIED,
        actor=actor,
        from_status=entitlement.status,
        reason=reason,
        details={"issued_count": issued_count},
    )
    return issued_count


def _locked_subscription(entitlement):
    locked = ServiceEntitlement.objects.select_for_update().get(pk=entitlement.pk)
    if locked.offering_mode_snapshot != OfferingMode.SUBSCRIPTION:
        raise PaymentGatewayError(_("Only subscriptions can be managed this way."))
    return locked


def _end_provider_checkout(provider_id, provider_data, client):
    method_status = str((provider_data.get("method") or {}).get("status") or "").lower()
    if method_status not in {"active", "inactive"} and not provider_data.get("transactions"):
        client.cancel_subscription_authorisation(provider_id)
    else:
        client.stop_subscription(provider_id)


def _verify_subscription_identity(entitlement, provider_data):
    if (
        str(provider_data.get("id") or entitlement.provider_subscription_id)
        != entitlement.provider_subscription_id
    ):
        raise PaymentGatewayError("The provider subscription identifier does not match.")
    if (
        str(provider_data.get("key") or entitlement.merchant_reference)
        != entitlement.merchant_reference
    ):
        raise PaymentGatewayError("The subscription reference does not match.")


def _release_unpaid_promotion(entitlement):
    """Return a reserved code when no subscription payment was captured."""
    from activities.services.discounts import activity_purchase_reference
    from discounts.services import release_redemption

    release_redemption(activity_purchase_reference(entitlement))


def _record_event(
    entitlement,
    *,
    action,
    actor,
    from_status,
    reason,
    details=None,
):
    return SubscriptionManagementEvent.objects.create(
        entitlement=entitlement,
        action=action,
        actor=actor,
        from_status=from_status,
        to_status=entitlement.status,
        reason=reason,
        details=details or {},
    )
