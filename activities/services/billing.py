import calendar
import hashlib
import json
import logging
from datetime import UTC, timedelta
from hmac import compare_digest
from uuid import uuid4
from zoneinfo import ZoneInfo

from django.conf import settings
from django.core.exceptions import ValidationError
from django.core.mail import send_mail
from django.db import IntegrityError, transaction
from django.db.models import Q, Sum
from django.utils import timezone
from django.utils.dateparse import parse_datetime
from django.utils.translation import gettext as _
from django.utils.translation import override

from accounts.models import CustomerProfile
from activities.models import (
    SUBSCRIPTION_EXCLUSIVE_STATUSES,
    ActivityCheckoutIntent,
    ActivityPaymentEvent,
    ActivityReservation,
    ActivitySession,
    CreditLedgerEntry,
    EntitlementRefund,
    EntitlementStatus,
    LedgerReason,
    OfferingMode,
    RefundStatus,
    ServiceEntitlement,
    ServiceFulfilmentStatus,
    ServiceOffering,
    SubscriptionCycle,
    SubscriptionCycleStatus,
    SubscriptionManagementAction,
    SubscriptionManagementEvent,
    SubscriptionProviderOperation,
)
from activities.services.checkout import (
    activity_checkout_quote,
    activity_checkout_url,
    activity_payment_requires_review,
    has_reviewable_pending_checkout,
    has_submitted_checkout,
)
from activities.services.invoicing import issue_activity_document, validate_activity_fiscal_lines
from catalog.models import CatalogOffer, CatalogWorkflow
from catalog.online_prices import MINIMUM_ONLINE_PAYMENT_EUR, activity_base_price_error
from discounts.models import DiscountSource
from discounts.services import PromotionUnavailable, consume_redemption, release_redemption
from hotel.models import BookingDocumentStatus, CatalogItem
from hotel.services.billing_identity import (
    billing_snapshot,
    payment_billing_identity,
    snapshot_billing_customer,
)
from hotel.services.invoicing import FiscalSettlementPrecisionError
from hotel.services.payments import (
    SINGLE_AUTHORISATION,
    EasypayClient,
    PaymentGatewayError,
    PaymentGatewayRejected,
    PaymentGatewayUnavailable,
    single_authorisation_notification,
    subscription_details,
    validate_single_authorisation_binding,
    verified_chargebacks_for_capture,
    verify_single_authorisation,
)
from olhocao.notifications import (
    NotificationDisposition,
    deliver_notification,
    notification_recipient,
    queue_notification,
)
from olhocao.payment_language import checkout_payment_language, notification_payment_language
from pets.models import Pet

logger = logging.getLogger(__name__)

FAILED_PAYMENT_STATUSES = {"failed", "failure", "declined", "error", "cancelled"}
SETTLED_SUBSCRIPTION_CAPTURE_STATUSES = {"success", "paid", "refunded"}
SUBSCRIPTION_NOTIFICATION_DELAY = timedelta(minutes=2)
TERMINAL_SINGLE_STATUSES = FAILED_PAYMENT_STATUSES | {"canceled", "deleted", "expired"}
TERMINAL_LINK_STATUSES = {"canceled", "cancelled", "deleted", "disabled", "expired"}
ACTIVITY_PAYMENT_CHECK_INTERVAL = timedelta(minutes=1)
ACTIVITY_ACTIVATION_EMAIL = "activity-activation"
ACTIVITY_CYCLE_RECEIPT_EMAIL = "activity-cycle-receipt"
UNEXPECTED_ACTIVITY_PAYMENT_EMAIL = "unexpected-activity-subscription-payment"


