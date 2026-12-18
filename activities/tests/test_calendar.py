from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, time, timedelta
from threading import Barrier

from django.core.exceptions import ValidationError
from django.db import connections
from django.test import TestCase, TransactionTestCase, skipUnlessDBFeature
from django.utils import timezone

from activities.models import (
    ActivitySession,
    ActivitySessionEvent,
    OperationalClosure,
    SessionSeries,
    Trainer,
)
from activities.services.calendar import (
    closure_reason,
    materialize_session_series,
    portuguese_national_holidays,
)
from activities.tests.factories import create_catalog_type
from catalog.models import CatalogWorkflow


def aware(year, month, day, hour=9):
    return timezone.make_aware(datetime(year, month, day, hour, 0))


class PortugalCalendarTests(TestCase):
    def test_national_holiday_is_derived_for_each_year(self):
        holidays = portuguese_national_holidays(2027)

        self.assertIn(date(2027, 3, 26), holidays)  # Good Friday
        self.assertIn(date(2027, 6, 10), holidays)
        self.assertNotIn(date(2027, 3, 27), holidays)

    def test_scheduled_type_can_close_on_national_holidays(self):
        catalog_type = create_catalog_type(
            workflow=CatalogWorkflow.FULL_DAY_SLOT,
            slug="holiday-sensitive",
        )
        catalog_type.closes_on_national_holidays = True
        catalog_type.save(update_fields=("closes_on_national_holidays", "updated_at"))

        reason = closure_reason(
            catalog_type,
            aware(2027, 6, 10),
            aware(2027, 6, 10, 18),
        )

        self.assertIn("Portugal", reason)

    def test_date_range_accommodation_ignores_every_closure(self):
        hotel_type = create_catalog_type(
            workflow=CatalogWorkflow.DATE_RANGE,
            slug="always-open-accommodation",
            capacity=20,
        )
        hotel_type.closes_on_national_holidays = True
        hotel_type.save(update_fields=("closes_on_national_holidays", "updated_at"))
        OperationalClosure.objects.create(
            name="Whole centre holiday",
            starts_at=aware(2027, 6, 9),
            ends_at=aware(2027, 6, 12),
            all_operational_services=True,
            reason="Team leave",
        )

        reason = closure_reason(
            hotel_type,
            aware(2027, 6, 10),
            aware(2027, 6, 11),
        )

        self.assertEqual(reason, "")

    def test_all_service_closure_blocks_non_accommodation_types(self):
        daycare_type = create_catalog_type(
            workflow=CatalogWorkflow.FULL_DAY_SLOT,
            slug="closed-daycare",
        )
        OperationalClosure.objects.create(
            name="Team holiday",
            starts_at=aware(2027, 7, 1),
            ends_at=aware(2027, 7, 8),
            all_operational_services=True,
            reason="Annual leave",
            customer_message="Closed for team holidays",
        )

        reason = closure_reason(
            daycare_type,
            aware(2027, 7, 3),
            aware(2027, 7, 3, 18),
        )

        self.assertEqual(reason, "Closed for team holidays")


