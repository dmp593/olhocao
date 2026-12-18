import json
from dataclasses import asdict, dataclass
from decimal import Decimal

from django.conf import settings
from django.db.models import Q
from django.utils import timezone
from django.utils.crypto import salted_hmac

from activities.models import (
    ActivityPaymentEvent,
    EasypayFrequency,
    EntitlementStatus,
    OfferingMode,
)
from hotel.easypay_hosts import is_easypay_checkout_url
from hotel.services.billing_identity import billing_details_for_review
from hotel.services.checkout_review import legal_documents_revision
from olhocao.payment_language import checkout_payment_language


@dataclass(frozen=True)
class ActivityCheckoutQuote:
    commercial_names: dict[str, str]
    mode: str
    unit_price: Decimal
    discount: Decimal
    currency: str
    promotion_code: str
    promotion_id: int | None
    promotion_type: str
    promotion_value: Decimal | None
    billing_frequency: str
    included_sessions: int | None
    sessions_per_week: int | None
    validity_days: int | None
    cancellation_notice_hours: int

    @property
    def name(self):
        return self.commercial_names[checkout_payment_language()]

    @property
    def amount(self):
        return max(self.unit_price - self.discount, Decimal("0.00"))

    @property
    def billing_label(self):
        return EasypayFrequency(self.billing_frequency).label if self.billing_frequency else ""

    @property
    def mode_label(self):
        return OfferingMode(self.mode).label

    def revision(self, *, source_activity_reservation=None, billing=None):
        session_date = None
        if source_activity_reservation is not None:
            session_date = source_activity_reservation.session.starts_at
        values = {
            **asdict(self),
            "terms_version": 1,
            "legal_documents": legal_documents_revision(),
            "billing": billing_details_for_review(billing or {}),
            "session_date": session_date,
            "payment_link_hours": settings.EASYPAY_PAYMENT_LINK_TTL_HOURS,
        }
        return salted_hmac(
            "activities.checkout.review",
            json.dumps(values, sort_keys=True, default=str, separators=(",", ":")),
            algorithm="sha256",
        ).hexdigest()


def checkout_scope_revision(scope):
    return salted_hmac(
        "activities.checkout.scope",
        json.dumps(scope, sort_keys=True, separators=(",", ":")),
        algorithm="sha256",
    ).hexdigest()


def has_reviewable_pending_checkout(entitlement):
    return bool(entitlement) and (
        entitlement.offering_mode_snapshot == OfferingMode.SUBSCRIPTION
        or not entitlement.payment_expires_at
        or entitlement.payment_expires_at > timezone.now()
    )


def has_submitted_checkout(entitlement):
    return bool(
        entitlement
        and (
            entitlement.payment_url
            or entitlement.provider_link_id
            or entitlement.provider_payment_id
            or entitlement.provider_submission_started_at
            or entitlement.provider_subscription_id
        )
    )


def activity_payment_review_events():
    return ActivityPaymentEvent.objects.filter(
        Q(details__requires_financial_review=True)
        | Q(
            event_type__iexact="subscription_capture",
            details__provider_refunded=True,
            entitlement__offering_mode_snapshot=OfferingMode.SUBSCRIPTION,
            entitlement__status=EntitlementStatus.PENDING,
            entitlement__paid_at__isnull=True,
        )
    )


def activity_payment_requires_review(entitlement):
    annotated_review = getattr(entitlement, "customer_financial_review", None)
    if annotated_review is not None:
        return annotated_review
    return activity_payment_review_events().filter(entitlement=entitlement).exists()


def activity_checkout_url(entitlement, *, now=None):
    """Return the stored hosted URL only while the original checkout is payable."""
    now = now or timezone.now()
    if (
        entitlement.status != EntitlementStatus.PENDING
        or entitlement.access_blocked_at
        or entitlement.paid_at
        or entitlement.provider_capture_id
        or entitlement.provider_payment_id
        or (entitlement.payment_expires_at and entitlement.payment_expires_at <= now)
    ):
        return ""
    if entitlement.offering_mode_snapshot == OfferingMode.SUBSCRIPTION:
        if (
            not entitlement.provider_subscription_id
            or entitlement.payment_method
            or hasattr(entitlement, "provider_operation")
            or activity_payment_requires_review(entitlement)
        ):
            return ""
    elif not entitlement.provider_link_id or not entitlement.payment_expires_at:
        return ""
    url = entitlement.payment_url
    return url if is_easypay_checkout_url(url) else ""


def activity_checkout_quote(offering, *, promotion=None, entitlement=None):
    if entitlement is not None:
        return ActivityCheckoutQuote(
            commercial_names=entitlement.commercial_names,
            mode=entitlement.offering_mode_snapshot,
            unit_price=entitlement.unit_price_eur_snapshot,
            discount=entitlement.discount_amount_eur_snapshot,
            currency=entitlement.currency_snapshot,
            promotion_code=entitlement.promotion_code_snapshot,
            promotion_id=entitlement.promotion_id,
            promotion_type=entitlement.promotion_discount_type_snapshot,
            promotion_value=entitlement.promotion_value_snapshot,
            billing_frequency=entitlement.billing_frequency_snapshot,
            included_sessions=entitlement.included_sessions_snapshot,
            sessions_per_week=entitlement.sessions_per_week_snapshot,
            validity_days=entitlement.validity_days_snapshot,
            cancellation_notice_hours=entitlement.cancellation_notice_hours_snapshot,
        )
    return ActivityCheckoutQuote(
        commercial_names=offering.commercial_names,
        mode=offering.mode,
        unit_price=offering.price_eur,
        discount=promotion.discount_amount_eur if promotion else Decimal("0.00"),
        currency=offering.catalog_item.currency.upper(),
        promotion_code=promotion.promotion.code if promotion else "",
        promotion_id=promotion.promotion.pk if promotion else None,
        promotion_type=promotion.promotion.discount_type if promotion else "",
        promotion_value=promotion.promotion.value if promotion else None,
        billing_frequency=offering.billing_frequency,
        included_sessions=offering.included_sessions,
        sessions_per_week=offering.sessions_per_week,
        validity_days=offering.validity_days,
        cancellation_notice_hours=offering.cancellation_notice_hours,
    )