def create_entitlement(
    *,
    customer,
    pet,
    offering,
    actor,
    client=None,
    notify_customer=True,
    promotion_code="",
    schedule_preference="unscheduled",
    preferred_date=None,
    preferred_time=None,
    customer_notes="",
    source_activity_reservation=None,
    checkout_intent_token=None,
    reviewed_revision=None,
):
    """Create one payment agreement and return its hosted authorisation URL."""
    client = client or EasypayClient()
    offering = ServiceOffering.objects.select_related(
        "catalog_offer__catalog_item",
        "catalog_offer__catalog_type",
        "catalog_offer__level",
    ).get(pk=offering.pk)
    if pet.owner_id != customer.pk:
        raise PaymentGatewayError(_("The selected dog does not belong to this customer."))
    if not offering.is_available:
        raise PaymentGatewayError(_("This service is no longer available."))
    from activities.services.fulfilments import create_awaiting_payment_fulfilment

    now = timezone.now()
    recovering = False
    reviewed_billing = {}
    unresolved = None
    if offering.mode in {OfferingMode.ONE_OFF, OfferingMode.PACK}:
        unresolved = (
            ServiceEntitlement.objects.filter(
                customer=customer,
                pet=pet,
                offering=offering,
                status=EntitlementStatus.PENDING,
                payment_expires_at__lte=now,
            )
            .filter(
                Q(provider_link_id__gt="")
                | Q(provider_payment_id__gt="")
                | Q(provider_submission_started_at__isnull=False)
                | Q(payment_url__gt="")
            )
            .first()
        )
        if unresolved:
            reconcile_activity_payment_if_due(unresolved, client=client)
    try:
        with transaction.atomic():
            locked_source_reservation = None
            if source_activity_reservation is not None:
                source_session = ActivitySession.objects.select_for_update().get(
                    pk=source_activity_reservation.session_id
                )
            # Serialize purchases and reservations for the same dog, after taking
            # any source session lock and before acquiring contracts.
            pet = Pet.objects.select_for_update().get(pk=pet.pk)
            if pet.owner_id != customer.pk:
                raise PaymentGatewayError(_("The selected dog does not belong to this customer."))
            if source_activity_reservation is not None:
                source_entitlement = ServiceEntitlement.objects.select_for_update().get(
                    pk=source_activity_reservation.entitlement_id
                )
                locked_source_reservation = ActivityReservation.objects.select_for_update().get(
                    pk=source_activity_reservation.pk,
                    entitlement=source_entitlement,
                    session=source_session,
                )
                if locked_source_reservation.pet_id != pet.pk:
                    raise PaymentGatewayError(
                        _("The optional service must be for the dog in the activity reservation.")
                    )
                locked_source_reservation.entitlement = source_entitlement
                locked_source_reservation.session = source_session
            if checkout_intent_token:
                used_intent = (
                    ActivityCheckoutIntent.objects.select_related("entitlement")
                    .filter(pk=checkout_intent_token)
                    .first()
                )
                if used_intent:
                    prior = used_intent.entitlement
                    if (
                        prior.customer_id != customer.pk
                        or prior.pet_id != pet.pk
                        or prior.offering_id != offering.pk
                        or prior.source_activity_reservation_id
                        != getattr(source_activity_reservation, "pk", None)
                    ):
                        raise PaymentGatewayError(_("This purchase confirmation has expired."))
                    if (
                        prior.status != EntitlementStatus.PENDING
                        or prior.payment_url
                        or not has_reviewable_pending_checkout(prior)
                    ):
                        return prior
            if unresolved and (
                unresolved.source_activity_reservation_id
                == getattr(source_activity_reservation, "pk", None)
            ):
                recovered_purchase = (
                    ServiceEntitlement.objects.select_for_update()
                    .filter(pk=unresolved.pk, status=EntitlementStatus.ACTIVE)
                    .first()
                )
                if recovered_purchase:
                    if checkout_intent_token:
                        ActivityCheckoutIntent.objects.get_or_create(
                            token=checkout_intent_token,
                            defaults={"entitlement": recovered_purchase},
                        )
                    return recovered_purchase

            current_offering = ServiceOffering.objects.select_for_update().get(pk=offering.pk)
            catalog_offer = CatalogOffer.objects.select_for_update().get(
                pk=current_offering.catalog_offer_id
            )
            CatalogItem.objects.select_for_update().get(pk=catalog_offer.catalog_item_id)
            offering = ServiceOffering.objects.select_related(
                "catalog_offer__catalog_item",
                "catalog_offer__catalog_type",
                "catalog_offer__level",
            ).get(pk=offering.pk)
            if not offering.is_available:
                raise PaymentGatewayError(_("This service is no longer available."))
            existing = (
                ServiceEntitlement.objects.select_for_update()
                .filter(
                    customer=customer,
                    pet=pet,
                    offering=offering,
                )
                .filter(
                    Q(status=EntitlementStatus.PENDING)
                    | Q(
                        status=EntitlementStatus.ACTIVE,
                        provider_link_id="",
                        provider_submission_started_at__gte=now - _submission_wait(),
                    )
                )
                .first()
            )
            if existing and existing.status == EntitlementStatus.ACTIVE:
                raise PaymentGatewayError(_("This payment has already been confirmed."))
            if (
                existing
                and offering.mode == OfferingMode.SUBSCRIPTION
                and activity_payment_requires_review(existing)
            ):
                raise PaymentGatewayError(_("Payment under review"))
            if (
                existing
                and offering.mode == OfferingMode.SUBSCRIPTION
                and SubscriptionProviderOperation.objects.filter(entitlement=existing).exists()
            ):
                from activities.services.subscriptions import PROVIDER_OPERATION_PENDING

                raise PaymentGatewayUnavailable(_(PROVIDER_OPERATION_PENDING))
            if existing and (
                existing.source_activity_reservation_id
                != getattr(locked_source_reservation, "pk", None)
            ):
                raise PaymentGatewayError(
                    _(
                        "There is already an unfinished payment for this service and dog. "
                        "Complete or let that link expire before starting another purchase."
                    )
                )
            previous_checkout_expired = (
                existing
                and existing.offering_mode_snapshot in {OfferingMode.ONE_OFF, OfferingMode.PACK}
                and existing.payment_expires_at
                and existing.payment_expires_at <= now
            )
            if previous_checkout_expired and has_submitted_checkout(existing):
                raise PaymentGatewayUnavailable(
                    _(
                        "The previous payment is still being verified. "
                        "Check its status in your account before starting another purchase."
                    )
                )
            if not has_submitted_checkout(existing):
                if price_error := activity_base_price_error(offering.catalog_item):
                    raise PaymentGatewayError(price_error)
            if locked_source_reservation is not None:
                from activities.services.add_ons import (
                    ActivityAddOnError,
                    validate_activity_add_on_purchase,
                )

                try:
                    validate_activity_add_on_purchase(
                        reservation=locked_source_reservation,
                        offering=offering,
                        customer=customer,
                        exclude_entitlement_id=getattr(existing, "pk", None),
                    )
                except ActivityAddOnError as exc:
                    raise PaymentGatewayError(exc.messages[0]) from exc
            if reviewed_revision is not None:
                customer = CustomerProfile.objects.select_related("user").get(pk=customer.pk)
                reviewed_billing = _validate_activity_review(
                    reviewed_revision,
                    offering=offering,
                    existing=existing,
                    customer=customer,
                    pet=pet,
                    promotion_code=promotion_code,
                    reservation=locked_source_reservation,
                )
            if existing:
                if previous_checkout_expired:
                    existing.status = EntitlementStatus.EXPIRED
                    existing.save(update_fields=("status", "updated_at"))
                    from activities.services.discounts import activity_purchase_reference

                    release_redemption(activity_purchase_reference(existing))
                    existing = None
                elif has_submitted_checkout(existing):
                    if (
                        promotion_code
                        and existing.promotion_code_snapshot != str(promotion_code).strip().upper()
                    ):
                        raise PaymentGatewayError(
                            _("A different promotion is already attached to this payment link.")
                        )
                    if existing.payment_url:
                        if checkout_intent_token:
                            ActivityCheckoutIntent.objects.get_or_create(
                                token=checkout_intent_token, defaults={"entitlement": existing}
                            )
                        return existing
                    recovering = True

            if offering.mode == OfferingMode.SUBSCRIPTION:
                conflicting_subscription = (
                    ServiceEntitlement.objects.select_for_update()
                    .filter(
                        customer=customer,
                        pet=pet,
                        catalog_type_reference=offering.catalog_offer.catalog_type_id,
                        offering_mode_snapshot=OfferingMode.SUBSCRIPTION,
                        status__in=SUBSCRIPTION_EXCLUSIVE_STATUSES,
                    )
                    .exclude(pk=getattr(existing, "pk", None))
                    .first()
                )
                if conflicting_subscription:
                    raise PaymentGatewayError(
                        _(
                            "This dog already has an open subscription for this activity. "
                            "Cancel or finish it before choosing another plan."
                        )
                    )

            language = (existing and existing.payment_language) or checkout_payment_language()
            if not recovering:
                if reviewed_revision is None:
                    customer = CustomerProfile.objects.select_related("user").get(pk=customer.pk)
                try:
                    snapshot, customer_data = payment_billing_identity(customer, language=language)
                except ValidationError as exc:
                    raise PaymentGatewayError(exc.messages[0]) from None
                customer_data["key"] = f"olhocao-customer-{customer.pk}"
            else:
                snapshot = existing.billing_customer_snapshot

            entitlement = existing or ServiceEntitlement.objects.create(
                customer=customer,
                pet=pet,
                offering=offering,
                source_activity_reservation=locked_source_reservation,
                billing_customer_snapshot=snapshot,
                payment_language=language,
                offering_mode_snapshot=offering.mode,
                included_sessions_snapshot=offering.included_sessions,
                sessions_per_week_snapshot=offering.sessions_per_week,
                validity_days_snapshot=offering.validity_days,
                billing_frequency_snapshot=offering.billing_frequency,
                cancellation_notice_hours_snapshot=offering.cancellation_notice_hours,
                status=EntitlementStatus.PENDING,
                item_name_snapshot=offering.catalog_item.name,
                commercial_names_snapshot=offering.commercial_names,
                item_code_snapshot=offering.catalog_item.item_code,
                tax_code_snapshot=offering.catalog_item.tax_code,
                unit_price_eur_snapshot=offering.catalog_item.unit_price_eur,
                currency_snapshot=offering.catalog_item.currency.upper(),
                merchant_reference=f"activity-{uuid4().hex}",
                created_by=actor,
            )
            if promotion_code and not recovering:
                if (
                    entitlement.discount_source == DiscountSource.PROMOTION
                    and entitlement.promotion_code_snapshot != str(promotion_code).strip().upper()
                ):
                    raise PaymentGatewayError(
                        _("A different promotion is already attached to this purchase.")
                    )
                if entitlement.discount_source != DiscountSource.PROMOTION:
                    from activities.services.discounts import apply_promotion_to_entitlement

                    try:
                        apply_promotion_to_entitlement(
                            entitlement,
                            promotion_code,
                            actor=actor,
                        )
                    except PromotionUnavailable as exc:
                        raise PaymentGatewayError(str(exc)) from exc
                    # The pricing service locks and updates its own model instance.
                    # Reload the purchase snapshot before validating or sending the
                    # amount to the payment provider.
                    entitlement.refresh_from_db()
            if reviewed_revision is not None and not compare_digest(
                reviewed_revision,
                activity_checkout_quote(offering, entitlement=entitlement).revision(
                    source_activity_reservation=locked_source_reservation,
                    billing=reviewed_billing,
                ),
            ):
                raise PaymentGatewayError(
                    _("The price or terms changed. Review the updated purchase.")
                )
            if entitlement.total_price_eur < MINIMUM_ONLINE_PAYMENT_EUR:
                raise PaymentGatewayError(
                    _(
                        "This promotion would reduce the service below the minimum online "
                        "payment amount. Please contact the team."
                    )
                )
            if not recovering:
                try:
                    validate_activity_fiscal_lines(entitlement)
                except FiscalSettlementPrecisionError as exc:
                    raise PaymentGatewayError(str(exc)) from exc
            if checkout_intent_token:
                ActivityCheckoutIntent.objects.get_or_create(
                    token=checkout_intent_token, defaults={"entitlement": entitlement}
                )
            if not recovering:
                entitlement.billing_customer_snapshot = snapshot
                entitlement.payment_language = language
                create_awaiting_payment_fulfilment(
                    entitlement,
                    schedule_preference=schedule_preference,
                    preferred_date=preferred_date,
                    preferred_time=preferred_time,
                    customer_notes=customer_notes,
                    actor=actor,
                )
                entitlement.provider_submission_started_at = now
                if entitlement.offering_mode_snapshot in {OfferingMode.ONE_OFF, OfferingMode.PACK}:
                    entitlement.payment_expires_at = now + _payment_link_lifetime()
                entitlement.last_payment_error = ""
                entitlement.save(
                    update_fields=(
                        "provider_submission_started_at",
                        "billing_customer_snapshot",
                        "payment_language",
                        "payment_expires_at",
                        "last_payment_error",
                        "updated_at",
                    )
                )
    except IntegrityError as exc:
        raise PaymentGatewayError(
            _(
                "This dog already has an open subscription for this activity. "
                "Cancel or finish it before choosing another plan."
            )
        ) from exc

    if recovering:
        return _recover_activity_checkout(entitlement, client=client)

    updates = {}
    checkout_name = entitlement.commercial_names[language]
    try:
        if offering.mode in {OfferingMode.ONE_OFF, OfferingMode.PACK}:
            result = client.create_single_payment_link(
                amount=entitlement.total_price_eur,
                merchant_reference=entitlement.merchant_reference,
                description=f"Olhocao {checkout_name}",
                customer=customer_data,
                expires_at=entitlement.payment_expires_at,
                notify_customer=notify_customer,
            )
            if not getattr(result, "provider_link_id", "") or not getattr(result, "url", ""):
                raise PaymentGatewayUnavailable(
                    _("Easypay returned an incomplete payment link response.")
                )
            updates.update(
                provider_link_id=result.provider_link_id,
                payment_url=result.url,
                qr_code_url=result.qr_code_url,
                payment_expires_at=result.expires_at or entitlement.payment_expires_at,
            )
        else:
            next_charge_at = add_billing_period(
                timezone.now(), entitlement.billing_frequency_snapshot
            )
            result = client.create_subscription(
                amount=entitlement.total_price_eur,
                merchant_reference=entitlement.merchant_reference,
                description=f"Olhocao {checkout_name}",
                frequency=entitlement.billing_frequency_snapshot,
                customer=customer_data,
                next_charge_at=next_charge_at,
            )
            if not getattr(result, "provider_subscription_id", "") or not getattr(
                result, "authorisation_url", ""
            ):
                raise PaymentGatewayUnavailable(
                    _("Easypay returned an incomplete subscription response.")
                )
            updates.update(
                provider_subscription_id=result.provider_subscription_id,
                payment_url=result.authorisation_url,
            )
    except PaymentGatewayError as exc:
        failure = {"last_payment_error": str(exc), "updated_at": timezone.now()}
        if isinstance(exc, PaymentGatewayRejected):
            failure["provider_submission_started_at"] = None
        recorded = ServiceEntitlement.objects.filter(
            pk=entitlement.pk,
            status=EntitlementStatus.PENDING,
            provider_submission_started_at=now,
            provider_subscription_id="",
            provider_link_id="",
        ).update(**failure)
        if not recorded:
            entitlement.refresh_from_db()
            if entitlement.status == EntitlementStatus.ACTIVE:
                return entitlement
        raise

    with transaction.atomic():
        locked = ServiceEntitlement.objects.select_for_update().get(pk=entitlement.pk)
        if locked.provider_subscription_id and locked.provider_subscription_id != updates.get(
            "provider_subscription_id"
        ):
            raise PaymentGatewayError(
                _("Another provider contract already exists for this purchase.")
            )
        if locked.provider_submission_started_at == now:
            for field, value in updates.items():
                setattr(locked, field, value)
            locked.provider_submission_started_at = None
            locked.save(update_fields=(*updates, "provider_submission_started_at", "updated_at"))
    if locked.status not in {EntitlementStatus.PENDING, EntitlementStatus.ACTIVE}:
        raise PaymentGatewayError(_("This payment link is no longer available."))
    return locked


def _validate_activity_review(
    reviewed_revision, *, offering, existing, customer, pet, promotion_code, reservation
):
    from activities.services.discounts import preview_activity_promotion

    pending = existing if has_reviewable_pending_checkout(existing) else None
    promotion = None
    if not pending and promotion_code:
        try:
            promotion = preview_activity_promotion(
                offering=offering,
                pet=pet,
                customer=customer,
                code=promotion_code,
                source_activity_reservation=reservation,
                lock=True,
            )
        except PromotionUnavailable as exc:
            raise PaymentGatewayError(str(exc)) from exc
    quote = activity_checkout_quote(offering, promotion=promotion, entitlement=pending)
    snapshot = (
        pending.billing_customer_snapshot
        if has_submitted_checkout(pending)
        else billing_snapshot(customer)
    )
    if not compare_digest(
        reviewed_revision,
        quote.revision(source_activity_reservation=reservation, billing=snapshot),
    ):
        raise PaymentGatewayError(_("The price or terms changed. Review the updated purchase."))
    return snapshot


def _submission_wait():
    return timedelta(seconds=settings.EASYPAY_TIMEOUT + 5)


def _payment_link_lifetime():
    return timedelta(hours=settings.EASYPAY_PAYMENT_LINK_TTL_HOURS)


def _checkout_submission_in_progress(entitlement):
    return (
        entitlement.provider_submission_started_at
        and not entitlement.last_payment_error
        and entitlement.provider_submission_started_at + _submission_wait() > timezone.now()
    )


def _recover_activity_checkout(entitlement, *, client):
    if _checkout_submission_in_progress(entitlement):
        raise PaymentGatewayUnavailable(
            _("The payment is being prepared. Please try again shortly.")
        )
    if entitlement.offering_mode_snapshot == OfferingMode.SUBSCRIPTION:
        locked = _recover_checkout_subscription(entitlement, client=client)
        if locked.status == EntitlementStatus.ACTIVE:
            return locked
        if locked.status == EntitlementStatus.PENDING and locked.payment_url:
            return locked
        if locked.provider_subscription_id:
            raise PaymentGatewayUnavailable(
                _("The subscription was found. Check its status in your account.")
            )
        raise PaymentGatewayUnavailable(
            _(
                "Easypay has not confirmed the authorisation link. "
                "You can cancel this pending subscription from your account."
            )
        )
    reconcile_activity_payment_if_due(entitlement, client=client)
    entitlement.refresh_from_db()
    if entitlement.status == EntitlementStatus.ACTIVE:
        return entitlement
    if entitlement.status == EntitlementStatus.PENDING:
        raise PaymentGatewayUnavailable(
            _(
                "The previous payment is still being verified. "
                "Check its status in your account before starting another purchase."
            )
        )
    raise PaymentGatewayError(_("This payment link is no longer available."))