class SessionSeriesMaterializationTests(TestCase):
    def setUp(self):
        self.catalog_type = create_catalog_type(
            workflow=CatalogWorkflow.TIMED_SLOT,
            slug="scheduled-training",
            capacity=8,
        )
        self.trainer = Trainer.objects.create(name="Trainer Ana")

    def create_series(self, *, starts_on, ends_on=None, weekdays=None):
        series = SessionSeries.objects.create(
            catalog_type=self.catalog_type,
            title="Training class",
            starts_on=starts_on,
            ends_on=ends_on or starts_on,
            weekdays=weekdays or [starts_on.isoweekday()],
            starts_at_time=time(10, 0),
            ends_at_time=time(11, 0),
        )
        series.trainers.add(self.trainer)
        return series

    def test_materialization_is_idempotent(self):
        monday = date(2027, 1, 4)
        series = self.create_series(
            starts_on=monday,
            ends_on=monday + timedelta(days=14),
            weekdays=[1],
        )

        first = materialize_session_series(series)
        second = materialize_session_series(series)

        self.assertEqual(first.created, 3)
        self.assertEqual(second.existing, 3)
        self.assertEqual(ActivitySession.objects.filter(source_series=series).count(), 3)

    def test_inactive_series_does_not_extend_but_keeps_existing_sessions(self):
        series = self.create_series(starts_on=date(2027, 1, 4))
        materialize_session_series(series)
        existing = ActivitySession.objects.get(source_series=series)
        SessionSeries.objects.filter(pk=series.pk).update(
            is_active=False, ends_on=series.ends_on + timedelta(days=7)
        )

        result = materialize_session_series(series)

        self.assertEqual(result.created, 0)
        existing.refresh_from_db()
        self.assertFalse(existing.is_cancelled)
        self.assertEqual(list(ActivitySession.objects.filter(source_series=series)), [existing])

    def test_ambiguous_and_nonexistent_occurrences_fail_validation(self):
        cases = (
            (date(2027, 3, 28), time(1, 30), time(2, 0), "starts_at_time"),
            (date(2027, 3, 28), time(1, 10), time(2, 30), "starts_at_time"),
            (date(2027, 10, 31), time(1, 10), time(2, 30), "starts_at_time"),
            (date(2027, 10, 31), time(0, 30), time(1, 10), "ends_at_time"),
        )
        with timezone.override("Europe/Lisbon"):
            for day, start, end, field in cases:
                with self.subTest(day=day, start=start, end=end):
                    series = self.create_series(starts_on=day)
                    series.starts_at_time, series.ends_at_time = start, end
                    with self.assertRaises(ValidationError) as raised:
                        series.full_clean()
                    self.assertEqual(
                        raised.exception.error_dict[field][0].code, "ambiguous_timezone"
                    )

    def test_legacy_invalid_series_creates_nothing_and_preserves_existing_sessions(self):
        with timezone.override("Europe/Lisbon"):
            series = self.create_series(starts_on=date(2027, 3, 21))
            series.starts_at_time, series.ends_at_time = time(1, 10), time(2, 30)
            series.skip_closed_days = False
            series.save()
            materialize_session_series(series)
            existing = series.sessions.get()
            SessionSeries.objects.filter(pk=series.pk).update(
                starts_on=date(2027, 3, 14), ends_on=date(2027, 3, 28)
            )
            with self.assertRaises(ValidationError):
                materialize_session_series(series)
            self.assertEqual(list(series.sessions.all()), [existing])

    def test_valid_boundaries_can_span_both_clock_transitions(self):
        with timezone.override("Europe/Lisbon"):
            for day, duration in ((date(2027, 3, 28), 1), (date(2027, 10, 31), 3)):
                with self.subTest(day=day):
                    series = self.create_series(starts_on=day - timedelta(days=7), ends_on=day)
                    series.starts_at_time, series.ends_at_time = time(0, 30), time(2, 30)
                    series.skip_closed_days = False
                    series.save()
                    self.assertEqual(materialize_session_series(series).created, 2)
                    session = series.sessions.latest("starts_at")
                    self.assertEqual(session.ends_at - session.starts_at, timedelta(hours=duration))
                    self.assertEqual(timezone.localtime(session.starts_at).time(), time(0, 30))
                    self.assertEqual(timezone.localtime(session.ends_at).time(), time(2, 30))

    def test_materializes_final_day_without_overflow_checking_closures(self):
        with timezone.override("Europe/Lisbon"):
            self.catalog_type.closes_on_national_holidays = True
            self.catalog_type.save(update_fields=["closes_on_national_holidays"])
            series = self.create_series(starts_on=date.max)
            self.assertEqual(materialize_session_series(series).created, 1)
            self.assertEqual(timezone.localtime(series.sessions.get().starts_at).date(), date.max)

    def test_regeneration_preserves_rescheduled_and_cancelled_occurrences(self):
        start = date(2027, 1, 4)
        series = self.create_series(
            starts_on=start, ends_on=start + timedelta(days=3), weekdays=[1, 4]
        )
        self.assertEqual(materialize_session_series(series).created, 2)
        first, second = series.sessions.order_by("starts_at")
        ActivitySessionEvent.objects.create(
            session=first,
            action="updated",
            details={"previous_schedule": {"starts_at": first.starts_at.isoformat()}},
        )
        ActivitySession.objects.filter(pk=first.pk).update(
            starts_at=first.starts_at + timedelta(days=1), ends_at=first.ends_at + timedelta(days=1)
        )
        ActivitySession.objects.filter(pk=second.pk).update(is_cancelled=True)
        self.assertEqual(materialize_session_series(series).existing, 2)

        SessionSeries.objects.filter(pk=series.pk).update(
            starts_at_time=time(13), ends_at_time=time(14)
        )
        self.assertEqual(materialize_session_series(series).existing, 2)
        self.assertEqual(series.sessions.count(), 2)
        first.refresh_from_db()
        second.refresh_from_db()
        self.assertEqual(timezone.localtime(first.starts_at).date(), start + timedelta(days=1))
        self.assertTrue(second.is_cancelled)

    def test_closed_date_is_skipped(self):
        session_date = date(2027, 2, 8)
        series = self.create_series(starts_on=session_date)
        closure = OperationalClosure.objects.create(
            name="Maintenance",
            starts_at=aware(2027, 2, 8, 8),
            ends_at=aware(2027, 2, 8, 18),
            reason="Site maintenance",
        )
        closure.catalog_types.add(self.catalog_type)

        result = materialize_session_series(series)

        self.assertEqual(result.skipped_closed, 1)
        self.assertEqual(result.created, 0)

    def test_trainer_cannot_be_double_booked(self):
        session_date = date(2027, 2, 15)
        existing = ActivitySession.objects.create(
            title="Existing class",
            catalog_type=self.catalog_type,
            starts_at=aware(2027, 2, 15, 9),
            ends_at=aware(2027, 2, 15, 11),
            capacity=8,
        )
        existing.trainers.add(self.trainer)
        series = self.create_series(starts_on=session_date)

        result = materialize_session_series(series)

        self.assertEqual(result.trainer_conflicts, 1)
        self.assertEqual(result.created, 0)


