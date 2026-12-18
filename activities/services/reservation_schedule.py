from datetime import timedelta

from django.db.models import Sum
from django.utils import timezone
from django.utils.translation import gettext as _

from activities.models import (
    CONSUMED_WEEKLY_USAGE_STATUSES,
    RESERVED_PLACE_STATUSES,
    ActivityReservation,
    OfferingMode,
    ReservationStatus,
    ServiceEntitlement,
    WeeklyUsageAdjustment,
)
from pets.models import Pet


def overlapping_activity_reservations(session, *, pet_ids, starts_at, ends_at):
    return (
        occupied_activity_reservations(
            pet_ids=pet_ids,
            starts_at=starts_at,
            ends_at=ends_at,
        )
        .filter(session__catalog_type_id=session.catalog_type_id)
        .exclude(session_id=session.pk)
    )


def occupied_activity_reservations(*, pet_ids, starts_at, ends_at):
    return ActivityReservation.objects.filter(
        pet_id__in=pet_ids,
        status__in=RESERVED_PLACE_STATUSES,
        session__is_cancelled=False,
        session__starts_at__lt=ends_at,
        session__ends_at__gt=starts_at,
    )


def subscription_week_start(starts_at):
    day = timezone.localtime(starts_at).replace(hour=0, minute=0, second=0, microsecond=0)
    return day - timedelta(days=day.weekday())


def subscription_week_available(entitlement, starts_at, *, exclude_session_id=None):
    week_start = subscription_week_start(starts_at)
    reservations = weekly_usage_reservations(
        entitlement_ids=(entitlement.pk,),
        starts_at=week_start,
        ends_at=week_start + timedelta(days=7),
    )
    if exclude_session_id is not None:
        reservations = reservations.exclude(session_id=exclude_session_id)
    extra_uses = (
        WeeklyUsageAdjustment.objects.filter(
            entitlement=entitlement, week_start=week_start.date()
        ).aggregate(total=Sum("extra_uses"))["total"]
        or 0
    )
    return subscription_uses_available(entitlement, reservations.count(), extra_uses)


def weekly_usage_reservations(*, entitlement_ids, starts_at, ends_at):
    return ActivityReservation.objects.filter(
        entitlement_id__in=entitlement_ids,
        status__in=CONSUMED_WEEKLY_USAGE_STATUSES,
        session__starts_at__gte=starts_at,
        session__starts_at__lt=ends_at,
    )


def subscription_uses_available(entitlement, used, extra):
    return used < (entitlement.sessions_per_week_snapshot or 0) + extra


def validate_reserved_session_move(session, *, starts_at, ends_at):
    """Validate time changes while holding the session, then its dogs and contracts."""
    reservations = list(
        session.reservations.exclude(status=ReservationStatus.CANCELLED)
        .order_by("pk")
        .values_list("pet_id", "entitlement_id", "status")
    )
    if any(status != ReservationStatus.BOOKED for _, _, status in reservations):
        return _(
            "The session time cannot change after attendance or a late cancellation is recorded."
        )
    if not reservations:
        return ""

    pet_ids = {pet_id for pet_id, _, _ in reservations}
    list(Pet.objects.select_for_update().filter(pk__in=pet_ids).order_by("pk"))
    entitlement_ids = {entitlement_id for _, entitlement_id, _ in reservations}
    entitlements = ServiceEntitlement.objects.select_for_update().filter(pk__in=entitlement_ids)
    new_week = subscription_week_start(starts_at) != subscription_week_start(session.starts_at)
    for entitlement in entitlements.order_by("pk"):
        if (entitlement.current_period_start and starts_at < entitlement.current_period_start) or (
            entitlement.current_period_end and starts_at >= entitlement.current_period_end
        ):
            return _(
                "The new time falls outside the paid access period for an existing reservation."
            )
        if (
            new_week
            and entitlement.offering_mode_snapshot == OfferingMode.SUBSCRIPTION
            and not subscription_week_available(
                entitlement, starts_at, exclude_session_id=session.pk
            )
        ):
            return _(
                "The new time exceeds the weekly subscription limit for an existing reservation."
            )

    if overlapping_activity_reservations(
        session, pet_ids=pet_ids, starts_at=starts_at, ends_at=ends_at
    ).exists():
        return _("The new time overlaps another reservation for a dog booked in this activity.")
    return ""
