import logging
from collections import defaultdict
from dataclasses import dataclass
from datetime import date, time, timedelta
from decimal import ROUND_DOWN, Decimal
from hmac import compare_digest

from django.conf import settings
from django.db import models, transaction
from django.db.models import Q
from django.utils import timezone
from django.utils.translation import gettext as _

from accounts.models import CustomerProfile
from activities.models import OfferingMode
from catalog.models import AddOnAvailability, CatalogOffer, CatalogWorkflow
from discounts.models import DiscountSource
from hotel.models import (
    CONFIRMED_BOOKING_STATUSES,
    Booking,
    BookingEvent,
    BookingEventType,
    BookingService,
    BookingStatus,
    BookingStay,
    CatalogItem,
    PaymentAttempt,
    PaymentStatus,
    ServiceSchedulePreference,
)
from hotel.services.billing_identity import snapshot_billing_customer
from hotel.services.checkout_prices import booking_checkout_total_error, hotel_catalog_prices
from hotel.services.payment_lifecycle import booking_sale_attempts, booking_sale_requires_review
from hotel.services.payments import (
    EasypayClient,
    PaymentGatewayError,
)
from hotel.services.refunds import (
    refundable_booking_balance,
    request_booking_refund,
    retry_booking_refund_request,
)
from pets.models import Pet

logger = logging.getLogger(__name__)


class BookingValidationError(ValueError):
    pass


class BookingOfferUnavailable(BookingValidationError):
    pass


class BookingCapacityUnavailable(BookingValidationError):
    pass


@dataclass(frozen=True)
class BookingReview:
    stay: CatalogOffer
    pets: tuple
    pets_services: dict
    pricing: dict
    start_date: date
    end_date: date
    duration: int


@dataclass(frozen=True)
class BookingCancellationResult:
    refund_requested: bool
    refund_error: str = ""
    payment_under_review: bool = False


@dataclass(frozen=True)
class BookingCancellationQuote:
    payment_id: int | None
    policy_percentage: Decimal
    captured: Decimal
    previously_reserved: Decimal
    amount: Decimal
    requires_review: bool
    payment_under_review: bool = False


def quote_booking_cancellation(booking, *, lock=False):
    payments = booking_sale_attempts(booking, require_capture=False, match_amount=False).exclude(
        status=PaymentStatus.DISPUTED
    )
    if lock:
        payments = payments.select_for_update()
    captured_payments = list(payments[:2])
    percentage = booking.refund_percentage
    zero = Decimal("0.00")
    if booking_sale_requires_review(booking):
        return BookingCancellationQuote(
            None,
            percentage * 100,
            zero,
            zero,
            zero,
            requires_review=True,
            payment_under_review=True,
        )
    if not captured_payments:
        return BookingCancellationQuote(None, percentage * 100, zero, zero, zero, False)
    payment = captured_payments[0]
    prior = payment.amount_eur - refundable_booking_balance(payment)
    expected = (payment.amount_eur * percentage).quantize(Decimal("0.01"), rounding=ROUND_DOWN)
    needs_review = (
        len(captured_payments) > 1
        or payment.amount_eur != booking.total_price_eur
        or (
            expected > prior
            and (
                prior > zero
                or payment.status != PaymentStatus.PAID
                or not payment.provider_capture_id
            )
        )
    )
    amount = expected if not needs_review and prior == zero else zero
    return BookingCancellationQuote(
        payment.pk, percentage * 100, payment.amount_eur, prior, amount, needs_review
    )


def available_stays():
    return (
        _available_catalog_offers()
        .filter(catalog_type__workflow=CatalogWorkflow.DATE_RANGE)
        .order_by(*CatalogOffer._meta.ordering, "pk")
    )


def available_extras(stay_offer):
    """Return reusable offers explicitly enabled for this accommodation."""

    availability = AddOnAvailability.objects.filter(
        add_on_id=models.OuterRef("pk"),
        target_type_id=stay_offer.catalog_type_id,
        is_active=True,
    ).filter(Q(target_level__isnull=True) | Q(target_level_id=stay_offer.level_id))
    return _available_catalog_offers().filter(
        models.Exists(availability),
        catalog_type__workflow=CatalogWorkflow.FLEXIBLE,
        activity_offering__mode=OfferingMode.ONE_OFF,
        activity_offering__is_published=True,
    )


