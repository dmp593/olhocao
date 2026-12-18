from dataclasses import dataclass

from django.db.models import Exists, OuterRef, Subquery, Sum
from django.utils import timezone
from django.utils.translation import gettext_lazy as _

from activities.models import (
    ActivityPaymentEvent,
    EntitlementRefund,
    EntitlementStatus,
    OfferingMode,
    RefundStatus,
    SubscriptionCycle,
)
from activities.services.billing import FAILED_PAYMENT_STATUSES
from activities.services.checkout import activity_checkout_url, activity_payment_review_events


@dataclass(frozen=True)
class CustomerPayment:
    label: str
    badge: str
    explanation: str = ""
    checkout_url: str = ""
    can_verify: bool = False
    needs_help: bool = False


def with_customer_payment_history(queryset):
    refunds = EntitlementRefund.objects.filter(entitlement_id=OuterRef("pk"))
    completed_refunds = (
        refunds.filter(status=RefundStatus.REFUNDED)
        .order_by()
        .values("entitlement")
        .annotate(total=Sum("amount_eur"))
        .values("total")
    )
    cycles = SubscriptionCycle.objects.filter(entitlement_id=OuterRef("pk"))
    return queryset.annotate(
        customer_refunded_total=Subquery(completed_refunds),
        customer_refunded_cycle_amount=Subquery(
            cycles.filter(refund_status=RefundStatus.REFUNDED)
            .order_by("-refunded_at", "-pk")
            .values("refund_amount_eur")[:1]
        ),
        customer_refund_pending=(
            Exists(refunds.filter(status=RefundStatus.PENDING))
            | Exists(cycles.filter(refund_status=RefundStatus.PENDING))
        ),
        customer_payment_disputed=Exists(
            ActivityPaymentEvent.objects.filter(
                entitlement_id=OuterRef("pk"), event_type="chargeback"
            )
        ),
        customer_payment_failed=Exists(
            ActivityPaymentEvent.objects.filter(
                entitlement_id=OuterRef("pk"),
                event_type__in=("capture", "checkout_closed", "subscription_create"),
                provider_status__in=FAILED_PAYMENT_STATUSES,
            )
        ),
        customer_financial_review=Exists(
            activity_payment_review_events().filter(entitlement_id=OuterRef("pk"))
        ),
        customer_external_refund_review=Exists(
            ActivityPaymentEvent.objects.filter(
                entitlement_id=OuterRef("pk"), details__external_refund_review=True
            )
        ),
    )


def can_check_customer_payment(entitlement, user, *, now=None):
    if user.is_staff or entitlement.customer.user_id != user.pk or entitlement.access_blocked_at:
        return False
    if entitlement.status == EntitlementStatus.PENDING:
        return not (
            entitlement.provider_capture_id
            or entitlement.paid_at
            or entitlement.customer_financial_review
        )
    now = now or timezone.now()
    return bool(
        entitlement.offering_mode_snapshot == OfferingMode.SUBSCRIPTION
        and entitlement.provider_subscription_id
        and (
            entitlement.status == EntitlementStatus.PAST_DUE
            or (
                entitlement.status == EntitlementStatus.ACTIVE
                and entitlement.current_period_end
                and entitlement.current_period_end <= now
            )
        )
    )


def customer_payment(entitlement, user, *, now):
    status = entitlement.status
    subscription = entitlement.offering_mode_snapshot == OfferingMode.SUBSCRIPTION
    period_ended = entitlement.current_period_end and entitlement.current_period_end <= now
    if entitlement.access_blocked_at and entitlement.customer_payment_disputed:
        return CustomerPayment(_("Payment disputed"), "danger", needs_help=True)
    if (
        not subscription
        and entitlement.customer_refunded_total
        and entitlement.customer_refunded_total >= entitlement.total_price_eur
    ):
        return CustomerPayment(RefundStatus.REFUNDED.label, "neutral")
    if entitlement.access_blocked_at:
        return CustomerPayment(_("Access temporarily blocked"), "danger", needs_help=True)
    if entitlement.customer_external_refund_review or (
        status == EntitlementStatus.PENDING and entitlement.customer_financial_review
    ):
        return CustomerPayment(_("Payment under review"), "warning", needs_help=True)
    if status == EntitlementStatus.PENDING:
        url = activity_checkout_url(entitlement, now=now)
        can_verify = can_check_customer_payment(entitlement, user, now=now)
        if subscription and entitlement.payment_method:
            label = _("Card authorised")
            description = _(
                "Your card is authorised. Access starts after Easypay confirms the first charge."
            )
        elif entitlement.provider_payment_id and entitlement.payment_method == "MB":
            label = _("Waiting for payment confirmation")
            description = _(
                "Easypay has yet to confirm the Multibanco payment. "
                "If you have already paid, wait for confirmation before trying again."
            )
        elif not url:
            label = _("Waiting for payment confirmation")
            description = _(
                "Easypay has not confirmed the payment yet. "
                "Check its status here before trying to pay again."
            )
        else:
            label = (
                EntitlementStatus.PAST_DUE.label
                if entitlement.customer_payment_failed
                else EntitlementStatus.PENDING.label
            )
            description = ""
        return CustomerPayment(
            label,
            "warning",
            description,
            checkout_url=(
                url if not user.is_staff and user.pk == entitlement.customer.user_id else ""
            ),
            can_verify=can_verify,
            needs_help=not url and not user.is_staff,
        )
    if (status == EntitlementStatus.CANCEL_AT_PERIOD_END and period_ended) or (
        status == EntitlementStatus.CANCELLED and subscription and entitlement.paid_at
    ):
        return CustomerPayment(_("Subscription ended"), "neutral")
    if status == EntitlementStatus.PAST_DUE or (
        status == EntitlementStatus.ACTIVE and subscription and period_ended
    ):
        return CustomerPayment(
            EntitlementStatus.PAST_DUE.label,
            "danger",
            can_verify=can_check_customer_payment(entitlement, user, now=now),
            needs_help=True,
        )
    if status == EntitlementStatus.ACTIVE and period_ended:
        status = EntitlementStatus.EXPIRED
    if (
        status == EntitlementStatus.EXPIRED
        and not entitlement.paid_at
        and entitlement.customer_payment_failed
    ):
        return CustomerPayment(EntitlementStatus.PAST_DUE.label, "neutral")
    return CustomerPayment(
        EntitlementStatus(status).label,
        "success" if status == EntitlementStatus.ACTIVE else "neutral",
        needs_help=status == EntitlementStatus.SUSPENDED,
    )
