from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta

from django.core.exceptions import ValidationError
from django.db import transaction
from django.db.models import OuterRef, Q, Subquery
from django.forms.utils import from_current_timezone
from django.utils import timezone
from django.utils.dateparse import parse_datetime
from django.utils.translation import gettext as _

from activities.models import (
    ActivitySession,
    ActivitySessionEvent,
    OperationalClosure,
    SessionSeries,
    Trainer,
)
from catalog.models import CatalogWorkflow


def _gregorian_easter(year):
    """Return Gregorian Easter Sunday using the Meeus/Jones/Butcher algorithm."""

    a = year % 19
    b = year // 100
    c = year % 100
    d = b // 4
    e = b % 4
    f = (b + 8) // 25
    g = (b - f + 1) // 3
    h = (19 * a + b - d - g + 15) % 30
    i = c // 4
    k = c % 4
    ell = (32 + 2 * e + 2 * i - h - k) % 7
    m = (a + 11 * h + 22 * ell) // 451
    month = (h + ell - 7 * m + 114) // 31
    day = ((h + ell - 7 * m + 114) % 31) + 1
    return date(year, month, day)


def portuguese_national_holidays(year):
    """Return Portugal's mandatory national public holidays for ``year``.

    Carnival and municipal holidays are intentionally excluded because their
    observance is optional and must be recorded as explicit calendar closures.
    """

    easter = _gregorian_easter(year)
    return {
        date(year, 1, 1): _("New Year's Day"),
        easter - timedelta(days=2): _("Good Friday"),
        easter: _("Easter Sunday"),
        date(year, 4, 25): _("Freedom Day"),
        date(year, 5, 1): _("Labour Day"),
        easter + timedelta(days=60): _("Corpus Christi"),
        date(year, 6, 10): _("Portugal Day"),
        date(year, 8, 15): _("Assumption Day"),
        date(year, 10, 5): _("Republic Day"),
        date(year, 11, 1): _("All Saints' Day"),
        date(year, 12, 1): _("Restoration of Independence"),
        date(year, 12, 8): _("Immaculate Conception"),
        date(year, 12, 25): _("Christmas Day"),
    }


def _local_dates_between(starts_at, ends_at):
    first = timezone.localtime(starts_at).date()
    final = timezone.localtime(ends_at - timedelta(microseconds=1)).date()
    for offset in range((final - first).days + 1):
        yield first + timedelta(days=offset)


def national_holiday_closure(catalog_type, starts_at, ends_at):
    if catalog_type.workflow == CatalogWorkflow.DATE_RANGE:
        return None
    if not catalog_type.closes_on_national_holidays:
        return None
    for local_date in _local_dates_between(starts_at, ends_at):
        holiday = portuguese_national_holidays(local_date.year).get(local_date)
        if holiday:
            return holiday
    return None


def manual_closure(catalog_type, starts_at, ends_at):
    if catalog_type.workflow == CatalogWorkflow.DATE_RANGE:
        return None
    return (
        matching_operational_closures(catalog_type.pk, starts_at, ends_at)
        .distinct()
        .order_by("starts_at", "pk")
        .first()
    )


def matching_operational_closures(catalog_type_id, starts_at, ends_at):
    return OperationalClosure.objects.filter(
        Q(all_operational_services=True) | Q(catalog_types=catalog_type_id),
        is_active=True,
        starts_at__lt=ends_at,
        ends_at__gt=starts_at,
    )


def closure_reason(catalog_type, starts_at, ends_at):
    holiday = national_holiday_closure(catalog_type, starts_at, ends_at)
    if holiday:
        return str(holiday)
    closure = manual_closure(catalog_type, starts_at, ends_at)
    if closure:
        return closure.customer_message or closure.name
    return ""


def is_closed(catalog_type, starts_at, ends_at):
    return bool(closure_reason(catalog_type, starts_at, ends_at))


@dataclass(frozen=True)
class MaterializationResult:
    created: int = 0
    existing: int = 0
    skipped_closed: int = 0
    trainer_conflicts: int = 0


def _weekly_boundary(day, local_time, field):
    try:
        local_value = from_current_timezone(datetime.combine(day, local_time))
        return local_value.astimezone(UTC)
    except ValidationError as exc:
        raise ValidationError({field: exc}) from exc
    except OverflowError as exc:
        raise ValidationError({field: _("Enter a valid date/time.")}) from exc


def _weekday_offsets(starts_on, weekdays):
    return sorted({(weekday - starts_on.isoweekday()) % 7 for weekday in weekdays})


def _occurrence_count(starts_on, ends_on, weekdays):
    days = (ends_on - starts_on).days + 1
    return sum(
        (days - offset + 6) // 7
        for offset in _weekday_offsets(starts_on, weekdays)
        if offset < days
    )


