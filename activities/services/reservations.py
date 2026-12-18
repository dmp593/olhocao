from datetime import timedelta

from django.core.exceptions import ValidationError
from django.db import transaction
from django.db.models import Prefetch
from django.utils import timezone
from django.utils.dateparse import parse_datetime
from django.utils.translation import gettext as _

from activities.models import (
    RESERVED_PLACE_STATUSES,
    ActivityReservation,
    ActivityReservationEvent,
    ActivitySession,
    ActivitySessionEvent,
    CreditLedgerEntry,
    EntitlementStatus,
    LedgerReason,
    OfferingMode,
    ReservationStatus,
    ServiceEntitlement,
    SubscriptionCycle,
    SubscriptionCycleStatus,
    SubscriptionManagementAction,
    SubscriptionManagementEvent,
)
from activities.services.calendar import closure_reason
from activities.services.reservation_schedule import (
    overlapping_activity_reservations,
    subscription_week_available,
)
from activities.services.session_notifications import queue_session_notices
from pets.models import Pet


class ActivityReservationError(ValidationError):
    pass


HOLD_ACTIONS = (
    SubscriptionManagementAction.ACCESS_BLOCKED,
    SubscriptionManagementAction.ACCESS_RESTORED,
    SubscriptionManagementAction.PAYMENT_DISPUTED,
)


def reserve_session(*, entitlement, session, actor, notes=""):
    with transaction.atomic():
        locked_session = ActivitySession.objects.select_for_update().get(pk=session.pk)
        pet = Pet.objects.select_for_update().get(pk=entitlement.pet_id)
        locked_entitlement = ServiceEntitlement.objects.select_for_update().get(pk=entitlement.pk)
        if (
            locked_entitlement.pet_id != pet.pk
            or pet.owner_id != locked_entitlement.customer_id
            or (not actor.is_staff and locked_entitlement.customer.user_id != actor.pk)
        ):
            raise ActivityReservationError(_("This session is no longer available."))
        if locked_entitlement.access_blocked_at:
            raise ActivityReservationError(
                _("This service is not active or has no remaining credit.")
            )

        existing = (
            ActivityReservation.objects.filter(
                session=locked_session,
                pet_id=locked_entitlement.pet_id,
                status__in=RESERVED_PLACE_STATUSES,
            )
            .select_related("entitlement")
            .first()
        )
        if existing:
            if existing.entitlement_id == locked_entitlement.pk:
                return existing
            if existing.entitlement.customer_id == locked_entitlement.customer_id:
                raise ActivityReservationError(
                    _("This dog already has a reservation for this session.")
                )
            raise ActivityReservationError(_("This session is no longer available."))

        if pet.deleted_at:
            raise ActivityReservationError(_("This session is no longer available."))
        _validate_reservation(locked_entitlement, locked_session)
        reservation = ActivityReservation(
            session=locked_session,
            entitlement=locked_entitlement,
            pet_id=locked_entitlement.pet_id,
            notes=notes,
            created_by=actor,
        )
        reservation.full_clean()
        reservation.save()
        ActivityReservationEvent.objects.create(
            reservation=reservation,
            actor=actor,
            from_status="",
            to_status=ReservationStatus.BOOKED,
        )
        if locked_entitlement.offering_mode_snapshot in {
            OfferingMode.ONE_OFF,
            OfferingMode.PACK,
        }:
            CreditLedgerEntry.objects.create(
                entitlement=locked_entitlement,
                delta=-1,
                reason=LedgerReason.RESERVATION,
                idempotency_key=f"activity-reservation-{reservation.pk}",
                note=locked_session.title,
                created_by=actor,
            )
        return reservation


def reservation_cancellation_deadline(session, entitlement):
    return session.starts_at - timedelta(hours=entitlement.cancellation_notice_hours_snapshot)


def can_return_cancelled_reservation_credit(entitlement):
    if (
        entitlement.status == EntitlementStatus.CANCELLED
        or entitlement.offering_mode_snapshot
        not in {
            OfferingMode.ONE_OFF,
            OfferingMode.PACK,
        }
    ):
        return False
    if not entitlement.access_blocked_at:
        return True
    latest_hold = entitlement.management_events.filter(
        action__in=(
            SubscriptionManagementAction.ACCESS_BLOCKED,
            SubscriptionManagementAction.PAYMENT_DISPUTED,
        )
    ).first()
    return bool(
        latest_hold
        and latest_hold.action == SubscriptionManagementAction.ACCESS_BLOCKED
        and not latest_hold.details.get("purchase_refund_id")
    )