def _find_checkout_subscription(entitlement, *, client):
    if entitlement.provider_subscription_id:
        candidates = [
            {"id": entitlement.provider_subscription_id, "key": entitlement.merchant_reference}
        ]
    else:
        candidates = client.list_subscriptions_by_key(entitlement.merchant_reference)
    if not candidates:
        return "", "", {}
    if len(candidates) != 1 or not isinstance(candidates[0], dict):
        raise PaymentGatewayUnavailable(
            _("Easypay returned ambiguous authorisations for this purchase.")
        )
    candidate = candidates[0]
    provider_id = str(candidate.get("id") or "")
    if not provider_id or str(candidate.get("key") or "") != entitlement.merchant_reference:
        raise PaymentGatewayUnavailable(_("Easypay returned an unrelated subscription."))
    details = subscription_details(client.get_subscription(provider_id))
    if (
        str(details.get("id") or "") != provider_id
        or str(details.get("key") or "") != entitlement.merchant_reference
        or _amount(details.get("value")) != entitlement.total_price_eur
        or str(details.get("currency") or "").upper() != entitlement.currency_snapshot
    ):
        raise PaymentGatewayUnavailable(
            _("Easypay returned a subscription that does not match this purchase.")
        )
    method = details.get("method") or {}
    candidate_method = candidate.get("method") or {}
    authorisation_url = ""
    if str(method.get("status") or "").lower() not in {"active", "inactive"}:
        authorisation_url = str(method.get("url") or candidate_method.get("url") or "")
    return provider_id, authorisation_url, details


def _recover_checkout_subscription(entitlement, *, client):
    provider_id, authorisation_url, details = _find_checkout_subscription(
        entitlement, client=client
    )
    if not provider_id:
        return entitlement
    with transaction.atomic():
        locked = ServiceEntitlement.objects.select_for_update().get(pk=entitlement.pk)
        if locked.provider_subscription_id and locked.provider_subscription_id != provider_id:
            raise PaymentGatewayUnavailable(
                _("Easypay returned another contract for this purchase.")
            )
        if not locked.provider_subscription_id and locked.status in {
            EntitlementStatus.CANCELLED,
            EntitlementStatus.EXPIRED,
        }:
            from activities.services.subscriptions import _end_provider_checkout

            _end_provider_checkout(provider_id, details, client)
        locked.provider_subscription_id = provider_id
        if authorisation_url and locked.status == EntitlementStatus.PENDING:
            locked.payment_url = authorisation_url
            locked.last_payment_error = ""
        locked.provider_submission_started_at = None
        locked.save(
            update_fields=(
                "provider_subscription_id",
                "payment_url",
                "last_payment_error",
                "provider_submission_started_at",
                "updated_at",
            )
        )
    return locked


def send_entitlement_payment_link_email(entitlement):
    """Email an activity checkout URL while keeping staff out of checkout."""
    entitlement = ServiceEntitlement.objects.select_related(
        "customer__user",
        "pet",
    ).get(pk=entitlement.pk)
    url = activity_checkout_url(entitlement)
    if not url:
        raise PaymentGatewayError(_("This payment link is no longer available."))

    user = entitlement.customer.user
    if not user.email:
        raise PaymentGatewayError(_("An email address is required to send the payment link."))
    try:
        with override(notification_payment_language(entitlement.payment_language)):
            delivered = send_mail(
                _("Complete payment for %(service_name)s")
                % {"service_name": entitlement.display_name},
                (
                    _(
                        "Hello %(name)s,\n\n"
                        "Use this secure link to complete payment for %(service_name)s "
                        "for %(pet_name)s:\n%(payment_url)s\n\n"
                        "If you did not request this service, contact Olhó Cão."
                    )
                    % {
                        "name": user.get_full_name() or user.username,
                        "service_name": entitlement.display_name,
                        "pet_name": entitlement.pet.name,
                        "payment_url": url,
                    }
                ),
                settings.DEFAULT_FROM_EMAIL,
                [user.email],
                using="default",
            )
        if delivered == 0:
            raise RuntimeError("The mail backend did not accept the payment link.")
    except Exception as exc:
        logger.exception(
            "Could not email activity payment link",
            extra={"entitlement_id": entitlement.pk},
        )
        raise PaymentGatewayError(
            _("The payment link could not be emailed. Please try again.")
        ) from exc


def process_activity_notification(payload, *, client=None):
    client = client or EasypayClient()
    reference = str(payload.get("key") or "")
    event_type = str(payload.get("type") or "").lower()
    fingerprint = _notification_fingerprint(payload)
    if event_type == "refund":
        cycle = (
            SubscriptionCycle.objects.select_related("entitlement")
            .filter(refund_reference=reference)
            .first()
        )
        purchase_refund = None
        if cycle is None:
            purchase_refund = (
                EntitlementRefund.objects.select_related("entitlement")
                .filter(refund_reference=reference)
                .first()
            )
        if cycle is None and purchase_refund is None:
            raise PaymentGatewayError("Unknown activity refund notification reference.")
        provider_refund_id = str(payload.get("id") or "")
        if not provider_refund_id:
            raise PaymentGatewayError("Activity refund notification has no provider id.")
        if cycle is not None:
            from activities.services.subscriptions import confirm_subscription_cycle_refund

            confirm_subscription_cycle_refund(
                cycle,
                provider_refund_id=provider_refund_id,
                client=client,
            )
            refund_entitlement = cycle.entitlement
        else:
            from activities.services.refunds import confirm_entitlement_refund

            confirm_entitlement_refund(
                purchase_refund,
                provider_refund_id=provider_refund_id,
                client=client,
            )
            refund_entitlement = purchase_refund.entitlement
        ActivityPaymentEvent.objects.get_or_create(
            fingerprint=fingerprint,
            defaults=_event_defaults(refund_entitlement, payload),
        )
        return refund_entitlement

    entitlement = (
        ServiceEntitlement.objects.select_related(
            "offering__catalog_offer__catalog_item",
            "customer__user",
        )
        .filter(merchant_reference=reference)
        .first()
    )
    if entitlement is None:
        raise PaymentGatewayError("Unknown activity payment notification reference.")

    if event_type == "chargeback":
        return _process_activity_chargeback(
            entitlement,
            payload,
            fingerprint=fingerprint,
            client=client,
        )

    if entitlement.offering_mode_snapshot in {OfferingMode.ONE_OFF, OfferingMode.PACK}:
        if event_type == SINGLE_AUTHORISATION:
            return _record_activity_single_authorisation(entitlement, payload, client=client)
        if event_type == "capture":
            purchase, _new_capture = _process_pack_capture(
                entitlement, payload, fingerprint, client
            )
            return purchase
    if entitlement.offering_mode_snapshot == OfferingMode.SUBSCRIPTION and event_type in {
        "subscription_create",
        "subscription_capture",
    }:
        return _process_subscription_event(entitlement, payload, fingerprint, client)
    raise PaymentGatewayError("The notification type does not match the purchased service.")


def _record_activity_single_authorisation(entitlement, payload, *, client):
    provider_id, notification_status, fingerprint = single_authorisation_notification(
        payload, entitlement.provider_payment_id
    )
    if entitlement.payment_events.filter(fingerprint=fingerprint).exists():
        return entitlement
    provider_status = verify_single_authorisation(
        client,
        provider_id=provider_id,
        reference=entitlement.merchant_reference,
        amount=entitlement.total_price_eur,
        currency=entitlement.currency_snapshot,
    )
    with transaction.atomic():
        locked = ServiceEntitlement.objects.select_for_update().get(pk=entitlement.pk)
        validate_single_authorisation_binding(provider_id, locked.provider_payment_id)
        ActivityPaymentEvent.objects.get_or_create(
            fingerprint=fingerprint,
            defaults={
                "entitlement": locked,
                "event_type": SINGLE_AUTHORISATION,
                "provider_event_id": provider_id,
                "provider_status": provider_status,
                "details": {"notification_status": notification_status},
            },
        )
    return locked


def cancel_subscription(entitlement, *, actor=None, reason="Customer request", client=None):
    from activities.services.subscriptions import cancel_subscription_at_period_end

    return cancel_subscription_at_period_end(
        entitlement,
        actor=actor,
        reason=reason,
        client=client,
    )