def _available_catalog_offers():
    return (
        CatalogOffer.objects.available()
        .filter(is_public=True)
        .filter(hotel_catalog_prices())
        .select_related("catalog_item", "catalog_type", "level")
    )


def build_booking_review(customer, booking_data):
    start_date, end_date, duration = _validated_dates(booking_data)
    stay = _available_offer(
        booking_data.get("offer_id"),
        workflow=CatalogWorkflow.DATE_RANGE,
    )
    pets = tuple(
        Pet.objects.select_related("species").filter(
            id__in=booking_data.get("pet_ids", ()),
            owner=customer,
            deleted_at__isnull=True,
        )
    )
    requested_pet_ids = {str(value) for value in booking_data.get("pet_ids", ())}
    if not pets or {str(pet.pk) for pet in pets} != requested_pet_ids:
        raise BookingValidationError(_("One or more selected pets are unavailable."))
    ensure_pets_have_no_overlapping_stays((pet.pk, start_date, end_date) for pet in pets)

    requested_services = booking_data.get("pets_services", {})
    service_ids = {
        str(service_id) for services in requested_services.values() for service_id in services
    }
    services = {
        str(service.pk): service for service in available_extras(stay).filter(pk__in=service_ids)
    }
    if set(services) != service_ids:
        raise BookingValidationError(_("One or more selected services are unavailable."))

    pets_services = {}
    pricing_services = {}
    grand_total = stay.catalog_item.unit_price_eur * duration * len(pets)

    for pet in pets:
        pet_key = str(pet.pk)
        pet_services = []
        for service_id, raw_selection in requested_services.get(pet_key, {}).items():
            selection = _validated_service_selection(
                raw_selection,
                start_date=start_date,
                end_date=end_date,
            )
            quantity = selection["quantity"]
            if quantity < 1 or quantity > duration:
                raise BookingValidationError(
                    _("Service quantities must fit within the booking duration.")
                )
            service = services[str(service_id)]
            total_price = service.catalog_item.unit_price_eur * quantity
            pet_services.append(
                {
                    "service": service,
                    "quantity": quantity,
                    "unit_price": service.catalog_item.unit_price_eur,
                    "total_price": total_price,
                    "schedule_preference": selection["schedule_preference"],
                    "preferred_date": selection["preferred_date"],
                    "preferred_time": selection["preferred_time"],
                }
            )

            aggregate = pricing_services.setdefault(
                str(service.pk),
                {"service": service, "quantity": 0, "total_price": Decimal("0")},
            )
            aggregate["quantity"] += quantity
            aggregate["total_price"] += total_price
            grand_total += total_price

        pets_services[pet_key] = {"pet": pet, "services": pet_services}

    return BookingReview(
        stay=stay,
        pets=pets,
        pets_services=pets_services,
        pricing={
            "stay": {
                "unit_price": stay.catalog_item.unit_price_eur,
                "total_price": stay.catalog_item.unit_price_eur * duration * len(pets),
            },
            "services": pricing_services,
            "grand_total": grand_total,
        },
        start_date=start_date,
        end_date=end_date,
        duration=duration,
    )