def cancel_reservation(
    reservation,
    *,
    actor,
    override_policy=False,
    reason="",
):
    """Return the reservation and whether credit was returned, or None for a no-op."""
    with transaction.atomic():
        # Refund revocation locks the entitlement before any of its reservations.
        session = ActivitySession.objects.select_for_update().get(pk=reservation.session_id)
        entitlement = ServiceEntitlement.objects.select_for_update().get(
            pk=reservation.entitlement_id
        )
        locked = ActivityReservation.objects.select_for_update().get(pk=reservation.pk)
        if locked.status != ReservationStatus.BOOKED:
            return locked, None
        now = timezone.now()
        if session.starts_at <= now:
            raise ActivityReservationError(_("A session that has started cannot be cancelled."))

        deadline = reservation_cancellation_deadline(session, entitlement)
        if override_policy and not str(reason).strip():
            raise ActivityReservationError(_("A reason is required to override the policy."))
        policy_honoured = now <= deadline or override_policy
        locked.status = (
            ReservationStatus.CANCELLED if policy_honoured else ReservationStatus.LATE_CANCELLED
        )
        locked.cancelled_at = now
        locked.cancellation_reason = str(reason).strip()
        locked.cancellation_policy_overridden = override_policy
        locked.save(
            update_fields=(
                "status",
                "cancelled_at",
                "cancellation_reason",
                "cancellation_policy_overridden",
            )
        )
        ActivityReservationEvent.objects.create(
            reservation=locked,
            actor=actor,
            from_status=ReservationStatus.BOOKED,
            to_status=locked.status,
            note=locked.cancellation_reason,
        )
        credit_returned = False
        if policy_honoured and can_return_cancelled_reservation_credit(entitlement):
            _credit_entry, credit_returned = CreditLedgerEntry.objects.get_or_create(
                idempotency_key=f"activity-cancellation-{locked.pk}",
                defaults={
                    "entitlement": entitlement,
                    "delta": 1,
                    "reason": LedgerReason.CANCELLATION,
                    "note": session.title,
                    "created_by": actor,
                },
            )
        return locked, credit_returned


def cancel_activity_session(session, *, actor, reason):
    """Cancel one future session and release every affected reservation."""

    reason = str(reason or "").strip()
    if not reason:
        raise ActivityReservationError(_("A reason is required to cancel the session."))

    with transaction.atomic():
        locked_session = ActivitySession.objects.select_for_update().get(pk=session.pk)
        if locked_session.is_cancelled:
            return locked_session, 0
        if locked_session.starts_at <= timezone.now():
            raise ActivityReservationError(_("A session that has started cannot be cancelled."))

        reservations = list(
            ActivityReservation.objects.filter(
                session=locked_session, status=ReservationStatus.BOOKED
            ).order_by("entitlement_id", "pk")
        )
        credits_returned = 0
        cancelled_reservations = []
        for reservation in reservations:
            _cancelled_reservation, credit_returned = cancel_reservation(
                reservation,
                actor=actor,
                override_policy=True,
                reason=reason,
            )
            if credit_returned is None:
                continue
            cancelled_reservations.append(reservation)
            if credit_returned:
                credits_returned += 1

        locked_session.is_cancelled = True
        locked_session.save(update_fields=("is_cancelled", "updated_at"))
        event = ActivitySessionEvent.objects.create(
            session=locked_session,
            action="cancelled",
            actor=actor,
            details={
                "title": locked_session.title,
                "starts_at": locked_session.starts_at.isoformat(),
                "reason": reason,
                "reservations_cancelled": len(cancelled_reservations),
                "pack_credits_returned": credits_returned,
            },
        )
        queue_session_notices(event, (reservation.pk for reservation in cancelled_reservations))
        return locked_session, len(cancelled_reservations)


def _attendance_cycles():
    return SubscriptionCycle.objects.filter(
        status__in=(SubscriptionCycleStatus.PAID, SubscriptionCycleStatus.DISPUTED),
        period_start__isnull=False,
    ).exclude(refund_reference__startswith="activity-unexpected-cycle-")


def reservation_attendance_prefetches():
    """Load the events and billing windows used by the attendance checks for a roster."""
    return (
        Prefetch(
            "entitlement__management_events",
            queryset=SubscriptionManagementEvent.objects.filter(
                action__in=(
                    *HOLD_ACTIONS,
                    SubscriptionManagementAction.TERMINATED,
                    SubscriptionManagementAction.SUSPENDED,
                    SubscriptionManagementAction.RESUME_SCHEDULED,
                )
            ).only("entitlement_id", "action", "created_at", "details"),
            to_attr="attendance_events",
        ),
        Prefetch(
            "entitlement__subscription_cycles",
            queryset=_attendance_cycles().only("entitlement_id", "period_start"),
            to_attr="attendance_cycles",
        ),
    )