def weekly_schedule_size(starts_on, ends_on, weekdays):
    """Count planned slots before closures, and flag occurrences beyond the first year."""

    count = _occurrence_count(starts_on, ends_on, weekdays)
    if ends_on.year <= starts_on.year:
        return count, False
    try:
        anniversary = starts_on.replace(year=starts_on.year + 1)
    except ValueError:
        anniversary = starts_on.replace(year=starts_on.year + 1, day=28)
    first_year = _occurrence_count(starts_on, anniversary - timedelta(days=1), weekdays)
    return count, count > first_year


def weekly_session_ranges(starts_on, ends_on, weekdays, starts_at_time, ends_at_time):
    """Yield the selected local occurrences with unambiguous UTC boundaries."""

    days = (ends_on - starts_on).days + 1
    offsets = _weekday_offsets(starts_on, weekdays)
    for week in range(0, days, 7):
        for offset in offsets:
            if week + offset >= days:
                return
            day = starts_on + timedelta(days=week + offset)
            starts_at = _weekly_boundary(day, starts_at_time, "starts_at_time")
            ends_at = _weekly_boundary(day, ends_at_time, "ends_at_time")
            if ends_at <= starts_at:
                raise ValidationError({"ends_at_time": _("End time must be after start time.")})
            yield starts_at, ends_at


def validate_weekly_session_times(starts_on, ends_on, weekdays, starts_at_time, ends_at_time):
    for _occurrence in weekly_session_ranges(
        starts_on, ends_on, weekdays, starts_at_time, ends_at_time
    ):
        pass


def trainers_have_conflict(
    trainers,
    starts_at,
    ends_at,
    *,
    exclude_session_id=None,
    current=False,
):
    """Return whether any selected trainer already has an overlapping session."""

    trainer_ids = [trainer.pk for trainer in trainers]
    if not trainer_ids:
        return False
    sessions = ActivitySession.objects.filter(
        is_cancelled=False,
        trainers__in=trainer_ids,
        starts_at__lt=ends_at,
        ends_at__gt=starts_at,
    )
    if exclude_session_id:
        sessions = sessions.exclude(pk=exclude_session_id)
    if current:
        sessions = sessions.select_for_update()
    return sessions.exists()


def lock_session_trainers(trainer_ids):
    return tuple(Trainer.objects.select_for_update().filter(pk__in=trainer_ids).order_by("pk"))


def _occupied_series_dates(series):
    first_previous_start = (
        ActivitySessionEvent.objects.filter(
            session_id=OuterRef("pk"),
            action="updated",
            details__previous_schedule__starts_at__isnull=False,
        )
        .order_by("created_at", "pk")
        .values("details__previous_schedule__starts_at")[:1]
    )
    sessions = (
        series.sessions.order_by()
        .annotate(original_start=Subquery(first_previous_start))
        .values_list("starts_at", "original_start")
    )
    dates = set()
    for current, original in sessions.iterator():
        dates.add(timezone.localtime(current).date())
        if not isinstance(original, str):
            continue
        try:
            original_time = parse_datetime(original)
            if original_time is not None and timezone.is_aware(original_time):
                dates.add(timezone.localtime(original_time).date())
        except (OverflowError, ValueError):
            continue
    return dates


@transaction.atomic
def materialize_session_series(series):
    """Idempotently create concrete sessions for one weekly schedule rule."""

    series = SessionSeries.objects.select_for_update().get(pk=series.pk)
    if not series.is_active:
        return MaterializationResult()

    trainers = tuple(
        trainer
        for trainer in lock_session_trainers(series.trainers.values_list("pk", flat=True))
        if trainer.is_active
    )
    series.full_clean()
    eligible_levels = tuple(series.eligible_levels.all())
    occupied_dates = _occupied_series_dates(series)
    counts = {"created": 0, "existing": 0, "skipped_closed": 0, "trainer_conflicts": 0}
    for starts_at, ends_at in weekly_session_ranges(
        series.starts_on,
        series.ends_on,
        series.weekdays,
        series.starts_at_time,
        series.ends_at_time,
    ):
        if series.skip_closed_days and is_closed(series.catalog_type, starts_at, ends_at):
            counts["skipped_closed"] += 1
            continue
        if timezone.localtime(starts_at).date() in occupied_dates:
            counts["existing"] += 1
            continue
        if trainers_have_conflict(trainers, starts_at, ends_at, current=True):
            counts["trainer_conflicts"] += 1
            continue
        session = ActivitySession.objects.create(
            title=series.title,
            catalog_type=series.catalog_type,
            source_series=series,
            starts_at=starts_at,
            ends_at=ends_at,
            capacity=series.effective_capacity,
            notes=series.notes,
            created_by=series.created_by,
        )
        session.eligible_levels.set(eligible_levels)
        session.trainers.set(trainers)
        counts["created"] += 1
    return MaterializationResult(**counts)