@transaction.atomic
def create_booking(
    customer,
    booking_data,
    *,
    notes="",
    actor=None,
    promotion_code="",
    intent_token=None,
    reviewed_revision=None,
):
    # Checkout for other services also locks the dog before referencing its owner.
    _lock_booking_pets(booking_data.get("pet_ids", ()), customer_id=customer.pk)
    if intent_token is not None:
        CustomerProfile.objects.select_for_update().get(pk=customer.pk)
        existing = Booking.objects.filter(intent_token=intent_token).first()
        if existing:
            if existing.customer_id != customer.pk or existing.created_by_id != getattr(
                actor, "pk", None
            ):
                raise BookingValidationError(_("This booking form has expired."))
            return existing

    review = build_booking_review(customer, booking_data)
    offer_ids = {review.stay.pk} | {
        row["service"].pk
        for selection in review.pets_services.values()
        for row in selection["services"]
    }
    catalog_items = list(
        CatalogOffer.objects.select_for_update()
        .filter(pk__in=offer_ids)
        .order_by("pk")
        .values_list("catalog_item_id", flat=True)
    )
    list(CatalogItem.objects.select_for_update().filter(pk__in=catalog_items).order_by("pk"))
    review = build_booking_review(customer, booking_data)
    locked_offer = review.stay
    from hotel.services.pricing import preview_booking_promotion

    quote = (
        preview_booking_promotion(review, customer=customer, code=promotion_code, lock=True)
        if promotion_code
        else None
    )
    if not getattr(actor, "is_staff", False):
        error = booking_checkout_total_error(
            quote.total_amount_eur if quote else review.pricing["grand_total"],
            complimentary=bool(quote and quote.discount_amount_eur > 0),
        )
        if error:
            raise BookingValidationError(error)

    billing_snapshot = {}
    if reviewed_revision is not None:
        from hotel.services.checkout_review import booking_review_revision

        billing_snapshot = snapshot_billing_customer(customer.pk)
        if not compare_digest(
            reviewed_revision, booking_review_revision(review, quote, billing=billing_snapshot)
        ):
            raise BookingValidationError(
                _("The price or terms changed. Review the updated booking before continuing.")
            )
    ensure_stay_capacity_available(
        locked_offer,
        start_date=review.start_date,
        end_date=review.end_date,
        requested_dogs=len(review.pets),
    )
    booking_fields = {
        "customer": customer,
        "created_by": actor,
        "notes": notes,
        "billing_customer_snapshot": billing_snapshot,
        "refund_percentage_snapshot": Decimal(str(settings.HOTEL_REFUND_PERCENTAGE)),
    }
    if intent_token is None:
        booking = Booking.objects.create(**booking_fields)
    else:
        booking, created = Booking.objects.get_or_create(
            intent_token=intent_token, defaults=booking_fields
        )
        if not created:
            if booking.customer_id != customer.pk or booking.created_by_id != getattr(
                actor, "pk", None
            ):
                raise BookingValidationError(_("This booking form has expired."))
            return booking

    for pet in review.pets:
        fiscal_item = locked_offer.catalog_item
        stay = BookingStay(
            booking=booking,
            pet=pet,
            catalog_item=fiscal_item,
            catalog_offer=locked_offer,
            catalog_type_reference=locked_offer.catalog_type_id,
            catalog_type_name_snapshot=locked_offer.catalog_type.name,
            catalog_level_reference=locked_offer.level_id,
            catalog_level_name_snapshot=(locked_offer.level.name if locked_offer.level_id else ""),
            toconline_item_id=fiscal_item.toconline_id or "",
            toconline_item_type=fiscal_item.toconline_type,
            item_code_snapshot=fiscal_item.item_code,
            tax_code_snapshot=fiscal_item.tax_code,
            item_name_snapshot=locked_offer.name,
            unit_price_eur_snapshot=fiscal_item.unit_price_eur,
            currency_snapshot=fiscal_item.currency.upper(),
            start_date=review.start_date,
            end_date=review.end_date,
        )
        stay.full_clean()
        stay.save()

        for service_data in review.pets_services[str(pet.pk)]["services"]:
            service_offer = service_data["service"]
            service_item = service_offer.catalog_item
            booking_service = BookingService(
                stay=stay,
                pet=pet,
                catalog_item=service_item,
                catalog_offer=service_offer,
                catalog_type_reference=service_offer.catalog_type_id,
                catalog_type_name_snapshot=service_offer.catalog_type.name,
                catalog_level_reference=service_offer.level_id,
                catalog_level_name_snapshot=(
                    service_offer.level.name if service_offer.level_id else ""
                ),
                toconline_item_id=service_item.toconline_id or "",
                toconline_item_type=service_item.toconline_type,
                item_code_snapshot=service_item.item_code,
                tax_code_snapshot=service_item.tax_code,
                item_name_snapshot=service_offer.name,
                unit_price_eur_snapshot=service_item.unit_price_eur,
                currency_snapshot=service_item.currency.upper(),
                quantity=service_data["quantity"],
                schedule_preference=service_data["schedule_preference"],
                preferred_date=service_data["preferred_date"],
                preferred_time=service_data["preferred_time"],
            )
            booking_service.full_clean()
            booking_service.save()
    BookingEvent.objects.create(
        booking=booking,
        event_type=BookingEventType.CREATED,
        actor=actor,
    )
    if promotion_code:
        from hotel.services.pricing import apply_promotion_to_booking

        final_quote = apply_promotion_to_booking(booking, promotion_code, actor=actor)
        if reviewed_revision is not None and not compare_digest(
            reviewed_revision,
            booking_review_revision(review, final_quote, billing=billing_snapshot),
        ):
            raise BookingValidationError(
                _("The discount changed. Review the updated booking before continuing.")
            )
    else:
        from hotel.services.invoicing import (
            FiscalSettlementPrecisionError,
            validate_booking_fiscal_lines,
        )

        try:
            validate_booking_fiscal_lines(booking)
        except FiscalSettlementPrecisionError as exc:
            raise BookingValidationError(str(exc)) from exc
    if reviewed_revision is not None:
        from hotel.services.checkout_review import booking_payment_revision

        booking.refresh_from_db()
        booking.reviewed_payment_revision = booking_payment_revision(
            booking, booking.total_price_eur
        )
    return booking