def _process_pack_capture(entitlement, payload, fingerprint, client, *, payment=None):
    from activities.services.discounts import activity_purchase_reference
    from activities.services.fulfilments import (
        ServiceFulfilmentError,
        activate_paid_entitlement_fulfilments,
    )
    from activities.services.refunds import (
        retry_entitlement_refund_request,
        verified_activity_capture,
    )

    provider_payment_id = str(payload.get("id") or "")
    if not provider_payment_id:
        raise PaymentGatewayError("The pack payment notification has no provider id.")
    if payment is None:
        payment = client.get_payment(provider_payment_id)
    if str(payment.get("id") or provider_payment_id) != provider_payment_id:
        raise PaymentGatewayError("The pack payment identifier does not match.")
    _verify_pack_payment_identity(entitlement, payment)
    if str(payment.get("payment_status") or "").lower() != "paid":
        if str(payload.get("status") or "").lower() in FAILED_PAYMENT_STATUSES:
            failed = _record_failed_pack_payment(entitlement, payload, fingerprint=fingerprint)
            return failed, False
        raise PaymentGatewayError("Easypay has not confirmed this pack payment.")
    captures = [
        capture
        for capture in payment.get("captures") or []
        if str(capture.get("status") or "").lower() in {"success", "refunded"}
    ]
    if not captures or any(not capture.get("id") for capture in captures):
        raise PaymentGatewayError("Easypay returned no successful pack capture.")

    capture_ids = {str(capture["id"]) for capture in captures}
    now = timezone.now()
    refund = None
    with transaction.atomic():
        locked = (
            ServiceEntitlement.objects.select_for_update()
            .select_related("offering")
            .get(pk=entitlement.pk)
        )
        if len(capture_ids) != 1 or (
            (locked.provider_capture_id or locked.paid_at)
            and (
                locked.provider_capture_id not in capture_ids
                or locked.provider_payment_id not in {"", provider_payment_id}
            )
        ):
            _record_unmatched_pack_capture(locked, payload, captures)
            return locked, False
        capture = captures[0]
        _verify_capture_amount_and_currency(locked, capture)
        provider_status = str(capture.get("status") or "").lower()
        if not locked.provider_capture_id and provider_status != "refunded":
            capture = verified_activity_capture(
                client, locked, str(capture["id"]), payment_id=provider_payment_id
            )
        refund_state, refund_ids, refunded_amount = _provider_capture_refund(
            capture, locked.total_price_eur
        )
        capture_refunded = refund_state in {"full", "partial", "ambiguous"}
        if refund_state in {"partial", "ambiguous"}:
            _remember_verified_pack_payment(locked, provider_payment_id, payment)
            _record_external_capture_refund(
                locked,
                payload,
                capture,
                provider_payment_id,
                refund_state,
                refund_ids,
                refunded_amount,
            )
            return locked, False
        if _external_capture_refund_review_exists(locked, str(capture["id"])):
            return locked, False
        if capture_refunded and not locked.provider_capture_id:
            _remember_verified_pack_payment(locked, provider_payment_id, payment)
            _record_unmatched_pack_capture(locked, payload, captures, provider_refunded=True)
            return locked, False
        if not locked.provider_capture_id and refund_state == "pending":
            _remember_verified_pack_payment(locked, provider_payment_id, payment)
            return locked, False
        ActivityPaymentEvent.objects.get_or_create(
            fingerprint=fingerprint,
            defaults=_event_defaults(locked, payload),
        )
        late_refund_reference = f"activity-late-purchase-refund-{locked.pk}"
        newly_captured = not locked.provider_capture_id
        if newly_captured:
            grant_access = locked.status == EntitlementStatus.PENDING
            locked.provider_payment_id = provider_payment_id
            locked.provider_capture_id = str(capture["id"])
            locked.payment_method = str((payment.get("method") or {}).get("type") or "").upper()
            locked.paid_at = now
            locked.document_status = BookingDocumentStatus.PENDING
            if grant_access:
                locked.status = EntitlementStatus.ACTIVE
                locked.last_payment_error = ""
                locked.current_period_start = now
                if locked.validity_days_snapshot:
                    locked.current_period_end = now + timedelta(days=locked.validity_days_snapshot)
            else:
                locked.last_payment_error = _(
                    "Payment was received after this purchase closed. Review its automatic refund."
                )
            locked.save()
            if grant_access:
                CreditLedgerEntry.objects.get_or_create(
                    idempotency_key=f"pack-purchase-{locked.pk}",
                    defaults={
                        "entitlement": locked,
                        "delta": locked.included_sessions_snapshot or 1,
                        "reason": LedgerReason.PURCHASE,
                        "note": locked.item_name_snapshot,
                    },
                )
            else:
                EntitlementRefund.objects.create(
                    entitlement=locked,
                    amount_eur=locked.total_price_eur,
                    reason="Automatic refund for a payment received after the purchase closed",
                    refund_reference=late_refund_reference,
                )
        refund = locked.refunds.filter(refund_reference=late_refund_reference).first()
        if locked.status == EntitlementStatus.ACTIVE and not capture_refunded:
            consume_redemption(activity_purchase_reference(locked))
            if not locked.access_blocked_at and not locked.confirmation_sent_at:
                queue_notification(locked, ACTIVITY_ACTIVATION_EMAIL)

    if not locked.toconline_sale_document_id:
        issue_activity_document_safely(locked)
    if refund is not None:
        try:
            retry_entitlement_refund_request(refund, client=client)
        except PaymentGatewayError:
            logger.exception(
                "Could not request an automatic refund for a closed activity purchase",
                extra={"entitlement_id": locked.pk, "refund_id": refund.pk},
            )
    elif (
        locked.status == EntitlementStatus.ACTIVE
        and not locked.access_blocked_at
        and not capture_refunded
    ):
        try:
            activate_paid_entitlement_fulfilments(locked)
        except ServiceFulfilmentError:
            logger.exception(
                "Could not release a paid activity purchase to operations",
                extra={"entitlement_id": locked.pk},
            )
        else:
            _send_activation_email(locked)
    return locked, newly_captured


def _record_unmatched_pack_capture(entitlement, payload, captures, *, provider_refunded=False):
    capture_ids = sorted({str(capture["id"]) for capture in captures})
    fingerprint = _notification_fingerprint({**payload, "status": capture_ids, "date": None})
    _payment_event, created = ActivityPaymentEvent.objects.get_or_create(
        fingerprint=fingerprint,
        defaults={
            **_event_defaults(entitlement, payload),
            "details": {
                "requires_financial_review": True,
                "provider_refunded": provider_refunded,
                "capture_ids": capture_ids,
                "original_capture_id": entitlement.provider_capture_id,
                "amount_eur": str(entitlement.total_price_eur),
                "currency": entitlement.currency_snapshot,
            },
        },
    )
    if created:
        entitlement.last_payment_error = (
            _("Easypay already refunded this capture. Financial review is required.")
            if provider_refunded
            else _(
                "Easypay returned another capture for this purchase. Financial review is required."
            )
        )
        entitlement.save(update_fields=("last_payment_error", "updated_at"))


def _external_capture_refund_review_exists(entitlement, capture_id):
    return entitlement.payment_events.filter(
        details__external_refund_review=True, details__capture_id=capture_id
    ).exists()


def _record_external_capture_refund(
    entitlement, payload, capture, payment_id, refund_state, refund_ids, refunded_amount
):
    capture_id = str(capture["id"])
    fingerprint = _notification_fingerprint(
        {
            "id": capture_id,
            "key": entitlement.merchant_reference,
            "type": "external_capture_refund_review",
        }
    )
    amount = capture.get("value", capture.get("amount"))
    details = {
        "requires_financial_review": True,
        "requires_fiscal_review": True,
        "external_refund_review": True,
        "refund_state": refund_state,
        "refund_ids": refund_ids,
        "capture_id": capture_id,
        "payment_id": payment_id,
        "amount_eur": str(entitlement.total_price_eur) if amount is not None else None,
        "refunded_amount_eur": str(refunded_amount) if refunded_amount is not None else None,
        "currency": entitlement.currency_snapshot,
    }
    _event, created = ActivityPaymentEvent.objects.get_or_create(
        fingerprint=fingerprint,
        defaults={**_event_defaults(entitlement, payload), "details": details},
    )
    if created and not entitlement.access_blocked_at:
        entitlement.last_payment_error = _(
            "Easypay reports an external refund. Financial and fiscal review is required."
        )
        entitlement.save(update_fields=("last_payment_error", "updated_at"))


def _verify_pack_payment_identity(entitlement, payment, *, require_currency=False):
    if str(payment.get("key") or "") != entitlement.merchant_reference:
        raise PaymentGatewayError("The pack payment reference does not match.")
    if _amount(payment.get("value")) != entitlement.total_price_eur:
        raise PaymentGatewayError("The paid amount does not match the pack price.")
    fallback_currency = "" if require_currency else "EUR"
    if str(payment.get("currency") or fallback_currency).upper() != entitlement.currency_snapshot:
        raise PaymentGatewayError("The payment currency does not match the pack currency.")


def reconcile_activity_payment_if_due(entitlement, *, client=None, lookup_by_reference=False):
    """Reserve one provider check across browser requests and application workers."""
    now = timezone.now()
    claimed = (
        ServiceEntitlement.objects.filter(
            pk=entitlement.pk,
            status=entitlement.status,
        )
        .filter(
            Q(provider_synced_at__isnull=True)
            | Q(provider_synced_at__lte=now - ACTIVITY_PAYMENT_CHECK_INTERVAL)
        )
        .update(provider_synced_at=now)
    )
    if not claimed:
        return False
    reconcile_activity_payment(entitlement, client=client, lookup_by_reference=lookup_by_reference)
    return True


def reconcile_activity_payment(entitlement, *, client=None, lookup_by_reference=False):
    """Recover purchases whose provider notification was lost."""
    client = client or EasypayClient()
    if entitlement.offering_mode_snapshot == OfferingMode.SUBSCRIPTION:
        if not entitlement.provider_subscription_id:
            if _checkout_submission_in_progress(entitlement):
                return 0
            entitlement = _recover_checkout_subscription(entitlement, client=client)
            if not entitlement.provider_subscription_id:
                return 0
        return _reconcile_subscription_captures(entitlement, client=client)
    if ServiceEntitlement.objects.filter(pk=entitlement.pk, provider_capture_id__gt="").exists():
        return 0
    link_status = ""
    provider_payment_id = entitlement.provider_payment_id
    if entitlement.provider_link_id:
        link = client.get_payment_link(entitlement.provider_link_id)
        if not isinstance(link, dict) or link.get("id") != entitlement.provider_link_id:
            raise PaymentGatewayError("The provider payment link identifier does not match.")
        link_payment = link.get("payment") or {}
        if (
            not isinstance(link_payment, dict)
            or not isinstance(link_payment.get("capture"), dict)
            or (
                str((link_payment.get("capture") or {}).get("key") or "")
                != entitlement.merchant_reference
            )
        ):
            raise PaymentGatewayError("The payment link reference does not match the purchase.")
        link_status = str(link.get("status") or "").lower()
        linked_payment_id = str(link_payment.get("id") or "")
        if provider_payment_id and linked_payment_id not in {"", provider_payment_id}:
            raise PaymentGatewayError("The payment link points to a different provider payment.")
        provider_payment_id = linked_payment_id or provider_payment_id
    elif (
        entitlement.provider_submission_started_at or entitlement.payment_url or lookup_by_reference
    ) and not provider_payment_id:
        if _checkout_submission_in_progress(entitlement):
            return 0
        candidates = client.list_payments_by_key(entitlement.merchant_reference)
        if len(candidates) > 1 or any(
            not isinstance(item, dict)
            or str(item.get("key") or "") != entitlement.merchant_reference
            or not item.get("id")
            for item in candidates
        ):
            raise PaymentGatewayUnavailable(
                _("Easypay returned ambiguous payments for this purchase.")
            )
        provider_payment_id = str(candidates[0]["id"]) if candidates else ""
    payment_status = ""
    if provider_payment_id:
        payment = client.get_payment(provider_payment_id)
        if not isinstance(payment, dict) or str(payment.get("id") or "") != provider_payment_id:
            raise PaymentGatewayError("The pack payment identifier does not match.")
        _verify_pack_payment_identity(entitlement, payment, require_currency=True)
        payment_status = str(payment.get("payment_status") or payment.get("status") or "").lower()
        if payment_status == "paid":
            payload = {
                "id": provider_payment_id,
                "key": entitlement.merchant_reference,
                "type": "capture",
                "status": "success",
            }
            _purchase, newly_captured = _process_pack_capture(
                entitlement,
                payload,
                _notification_fingerprint(payload),
                client,
                payment=payment,
            )
            return int(newly_captured)
        if not _single_closed_without_capture(payment, payment_status):
            _remember_verified_pack_payment(entitlement, provider_payment_id, payment)
            return 0

    expired = entitlement.payment_expires_at and entitlement.payment_expires_at <= timezone.now()
    if (
        link_status in TERMINAL_LINK_STATUSES
        or (link_status == "finalized" and provider_payment_id)
        or (expired and not entitlement.provider_link_id)
        or (expired and provider_payment_id)
    ):
        _close_unpaid_single_checkout(
            entitlement, provider_payment_id, payment_status or link_status
        )
    return 0


def _remember_verified_pack_payment(entitlement, provider_payment_id, payment):
    method = payment.get("method")
    ServiceEntitlement.objects.filter(
        pk=entitlement.pk,
        status=EntitlementStatus.PENDING,
        provider_payment_id__in=("", provider_payment_id),
        provider_capture_id="",
    ).update(
        provider_payment_id=provider_payment_id,
        payment_method=str(method.get("type") or "").upper()[:20]
        if isinstance(method, dict)
        else "",
        updated_at=timezone.now(),
    )