def _latest_attendance_event(entitlement, *, actions, through=None, after=None):
    events = getattr(entitlement, "attendance_events", None)
    if events is not None:
        return next(
            (
                event
                for event in events
                if event.action in actions
                and (through is None or event.created_at <= through)
                and (after is None or event.created_at > after)
            ),
            None,
        )
    queryset = entitlement.management_events.filter(action__in=actions)
    if through is not None:
        queryset = queryset.filter(created_at__lte=through)
    if after is not None:
        queryset = queryset.filter(created_at__gt=after)
    return queryset.first()


def _subscription_resumed_in_time(entitlement, resume_at, starts_at):
    cycles = getattr(entitlement, "attendance_cycles", None)
    if cycles is not None:
        return any(resume_at <= cycle.period_start <= starts_at for cycle in cycles)
    return (
        _attendance_cycles()
        .filter(entitlement=entitlement, period_start__gte=resume_at, period_start__lte=starts_at)
        .exists()
    )


def reservation_access_warning(entitlement, starts_at, *, check_history=False, for_staff=False):
    """Assess access for the reserved session independently of the remaining pack credit."""
    if entitlement.status in {EntitlementStatus.CANCELLED, EntitlementStatus.EXPIRED}:
        cutoff = entitlement.current_period_end or entitlement.cancelled_at
        if check_history and entitlement.status == EntitlementStatus.CANCELLED:
            confirmed_termination = _latest_attendance_event(
                entitlement, actions=(SubscriptionManagementAction.TERMINATED,)
            )
            if confirmed_termination:
                cutoff = confirmed_termination.created_at
        if not cutoff or cutoff <= starts_at:
            return _("This reservation is linked to a service that has ended.")

    held = entitlement.access_blocked_at and entitlement.access_blocked_at <= starts_at
    previous_hold = None
    if (check_history and not held) or (held and for_staff):
        previous_hold = _latest_attendance_event(
            entitlement, actions=HOLD_ACTIONS, through=starts_at
        )
        held = held or (
            previous_hold and previous_hold.action != SubscriptionManagementAction.ACCESS_RESTORED
        )
    if held:
        if (
            for_staff
            and previous_hold
            and previous_hold.action == SubscriptionManagementAction.PAYMENT_DISPUTED
        ):
            return _("A payment dispute blocks attendance for this reservation.")
        return _("This reservation is on hold. Contact the team before attending.")
    if entitlement.status == EntitlementStatus.SUSPENDED and (
        not entitlement.suspended_at or entitlement.suspended_at <= starts_at
    ):
        return _("This reservation is on hold while the subscription is suspended.")
    if check_history and entitlement.offering_mode_snapshot == OfferingMode.SUBSCRIPTION:
        suspended = _latest_attendance_event(
            entitlement, actions=(SubscriptionManagementAction.SUSPENDED,), through=starts_at
        )
        if suspended:
            resume = _latest_attendance_event(
                entitlement,
                actions=(SubscriptionManagementAction.RESUME_SCHEDULED,),
                after=suspended.created_at,
                through=starts_at,
            )
            resume_at = parse_datetime(resume.details.get("resume_at", "")) if resume else None
            if not resume_at or not _subscription_resumed_in_time(
                entitlement, resume_at, starts_at
            ):
                return _("This reservation was on hold when the session started.")
    return ""