def cancel_booking(
    booking,
    *,
    payment_client=None,
    actor=None,
    enforce_customer_policy=True,
    reviewed_revision=None,
):
    from hotel.services.payment_lifecycle import release_unpaid_booking_promotion

    payment_client = payment_client or EasypayClient()
    if booking.status in {BookingStatus.CANCELLED, BookingStatus.PAYMENT_DISPUTED}:
        raise BookingValidationError(_("This booking cannot be cancelled in its current state."))
    if enforce_customer_policy and not booking.can_cancel:
        raise BookingValidationError(
            _("This booking can no longer be cancelled under the current policy.")
        )

    refund = None
    pending_link = None
    with transaction.atomic():
        locked_booking = Booking.objects.select_for_update().get(pk=booking.pk)
        if locked_booking.status in {BookingStatus.CANCELLED, BookingStatus.PAYMENT_DISPUTED}:
            raise BookingValidationError(
                _("This booking cannot be cancelled in its current state.")
            )
        if enforce_customer_policy and not locked_booking.can_cancel:
            raise BookingValidationError(
                _("This booking can no longer be cancelled under the current policy.")
            )
        quote = quote_booking_cancellation(locked_booking, lock=True)
        if reviewed_revision is not None:
            from hotel.services.checkout_review import booking_cancellation_revision

            if not compare_digest(
                reviewed_revision, booking_cancellation_revision(locked_booking, quote)
            ):
                raise BookingValidationError(
                    _("The payment or refund changed. Review the cancellation before continuing.")
                )
        if quote.amount > 0:
            refund = request_booking_refund(
                locked_booking.payment_attempts.get(pk=quote.payment_id),
                amount=quote.amount,
                actor=actor,
                reason=str(_("Booking cancellation under the configured refund policy.")),
                request_token=f"cancellation:{locked_booking.pk}",
                defer_submission=True,
                client=payment_client,
            )
        locked_booking.status = BookingStatus.CANCELLED
        locked_booking.save(update_fields=("status", "updated_at"))
        BookingEvent.objects.create(
            booking=locked_booking,
            event_type=BookingEventType.CANCELLED,
            actor=actor,
        )
        if quote.payment_id is None and not quote.payment_under_review:
            pending_link = locked_booking.payment_attempts.filter(
                status__in=(PaymentStatus.PENDING, PaymentStatus.FAILED),
                provider_link_id__gt="",
                provider_payment_id="",
            ).first()
            if pending_link:
                pending_link.status = PaymentStatus.CANCELLED
                pending_link.save(update_fields=("status", "updated_at"))
        release_unpaid_booking_promotion(locked_booking)

    refund_requested = False
    refund_error = str(_("The refund requires financial review.")) if quote.requires_review else ""
    if refund is not None:
        try:
            retry_booking_refund_request(refund, actor=actor, client=payment_client)
            refund_requested = True
        except PaymentGatewayError as exc:
            refund_error = str(exc)
            logger.exception(
                "Easypay refund request failed after booking cancellation",
                extra={"booking_id": booking.pk, "payment_id": refund.payment_attempt_id},
            )
    if pending_link:
        from hotel.services.payments import refresh_payment_attempt

        try:
            refresh_payment_attempt(pending_link, client=payment_client)
        except PaymentGatewayError as exc:
            refund_error = str(exc)
            logger.exception(
                "Could not disable Easypay link after booking cancellation",
                extra={"booking_id": booking.pk, "payment_id": pending_link.pk},
            )

    booking.refresh_from_db()
    return BookingCancellationResult(
        refund_requested=refund_requested,
        refund_error=refund_error,
        payment_under_review=quote.payment_under_review,
    )


def _available_offer(offer_id, *, workflow):
    try:
        return _available_catalog_offers().get(
            pk=offer_id,
            catalog_type__workflow=workflow,
        )
    except (CatalogOffer.DoesNotExist, TypeError, ValueError) as exc:
        raise BookingOfferUnavailable(_("The selected catalog offer is unavailable.")) from exc