def _single_closed_without_capture(payment, status):
    captures = payment.get("captures")
    return status in TERMINAL_SINGLE_STATUSES and (
        captures is None
        or (
            isinstance(captures, list)
            and all(
                isinstance(capture, dict)
                and str(capture.get("status") or "").lower() in TERMINAL_SINGLE_STATUSES
                for capture in captures
            )
        )
    )


def _close_unpaid_single_checkout(entitlement, provider_payment_id, provider_status):
    from activities.services.discounts import activity_purchase_reference

    with transaction.atomic():
        locked = ServiceEntitlement.objects.select_for_update().get(pk=entitlement.pk)
        if (
            locked.status != EntitlementStatus.PENDING
            or locked.provider_capture_id
            or locked.paid_at
            or locked.provider_link_id != entitlement.provider_link_id
            or locked.provider_submission_started_at != entitlement.provider_submission_started_at
            or locked.provider_payment_id not in {"", provider_payment_id}
        ):
            return
        if provider_status:
            payload = {
                "id": provider_payment_id or locked.provider_link_id,
                "key": locked.merchant_reference,
                "type": "checkout_closed",
                "status": provider_status,
            }
            ActivityPaymentEvent.objects.get_or_create(
                fingerprint=_notification_fingerprint(payload),
                defaults=_event_defaults(locked, payload),
            )
        locked.status = EntitlementStatus.EXPIRED
        locked.save(update_fields=("status", "updated_at"))
        release_redemption(activity_purchase_reference(locked))


def _verify_capture_amount_and_currency(entitlement, capture):
    amount = capture.get("value", capture.get("amount"))
    if amount is not None and _amount(amount) != entitlement.total_price_eur:
        raise PaymentGatewayError("The capture amount does not match the purchased service.")
    currency = capture.get("currency")
    if currency and str(currency).upper() != entitlement.currency_snapshot:
        raise PaymentGatewayError("The capture currency does not match the purchased service.")


def _record_failed_pack_payment(entitlement, payload, *, fingerprint):
    """Record a verified failed checkout without granting pack credits."""
    with transaction.atomic():
        locked = ServiceEntitlement.objects.select_for_update().get(pk=entitlement.pk)
        ActivityPaymentEvent.objects.get_or_create(
            fingerprint=fingerprint,
            defaults=_event_defaults(locked, payload),
        )
        if locked.status == EntitlementStatus.PENDING:
            locked.last_payment_error = _(
                "The payment was not completed. You can safely try again."
            )
            locked.save(update_fields=("last_payment_error", "updated_at"))
    return locked


def _process_activity_chargeback(entitlement, payload, *, fingerprint, client):
    """Block disputed access while preserving the original purchase and receipt."""
    if ActivityPaymentEvent.objects.filter(fingerprint=fingerprint).exists():
        return entitlement

    cycle = None
    payment_id = entitlement.provider_payment_id
    if entitlement.offering_mode_snapshot == OfferingMode.SUBSCRIPTION:
        notified_capture_id = str(payload.get("id") or "")
        cycle = entitlement.subscription_cycles.filter(
            provider_capture_id=notified_capture_id,
            status__in=(SubscriptionCycleStatus.PAID, SubscriptionCycleStatus.DISPUTED),
        ).first()
        if cycle is None:
            raise PaymentGatewayError("Unknown subscription cycle chargeback.")
        capture_id = cycle.provider_capture_id
        maximum_amount = cycle.amount_eur
        capture_event = entitlement.payment_events.filter(
            details__cycle_id=cycle.pk,
            details__payment_id__gt="",
        ).first()
        if capture_event is not None:
            payment_id = capture_event.details["payment_id"]
    else:
        capture_id = entitlement.provider_capture_id
        maximum_amount = entitlement.total_price_eur

    if not capture_id:
        raise PaymentGatewayError("The disputed activity payment has no provider capture id.")
    chargebacks = verified_chargebacks_for_capture(
        client,
        capture_id=capture_id,
        payment_id=payment_id,
        maximum_amount=maximum_amount,
    )
    chargeback_ids = sorted({str(chargeback["id"]) for chargeback in chargebacks})
    total_amount = sum(
        (_amount(chargeback.get("amount", chargeback.get("value"))) for chargeback in chargebacks),
        0,
    )

    with transaction.atomic():
        locked = ServiceEntitlement.objects.select_for_update().get(pk=entitlement.pk)
        already_reported = locked.payment_events.filter(
            event_type="chargeback", details__capture_id=capture_id
        ).values_list("details__chargeback_ids", flat=True)
        if any(sorted(set(ids or ())) == chargeback_ids for ids in already_reported):
            return locked

        preserve_closure = locked.status in {
            EntitlementStatus.CANCEL_AT_PERIOD_END,
            EntitlementStatus.CANCELLED,
            EntitlementStatus.EXPIRED,
        }
        provider_stop_error = ""
        if cycle is not None and not preserve_closure:
            if not locked.provider_subscription_id:
                provider_stop_error = _(
                    "The provider subscription identifier is missing and requires "
                    "administrative attention."
                )
            else:
                try:
                    client.stop_subscription(locked.provider_subscription_id)
                except PaymentGatewayError:
                    provider_stop_error = _(
                        "Automatic provider suspension failed and requires "
                        "administrative attention."
                    )
                    logger.exception(
                        "Could not stop a disputed activity subscription",
                        extra={"entitlement_id": locked.pk},
                    )
        _payment_event, created = ActivityPaymentEvent.objects.get_or_create(
            fingerprint=fingerprint,
            defaults={
                "entitlement": locked,
                "event_type": "chargeback",
                "provider_event_id": chargeback_ids[-1],
                "provider_status": str(payload.get("status") or "received"),
                "details": {
                    "chargeback_ids": chargeback_ids,
                    "amount_eur": str(total_amount),
                    "capture_id": capture_id,
                    "requires_fiscal_review": True,
                    "provider_stop_error": str(provider_stop_error),
                },
            },
        )
        if not created:
            return locked

        now = timezone.now()
        previous_status = locked.status
        locked.access_blocked_at = locked.access_blocked_at or now
        locked.access_blocked_reason = _(
            "Access blocked because the related payment is under dispute."
        )
        locked.last_payment_error = _(
            "The payment was disputed. Financial and fiscal review is required."
        )
        update_fields = [
            "access_blocked_at",
            "access_blocked_reason",
            "last_payment_error",
            "updated_at",
        ]
        if cycle is not None:
            if not preserve_closure:
                locked.status = EntitlementStatus.SUSPENDED
                locked.suspended_at = locked.suspended_at or now
                update_fields.extend(("status", "suspended_at"))
            SubscriptionCycle.objects.filter(pk=cycle.pk).update(
                status=SubscriptionCycleStatus.DISPUTED
            )
        locked.save(update_fields=update_fields)
        SubscriptionManagementEvent.objects.create(
            entitlement=locked,
            action=SubscriptionManagementAction.PAYMENT_DISPUTED,
            actor=None,
            from_status=previous_status,
            to_status=locked.status,
            reason=_("Easypay reported a payment chargeback."),
            details={
                "chargeback_ids": chargeback_ids,
                "amount_eur": str(total_amount),
                "cycle_id": cycle.pk if cycle else None,
                "provider_stop_error": str(provider_stop_error),
            },
        )
    return locked


def _process_subscription_event(entitlement, payload, fingerprint, client, *, response=None):
    from activities.services.discounts import activity_purchase_reference

    event_type = str(payload.get("type") or "").lower()
    notified_id = str(payload.get("id") or "")
    provider_subscription_id = entitlement.provider_subscription_id or notified_id
    if not notified_id or (
        event_type == "subscription_create" and notified_id != provider_subscription_id
    ):
        raise PaymentGatewayError("The notified subscription identifier does not match.")
    if response is None:
        response = client.get_subscription(provider_subscription_id)
    subscription = subscription_details(response)
    if str(subscription.get("id") or provider_subscription_id) != provider_subscription_id:
        raise PaymentGatewayError("The provider subscription identifier does not match.")
    if str(subscription.get("key") or "") != entitlement.merchant_reference:
        raise PaymentGatewayError("The subscription reference does not match.")
    if _amount(subscription.get("value")) != entitlement.total_price_eur:
        raise PaymentGatewayError("The subscription amount does not match the service price.")
    if str(subscription.get("currency") or "EUR").upper() != entitlement.currency_snapshot:
        raise PaymentGatewayError("The subscription currency does not match the service currency.")

    now = timezone.now()
    with transaction.atomic():
        locked = ServiceEntitlement.objects.select_for_update().get(pk=entitlement.pk)
        if locked.provider_subscription_id not in {"", provider_subscription_id}:
            raise PaymentGatewayError("The notified subscription identifier does not match.")
        if (
            not locked.provider_subscription_id
            and str(subscription.get("id") or "") == provider_subscription_id
        ):
            if locked.status in {EntitlementStatus.CANCELLED, EntitlementStatus.EXPIRED}:
                from activities.services.subscriptions import _end_provider_checkout

                _end_provider_checkout(provider_subscription_id, subscription, client)
            locked.provider_subscription_id = provider_subscription_id
            locked.save(update_fields=("provider_subscription_id", "updated_at"))
        event = locked.payment_events.filter(fingerprint=fingerprint).first()
        if event_type == "subscription_create":
            if event is None:
                _record_subscription_authorisation(locked, payload, fingerprint, subscription)
            return locked

        if event is not None and event.details.get("cycle_id"):
            cycle = locked.subscription_cycles.get(pk=event.details["cycle_id"])
        else:
            cycle, _created = _record_subscription_cycle(
                locked,
                payload,
                fingerprint,
                subscription,
                client=client,
                now=now,
                replay=event is not None,
                provider_subscription_id=provider_subscription_id,
                legacy_response=subscription is not response,
            )
        if cycle is None or cycle.status == SubscriptionCycleStatus.FAILED:
            return locked

        unexpected_refund = cycle.refund_reference == f"activity-unexpected-cycle-{cycle.pk}"
        if not unexpected_refund and locked.status == EntitlementStatus.ACTIVE:
            consume_redemption(activity_purchase_reference(locked))
            if not locked.access_blocked_at and not locked.confirmation_sent_at:
                queue_notification(locked, ACTIVITY_ACTIVATION_EMAIL)
        if cycle.status == SubscriptionCycleStatus.PAID and not cycle.document_notification_sent_at:
            queue_notification(cycle, ACTIVITY_CYCLE_RECEIPT_EMAIL)
        if unexpected_refund:
            queue_notification(cycle, UNEXPECTED_ACTIVITY_PAYMENT_EMAIL)

    if cycle.status == SubscriptionCycleStatus.PAID:
        if issue_activity_document_safely(locked, cycle=cycle):
            _send_cycle_document_email(cycle)
    if unexpected_refund:
        _request_unexpected_subscription_refund(cycle, client=client)
        _send_unexpected_subscription_payment_email(locked, cycle)
    elif locked.status == EntitlementStatus.ACTIVE and not locked.access_blocked_at:
        _send_activation_email(locked)
    return locked


