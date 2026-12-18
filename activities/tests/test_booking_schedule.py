from datetime import UTC, datetime, timedelta
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

from django.db import connection
from django.test import TestCase
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone

from activities.models import (
    ActivityReservation,
    ActivitySession,
    CreditLedgerEntry,
    EntitlementStatus,
    LedgerReason,
    OfferingMode,
    OperationalClosure,
    ReservationStatus,
    Trainer,
    WeeklyUsageAdjustment,
)
from activities.services.reservation_schedule import subscription_week_start
from activities.services.reservations import reserve_session
from activities.tests.factories import create_catalog_level, create_catalog_type, create_offering
from catalog.models import CatalogWorkflow
from hotel.tests.factories import create_account, create_pet


class BookingScheduleTests(TestCase):
    now = datetime(2027, 2, 1, 8, tzinfo=UTC)

    @classmethod
    def setUpTestData(cls):
        cls.customer = create_account(username="agenda-tiago")
        cls.pet = create_pet(cls.customer, name="Pingo")
        cls.offering = create_offering()
        cls.training = create_catalog_type(workflow=CatalogWorkflow.TIMED_SLOT)

    def setUp(self):
        clock = patch("django.utils.timezone.now", return_value=self.now)
        clock.start()
        self.addCleanup(clock.stop)
        self.client.force_login(self.customer.user)

    def entitlement(
        self, reference, *, offering=None, customer=None, pet=None, credits=2, **fields
    ):
        offering = offering or self.offering
        entitlement = offering.entitlements.create(
            customer=customer or self.customer,
            pet=pet or self.pet,
            item_name_snapshot=reference,
            unit_price_eur_snapshot=offering.price_eur,
            merchant_reference=reference,
            **{"status": EntitlementStatus.ACTIVE, **fields},
        )
        if credits:
            CreditLedgerEntry.objects.create(
                entitlement=entitlement,
                delta=credits,
                reason=LedgerReason.PURCHASE,
                idempotency_key=f"credit-{reference}",
            )
        return entitlement

    def session(self, title="ATL", *, day=1, hour=9, catalog_type=None, starts_at=None, **fields):
        starts_at = starts_at or self.now.replace(hour=hour) + timedelta(days=day)
        return ActivitySession.objects.create(
            title=title,
            catalog_type=catalog_type or self.offering.catalog_type,
            starts_at=starts_at,
            ends_at=starts_at + timedelta(hours=2),
            **fields,
        )

    def agenda(self, **query):
        return self.client.get(reverse("activities:session_list", query=query)).context

    def confirmation_url(self, session, **query):
        return reverse("activities:reserve", args=(session.pk,), query=query)

    def test_scoped_agenda_groups_titles_and_uses_actual_dates_and_active_trainers(self):
        plan = self.entitlement("Pack ATL")
        morning = self.session()
        afternoon = self.session("atl ", hour=15)
        next_day = self.session("ATL", day=2)
        self.session("Passeio", day=3)
        self.session("Treino", catalog_type=self.training)
        ana = Trainer.objects.create(name="Ana")
        luis = Trainer.objects.create(name="Luís")
        removed = Trainer.objects.create(name="Nome inativo", is_active=False)
        morning.trainers.set((ana, removed))
        next_day.trainers.add(luis)

        for context in (self.agenda(entitlement=plan.pk), self.agenda()):
            self.assertEqual([group["title"] for group in context["groups"]], ["ATL", "Passeio"])
            self.assertEqual(context["groups"][0]["day_count"], 2)
            self.assertEqual(context["groups"][0]["next_session"], morning)

        group = self.agenda(entitlement=plan.pk)["groups"][0]
        agenda = self.client.get(group["url"]).context
        self.assertEqual(agenda["sessions"], [morning, afternoon])
        self.assertEqual(agenda["sessions"][0].active_trainers, [ana])
        self.assertEqual(agenda["sessions"][1].active_trainers, [])
        self.assertEqual([trainer["name"] for trainer in agenda["trainers"]], [ana.name, luis.name])
        self.assertEqual(agenda["selected_date"], timezone.localdate(morning.starts_at))
        self.assertNotIn("date", parse_qs(urlsplit(agenda["trainers"][1]["url"]).query))
        with_trainer = self.client.get(agenda["trainers"][1]["url"]).context
        self.assertEqual(with_trainer["selected_trainer"]["id"], luis.pk)
        self.assertEqual(with_trainer["calendar_month"], agenda["calendar_month"])
        self.assertEqual(with_trainer["selected_date"], timezone.localdate(next_day.starts_at))
        self.assertEqual(with_trainer["sessions"], [next_day])

        first_day = self.calendar_day(agenda, timezone.localdate(morning.starts_at))
        explicitly_chosen = self.client.get(first_day["url"]).context
        with_explicit_day = self.client.get(explicitly_chosen["trainers"][1]["url"]).context
        self.assertEqual(with_explicit_day["selected_date"], first_day["date"])
        self.assertFalse(with_explicit_day["sessions"])
        self.assertEqual(with_explicit_day["next_available_date"], with_trainer["selected_date"])
        reset = self.client.get(with_explicit_day["all_trainers_url"]).context
        self.assertEqual(reset["selected_date"], first_day["date"])
        self.assertEqual(reset["sessions"], [morning, afternoon])

        with_trainer_day = self.client.get(with_explicit_day["next_available_url"]).context
        self.assertEqual(with_trainer_day["sessions"], [next_day])
        self.assertEqual(with_trainer_day["calendar_month"], with_explicit_day["calendar_month"])
        self.assertEqual(with_trainer_day["selected_trainer"]["id"], luis.pk)
        second_day = self.calendar_day(with_trainer_day, timezone.localdate(next_day.starts_at))
        confirmation = self.client.get(with_trainer_day["sessions"][0].booking_url).context
        self.assertEqual(confirmation["selected_entitlement"], plan)
        self.assertTrue(confirmation["form"]["entitlement"].is_hidden)
        self.assertEqual(confirmation["schedule_url"], second_day["url"])
        self.assertEqual(confirmation["session"].duration_minutes, 120)

        training_offer = create_offering(catalog_type=self.training, remote_id="training-two")
        self.entitlement("Treino com Pingo", offering=training_offer)
        self.assertIn("Treino", [group["title"] for group in self.agenda()["groups"]])
        self.assertNotIn(
            "Treino", [group["title"] for group in self.agenda(entitlement=plan.pk)["groups"]]
        )

    def test_agenda_excludes_exhausted_slots_and_uses_paid_period_and_level(self):
        valid = self.session("Disponível", day=4, hour=15)
        plan = self.entitlement(
            "Pack com período",
            current_period_start=self.now + timedelta(days=2),
            current_period_end=self.now + timedelta(days=10),
        )
        wrong_level = create_catalog_level(self.offering.catalog_type, name="Prática avançada")
        self.session("Nível incompatível", day=3).eligible_levels.add(wrong_level)
        self.session("Antes do período")
        self.session("Depois do período", day=11)
        self.session("Cancelada", day=3, is_cancelled=True)
        self.session("Já começou", day=0, hour=7)
        booked = self.session("Já reservada", day=4)
        reserve_session(entitlement=plan, session=booked, actor=self.customer.user)
        self.session("Sobreposta", day=4, hour=10)
        full = self.session("Lotada", day=6, capacity=1)
        other = create_account(username="agenda-outro")
        other_dog = create_pet(other, name="Mel")
        other_plan = self.entitlement("Pack Mel", customer=other, pet=other_dog)
        reserve_session(entitlement=other_plan, session=full, actor=other.user)
        closed = self.session("Encerrada", day=7)
        closure = OperationalClosure.objects.create(
            name="Manutenção",
            starts_at=closed.starts_at,
            ends_at=closed.ends_at,
        )
        closure.catalog_types.add(self.offering.catalog_type)

        context = self.agenda(entitlement=plan.pk)

        self.assertEqual([group["next_session"] for group in context["groups"]], [valid])
        self.assertFalse(
            self.client.get(self.confirmation_url(full, entitlement=plan.pk)).context["can_book"]
        )

    def test_agenda_observes_subscription_allowance_and_weekly_adjustments(self):
        offering = create_offering(mode=OfferingMode.SUBSCRIPTION, remote_id="schedule-sub")
        plan = self.entitlement("Assinatura ATL", offering=offering, credits=0)
        for hour in (5, 6):
            booked = self.session("Utilização anterior", day=0, hour=hour)
            ActivityReservation.objects.create(
                session=booked,
                entitlement=plan,
                pet=self.pet,
                status=ReservationStatus.LATE_CANCELLED,
            )
        same_week = self.session("Esta semana", day=4)
        next_week = self.session("Próxima semana", day=8)

        self.assertEqual(
            [group["next_session"] for group in self.agenda(entitlement=plan.pk)["groups"]],
            [next_week],
        )
        WeeklyUsageAdjustment.objects.create(
            entitlement=plan,
            week_start=subscription_week_start(same_week.starts_at).date(),
            extra_uses=1,
            reason="Compensação de feriado",
        )
        self.assertEqual(
            [group["next_session"] for group in self.agenda(entitlement=plan.pk)["groups"]],
            [same_week, next_week],
        )

    def test_confirmation_rejects_another_plan_and_replays_the_last_credit(self):
        plan = self.entitlement("Pack utilizado", credits=1)
        another_dog = create_pet(self.customer, name="Luna")
        another_plan = self.entitlement("Pack alternativo", pet=another_dog)
        slot = self.session(capacity=1)
        url = self.confirmation_url(slot, entitlement=plan.pk)

        page = self.client.get(url).context
        self.assertEqual(page["selected_entitlement"].pet, self.pet)
        self.assertTrue(page["can_book"])
        self.assertTrue(page["form"]["entitlement"].is_hidden)
        self.assertEqual(
            parse_qs(urlsplit(page["confirmation_url"]).query)["entitlement"], [str(plan.pk)]
        )
        forged = self.client.post(url, {"entitlement": another_plan.pk})
        self.assertIn("entitlement", forged.context["form"].errors)
        self.assertFalse(ActivityReservation.objects.exists())

        for _ in range(2):
            response = self.client.post(url, {"entitlement": plan.pk, "notes": "Pingo"})
            self.assertRedirects(response, reverse("activities:portal"))
        self.assertEqual(plan.reservations.get().pet, self.pet)
        self.assertEqual(plan.credit_balance, 0)
        self.assertFalse(self.client.get(url).context["can_book"])

    def test_stale_confirmation_explains_why_last_place_cannot_be_taken(self):
        plan = self.entitlement("Pack ATL")
        slot = self.session(capacity=1)
        url = self.confirmation_url(slot, entitlement=plan.pk)
        self.assertTrue(self.client.get(url).context["can_book"])
        other = create_account(username="agenda-cheia")
        other_plan = self.entitlement("Pack cheio", customer=other, pet=create_pet(other))
        reserve_session(entitlement=other_plan, session=slot, actor=other.user)

        response = self.client.post(url, {"entitlement": plan.pk}, HTTP_ACCEPT_LANGUAGE="en")

        self.assertFalse(response.context["can_book"])
        self.assertEqual(response.context["booking_message"], "This session is full.")
        self.assertEqual(response.context["selected_entitlement"], plan)
        self.assertFalse(plan.reservations.exists())

    def test_foreign_plan_and_missing_slot_do_not_offer_confirmation(self):
        other = create_account(username="agenda-reservada")
        foreign = self.entitlement("Pack de outro cliente", customer=other, pet=create_pet(other))
        current = self.session()
        missing_url = reverse("activities:reserve", args=(current.pk + 100,))
        missing = self.client.get(missing_url)
        self.assertEqual(missing.status_code, 404)
        self.assertFalse(missing.context["can_book"])
        self.assertIsNone(self.agenda(entitlement=foreign.pk)["selected_entitlement"])
        response = self.client.get(self.confirmation_url(current, entitlement=foreign.pk))
        self.assertIsNone(response.context["selected_entitlement"])
        self.assertFalse(response.context["can_book"])
        self.assertNotContains(response, foreign.display_name)

    def test_more_bookable_sessions_do_not_add_queries(self):
        subscription = create_offering(mode=OfferingMode.SUBSCRIPTION, remote_id="agenda-in-lote")
        plan = self.entitlement("Agenda em lote", offering=subscription, credits=0)
        self.session()
        group = self.agenda(entitlement=plan.pk)["groups"][0]

        with CaptureQueriesContext(connection) as initial:
            self.client.get(group["url"])
        eligible_level = subscription.catalog_level
        trainer = Trainer.objects.create(name="Suse")
        for index in range(2, 22):
            session = self.session(day=index)
            session.eligible_levels.add(eligible_level)
            session.trainers.add(trainer)
        with CaptureQueriesContext(connection) as larger:
            response = self.client.get(group["url"])

        available_days = [
            day
            for week in response.context["calendar_weeks"]
            for day in week
            if day and day["available"]
        ]
        self.assertEqual(len(available_days), 21)
        self.assertEqual(len(initial), len(larger))

    @staticmethod
    def calendar_day(context, requested_date):
        return next(
            day
            for week in context["calendar_weeks"]
            for day in week
            if day and day["date"] == requested_date
        )

    def test_calendar_keeps_empty_months_and_limits_navigation_to_paid_period(self):
        with patch("django.utils.timezone.now", return_value=datetime(2026, 12, 14, 8, tzinfo=UTC)):
            plan = self.entitlement(
                "Pack ATL até março", current_period_end=datetime(2027, 3, 5, 0, tzinfo=UTC)
            )
            starts_at = datetime(2026, 12, 16, 9, tzinfo=UTC)
            self.session(starts_at=starts_at)
            february = self.session(starts_at=datetime(2027, 2, 8, 9, tzinfo=UTC))
            trainer = Trainer.objects.create(name="Suse")
            february.trainers.add(trainer)
            group = self.agenda(entitlement=plan.pk)["groups"][0]
            december = self.client.get(group["url"]).context
            january = self.client.get(december["next_month_url"]).context
            february_page = self.client.get(january["next_available_url"]).context
            march = self.client.get(february_page["next_month_url"]).context

        self.assertEqual(december["calendar_month"].isoformat(), "2026-12-01")
        self.assertIsNone(december["calendar_weeks"][0][0])
        self.assertEqual(december["calendar_weeks"][0][1]["date"].isoformat(), "2026-12-01")
        self.assertEqual(january["calendar_month"].isoformat(), "2027-01-01")
        self.assertTrue(january["calendar_only"])
        self.assertFalse(january["calendar_month_has_available"])
        self.assertEqual(january["next_available_date"], timezone.localdate(february.starts_at))
        self.assertEqual(february_page["sessions"], [february])
        self.assertEqual(march["calendar_month"].isoformat(), "2027-03-01")
        self.assertEqual(march["calendar_horizon_date"].isoformat(), "2027-03-04")
        self.assertFalse(march["next_month_url"])
        self.assertTrue(march["calendar_end_message"])
        expired_day = self.calendar_day(march, march["calendar_month"].replace(day=5))
        self.assertEqual(expired_day["state"], "outside_period")

    def test_scoped_calendar_shows_last_available_day_within_the_plan_and_trainer(self):
        plan = self.entitlement(
            "Pack ATL", current_period_end=datetime(2027, 3, 6, 0, 0, 54, tzinfo=UTC)
        )
        earlier = self.session(starts_at=datetime(2027, 3, 2, 9, tzinfo=UTC))
        later = self.session(starts_at=datetime(2027, 3, 5, 9, tzinfo=UTC))
        self.session(starts_at=datetime(2027, 3, 6, 9, tzinfo=UTC))
        ana = Trainer.objects.create(name="Ana")
        luis = Trainer.objects.create(name="Luís")
        earlier.trainers.add(ana)
        later.trainers.add(luis)
        group = self.agenda(entitlement=plan.pk)["groups"][0]

        response = self.client.get(group["url"], HTTP_ACCEPT_LANGUAGE="pt")
        self.assertEqual(response.context["calendar_last_available_day"].isoformat(), "2027-03-05")
        self.assertContains(response, "Último dia com vagas para este plano")
        self.assertContains(
            response, '<time datetime="2027-03-05">5 de março de 2027</time>', html=True
        )
        trainer_url = next(
            option["url"] for option in response.context["trainers"] if option["id"] == ana.pk
        )
        filtered = self.client.get(trainer_url, HTTP_ACCEPT_LANGUAGE="pt")
        self.assertEqual(filtered.context["calendar_last_available_day"].isoformat(), "2027-03-02")
        self.assertContains(filtered, "Último dia com vagas na agenda de Ana")
        self.assertContains(
            filtered, '<time datetime="2027-03-02">2 de março de 2027</time>', html=True
        )

        for session in (earlier, later):
            session.is_cancelled = True
            session.save(update_fields=("is_cancelled",))
        exhausted = self.client.get(group["url"], HTTP_ACCEPT_LANGUAGE="pt")
        self.assertIsNone(exhausted.context["calendar_last_available_day"])
        self.assertNotContains(exhausted, "Último dia com vagas para este plano")

    def test_calendar_reports_day_states_after_the_last_available_slot_changes(self):
        plan = self.entitlement("Pack ATL", credits=2)
        booked = self.session(day=1)
        full = self.session(day=2, capacity=1)
        closed = self.session(day=3)
        bookable = self.session(day=4)
        group = self.agenda(entitlement=plan.pk)["groups"][0]
        reserve_session(entitlement=plan, session=booked, actor=self.customer.user)
        other = create_account(username="agenda-outro-cheio")
        other_plan = self.entitlement("Pack de Outro", customer=other, pet=create_pet(other))
        reserve_session(entitlement=other_plan, session=full, actor=other.user)
        OperationalClosure.objects.create(
            name="Manutenção",
            starts_at=closed.starts_at,
            ends_at=closed.ends_at,
            all_operational_services=True,
        )
        bookable.is_cancelled = True
        bookable.save(update_fields=("is_cancelled",))

        context = self.client.get(group["url"]).context

        self.assertEqual(context["selected_group"]["key"], group["key"])
        self.assertFalse(context["calendar_month_has_available"])
        self.assertTrue(context["next_month_url"])
        for session, state in (
            (booked, "booked"),
            (full, "full"),
            (closed, "closed"),
            (bookable, "unavailable"),
        ):
            with self.subTest(state=state):
                day = self.calendar_day(context, timezone.localdate(session.starts_at))
                self.assertEqual(day["state"], state)
                day_context = self.client.get(day["url"]).context
                self.assertEqual(day_context["selected_date"], day["date"])
                self.assertEqual(day_context["selected_day_message"], day["message"])
                self.assertFalse(day_context["sessions"])

    def test_calendar_defaults_to_first_available_month_unless_a_date_was_requested(self):
        plan = self.entitlement("Pack sem validade")
        march = self.session(starts_at=datetime(2027, 3, 5, 9, tzinfo=UTC))
        group = self.agenda(entitlement=plan.pk)["groups"][0]
        key = group["key"]

        default = self.client.get(group["url"]).context
        self.assertEqual(default["calendar_month"].isoformat(), "2027-03-01")
        self.assertEqual(default["sessions"], [march])
        requested = self.agenda(entitlement=plan.pk, group=key, month="2027-02", date="2027-02-20")
        self.assertEqual(requested["selected_date"].isoformat(), "2027-02-20")
        invalid = self.agenda(entitlement=plan.pk, group=key, month="2027-99", date="2027-02-31")
        self.assertEqual(invalid["calendar_month"], default["calendar_month"])
        unlimited = self.agenda(entitlement=plan.pk, group=key, month="2047-09")
        self.assertEqual(unlimited["calendar_month"].isoformat(), "2047-09-01")
        self.assertTrue(unlimited["next_month_url"])

    def test_generic_calendar_horizon_uses_only_plans_matching_the_groups_levels(self):
        short = self.entitlement(
            "Pack que acaba primeiro", current_period_end=self.now + timedelta(days=14)
        )
        long_plan = self.entitlement(
            "Pack válido até abril", current_period_end=self.now + timedelta(days=70)
        )
        advanced = create_offering(
            catalog_type=self.offering.catalog_type,
            level_name="Nível avançado",
            remote_id="long-advanced",
        )
        self.entitlement("Pack incompatível sem validade", offering=advanced)
        session = self.session()
        session.eligible_levels.add(self.offering.catalog_level)

        group = self.agenda()["groups"][0]
        generic = self.client.get(group["url"]).context
        scoped = self.agenda(entitlement=short.pk, group=group["key"])

        self.assertEqual(
            generic["calendar_horizon_date"], timezone.localdate(long_plan.current_period_end)
        )
        self.assertEqual(
            scoped["calendar_horizon_date"], timezone.localdate(short.current_period_end)
        )

    def test_removed_dog_does_not_have_new_booking_actions(self):
        plan = self.entitlement("Pack do cão removido")
        slot = self.session()
        self.pet.deleted_at = self.now
        self.pet.save(update_fields=("deleted_at",))

        self.assertFalse(self.agenda()["groups"])
        response = self.client.get(self.confirmation_url(slot, entitlement=plan.pk))
        self.assertFalse(response.context["can_book"])
        portal = self.client.get(reverse("activities:portal")).context
        self.assertNotIn(plan, portal["active_entitlements"])

    def test_portal_orders_usable_plans_and_prefetches_active_trainers(self):
        usable = self.entitlement("Pack ativo")
        exhausted = self.entitlement("Pack esgotado", credits=0)
        slot = self.session()
        active = Trainer.objects.create(name="Suse")
        inactive = Trainer.objects.create(name="Fora de funções", is_active=False)
        slot.trainers.set((active, inactive))
        reserve_session(entitlement=usable, session=slot, actor=self.customer.user)

        portal = self.client.get(reverse("activities:portal")).context

        self.assertEqual(portal["entitlements"], [usable, exhausted])
        self.assertEqual(
            portal["active_entitlements"][0].booking_url,
            reverse("activities:session_list", query={"entitlement": usable.pk}),
        )
        with self.assertNumQueries(0):
            self.assertEqual(portal["reservations"][0].session.active_trainers, [active])