def _validated_service_selection(raw_selection, *, start_date, end_date):
    if not isinstance(raw_selection, dict):
        raise BookingValidationError(_("The selected service details are invalid."))
    try:
        quantity = int(raw_selection.get("quantity", 0))
    except (TypeError, ValueError) as exc:
        raise BookingValidationError(_("The selected service quantity is invalid.")) from exc
    preference = str(
        raw_selection.get("schedule_preference") or ServiceSchedulePreference.UNSCHEDULED
    )
    if preference not in ServiceSchedulePreference.values:
        raise BookingValidationError(_("The selected scheduling preference is invalid."))
    try:
        preferred_date = (
            date.fromisoformat(str(raw_selection["preferred_date"]))
            if raw_selection.get("preferred_date")
            else None
        )
        preferred_time = (
            time.fromisoformat(str(raw_selection["preferred_time"]))
            if raw_selection.get("preferred_time")
            else None
        )
    except (TypeError, ValueError) as exc:
        raise BookingValidationError(_("The preferred service date or time is invalid.")) from exc

    if quantity < 1:
        raise BookingValidationError(_("Service quantity must be at least one."))
    if quantity > (end_date - start_date).days:
        raise BookingValidationError(_("Service quantities must fit within the booking duration."))
    if (
        preference
        in {
            ServiceSchedulePreference.DATE,
            ServiceSchedulePreference.DATE_TIME,
        }
        and preferred_date is None
    ):
        raise BookingValidationError(_("The selected service requires a preferred date."))
    if preference == ServiceSchedulePreference.DATE_TIME and preferred_time is None:
        raise BookingValidationError(_("The selected service requires a preferred time."))
    if preference != ServiceSchedulePreference.DATE_TIME and preferred_time is not None:
        raise BookingValidationError(_("A time is only allowed with a date and time preference."))
    if preference == ServiceSchedulePreference.UNSCHEDULED and preferred_date is not None:
        raise BookingValidationError(_("A date is not allowed without a date preference."))
    if preferred_date and not start_date <= preferred_date < end_date:
        raise BookingValidationError(
            _("The preferred service date must be before check-out and within the stay.")
        )
    return {
        "quantity": quantity,
        "schedule_preference": preference,
        "preferred_date": preferred_date,
        "preferred_time": preferred_time,
    }


def ensure_stay_capacity_available(
    offer,
    *,
    start_date,
    end_date,
    requested_dogs,
    exclude_booking_id=None,
):
    """Check every night; authoritative booking callers must hold the offer row lock."""
    _ensure_offer_capacity_available(
        offer, [(start_date, end_date, requested_dogs)], exclude_booking_id=exclude_booking_id
    )


def ensure_booking_capacity_available(booking):
    """Lock dogs and offers before allowing a booking to occupy the requested nights."""
    stays_by_offer = defaultdict(list)
    requested_stays = list(
        booking.stays.values_list("pet_id", "start_date", "end_date", "catalog_offer_id")
    )
    _lock_booking_pets(pet_id for pet_id, _, _, _ in requested_stays)
    ensure_pets_have_no_overlapping_stays(
        ((pet_id, start, end) for pet_id, start, end, _ in requested_stays),
        exclude_booking_id=booking.pk,
    )
    for _pet_id, start, end, offer_id in requested_stays:
        stays_by_offer[offer_id].append((start, end, 1))

    offers = CatalogOffer.objects.select_for_update().filter(pk__in=stays_by_offer).order_by("pk")
    for offer in offers:
        _ensure_offer_capacity_available(
            offer, stays_by_offer[offer.pk], exclude_booking_id=booking.pk
        )


def _lock_booking_pets(pet_ids, *, customer_id=None):
    pets = Pet.objects.select_for_update().order_by("pk")
    if customer_id is not None:
        pets = pets.filter(owner_id=customer_id)
    list(pets.filter(pk__in=set(pet_ids)).values_list("pk", flat=True))


def _occupying_booking_stays():
    now = timezone.now()
    hold_started_at = now - timedelta(hours=settings.EASYPAY_PAYMENT_LINK_TTL_HOURS)
    holding_payment = PaymentAttempt.objects.filter(
        booking_id=models.OuterRef("booking_id"),
        status=PaymentStatus.PENDING,
        expires_at__gt=now,
    )
    return BookingStay.objects.filter(
        Q(booking__status__in=CONFIRMED_BOOKING_STATUSES)
        | Q(
            booking__status=BookingStatus.PENDING,
            booking__created_at__gte=hold_started_at,
        )
        | Q(
            models.Exists(holding_payment),
            booking__status=BookingStatus.PENDING,
        )
    )