def _record_subscription_authorisation(entitlement, payload, fingerprint, subscription):
    status = str(payload.get("status") or "").lower()
    method = subscription.get("method") or {}
    if status == "completed":
        provider_status = str(subscription.get("status") or "").lower()
        method_status = str(method.get("status") or "").lower()
        provider_statuses = {provider_status, method_status}
        authorised = method_status in {"active", "authorised", "authorized"} or (
            not method_status and provider_status in {"authorised", "authorized"}
        )
        terminal = bool(provider_statuses & (TERMINAL_SINGLE_STATUSES | {"terminated"}))
        if authorised == terminal:
            raise PaymentGatewayUnavailable(
                "Easypay has not verified the subscription authorisation."
            )
        status = "success" if authorised else "failed"

    ActivityPaymentEvent.objects.create(
        fingerprint=fingerprint,
        **_event_defaults(entitlement, payload),
    )
    if status == "success":
        entitlement.payment_method = str(method.get("type") or "CC").upper()
        if entitlement.status == EntitlementStatus.PENDING and not entitlement.access_blocked_at:
            entitlement.last_payment_error = ""
    elif entitlement.status == EntitlementStatus.PENDING and not entitlement.access_blocked_at:
        entitlement.last_payment_error = _(
            "The subscription could not be authorised. Please try again safely."
        )
    entitlement.save(update_fields=("payment_method", "last_payment_error", "updated_at"))


def _record_subscription_cycle(
    entitlement,
    payload,
    fingerprint,
    subscription,
    *,
    client,
    now,
    replay,
    provider_subscription_id,
    legacy_response,
):
    transactions = subscription.get("transactions") or []
    latest = transactions[-1] if transactions else {}
    capture_id = ""
    provider_payment_id = ""
    captured_at = None
    notified_id = str(payload["id"])
    notified_capture_id = notified_id if notified_id != provider_subscription_id else ""
    notification_status = str(payload.get("status") or "").lower()
    is_legacy = bool(
        latest.get("status") or latest.get("capture") or (legacy_response and not latest)
    )
    is_flat_capture = False
    has_provider_cycle = False
    if is_legacy:
        transactions_with_dates = [
            (item, _subscription_transaction_datetime(item)) for item in transactions
        ]
        if (
            notified_capture_id
            or any(occurred_at for _, occurred_at in transactions_with_dates)
            or (
                len(transactions) > 1
                and (
                    notification_status == "completed"
                    or _parse_provider_datetime(payload.get("date")) is not None
                )
            )
        ):
            selected, captured_at = _select_subscription_transaction(
                transactions_with_dates, payload, notified_capture_id
            )
        else:
            selected = latest
    elif notification_status == "completed":
        captures = _flat_subscription_transactions(entitlement, transactions)
        cycles = [
            (item, _provider_datetime(item.get("capture_at")))
            for item in client.list_subscription_cycles(provider_subscription_id)
            if str(item.get("status") or "").lower() not in SETTLED_SUBSCRIPTION_CAPTURE_STATUSES
        ]
        selected, captured_at = _select_subscription_transaction(
            captures + cycles, payload, notified_capture_id
        )
        # A settled provider cycle's scheduled time is not evidence of its capture.
        is_flat_capture = (selected, captured_at) in captures
        has_provider_cycle = not is_flat_capture
    elif notification_status == "success" and latest:
        selected, captured_at = _select_subscription_transaction(
            _flat_subscription_transactions(entitlement, transactions), payload, notified_capture_id
        )
        is_flat_capture = True
    elif notification_status != "success":
        selected, captured_at = _select_subscription_transaction(
            [
                (item, _provider_datetime(item.get("capture_at")))
                for item in client.list_subscription_cycles(provider_subscription_id)
            ],
            payload,
            notified_capture_id,
        )
        has_provider_cycle = True
    else:
        selected = latest

    evidence = selected.get("capture") or selected
    if is_flat_capture:
        if captured_at is None:
            raise PaymentGatewayError("Easypay returned no timestamp for the subscription capture.")
        evidence = _verify_flat_subscription_capture(entitlement, selected, client=client)
        provider_payment_id = str(evidence.get("payment_id") or "")
    elif has_provider_cycle:
        if not evidence.get("id") or captured_at is None:
            raise PaymentGatewayError("Easypay did not identify the failed subscription cycle.")
        if _amount(evidence.get("value")) != entitlement.total_price_eur:
            raise PaymentGatewayError("The failed cycle amount does not match the service price.")

    provider_status = str(evidence.get("status") or "").lower()
    is_success = notification_status == "success" or (
        notification_status == "completed"
        and provider_status in SETTLED_SUBSCRIPTION_CAPTURE_STATUSES
    )
    if (
        notification_status == "completed"
        and not is_success
        and provider_status not in FAILED_PAYMENT_STATUSES
    ):
        raise PaymentGatewayUnavailable("Easypay has not verified the subscription cycle outcome.")

    if is_success:
        capture = evidence
        capture_id = str(capture.get("id") or "")
        if (
            not capture_id
            or provider_status not in SETTLED_SUBSCRIPTION_CAPTURE_STATUSES
            or (notified_capture_id and notified_capture_id != capture_id)
        ):
            if replay:
                return None, False
            raise PaymentGatewayError("Easypay returned no successful subscription capture.")
        _verify_capture_amount_and_currency(entitlement, capture)
        provider_cycle_id = f"capture:{capture_id}"
        # Some historical cycles have the capture ID with a different cycle key.
        cycle = SubscriptionCycle.objects.filter(provider_capture_id=capture_id).first()
        refund_state, refund_ids, refunded_amount = _provider_capture_refund(
            capture, entitlement.total_price_eur
        )
        if refund_state in {"partial", "ambiguous"}:
            _record_external_capture_refund(
                entitlement,
                payload,
                capture,
                provider_payment_id,
                refund_state,
                refund_ids,
                refunded_amount,
            )
            return None, False
        if _external_capture_refund_review_exists(entitlement, capture_id):
            return None, False
        if cycle is None and refund_state == "full":
            ActivityPaymentEvent.objects.get_or_create(
                fingerprint=fingerprint,
                defaults={
                    **_event_defaults(entitlement, payload),
                    "details": {"capture_id": capture_id, "provider_refunded": True},
                },
            )
            return None, False
        if cycle is None and refund_state == "pending":
            return None, False
    else:
        transaction_id = str(selected.get("id") or evidence.get("id") or "")
        if notified_capture_id and notified_capture_id not in {transaction_id, evidence.get("id")}:
            raise PaymentGatewayError("The notified subscription identifier does not match.")
        if provider_status not in FAILED_PAYMENT_STATUSES:
            if replay:
                return None, False
            raise PaymentGatewayError("Easypay returned no failed subscription transaction.")
        provider_cycle_id = f"transaction:{transaction_id}" if transaction_id else fingerprint
        cycle = SubscriptionCycle.objects.filter(provider_cycle_id=provider_cycle_id).first()

    if cycle is not None and cycle.entitlement_id != entitlement.pk:
        raise PaymentGatewayError("This billing cycle belongs to a different subscription.")
    if replay:
        # Legacy events do not identify their cycle. They cannot create a new cycle
        # from a later provider transaction that happens to be visible now.
        return cycle, False
    if cycle is None:
        period_start = captured_at or now
        period_end = add_billing_period(period_start, entitlement.billing_frequency_snapshot)
        billing_snapshot = {}
        if is_success and not (
            entitlement.current_period_start and period_start < entitlement.current_period_start
        ):
            billing_snapshot = (
                entitlement.billing_customer_snapshot
                if entitlement.paid_at is None
                else snapshot_billing_customer(entitlement.customer_id)
            )
        cycle, created = SubscriptionCycle.objects.get_or_create(
            provider_cycle_id=provider_cycle_id,
            defaults={
                "entitlement": entitlement,
                "status": SubscriptionCycleStatus.PAID
                if is_success
                else SubscriptionCycleStatus.FAILED,
                "amount_eur": entitlement.total_price_eur,
                "billing_customer_snapshot": billing_snapshot,
                "provider_capture_id": capture_id,
                "payment_method": str(
                    (subscription.get("method") or {}).get("type") or entitlement.payment_method
                ).upper(),
                "period_start": period_start,
                "period_end": period_end,
                "document_status": (
                    BookingDocumentStatus.PENDING
                    if is_success
                    else BookingDocumentStatus.NOT_REQUIRED
                ),
            },
        )
        if cycle.entitlement_id != entitlement.pk:
            raise PaymentGatewayError("This billing cycle belongs to a different subscription.")
    else:
        created = False

    ActivityPaymentEvent.objects.create(
        fingerprint=fingerprint,
        details={"cycle_id": cycle.pk, "payment_id": provider_payment_id},
        **_event_defaults(entitlement, payload),
    )
    if created:
        if is_success and entitlement.status == EntitlementStatus.SUSPENDED:
            from activities.services.subscriptions import confirm_subscription_resume_from_capture

            confirm_subscription_resume_from_capture(entitlement, subscription)
        _apply_subscription_cycle(entitlement, cycle, now=now)
    return cycle, created


def _reconcile_subscription_captures(entitlement, *, client):
    from activities.services.subscriptions import flag_subscription_provider_divergence

    response = client.get_subscription(entitlement.provider_subscription_id, allow_not_found=True)
    if not response:
        return 0
    subscription = subscription_details(response)
    if _close_terminal_subscription_checkout(entitlement, subscription):
        return 0
    _sync_pending_subscription_authorisation(entitlement, subscription)
    flag_subscription_provider_divergence(entitlement, subscription)
    known_captures = set(
        entitlement.subscription_cycles.values_list("provider_capture_id", flat=True)
    )
    known_captures.update(
        entitlement.payment_events.filter(
            Q(details__provider_refunded=True) | Q(details__external_refund_review=True)
        ).values_list("details__capture_id", flat=True)
    )
    pending_captures = []
    for item in subscription.get("transactions") or []:
        capture_id = str(item.get("id") or "")
        captured_at = _provider_datetime(item.get("date") or item.get("created_at"))
        if (
            capture_id
            and capture_id not in known_captures
            and item.get("key") == entitlement.merchant_reference
            and captured_at
        ):
            pending_captures.append((captured_at, capture_id))

    recovered = 0
    for captured_at, capture_id in sorted(set(pending_captures))[-5:]:
        payload = {
            "id": capture_id,
            "key": entitlement.merchant_reference,
            "type": "subscription_capture",
            "status": "success",
            "date": captured_at.isoformat(),
        }
        try:
            _process_subscription_event(
                entitlement,
                payload,
                _notification_fingerprint(payload),
                client,
                response=response,
            )
        except PaymentGatewayError:
            logger.exception(
                "Could not verify a lost activity subscription capture",
                extra={"entitlement_id": entitlement.pk, "capture_id": capture_id},
            )
        else:
            recovered += entitlement.subscription_cycles.filter(
                provider_capture_id=capture_id
            ).exists()
    return recovered


