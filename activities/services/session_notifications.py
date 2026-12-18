import logging
from functools import partial

from django.core.mail import EmailMessage, mailers
from django.core.mail.backends.smtp import EmailBackend as SMTPEmailBackend
from django.db import transaction
from django.utils import timezone
from django.utils.dateparse import parse_datetime
from django.utils.translation import gettext as _
from django.utils.translation import override

from activities.models import ActivityReservation, ActivitySessionEvent, ReservationStatus
from olhocao.notifications import (
    NotificationDisposition,
    deliver_notification,
    notification_recipient,
    queue_notification,
)
from olhocao.payment_language import notification_payment_language

logger = logging.getLogger(__name__)
SESSION_NOTICE_PREFIX = "activity-session-reservation:"
IMMEDIATE_SMTP_TIMEOUT = 3


def queue_session_notices(event, reservation_ids):
    names = [f"{SESSION_NOTICE_PREFIX}{reservation_id}" for reservation_id in reservation_ids]
    for name in names:
        queue_notification(event, name)
    if len(names) == 1:
        transaction.on_commit(partial(send_session_notice, event, names[0]), using=event._state.db)


def send_session_notice(event, name, *, only_due=False):
    def send():
        current = (
            ActivitySessionEvent.objects.using(event._state.db)
            .select_related("session")
            .get(pk=event.pk)
        )
        reservation = _notice_reservation(current, name)
        if reservation is None:
            return NotificationDisposition.DISCARD
        entitlement = reservation.entitlement
        user = entitlement.customer.user
        if (
            not user.is_active
            or reservation.pet.deleted_at
            or reservation.pet.owner_id != entitlement.customer_id
        ):
            return NotificationDisposition.DISCARD
        address = notification_recipient(user.email)
        if address is None:
            return NotificationDisposition.WAIT
        with override(notification_payment_language(entitlement.payment_language)):
            message = _notice_message(current, reservation, user, address)
            mailer = mailers.default
            if not only_due and isinstance(mailer, SMTPEmailBackend):
                mailer.timeout = min(
                    mailer.timeout or IMMEDIATE_SMTP_TIMEOUT, IMMEDIATE_SMTP_TIMEOUT
                )
            return mailer.send_messages([message])

    try:
        return deliver_notification(event, name, send, only_due=only_due)
    except Exception as exc:
        logger.warning(
            "Could not send activity session notice",
            extra={"session_event_id": event.pk, "error_type": type(exc).__name__},
        )
        return False


def _notice_reservation(event, name):
    key = name.removeprefix(SESSION_NOTICE_PREFIX)
    if not name.startswith(SESSION_NOTICE_PREFIX) or not key.isascii() or not key.isdecimal():
        return None
    reservation_id = int(key)
    if not 0 < reservation_id < 2**63:
        return None

    session = event.session
    if event.action == "cancelled" and session.is_cancelled:
        status = ReservationStatus.CANCELLED
    elif (
        event.action == "updated"
        and event.details.get("schedule_changed")
        and not session.is_cancelled
        and session.starts_at > timezone.now()
        and session.starts_at == parse_datetime(event.details["starts_at"])
        and session.ends_at == parse_datetime(event.details["ends_at"])
        and not session.events.filter(
            action="updated", details__schedule_changed=True, pk__gt=event.pk
        ).exists()
    ):
        status = ReservationStatus.BOOKED
    else:
        return None
    return (
        ActivityReservation.objects.using(event._state.db)
        .select_related("entitlement__customer__user", "pet")
        .filter(pk=reservation_id, session=session, status=status)
        .first()
    )


def _notice_message(event, reservation, user, address):
    details = event.details
    fields = {
        "name": user.get_full_name() or user.username,
        "title": details["title"],
        "pet": reservation.pet.name,
    }
    starts_at = parse_datetime(details["starts_at"])
    if event.action == "cancelled":
        subject = _("Session cancelled: %(title)s")
        body = _(
            "Hello %(name)s,\n\n"
            "The session %(title)s on %(date)s for %(pet)s was cancelled.\n"
            "Reason: %(reason)s\n\n"
            "Any applicable pack credit was returned automatically. "
            "Please sign in to choose another available date."
        )
        fields.update(
            date=timezone.localtime(starts_at).strftime("%d/%m/%Y %H:%M"), reason=details["reason"]
        )
    else:
        subject = _("Session rescheduled: %(title)s")
        body = _(
            "Hello %(name)s,\n\n"
            "The session %(title)s for %(pet)s was rescheduled.\n"
            "Previous schedule: %(previous_period)s\n"
            "New schedule: %(new_period)s\n\n"
            "Your reservation remains confirmed. Please contact us if the new "
            "schedule is not suitable."
        )
        previous = details["previous_schedule"]
        fields.update(
            previous_period=_format_session_period(
                parse_datetime(previous["starts_at"]), parse_datetime(previous["ends_at"])
            ),
            new_period=_format_session_period(starts_at, parse_datetime(details["ends_at"])),
        )
    return EmailMessage(subject % fields, body % fields, to=[address])


def _format_session_period(starts_at, ends_at):
    local_start = timezone.localtime(starts_at)
    local_end = timezone.localtime(ends_at)
    if local_start.date() == local_end.date():
        return _("%(date)s, %(start)s–%(end)s") % {
            "date": local_start.strftime("%d/%m/%Y"),
            "start": local_start.strftime("%H:%M"),
            "end": local_end.strftime("%H:%M"),
        }
    return _("%(start)s to %(end)s") % {
        "start": local_start.strftime("%d/%m/%Y %H:%M"),
        "end": local_end.strftime("%d/%m/%Y %H:%M"),
    }