def ensure_pets_have_no_overlapping_stays(requested_stays, *, exclude_booking_id=None):
    pets_by_dates = defaultdict(set)
    for pet_id, start, end in requested_stays:
        pets_by_dates[start, end].add(pet_id)
    if not pets_by_dates:
        return
    overlap = Q()
    for (start, end), pets in pets_by_dates.items():
        overlap |= Q(pet_id__in=pets, start_date__lt=end, end_date__gt=start)
    overlapping_stays = _occupying_booking_stays().filter(overlap)
    if exclude_booking_id is not None:
        overlapping_stays = overlapping_stays.exclude(booking_id=exclude_booking_id)
    if overlapping_stays.exists():
        raise BookingValidationError(
            _("One of the selected dogs already has a booking for these nights.")
        )


def _ensure_offer_capacity_available(offer, requested_stays, *, exclude_booking_id):
    capacity = offer.effective_capacity
    if not capacity:
        raise BookingValidationError(_("This accommodation has no capacity configured."))
    start_date = min(start for start, _, _ in requested_stays)
    end_date = max(end for _, end, _ in requested_stays)
    stays = _occupying_booking_stays().filter(
        catalog_offer=offer,
        start_date__lt=end_date,
        end_date__gt=start_date,
    )
    if exclude_booking_id:
        stays = stays.exclude(booking_id=exclude_booking_id)

    occupied_changes = defaultdict(int)
    requested_changes = defaultdict(int)
    for requested_start, requested_end, dogs in requested_stays:
        requested_changes[requested_start] += dogs
        requested_changes[requested_end] -= dogs

    # Each stay represents one dog. The payment subquery makes every stay count once.
    for existing_start, existing_end in stays.values_list("start_date", "end_date"):
        overlap_start = max(existing_start, start_date)
        overlap_end = min(existing_end, end_date)
        occupied_changes[overlap_start] += 1
        occupied_changes[overlap_end] -= 1

    occupied = 0
    requested = 0
    for service_date in sorted(occupied_changes.keys() | requested_changes.keys()):
        occupied += occupied_changes[service_date]
        requested += requested_changes[service_date]
        if requested and occupied + requested > capacity:
            raise BookingCapacityUnavailable(
                _("This accommodation is full for one or more selected nights.")
            )


