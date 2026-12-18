from collections import Counter, defaultdict
from dataclasses import dataclass
from datetime import timedelta

from django.db.models import Count, Exists, IntegerField, OuterRef, Prefetch, Q, Sum, Value
from django.db.models.functions import Coalesce
from django.urls import reverse

from activities.models import (
    RESERVED_PLACE_STATUSES,
    ActivitySession,
    OfferingMode,
    Trainer,
    WeeklyUsageAdjustment,
)
from activities.services.calendar import matching_operational_closures, national_holiday_closure
from activities.services.reservation_schedule import (
    occupied_activity_reservations,
    subscription_uses_available,
    subscription_week_start,
    weekly_usage_reservations,
)
from catalog.models import CatalogWorkflow


def with_credit_balance(queryset):
    return queryset.annotate(
        credit_balance_value=Coalesce(
            Sum("credit_entries__delta"), Value(0), output_field=IntegerField()
        )
    )


def partition_customer_plans(entitlements, customer):
    active, other = [], []
    for entitlement in entitlements:
        if (
            entitlement.has_access
            and entitlement.pet.owner_id == customer.pk
            and entitlement.pet.deleted_at is None
        ):
            active.append(entitlement)
            if entitlement.offering.catalog_offer.catalog_type.is_scheduled:
                entitlement.booking_url = reverse(
                    "activities:session_list", query={"entitlement": entitlement.pk}
                )
        else:
            other.append(entitlement)
    return active, other


def active_trainer_prefetch(lookup="trainers"):
    return Prefetch(
        lookup, queryset=Trainer.objects.filter(is_active=True), to_attr="active_trainers"
    )


def sessions_with_booking_details():
    return (
        ActivitySession.objects.select_related("catalog_type")
        .prefetch_related("eligible_levels", active_trainer_prefetch())
        .annotate(
            reserved_places_value=Count(
                "reservations", filter=Q(reservations__status__in=RESERVED_PLACE_STATUSES)
            ),
            has_operational_closure=Exists(
                matching_operational_closures(
                    OuterRef("catalog_type_id"), OuterRef("starts_at"), OuterRef("ends_at")
                )
            ),
        )
        .order_by("starts_at", "pk")
    )


@dataclass(frozen=True)
class SessionAvailability:
    state: str
    compatible_plans: tuple
    options: tuple = ()


def _session_is_closed(session):
    return session.catalog_type.workflow != CatalogWorkflow.DATE_RANGE and (
        session.has_operational_closure
        or national_holiday_closure(session.catalog_type, session.starts_at, session.ends_at)
    )


def _booked_dog_times(sessions, entitlements):
    occupied = defaultdict(list)
    bookings = occupied_activity_reservations(
        pet_ids={entitlement.pet_id for entitlement in entitlements},
        starts_at=min(session.starts_at for session in sessions),
        ends_at=max(session.ends_at for session in sessions),
    ).order_by()
    for pet_id, type_id, customer_id, starts_at, ends_at in bookings.values_list(
        "pet_id",
        "session__catalog_type_id",
        "entitlement__customer_id",
        "session__starts_at",
        "session__ends_at",
    ):
        occupied[pet_id, type_id].append((starts_at, ends_at, customer_id))
    return occupied


def _weekly_usage(sessions, entitlements):
    usage, adjustments = Counter(), Counter()
    subscriptions = [
        entitlement.pk
        for entitlement in entitlements
        if entitlement.offering_mode_snapshot == OfferingMode.SUBSCRIPTION
    ]
    if subscriptions:
        first_week = subscription_week_start(min(session.starts_at for session in sessions))
        last_week = subscription_week_start(max(session.starts_at for session in sessions))
        reservations = weekly_usage_reservations(
            entitlement_ids=subscriptions,
            starts_at=first_week,
            ends_at=last_week + timedelta(days=7),
        ).order_by()
        for entitlement_id, starts_at in reservations.values_list(
            "entitlement_id", "session__starts_at"
        ):
            usage[entitlement_id, subscription_week_start(starts_at).date()] += 1
        overrides = WeeklyUsageAdjustment.objects.filter(
            entitlement_id__in=subscriptions,
            week_start__range=(first_week.date(), last_week.date()),
        ).order_by()
        for entitlement_id, week, extra in overrides.values_list(
            "entitlement_id", "week_start", "extra_uses"
        ):
            adjustments[entitlement_id, week] += extra
    return usage, adjustments


def _plan_time_state(entitlement, session, occupied, weekly_usage, adjustments):
    if (
        entitlement.current_period_start and session.starts_at < entitlement.current_period_start
    ) or (entitlement.current_period_end and session.starts_at >= entitlement.current_period_end):
        return "outside_period"
    overlap_owners = {
        customer_id
        for starts_at, ends_at, customer_id in occupied[entitlement.pet_id, session.catalog_type_id]
        if starts_at < session.ends_at and ends_at > session.starts_at
    }
    if overlap_owners:
        if overlap_owners == {entitlement.customer_id}:
            return "booked"
        return "unavailable"
    if entitlement.offering_mode_snapshot == OfferingMode.SUBSCRIPTION:
        key = entitlement.pk, subscription_week_start(session.starts_at).date()
        if not subscription_uses_available(entitlement, weekly_usage[key], adjustments[key]):
            return "weekly_limit"
    return "available"


def session_availability(sessions, entitlements, *, now):
    """Evaluate scheduled times in batches, leaving final checks to the locked booking."""
    by_type = defaultdict(list)
    for entitlement in entitlements:
        if entitlement.has_access:
            by_type[entitlement.catalog_type_reference].append(entitlement)
    if not by_type:
        return {}
    sessions = list(sessions)
    if not sessions:
        return {}
    entitlements = [entitlement for options in by_type.values() for entitlement in options]
    occupied = _booked_dog_times(sessions, entitlements)
    weekly_usage, adjustments = _weekly_usage(sessions, entitlements)
    availability = {}
    for session in sessions:
        eligible_levels = {level.pk for level in session.eligible_levels.all()}
        compatible = tuple(
            entitlement
            for entitlement in by_type[session.catalog_type_id]
            if not eligible_levels or entitlement.catalog_level_reference in eligible_levels
        )
        if not compatible:
            continue
        state = (
            "past" if session.starts_at <= now else "unavailable" if session.is_cancelled else ""
        )
        if state:
            availability[session] = SessionAvailability(state, compatible)
            continue
        by_state = defaultdict(list)
        for entitlement in compatible:
            state = _plan_time_state(entitlement, session, occupied, weekly_usage, adjustments)
            by_state[state].append(entitlement)
        options = tuple(by_state["available"])
        if options and _session_is_closed(session):
            state, options = "closed", ()
        elif options and not session.available_places:
            state, options = "full", ()
        else:
            state = next(
                key
                for key in ("available", "booked", "weekly_limit", "unavailable", "outside_period")
                if by_state[key]
            )
        availability[session] = SessionAvailability(state, compatible, options)
    return availability


def booking_options(sessions, entitlements, *, now):
    return {
        session: list(result.options)
        for session, result in session_availability(sessions, entitlements, now=now).items()
        if result.options
    }


def upcoming_booking_options(entitlements, *, now):
    eligible = [entitlement for entitlement in entitlements if entitlement.has_access]
    sessions = sessions_with_booking_details().filter(
        catalog_type_id__in={entitlement.catalog_type_reference for entitlement in eligible},
        starts_at__gt=now,
        is_cancelled=False,
    )
    return booking_options(sessions, eligible, now=now)