def _sync_pending_subscription_authorisation(entitlement, subscription):
    if entitlement.status != EntitlementStatus.PENDING:
        return
    if (
        subscription.get("id") != entitlement.provider_subscription_id
        or subscription.get("key") != entitlement.merchant_reference
        or not subscription.get("currency")
        or str(subscription["currency"]).upper() != entitlement.currency_snapshot
        or _amount(subscription.get("value")) != entitlement.total_price_eur
    ):
        return
    method = subscription.get("method")
    method = method if isinstance(method, dict) else {}
    updates = {}
    if expires_at := _provider_datetime(subscription.get("expiration_time")):
        updates["payment_expires_at"] = expires_at
    if str(method.get("status") or "").lower() in {"active", "authorized", "authorised"}:
        updates["payment_method"] = str(method.get("type") or "CC").upper()[:20]
    if updates:
        ServiceEntitlement.objects.filter(
            pk=entitlement.pk,
            status=EntitlementStatus.PENDING,
            provider_subscription_id=entitlement.provider_subscription_id,
        ).update(**updates)


def _close_terminal_subscription_checkout(entitlement, subscription):
    if entitlement.status != EntitlementStatus.PENDING:
        return False
    for item in subscription.get("transactions") or []:
        if not isinstance(item, dict):
            return False
        outcome = item.get("capture") or item
        if not isinstance(outcome, dict) or (
            str(outcome.get("status") or "").lower() not in FAILED_PAYMENT_STATUSES
        ):
            return False
    provider_status = str(subscription.get("status") or "").lower()
    method_status = str((subscription.get("method") or {}).get("status") or "").lower()
    if provider_status in {"paused", "suspended"} or method_status in {
        "active",
        "authorized",
        "authorised",
        "paused",
        "suspended",
    }:
        return False
    next_status = None
    if provider_status in {"cancelled", "canceled", "deleted", "terminated"}:
        next_status = EntitlementStatus.CANCELLED
    elif provider_status == "expired":
        next_status = EntitlementStatus.EXPIRED
    elif "inactive" in {provider_status, method_status}:
        expires_at = _provider_datetime(subscription.get("expiration_time"))
        if expires_at and expires_at <= timezone.now():
            next_status = EntitlementStatus.EXPIRED
    if not next_status:
        return False
    if (
        subscription.get("id") != entitlement.provider_subscription_id
        or subscription.get("key") != entitlement.merchant_reference
        or _amount(subscription.get("value")) != entitlement.total_price_eur
        or str(subscription.get("currency") or "").upper() != entitlement.currency_snapshot
    ):
        raise PaymentGatewayError("The closed provider subscription does not match the purchase.")

    from activities.services.discounts import activity_purchase_reference

    with transaction.atomic():
        locked = ServiceEntitlement.objects.select_for_update().get(pk=entitlement.pk)
        if (
            locked.status != EntitlementStatus.PENDING
            or locked.provider_subscription_id != entitlement.provider_subscription_id
            or locked.paid_at
            or locked.subscription_cycles.filter(provider_capture_id__gt="").exists()
        ):
            return False
        locked.status = next_status
        if next_status == EntitlementStatus.CANCELLED:
            locked.cancelled_at = timezone.now()
        locked.last_payment_error = _("Easypay confirmed that this authorisation has closed.")
        locked.save(update_fields=("status", "cancelled_at", "last_payment_error", "updated_at"))
        release_redemption(activity_purchase_reference(locked))
        SubscriptionManagementEvent.objects.create(
            entitlement=locked,
            action=SubscriptionManagementAction.PROVIDER_SYNCED,
            from_status=EntitlementStatus.PENDING,
            to_status=next_status,
            reason=_("Easypay confirmed that this authorisation has closed."),
            details={"provider_status": provider_status, "method_status": method_status},
        )
    return True


def _subscription_transaction_datetime(item):
    return _provider_datetime(item.get("date") or item.get("created_at"))


def _flat_subscription_transactions(entitlement, transactions):
    return [
        (item, _subscription_transaction_datetime(item))
        for item in transactions
        if item.get("id") and item.get("key") == entitlement.merchant_reference
    ]


def _verify_flat_subscription_capture(entitlement, cycle_transaction, *, client):
    capture_id = str(cycle_transaction["id"])
    values = cycle_transaction.get("values") or {}
    if any(
        _amount(values.get(field)) != entitlement.total_price_eur for field in ("paid", "requested")
    ):
        raise PaymentGatewayError(
            "The subscription transaction amount does not match the service price."
        )
    capture = client.get_capture(capture_id)
    if (
        str(capture.get("id") or "") != capture_id
        or str(capture.get("payment_type") or "").lower() != "subscription"
        or str(capture.get("transaction_key") or "") != entitlement.merchant_reference
        or _amount(capture.get("value")) != entitlement.total_price_eur
    ):
        raise PaymentGatewayError("The capture does not match this subscription transaction.")
    return capture


def _select_subscription_transaction(transactions, payload, notified_capture_id):
    date = payload.get("date")
    if notified_capture_id:
        candidates = [
            (item, occurred_at)
            for item, occurred_at in transactions
            if notified_capture_id
            in {str(item.get("id") or ""), str((item.get("capture") or {}).get("id") or "")}
        ]
    elif date:
        notified_times = _subscription_notification_times(date)
        candidates = [
            (item, occurred_at)
            for item, occurred_at in transactions
            if occurred_at and occurred_at.replace(microsecond=0) in notified_times
        ]
        if not candidates:
            candidates = [
                (item, occurred_at)
                for item, occurred_at in transactions
                if occurred_at
                and any(
                    timedelta(0) <= notified_at - occurred_at <= SUBSCRIPTION_NOTIFICATION_DELAY
                    for notified_at in notified_times
                )
            ]
    else:
        candidates = transactions
    if len(candidates) != 1:
        raise PaymentGatewayError(
            "The notification does not identify a unique subscription capture."
        )

    return candidates[0]


def _subscription_notification_times(value):
    occurred_at = _parse_provider_datetime(value)
    if occurred_at is None:
        return set()
    occurred_at = occurred_at.replace(microsecond=0)
    if timezone.is_aware(occurred_at):
        return {occurred_at.astimezone(UTC)}

    # Generic notifications can use UTC or Lisbon wall time without an offset.
    # Normalizing both folds to UTC preserves the two instants in the autumn overlap.
    lisbon = ZoneInfo("Europe/Lisbon")
    possibilities = {occurred_at.replace(tzinfo=UTC)}
    for fold in (0, 1):
        local_at = occurred_at.replace(tzinfo=lisbon, fold=fold)
        utc_at = local_at.astimezone(UTC)
        if utc_at.astimezone(lisbon).replace(tzinfo=None) == occurred_at:
            possibilities.add(utc_at)
    return possibilities


def _parse_provider_datetime(value):
    if not isinstance(value, str) or not value:
        return None
    try:
        return parse_datetime(value)
    except ValueError:
        return None


def _provider_datetime(value):
    occurred_at = _parse_provider_datetime(value)
    if occurred_at and timezone.is_naive(occurred_at):
        return timezone.make_aware(occurred_at)
    return occurred_at


def _provider_capture_refund(capture, amount):
    refunded_status = str(capture.get("status") or "").lower() == "refunded"
    refunds = capture.get("refunds")
    if refunds is None or refunds == []:
        return ("full" if refunded_status else ""), [], None
    if not isinstance(refunds, list):
        return "ambiguous", [], None

    refund_ids = set()
    refund_total = 0
    pending = False
    for refund in refunds:
        if not isinstance(refund, dict):
            return "ambiguous", sorted(refund_ids), None
        status = str(refund.get("status") or "").lower()
        if status in TERMINAL_SINGLE_STATUSES:
            continue
        refund_id = str(refund.get("id") or "")
        if not refund_id or refund_id in refund_ids:
            return "ambiguous", sorted(refund_ids), None
        refund_ids.add(refund_id)
        if status in {"pending", "waiting"}:
            pending = True
            continue
        if status != "success":
            return "ambiguous", sorted(refund_ids), None
        try:
            value = _amount(refund.get("value", refund.get("amount")))
        except PaymentGatewayError:
            return "ambiguous", sorted(refund_ids), None
        if not 0 < value <= amount or value != round(value, 2):
            return "ambiguous", sorted(refund_ids), None
        refund_total += value

    ids = sorted(refund_ids)
    if refund_total > amount or (refunded_status and refund_total != amount):
        return "ambiguous", ids, None
    if refund_total == amount and not pending:
        return "full", ids, refund_total
    if refund_total > 0:
        return ("ambiguous" if pending else "partial"), ids, refund_total
    return ("pending" if pending else ""), ids, None


def _apply_subscription_cycle(entitlement, cycle, *, now):
    open_statuses = {
        EntitlementStatus.PENDING,
        EntitlementStatus.ACTIVE,
        EntitlementStatus.PAST_DUE,
    }
    if cycle.status == SubscriptionCycleStatus.PAID:
        entitlement.paid_at = entitlement.paid_at or cycle.period_start
        pending_stop = (
            SubscriptionProviderOperation.objects.filter(
                entitlement=entitlement, requested_at__lte=cycle.period_start
            )
            .exclude(action=SubscriptionProviderOperation.Action.RESUME)
            .first()
        )
        accepts_renewals = not pending_stop and (
            entitlement.status in open_statuses
            or (
                entitlement.status == EntitlementStatus.SUSPENDED
                and entitlement.resume_scheduled_at
                and entitlement.resume_scheduled_at <= cycle.period_start
            )
        )
        if accepts_renewals:
            if (
                entitlement.current_period_start
                and cycle.period_start <= entitlement.current_period_start
            ):
                # The earlier capture still requires its own document.
                entitlement.save(update_fields=("paid_at", "updated_at"))
                return
            entitlement.status = EntitlementStatus.ACTIVE
            entitlement.current_period_start = cycle.period_start
            entitlement.current_period_end = cycle.period_end
            entitlement.suspended_at = None
            entitlement.resume_scheduled_at = None
            if not entitlement.access_blocked_at:
                entitlement.last_payment_error = ""
        else:
            closed_at = (
                pending_stop.requested_at
                if pending_stop
                else {
                    EntitlementStatus.SUSPENDED: entitlement.suspended_at,
                    EntitlementStatus.EXPIRED: entitlement.current_period_end,
                }.get(entitlement.status, entitlement.cancelled_at)
            )
            if (
                closed_at
                and cycle.period_start < closed_at
                and _preserve_preclosure_subscription_cycle(entitlement, cycle)
            ):
                return
            cycle.refund_status = RefundStatus.PENDING
            cycle.refund_amount_eur = cycle.amount_eur
            cycle.refund_reference = f"activity-unexpected-cycle-{cycle.pk}"
            cycle.save(update_fields=("refund_status", "refund_amount_eur", "refund_reference"))
            if not entitlement.access_blocked_at or not entitlement.last_payment_error:
                entitlement.last_payment_error = _(
                    "Unexpected subscription payment received; review its automatic refund."
                )
    elif entitlement.status in open_statuses:
        if (
            entitlement.current_period_start
            and cycle.period_start < entitlement.current_period_start
        ):
            return
        if not entitlement.current_period_end or entitlement.current_period_end <= now:
            entitlement.status = EntitlementStatus.PAST_DUE
        if not entitlement.access_blocked_at or not entitlement.last_payment_error:
            entitlement.last_payment_error = _("Easypay could not collect this subscription cycle.")
    entitlement.save()


