from datetime import date
from decimal import Decimal
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.core.exceptions import ValidationError
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from activities.models import ActivitySession, EasypayFrequency, OfferingMode, Trainer
from catalog.models import CatalogType, CatalogWorkflow
from hotel.models import CatalogItem, CatalogSyncStatus
from hotel.services.bookings import available_stays


class GuidedServiceTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.staff = get_user_model().objects.create_user(username="catalog-guide", is_staff=True)
        cls.customer = get_user_model().objects.create_user(username="catalog-customer")
        cls.trainer = Trainer.objects.create(name="Joana")

    def setUp(self):
        self.client.force_login(self.staff)
        self.url = reverse("backoffice:catalog_service_create")

    def review(self, **overrides):
        return self.client.post(
            self.url,
            {
                "action": "review",
                "workflow": CatalogWorkflow.FULL_DAY_SLOT,
                "name_pt": "ATL de férias",
                "name_en": "Holiday daycare",
                "capacity": "12",
                "sale_mode": OfferingMode.PACK,
                "public": "public",
                "price": "75.00",
                "vat": "NOR",
                "pack_uses": "5",
                "pack_validity": "60",
                **overrides,
            },
        )

    def confirm(self, review):
        return self.client.post(self.url, {"action": "save", "review": review.context["review"]})

    def test_creates_pack_with_optional_variant_and_weekly_schedule(self):
        review = self.review(
            level_name="Grupo pequeno",
            offer_name="Pack de 5 sessões",
            add_schedule="on",
            weekdays=["1", "3"],
            starts_on="2027-01-04",
            ends_on="2027-01-22",
            starts_at="08:30",
            ends_at="18:00",
        )
        self.assertContains(review, "Review new service")
        self.assertFalse(CatalogType.objects.filter(created_by=self.staff).exists())

        response = self.confirm(review)
        service = CatalogType.objects.get(created_by=self.staff)
        self.assertRedirects(
            response, reverse("backoffice:catalog_type_detail", args=(service.pk,))
        )
        self.assertTrue(service.slug.startswith("atl-de-ferias-"))
        self.assertEqual(service.default_capacity, 12)
        level = service.levels.get()
        self.assertEqual(level.slug, "grupo-pequeno")
        offer = service.offers.get()
        self.assertTrue(offer.is_public)
        self.assertEqual(offer.level_id, level.pk)
        self.assertEqual(offer.catalog_item.sync_status, CatalogSyncStatus.PENDING)
        self.assertEqual(offer.catalog_item.unit_price_eur, Decimal("75.00"))
        self.assertEqual(offer.activity_offering.mode, OfferingMode.PACK)
        self.assertEqual(offer.activity_offering.included_sessions, 5)
        series = service.session_series.get()
        self.assertEqual(series.weekdays, [1, 3])
        self.assertEqual(series.starts_on, date(2027, 1, 4))
        self.assertEqual(list(series.eligible_levels.all()), [level])
        self.assertFalse(ActivitySession.objects.filter(catalog_type=service).exists())
        self.assertRedirects(self.confirm(review), response.url)
        self.assertEqual(CatalogType.objects.filter(created_by=self.staff).count(), 1)

    def test_timed_subscription_uses_real_recurring_terms(self):
        review = self.review(
            workflow=CatalogWorkflow.TIMED_SLOT,
            sale_mode=OfferingMode.SUBSCRIPTION,
            name_pt="Treino mensal",
            weekly_allowance="3",
            frequency=EasypayFrequency.MONTHLY,
            public="team",
            add_schedule="on",
            weekdays=["1"],
            starts_on="2027-01-04",
            ends_on="2027-01-04",
            starts_at="09:00",
            ends_at="10:00",
        )
        self.assertTrue(review.context["form"].has_error("trainer"))
        review = self.review(
            workflow=CatalogWorkflow.TIMED_SLOT,
            sale_mode=OfferingMode.SUBSCRIPTION,
            name_pt="Treino mensal",
            weekly_allowance="3",
            frequency=EasypayFrequency.MONTHLY,
            public="team",
            add_schedule="on",
            weekdays=["1"],
            starts_on="2027-01-04",
            ends_on="2027-01-04",
            starts_at="09:00",
            ends_at="10:00",
            trainer=self.trainer.pk,
        )
        self.assertEqual(self.confirm(review).status_code, 302)
        service = CatalogType.objects.get(created_by=self.staff)
        offer = service.offers.get()
        self.assertFalse(offer.is_public)
        self.assertEqual(offer.activity_offering.billing_frequency, EasypayFrequency.MONTHLY)
        self.assertEqual(offer.activity_offering.sessions_per_week, 3)
        self.assertEqual(list(service.session_series.get().trainers.all()), [self.trainer])

    def test_schedule_with_nonexistent_local_time_cannot_reach_review(self):
        with timezone.override("Europe/Lisbon"):
            response = self.review(
                add_schedule="on",
                weekdays=["7"],
                starts_on="2027-03-28",
                ends_on="2027-03-28",
                starts_at="01:10",
                ends_at="02:30",
            )
        self.assertTrue(response.context["form"].has_error("starts_at", "ambiguous_timezone"))
        self.assertFalse(response.context["review"])
        self.assertFalse(CatalogType.objects.filter(created_by=self.staff).exists())

    def test_guided_creation_requires_confirmation_for_more_than_one_year(self):
        schedule = {
            "add_schedule": "on",
            "weekdays": ["1"],
            "starts_on": "2027-01-04",
            "ends_on": "2028-01-10",
            "starts_at": "08:30",
            "ends_at": "18:00",
        }
        response = self.review(**schedule)
        self.assertContains(response, "Planned sessions before closures: 54.")
        self.assertTrue(response.context["form"].has_error("confirm_long_schedule", "required"))
        self.assertFalse(response.context["review"])

        review = self.review(**schedule, confirm_long_schedule="on")
        self.assertEqual(self.confirm(review).status_code, 302)
        self.assertEqual(CatalogType.objects.get(created_by=self.staff).session_series.count(), 1)

    def test_hotel_uses_nightly_price_without_activity_offering(self):
        impossible = self.review(workflow=CatalogWorkflow.DATE_RANGE, sale_mode=OfferingMode.PACK)
        self.assertTrue(impossible.context["form"].has_error("sale_mode"))
        review = self.review(workflow=CatalogWorkflow.DATE_RANGE, sale_mode=OfferingMode.ONE_OFF)
        self.assertEqual(self.confirm(review).status_code, 302)

        service = CatalogType.objects.get(created_by=self.staff)
        self.assertEqual(service.default_cancellation_notice_hours, 168)
        self.assertTrue(available_stays().filter(catalog_type=service).exists())
        self.assertFalse(hasattr(service.offers.get(), "activity_offering"))

    def test_atomic_creation_rolls_back_service_and_price_on_schedule_failure(self):
        review = self.review(
            add_schedule="on",
            weekdays=["1"],
            starts_on="2027-01-04",
            ends_on="2027-01-22",
            starts_at="08:30",
            ends_at="18:00",
        )
        previous_items = CatalogItem.objects.count()
        with patch(
            "backoffice.catalog_service_create.SessionSeriesForm.save",
            side_effect=ValidationError("Failed"),
        ):
            response = self.confirm(review)
        self.assertContains(response, "The service could not be created")
        self.assertContains(response, "data-error-focus", count=1)
        self.assertFalse(CatalogType.objects.filter(created_by=self.staff).exists())
        self.assertEqual(CatalogItem.objects.count(), previous_items)

    def test_confirmation_requires_staff_authorization(self):
        review = self.review()
        self.client.force_login(self.customer)
        self.assertEqual(self.client.get(self.url).status_code, 403)
        self.assertEqual(self.confirm(review).status_code, 403)
        self.assertFalse(CatalogType.objects.filter(created_by=self.staff).exists())
