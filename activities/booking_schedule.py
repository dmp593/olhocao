from calendar import Calendar, monthrange
from collections import defaultdict
from datetime import date, datetime, time, timedelta
from hashlib import sha256
from unicodedata import normalize

from django.urls import reverse
from django.utils import timezone
from django.utils.translation import gettext_lazy as _

from activities.services.calendar import matching_operational_closures, national_holiday_closure

DAY_MESSAGES = {
    "available": _("Bookable times available."),
    "past": _("The times on this day have already passed."),
    "outside_period": _("This date is outside the period covered by your plan."),
    "no_session": _("There are no sessions scheduled for this day."),
    "trainer_unavailable": _("There are no sessions for this trainer on this day."),
    "full": _("The sessions on this day are full."),
    "closed": _("Bookings are closed for the scheduled times on this day."),
    "booked": _("Your dog already has a reservation that conflicts with a time on this day."),
    "weekly_limit": _("Your plan's weekly limit is reached for this day."),
    "unavailable": _("There are no bookable times on this day."),
}


def schedule_url(
    *, entitlement=None, group=None, date=None, month=None, trainer=None, session=None
):
    query = {
        key: value
        for key, value in {
            "entitlement": entitlement,
            "group": group,
            "month": month.strftime("%Y-%m") if month else None,
            "date": date,
            "trainer": trainer,
        }.items()
        if value is not None
    }
    if session is not None:
        return reverse("activities:reserve", args=(session,), query=query)
    return reverse("activities:session_list", query=query)


def schedule_pk(value):
    if value and len(value) <= 19 and value.isascii() and value.isdecimal():
        pk = int(value)
        if 0 < pk < 2**63:
            return pk
    return None


def activity_group_key(session):
    title = normalize("NFC", " ".join(session.title.split()).casefold())
    return sha256(f"{session.catalog_type_id}:{title}".encode()).hexdigest()[:24]


def booking_horizon(entitlements):
    ends = [entitlement.current_period_end for entitlement in entitlements]
    if not ends or any(end is None for end in ends):
        return None
    return timezone.localdate(max(ends) - timedelta(microseconds=1))


def start_of_day(day):
    return datetime.combine(day, time.min, tzinfo=timezone.get_current_timezone())


def end_of_day(day):
    if day == date.max:
        return datetime.combine(day, time.max, tzinfo=timezone.get_current_timezone())
    return start_of_day(day + timedelta(days=1))


def _shift_month(month, offset):
    year, index = divmod(month.year * 12 + month.month - 1 + offset, 12)
    if 1 <= year <= 9999:
        return date(year, index + 1, 1)
    return None


def _requested_date(value):
    if value:
        try:
            result = date.fromisoformat(value)
        except ValueError:
            return None
        if result.isoformat() == value:
            return result
    return None


def _month_end(month):
    return month.replace(day=monthrange(month.year, month.month)[1])


def _day_state(day, today, plans, all_slots, filtered_slots, trainer_id, catalog_type, closures):
    if day < today:
        return "past"
    starts_at, ends_at = start_of_day(day), end_of_day(day)
    if not any(
        (not plan.current_period_start or plan.current_period_start < ends_at)
        and (not plan.current_period_end or plan.current_period_end > starts_at)
        for plan in plans
    ):
        return "outside_period"
    states = {availability.state for _, availability in filtered_slots}
    for state in ("available", "booked", "closed", "full", "weekly_limit", "unavailable"):
        if state in states:
            return state
    if "outside_period" in states:
        return "outside_period"
    if national_holiday_closure(catalog_type, starts_at, ends_at) or any(
        closure.starts_at <= starts_at and closure.ends_at >= ends_at for closure in closures
    ):
        return "closed"
    if trainer_id and all_slots and not filtered_slots:
        return "trainer_unavailable"
    return "past" if states else "no_session"