class SessionSeriesConcurrencyTests(TransactionTestCase):
    @skipUnlessDBFeature("has_select_for_update")
    def test_overlapping_series_share_one_trainer(self):
        trainer = Trainer.objects.create(name="Shared trainer")
        session_date = date(2027, 1, 4)
        series_list = []
        for index in range(4):
            service = create_catalog_type(
                workflow=CatalogWorkflow.TIMED_SLOT, slug=f"parallel-training-{index}"
            )
            series = SessionSeries.objects.create(
                catalog_type=service,
                title=f"Parallel schedule {index}",
                starts_on=session_date,
                ends_on=session_date,
                weekdays=[1],
                starts_at_time=time(10),
                ends_at_time=time(11),
            )
            series.trainers.add(trainer)
            series_list.append(series)

        barrier = Barrier(len(series_list))

        def generate(series):
            try:
                barrier.wait(timeout=10)
                return materialize_session_series(series)
            finally:
                connections.close_all()

        with ThreadPoolExecutor(max_workers=len(series_list)) as pool:
            results = list(pool.map(generate, series_list))

        self.assertEqual(sum(result.created for result in results), 1)
        self.assertEqual(sum(result.trainer_conflicts for result in results), 3)
        self.assertEqual(ActivitySession.objects.filter(trainers=trainer).count(), 1)