@transaction.atomic
def set_reservation_attendance(reservation, *, status, actor, note=""):
    """Record or correct attendance without bypassing time and capacity rules."""

    allowed_statuses = {
        ReservationStatus.BOOKED,
        ReservationStatus.ATTENDED,
        ReservationStatus.NO_SHOW,
    }
    if status not in allowed_statuses:
        raise ActivityReservationError(_("That reservation status change is not allowed."))

    session = ActivitySession.objects.select_for_update().get(pk=reservation.session_id)
    entitlement = ServiceEntitlement.objects.select_for_update().get(pk=reservation.entitlement_id)
    locked = ActivityReservation.objects.select_for_update().get(pk=reservation.pk)
    if locked.status in {
        ReservationStatus.CANCELLED,
        ReservationStatus.LATE_CANCELLED,
    }:
        raise ActivityReservationError(_("A cancelled reservation cannot be reopened."))
    if locked.status == status:
        return locked

    now = timezone.now()
    if status in {ReservationStatus.ATTENDED, ReservationStatus.BOOKED}:
        warning = reservation_access_warning(entitlement, session.starts_at, check_history=True)
        if warning:
            raise ActivityReservationError(warning)
    if status in {ReservationStatus.ATTENDED, ReservationStatus.NO_SHOW}:
        if session.starts_at > now:
            raise ActivityReservationError(
                _("Attendance can only be recorded after the session starts.")
            )
    elif status == ReservationStatus.BOOKED:
        if session.ends_at <= now:
            raise ActivityReservationError(
                _("A finished session cannot be restored to an upcoming reservation.")
            )
        occupied = (
            session.reservations.filter(status__in=RESERVED_PLACE_STATUSES)
            .exclude(pk=locked.pk)
            .count()
        )
        if occupied >= locked.session.capacity:
            raise ActivityReservationError(_("This session no longer has a free place."))

    previous_status = locked.status
    locked.status = status
    locked.save(update_fields=("status",))
    ActivityReservationEvent.objects.create(
        reservation=locked,
        actor=actor,
        from_status=previous_status,
        to_status=status,
        note=str(note).strip(),
    )
    return locked


def _validate_reservation(entitlement, session):
    now = timezone.now()
    if session.is_cancelled or session.starts_at <= now:
        raise ActivityReservationError(_("This session is no longer available."))
    if not entitlement.has_access:
        raise ActivityReservationError(_("This service is not active or has no remaining credit."))
    if session.catalog_type_id != entitlement.catalog_type_reference:
        raise ActivityReservationError(_("This service does not include that activity."))
    overlaps = overlapping_activity_reservations(
        session, pet_ids=(entitlement.pet_id,), starts_at=session.starts_at, ends_at=session.ends_at
    )
    if overlaps.exclude(entitlement__customer_id=entitlement.customer_id).exists():
        raise ActivityReservationError(_("This session is no longer available."))
    if overlaps.exists():
        raise ActivityReservationError(
            _("This dog already has an overlapping reservation for this activity.")
        )
    if entitlement.current_period_start and session.starts_at < entitlement.current_period_start:
        raise ActivityReservationError(
            _("This session is before the purchased access period starts.")
        )
    if entitlement.current_period_end and session.starts_at >= entitlement.current_period_end:
        raise ActivityReservationError(_("This session is outside the purchased access period."))
    eligible_level_ids = set(session.eligible_levels.values_list("pk", flat=True))
    if eligible_level_ids and entitlement.catalog_level_reference not in eligible_level_ids:
        raise ActivityReservationError(_("This service level cannot book that session."))
    closed_message = closure_reason(session.catalog_type, session.starts_at, session.ends_at)
    if closed_message:
        raise ActivityReservationError(
            _("Reservations are closed for this period: %(reason)s") % {"reason": closed_message}
        )
    if session.reservations.filter(status__in=RESERVED_PLACE_STATUSES).count() >= session.capacity:
        raise ActivityReservationError(_("This session is full."))
    if (
        entitlement.offering_mode_snapshot in {OfferingMode.ONE_OFF, OfferingMode.PACK}
        and entitlement.credit_balance < 1
    ):
        raise ActivityReservationError(_("This pack has no remaining sessions."))
    if entitlement.offering_mode_snapshot == OfferingMode.SUBSCRIPTION and not (
        subscription_week_available(entitlement, session.starts_at)
    ):
        raise ActivityReservationError(_("The weekly limit for this subscription is reached."))


def expire_finished_entitlements():
    """Idempotent maintenance hook used by the daily management command."""
    now = timezone.now()
    cancelled_count = ServiceEntitlement.objects.filter(
        status=EntitlementStatus.CANCEL_AT_PERIOD_END,
        current_period_end__lte=now,
    ).update(status=EntitlementStatus.CANCELLED, updated_at=now)
    past_due_count = ServiceEntitlement.objects.filter(
        offering_mode_snapshot=OfferingMode.SUBSCRIPTION,
        status=EntitlementStatus.ACTIVE,
        current_period_end__lte=now,
    ).update(
        status=EntitlementStatus.PAST_DUE,
        last_payment_error=_("No successful renewal was received before the paid period ended."),
        updated_at=now,
    )
    expired_pack_count = ServiceEntitlement.objects.filter(
        offering_mode_snapshot__in=(OfferingMode.ONE_OFF, OfferingMode.PACK),
        status=EntitlementStatus.ACTIVE,
        current_period_end__lte=now,
    ).update(status=EntitlementStatus.EXPIRED, updated_at=now)
    return cancelled_count + past_due_count + expired_pack_count