@transaction.atomic
def reschedule_booking(booking, *, start_date, end_date, actor, expected_revision=None):
    """Move the stay ranges and preferences while reconfirming exact appointments."""
    from hotel.services.checkout_review import booking_reschedule_revision

    locked_booking = Booking.objects.select_for_update().get(pk=booking.pk)
    if locked_booking.status in {BookingStatus.CANCELLED, BookingStatus.PAYMENT_DISPUTED}:
        raise BookingValidationError(_("This booking can no longer be changed."))
    if actor is None or (not actor.is_staff and locked_booking.customer.user_id != actor.pk):
        raise BookingValidationError(_("This booking can no longer be changed."))
    if booking_sale_requires_review(locked_booking):
        raise BookingValidationError(
            _("The booking cannot be changed while its payment is under review.")
        )

    stays = list(locked_booking.stays.prefetch_related("services").order_by("pk"))
    if not stays:
        raise BookingValidationError(_("This booking has no accommodation to move."))
    if expected_revision is not None and not compare_digest(
        expected_revision, booking_reschedule_revision(locked_booking, actor, stays=stays)
    ):
        raise BookingValidationError(
            _("This booking changed while you were editing. Reload it to review the current dates.")
        )

    original_start = min(stay.start_date for stay in stays)
    original_end = max(stay.end_date for stay in stays)
    today = timezone.localdate()
    if not actor.is_staff and (original_start - today).days < 7:
        raise BookingValidationError(
            _("Changes or cancellations must be made at least 7 days before the start date.")
        )
    if type(start_date) is not date or type(end_date) is not date:
        raise BookingValidationError(_("The booking dates are invalid."))
    if end_date <= start_date:
        raise BookingValidationError(_("Check-out must be after check-in."))
    if (end_date - start_date) != (original_end - original_start):
        raise BookingValidationError(_("The original length of stay must be preserved."))
    if start_date == original_start:
        return locked_booking
    if start_date < today:
        raise BookingValidationError(_("The check-in date cannot be in the past."))

    day_delta = start_date - original_start
    moved_stays = [(stay, stay.start_date + day_delta, stay.end_date + day_delta) for stay in stays]
    _validate_rescheduled_promotion_dates(locked_booking, moved_stays)
    _lock_booking_pets(stay.pet_id for stay in stays)
    ensure_pets_have_no_overlapping_stays(
        ((stay.pet_id, start, end) for stay, start, end in moved_stays),
        exclude_booking_id=locked_booking.pk,
    )
    stays_by_offer = defaultdict(list)
    for stay, start, end in moved_stays:
        stays_by_offer[stay.catalog_offer_id].append((start, end, 1))
    locked_offers = (
        CatalogOffer.objects.select_for_update().filter(pk__in=stays_by_offer).order_by("pk")
    )
    for offer in locked_offers:
        _ensure_offer_capacity_available(
            offer, stays_by_offer[offer.pk], exclude_booking_id=locked_booking.pk
        )

    from activities.services.fulfilments import reset_booking_fulfilments_after_reschedule

    try:
        for stay, start, end in moved_stays:
            stay.start_date = start
            stay.end_date = end
            stay.full_clean()
            stay.save(update_fields=("start_date", "end_date"))
            for service in stay.services.all():
                update_fields = []
                if service.preferred_date:
                    service.preferred_date += day_delta
                    update_fields.append("preferred_date")
                if service.scheduled_time:
                    service.scheduled_time = None
                    update_fields.append("scheduled_time")
                if update_fields:
                    service.full_clean()
                    service.save(update_fields=tuple(update_fields))

        cleared_appointments = reset_booking_fulfilments_after_reschedule(
            locked_booking,
            day_delta=day_delta,
            actor=actor,
        )
    except OverflowError as exc:
        raise BookingValidationError(_("The new dates are outside the supported range.")) from exc

    locked_booking.save(update_fields=("updated_at",))
    BookingEvent.objects.create(
        booking=locked_booking,
        event_type=BookingEventType.RESCHEDULED,
        actor=actor,
        details={
            "original_start": original_start.isoformat(),
            "original_end": original_end.isoformat(),
            "new_start": start_date.isoformat(),
            "new_end": end_date.isoformat(),
            "cleared_confirmed_service_appointments": cleared_appointments,
        },
    )
    return locked_booking


def booking_promotion_service_dates(booking):
    if booking.discount_source != DiscountSource.PROMOTION:
        return None, None
    recorded = (
        booking.events.filter(
            event_type=BookingEventType.PRICE_ADJUSTED,
            details__promotion_service_dates__promotion_code=booking.promotion_code_snapshot,
        )
        .order_by("-pk")
        .values_list("details", flat=True)
        .first()
    )
    if not recorded:
        return None, None
    limits = recorded["promotion_service_dates"]
    starts_on = date.fromisoformat(limits["starts_on"]) if limits["starts_on"] else None
    ends_on = date.fromisoformat(limits["ends_on"]) if limits["ends_on"] else None
    return starts_on, ends_on


def _validate_rescheduled_promotion_dates(booking, moved_stays):
    starts_on, ends_on = booking_promotion_service_dates(booking)
    if starts_on is None and ends_on is None:
        return
    for stay, start, end in moved_stays:
        discounted = stay.discount_amount_eur_snapshot > 0 or any(
            service.discount_amount_eur_snapshot > 0 for service in stay.services.all()
        )
        if discounted and (
            (starts_on and start < starts_on) or (ends_on and end - timedelta(days=1) > ends_on)
        ):
            raise BookingValidationError(
                _("Choose dates within the original promotion period to keep this booking price.")
            )


def _validated_dates(booking_data):
    try:
        start_date = date.fromisoformat(str(booking_data["start_date"]))
        end_date = date.fromisoformat(str(booking_data["end_date"]))
    except (KeyError, TypeError, ValueError) as exc:
        raise BookingValidationError(_("The booking dates are invalid.")) from exc

    if start_date < timezone.localdate():
        raise BookingValidationError(_("The check-in date cannot be in the past."))
    if end_date <= start_date:
        raise BookingValidationError(_("Check-out must be after check-in."))
    return start_date, end_date, (end_date - start_date).days
