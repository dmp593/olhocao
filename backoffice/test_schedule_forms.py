from datetime import UTC, date, datetime, time, timedelta
from unittest.mock import patch

from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from activities.models import ActivitySession, SessionSeries, Trainer
from activities.tests.factories import create_catalog_level, create_catalog_type
from catalog.models import CatalogWorkflow
from hotel.tests.factories import create_account


class ScheduleChoiceTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.staff = create_account(username="schedule-form-staff", staff=True).user
        cls.atl = create_catalog_type(name="ATL")
        cls.training = create_catalog_type(workflow=CatalogWorkflow.TIMED_SLOT, name="Treino")
        cls.atl_level = create_catalog_level(cls.atl, name="ATL prolongado")
        cls.training_level = create_catalog_level(cls.training, name="Treino de iniciação")
        cls.trainer = Trainer.objects.create(name="Nome completo visível no formulário")

    def setUp(self):
        self.client.force_login(self.staff)

    def test_new_and_existing_schedule_forms_offer_native_grouped_checkboxes(self):
        for route in ("activity_session_create", "session_series_create"):
            with self.subTest(route=route):
                response = self.client.get(reverse(f"backoffice:{route}"))
                self.assertContains(response, f'data-schedule-level-group="{self.atl.pk}"')
                self.assertContains(response, f'data-schedule-level-group="{self.training.pk}"')
                self.assertContains(response, self.atl_level.name)
                self.assertContains(response, self.training_level.name)
                self.assertContains(response, self.trainer.name)
                self.assertContains(response, 'type="checkbox" name="trainers"')
                self.assertContains(response, 'type="checkbox" name="eligible_levels"')
                self.assertNotContains(response, '<select name="trainers"')

    def test_weekly_schedule_rejects_levels_from_another_activity_without_javascript(self):
        starts = timezone.localdate() + timedelta(days=2)
        route = reverse("backoffice:session_series_create")
        data = {
            "title": "Treino regular",
            "catalog_type": self.training.pk,
            "starts_on": starts.isoformat(),
            "ends_on": (starts + timedelta(days=6)).isoformat(),
            "weekdays": [starts.isoweekday()],
            "starts_at_time": "10:00",
            "ends_at_time": "11:00",
            "eligible_levels": [self.atl_level.pk],
            "trainers": [self.trainer.pk],
            "is_active": "on",
        }
        bad = self.client.post(route, data)
        self.assertIn("eligible_levels", bad.context["form"].errors)
        self.assertFalse(SessionSeries.objects.exists())

        data["eligible_levels"] = [self.training_level.pk]
        self.assertRedirects(self.client.post(route, data), reverse("backoffice:session_series"))
        created = ActivitySession.objects.get(title=data["title"])
        self.assertEqual(list(created.eligible_levels.all()), [self.training_level])
        self.assertEqual(list(created.trainers.all()), [self.trainer])
        listing = self.client.get(reverse("backoffice:session_series"))
        self.assertEqual(
            listing.context["series_list"][0].latest_session_starts_at, created.starts_at
        )

    def test_calendar_session_edit_keeps_selected_day_and_service(self):
        start = timezone.now() + timedelta(days=3)
        session = ActivitySession.objects.create(
            catalog_type=self.atl,
            title="ATL de manhã",
            starts_at=start,
            ends_at=start + timedelta(hours=2),
        )
        date_filter = timezone.localdate(start)
        origin = reverse("backoffice:calendar", query={"from": date_filter, "service": self.atl.pk})
        route = reverse(
            "backoffice:activity_session_edit", args=(session.pk,), query={"next": origin}
        )
        response = self.client.get(route)
        self.assertEqual(response.context["return_url"], origin)
        self.assertContains(response, "Free places")
        self.assertEqual(response.context["object"].available_places, session.capacity)