def group_calendar(slots, query, *, entitlement_id, key, today):
    """Keep the displayed month stable while dates, trainers and capacity change."""
    compatible_plans = {
        plan for availability in slots.values() for plan in availability.compatible_plans
    }
    horizon = booking_horizon(compatible_plans)
    earliest_month = today.replace(day=1)
    latest_month = horizon.replace(day=1) if horizon else None
    requested_day = _requested_date(query.get("date"))
    requested_month = _requested_date(f"{query['month']}-01") if query.get("month") else None
    first_available_day = next(
        (
            timezone.localdate(session.starts_at)
            for session, value in slots.items()
            if value.options
        ),
        today,
    )
    month = requested_month or (requested_day or first_available_day).replace(day=1)
    month = max(earliest_month, month)
    if latest_month:
        month = min(latest_month, month)
    last_day = _month_end(month)
    previous_month, next_month = _shift_month(month, -1), _shift_month(month, 1)

    def filter_url(
        *, day=None, trainer=None, display_month=month, session=None, plan=entitlement_id
    ):
        return schedule_url(
            entitlement=plan,
            group=key,
            date=day,
            month=display_month,
            trainer=trainer,
            session=session,
        )

    trainer_id = schedule_pk(query.get("trainer"))
    trainers_by_id = {}
    slots_by_date, trainer_slots_by_date, bookable_slots_by_date = (
        defaultdict(list),
        defaultdict(list),
        defaultdict(list),
    )
    has_an_unassigned_slot = False
    selected_trainer = None
    for session, availability in slots.items():
        day = timezone.localdate(session.starts_at)
        trainers = {trainer.pk: trainer for trainer in session.active_trainers}
        slots_by_date[day].append((session, availability))
        if trainer_id is None or trainer_id in trainers:
            trainer_slots_by_date[day].append((session, availability))
            if availability.options:
                bookable_slots_by_date[day].append(session)
        if trainer_id in trainers:
            selected_trainer = trainers[trainer_id]
        if availability.options:
            trainers_by_id.update(trainers)
            has_an_unassigned_slot |= not trainers

    available_days = [day for day in bookable_slots_by_date if month <= day <= last_day]
    explicit_day = requested_day if requested_day and month <= requested_day <= last_day else None
    selected_day = explicit_day
    if selected_day is None and available_days:
        selected_day = available_days[0]
    if selected_trainer:
        trainers_by_id.setdefault(selected_trainer.pk, selected_trainer)
    trainers = [
        {
            "id": trainer.pk,
            "name": trainer.name,
            "url": filter_url(day=explicit_day, trainer=trainer.pk),
            "selected": trainer.pk == trainer_id,
        }
        for trainer in sorted(
            trainers_by_id.values(), key=lambda trainer: (trainer.name.casefold(), trainer.pk)
        )
    ]
    catalog_type = next(iter(slots)).catalog_type
    closures = list(
        matching_operational_closures(
            catalog_type.pk, start_of_day(month), end_of_day(last_day)
        ).distinct()
    )

    calendar_weeks = []
    selected_day_message = ""
    for week in Calendar().monthdayscalendar(month.year, month.month):
        cells = []
        for day_number in week:
            if day_number == 0:
                cells.append(None)
                continue
            day = month.replace(day=day_number)
            state = _day_state(
                day,
                today,
                compatible_plans,
                slots_by_date[day],
                trainer_slots_by_date[day],
                trainer_id,
                catalog_type,
                closures,
            )
            cells.append(
                {
                    "date": day,
                    "in_month": True,
                    "available": state == "available",
                    "selected": day == selected_day,
                    "today": day == today,
                    "url": filter_url(day=day, trainer=trainer_id),
                    "state": state,
                    "message": DAY_MESSAGES[state],
                }
            )
            if day == selected_day and state != "available":
                selected_day_message = DAY_MESSAGES[state]
        calendar_weeks.append(cells)

    selected_sessions = bookable_slots_by_date.get(selected_day, ())
    for session in selected_sessions:
        eligible = slots[session].options
        session.booking_url = filter_url(
            day=selected_day,
            trainer=trainer_id,
            session=session.pk,
            plan=eligible[0].pk if len(eligible) == 1 else entitlement_id,
        )
    later_day = next(
        (day for day in bookable_slots_by_date if day > (explicit_day or last_day)), None
    )
    next_available_url = (
        filter_url(day=later_day, trainer=trainer_id, display_month=later_day.replace(day=1))
        if later_day and not selected_sessions
        else ""
    )
    calendar_end_message = ""
    if not available_days and not later_day:
        calendar_end_message = (
            _("There are no more bookable times before your plan expires.")
            if horizon
            else _("There are no more bookable times published yet.")
        )
    return {
        "calendar_month": month,
        "calendar_weeks": calendar_weeks,
        "calendar_month_has_available": bool(available_days),
        "calendar_only": selected_day is None,
        "calendar_horizon_date": horizon,
        "calendar_last_available_day": max(bookable_slots_by_date, default=None),
        "calendar_end_message": calendar_end_message,
        "previous_month_url": (
            filter_url(trainer=trainer_id, display_month=previous_month)
            if previous_month and previous_month >= earliest_month
            else ""
        ),
        "next_month_url": (
            filter_url(trainer=trainer_id, display_month=next_month)
            if next_month and (latest_month is None or next_month <= latest_month)
            else ""
        ),
        "next_available_url": next_available_url,
        "next_available_date": later_day if next_available_url else None,
        "trainers": trainers,
        "trainer_filter_active": trainer_id is not None,
        "show_trainer_filter": (
            trainer_id is not None or len(trainers) > 1 or bool(trainers and has_an_unassigned_slot)
        ),
        "selected_trainer": next((trainer for trainer in trainers if trainer["selected"]), None),
        "selected_date": selected_day,
        "selected_day_message": selected_day_message,
        "sessions": selected_sessions,
        "all_trainers_url": filter_url(day=explicit_day),
    }