def _preserve_preclosure_subscription_cycle(entitlement, cycle):
    if entitlement.status == EntitlementStatus.CANCEL_AT_PERIOD_END:
        if not entitlement.current_period_end or cycle.period_end > entitlement.current_period_end:
            entitlement.current_period_start = cycle.period_start
            entitlement.current_period_end = cycle.period_end
    elif entitlement.status == EntitlementStatus.CANCELLED and (
        not entitlement.current_period_end or cycle.period_end > entitlement.current_period_end
    ):
        last_closure = entitlement.management_events.filter(
            action__in=(
                SubscriptionManagementAction.CANCELLATION_SCHEDULED,
                SubscriptionManagementAction.TERMINATED,
            )
        ).first()
        if (
            last_closure
            and last_closure.action == SubscriptionManagementAction.CANCELLATION_SCHEDULED
        ):
            # The subscription has already closed and a replacement may exist.
            return False
    entitlement.save(
        update_fields=("paid_at", "current_period_start", "current_period_end", "updated_at")
    )
    return True


def add_billing_period(value, frequency):
    if frequency == "1W":
        return value + timedelta(weeks=1)
    if frequency == "2W":
        return value + timedelta(weeks=2)
    months = {"1M": 1, "2M": 2, "3M": 3, "6M": 6, "1Y": 12}.get(frequency)
    if months is None:
        raise PaymentGatewayError("Unsupported subscription billing frequency.")
    month_index = value.month - 1 + months
    year = value.year + month_index // 12
    month = month_index % 12 + 1
    day = min(value.day, calendar.monthrange(year, month)[1])
    return value.replace(year=year, month=month, day=day)


def issue_activity_document_safely(entitlement, *, cycle=None):
    try:
        return issue_activity_document(entitlement, cycle=cycle)
    except Exception as exc:
        logger.warning(
            "TOConline document issuance failed after an activity payment",
            extra={
                "entitlement_id": entitlement.pk,
                "cycle_id": getattr(cycle, "pk", None),
                "error_type": type(exc).__name__,
            },
        )
        return None


def _send_cycle_document_email(cycle, *, only_due=False):
    def send():
        current = (
            SubscriptionCycle.objects.select_related(
                "entitlement__customer__user", "entitlement__pet"
            )
            .filter(pk=cycle.pk)
            .first()
        )
        if (
            current is None
            or current.status != SubscriptionCycleStatus.PAID
            or not current.provider_capture_id
            or current.entitlement.offering_mode_snapshot != OfferingMode.SUBSCRIPTION
        ):
            return NotificationDisposition.DISCARD
        if not current.toconline_sale_document_id:
            return NotificationDisposition.WAIT
        entitlement = current.entitlement
        user = entitlement.customer.user
        recipient = notification_recipient(user.email) if user.is_active else None
        if recipient is None:
            return NotificationDisposition.WAIT
        with override(notification_payment_language(entitlement.payment_language)):
            return send_mail(
                _("Your receipt for %(service_name)s is available")
                % {"service_name": entitlement.display_name},
                _(
                    "Hello %(name)s,\n\nYour receipt for %(service_name)s for %(pet_name)s "
                    "is available in your customer area:\n%(documents_url)s"
                )
                % {
                    "name": user.get_full_name() or user.username,
                    "service_name": entitlement.display_name,
                    "pet_name": entitlement.pet.name,
                    "documents_url": f"{settings.PUBLIC_BASE_URL}/activities/my/documents/",
                },
                settings.DEFAULT_FROM_EMAIL,
                [recipient],
                using="default",
            )

    try:
        return deliver_notification(
            cycle,
            ACTIVITY_CYCLE_RECEIPT_EMAIL,
            send,
            sent_at_field="document_notification_sent_at",
            only_due=only_due,
        )
    except Exception as exc:
        logger.warning(
            "Could not send activity document notification",
            extra={"cycle_id": cycle.pk, "error_type": type(exc).__name__},
        )
        return False


def _send_activation_email(entitlement, *, only_due=False):
    def send():
        current = (
            ServiceEntitlement.objects.select_related(
                "customer__user",
                "pet",
                "offering__catalog_offer__catalog_type",
            )
            .filter(pk=entitlement.pk)
            .first()
        )
        if (
            current is None
            or not current.paid_at
            or current.status != EntitlementStatus.ACTIVE
            or current.access_blocked_at
            or (current.current_period_end and current.current_period_end <= timezone.now())
        ):
            return NotificationDisposition.DISCARD
        if current.offering_mode_snapshot == OfferingMode.SUBSCRIPTION:
            paid_cycle = (
                current.subscription_cycles.filter(
                    status=SubscriptionCycleStatus.PAID,
                    provider_capture_id__gt="",
                )
                .exclude(refund_reference__startswith="activity-unexpected-cycle-")
                .order_by("-period_end", "-pk")
                .first()
            )
            if paid_cycle is None or (
                paid_cycle.refund_status == RefundStatus.REFUNDED
                and (
                    paid_cycle.refund_amount_eur is None
                    or paid_cycle.refund_amount_eur >= paid_cycle.amount_eur
                )
            ):
                return NotificationDisposition.DISCARD
        elif current.offering_mode_snapshot in (OfferingMode.ONE_OFF, OfferingMode.PACK):
            refunded = current.refunds.filter(status=RefundStatus.REFUNDED).aggregate(
                total=Sum("amount_eur"),
            )["total"]
            if not current.provider_capture_id or (
                refunded is not None and refunded >= current.total_price_eur
            ):
                return NotificationDisposition.DISCARD
            if (
                current.offering_mode_snapshot == OfferingMode.ONE_OFF
                and current.offering.catalog_offer.catalog_type.workflow == CatalogWorkflow.FLEXIBLE
            ):
                status = (
                    current.fulfilments.filter(source_unit_number=1)
                    .values_list("status", flat=True)
                    .first()
                )
                if status in (None, ServiceFulfilmentStatus.AWAITING_PAYMENT):
                    return NotificationDisposition.WAIT
                if status == ServiceFulfilmentStatus.CANCELLED:
                    return NotificationDisposition.DISCARD
        else:
            return NotificationDisposition.DISCARD
        user = current.customer.user
        recipient = notification_recipient(user.email) if user.is_active else None
        if recipient is None:
            return NotificationDisposition.WAIT
        with override(notification_payment_language(current.payment_language)):
            return send_mail(
                _("%(service_name)s is ready") % {"service_name": current.display_name},
                _(
                    "Hello %(name)s,\n\n"
                    "Your service for %(pet_name)s is active. "
                    "Manage reservations at %(portal_url)s."
                )
                % {
                    "name": user.get_full_name() or user.username,
                    "pet_name": current.pet.name,
                    "portal_url": f"{settings.PUBLIC_BASE_URL}/activities/my/",
                },
                settings.DEFAULT_FROM_EMAIL,
                [recipient],
                using="default",
            )

    try:
        return deliver_notification(
            entitlement,
            ACTIVITY_ACTIVATION_EMAIL,
            send,
            sent_at_field="confirmation_sent_at",
            only_due=only_due,
        )
    except Exception as exc:
        logger.warning(
            "Could not send activity activation email",
            extra={"entitlement_id": entitlement.pk, "error_type": type(exc).__name__},
        )
        return False


def _event_defaults(entitlement, payload):
    return {
        "entitlement": entitlement,
        "event_type": str(payload.get("type") or ""),
        "provider_event_id": str(payload.get("id") or ""),
        "provider_status": str(payload.get("status") or ""),
    }


def _request_unexpected_subscription_refund(cycle, *, client):
    from activities.services.subscriptions import request_subscription_cycle_refund

    try:
        request_subscription_cycle_refund(
            cycle,
            amount=cycle.amount_eur,
            actor=None,
            reason="Automatic refund for an unexpected subscription payment",
            client=client,
        )
    except PaymentGatewayError:
        logger.exception(
            "Could not request an automatic refund for an unexpected subscription payment",
            extra={"entitlement_id": cycle.entitlement_id, "cycle_id": cycle.pk},
        )


def _send_unexpected_subscription_payment_email(entitlement, cycle, *, only_due=False):
    if cycle.entitlement_id != entitlement.pk:
        return False

    def send():
        current = (
            SubscriptionCycle.objects.select_related("entitlement__customer__user")
            .filter(
                pk=cycle.pk,
            )
            .first()
        )
        if (
            current is None
            or current.status != SubscriptionCycleStatus.PAID
            or not current.provider_capture_id
            or current.entitlement.offering_mode_snapshot != OfferingMode.SUBSCRIPTION
            or current.refund_reference != f"activity-unexpected-cycle-{current.pk}"
        ):
            return NotificationDisposition.DISCARD
        purchase = current.entitlement
        user = purchase.customer.user
        recipient = notification_recipient(user.email) if user.is_active else None
        if recipient is None:
            return NotificationDisposition.WAIT
        with override(notification_payment_language(purchase.payment_language)):
            if current.refund_status == RefundStatus.REFUNDED:
                refund_message = _("The refund was confirmed.")
            elif current.refund_requires_manual_retry:
                refund_message = _(
                    "Our team is reviewing the refund. No action is required from you."
                )
            elif current.refund_status == RefundStatus.FAILED:
                refund_message = _(
                    "We detected the unexpected charge and our team will retry the refund. "
                    "No action is required from you."
                )
            elif current.refund_status == RefundStatus.PENDING:
                refund_message = _(
                    "An automatic refund was requested. No action is required from you."
                )
            else:
                refund_message = _("The refund requires administrator attention.")
            return send_mail(
                _("Unexpected payment for %(service_name)s")
                % {"service_name": purchase.display_name},
                _(
                    "Hello %(name)s,\n\n"
                    "We received a payment for %(service_name)s after the subscription "
                    "was no longer accepting renewals. %(refund_message)s\n\n"
                    "You can review your documents at %(documents_url)s"
                )
                % {
                    "name": user.get_full_name() or user.username,
                    "service_name": purchase.display_name,
                    "refund_message": refund_message,
                    "documents_url": f"{settings.PUBLIC_BASE_URL}/activities/my/documents/",
                },
                settings.DEFAULT_FROM_EMAIL,
                [recipient],
                using="default",
            )

    try:
        return deliver_notification(
            cycle, UNEXPECTED_ACTIVITY_PAYMENT_EMAIL, send, only_due=only_due
        )
    except Exception as exc:
        logger.warning(
            "Could not send unexpected subscription payment email",
            extra={"cycle_id": cycle.pk, "error_type": type(exc).__name__},
        )
        return False


def _notification_fingerprint(payload):
    serialized = json.dumps(
        {
            "id": payload.get("id"),
            "key": payload.get("key"),
            "type": payload.get("type"),
            "status": payload.get("status"),
            "date": payload.get("date"),
        },
        sort_keys=True,
        separators=(",", ":"),
    )
    return hashlib.sha256(serialized.encode()).hexdigest()


def _amount(value):
    from decimal import Decimal, InvalidOperation

    try:
        amount = Decimal(str(value))
        if not amount.is_finite():
            raise InvalidOperation
        return amount
    except (InvalidOperation, TypeError) as exc:
        raise PaymentGatewayError("The activity payment amount is invalid.") from exc