class SessionCalendarReturnTests(TestCase):
    today = date(2027, 6, 1)

    @classmethod
    def setUpTestData(cls):
        cls.staff = create_account(username="calendar-return-staff", staff=True).user
        cls.atl = create_catalog_type(name="ATL")
        cls.training = create_catalog_type(workflow=CatalogWorkflow.TIMED_SLOT, name="Treino")

    def setUp(self):
        now = datetime.combine(self.today, time(10), tzinfo=UTC)
        clock = patch("django.utils.timezone.now", return_value=now)
        clock.start()
        self.addCleanup(clock.stop)
        self.client.force_login(self.staff)

    def session_data(self, title, day, **extra):
        return {
            "title": title,
            "catalog_type": self.atl.pk,
            "starts_at": f"{day.isoformat()}T00:15",
            "ends_at": f"{day.isoformat()}T01:15",
            "capacity": 1,
            **extra,
        }

    def test_calendar_creation_returns_to_a_window_that_includes_the_saved_slot(self):
        for days, requested_type, keep_filter in (
            (7, self.atl, True),
            (52, self.atl, True),
            (8, self.training, False),
        ):
            with self.subTest(days=days, requested_type=requested_type):
                session_day = self.today + timedelta(days=days)
                origin = reverse(
                    "backoffice:calendar", query={"from": self.today, "service": requested_type.pk}
                )
                title = f"ATL com vaga {days}"
                response = self.client.post(
                    reverse("backoffice:activity_session_create"),
                    self.session_data(title, session_day, next=origin),
                    HTTP_ACCEPT_LANGUAGE="en",
                )
                self.assertEqual(response.status_code, 302)
                session = ActivitySession.objects.get(title=title)
                self.assertEqual(session.starts_at.date(), session_day - timedelta(days=1))
                expected_start = self.today if days < 42 and keep_filter else session_day
                query = {"from": expected_start}
                if keep_filter:
                    query["service"] = self.atl.pk
                target = f"calendar-session-{session.pk}"
                self.assertRedirects(
                    response,
                    reverse("backoffice:calendar", query=query, fragment=target),
                    fetch_redirect_response=False,
                )
                calendar = self.client.get(response.url, HTTP_ACCEPT_LANGUAGE="en")
                self.assertContains(calendar, f'id="{target}"')
                self.assertContains(calendar, title)
                self.assertContains(calendar, "Session scheduled.", count=1)
                self.assertEqual(calendar.context["calendar_page_messages"], [])
                saved_slot = self.calendar_slot(calendar, session.pk)
                self.assertEqual(
                    [str(message) for message in saved_slot.calendar_messages],
                    ["Session scheduled."],
                )
                self.assertEqual(calendar.context["start_date"], expected_start)

    def test_moving_a_session_outside_the_window_keeps_it_visible_after_saving(self):
        original_start = datetime.combine(self.today + timedelta(days=3), time(10), tzinfo=UTC)
        session = ActivitySession.objects.create(
            title="ATL a reagendar",
            catalog_type=self.atl,
            starts_at=original_start,
            ends_at=original_start + timedelta(hours=2),
        )
        origin = reverse("backoffice:calendar", query={"from": self.today, "service": self.atl.pk})
        edit_url = reverse("backoffice:activity_session_edit", args=(session.pk,))
        revision = self.client.get(edit_url).context["form"]["edit_revision"].value()
        new_day = self.today + timedelta(days=56)

        response = self.client.post(
            edit_url,
            self.session_data(session.title, new_day, next=origin, edit_revision=revision),
            HTTP_ACCEPT_LANGUAGE="en",
        )

        target = f"calendar-session-{session.pk}"
        self.assertRedirects(
            response,
            reverse(
                "backoffice:calendar",
                query={"from": new_day, "service": self.atl.pk},
                fragment=target,
            ),
            fetch_redirect_response=False,
        )
        calendar = self.client.get(response.url, HTTP_ACCEPT_LANGUAGE="en")
        self.assertContains(calendar, f'id="{target}"')
        self.assertContains(calendar, "Session updated.", count=1)
        self.assertEqual(calendar.context["calendar_page_messages"], [])
        saved_slot = self.calendar_slot(calendar, session.pk)
        self.assertEqual(
            [str(message) for message in saved_slot.calendar_messages], ["Session updated."]
        )

        refresh = self.client.get(response.url, HTTP_ACCEPT_LANGUAGE="en")
        self.assertContains(refresh, f'id="{target}"')
        self.assertNotContains(refresh, "Session updated.")

    @staticmethod
    def calendar_slot(response, session_id):
        return next(
            session
            for week in response.context["weeks"]
            for day in week
            if day
            for session in day["sessions"]
            if session.pk == session_id
        )

    def test_creation_preserves_other_safe_destinations_and_old_default(self):
        create_url = reverse("backoffice:activity_session_create")
        fallback = reverse("backoffice:activities_dashboard")
        overview = reverse("backoffice:overview", fragment="today-sessions")
        for offset, next_url, expected in (
            (7, None, fallback),
            (8, "https://example.invalid/not-allowed/", fallback),
            (9, overview, overview),
        ):
            with self.subTest(next_url=next_url):
                data = self.session_data(
                    f"ATL destino {offset}", self.today + timedelta(days=offset)
                )
                if next_url:
                    data["next"] = next_url
                response = self.client.post(create_url, data)
                self.assertRedirects(response, expected, fetch_redirect_response=False)
