from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal
from threading import Barrier
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.db import IntegrityError, connections
from django.test import Client, TestCase, TransactionTestCase, skipUnlessDBFeature
from django.urls import reverse

from activities.models import OfferingMode
from activities.tests.factories import create_offering
from catalog.models import (
    EXTRA_CATALOG_SLUG,
    AddOnAvailability,
    CatalogLevel,
    CatalogOffer,
    CatalogType,
    CatalogWorkflow,
)
from hotel.models import CatalogItem, CatalogItemOrigin, CatalogSyncStatus
from hotel.services.bookings import available_extras
from hotel.tests.factories import create_catalog_item, create_catalog_offer

from .catalog_extras import extras_url


class CatalogExtraCreationTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.staff = get_user_model().objects.create_user(username="extra-editor", is_staff=True)
        cls.customer = get_user_model().objects.create_user(username="regular-customer")
        cls.stay = create_catalog_offer(create_catalog_item(remote_id="extra-tests-stay"))
        cls.hotel = cls.stay.catalog_type
        cls.hotel_level = CatalogLevel.objects.create(
            catalog_type=cls.hotel, name="Suite", slug="suite"
        )
        cls.atl = CatalogType.objects.create(
            name="ATL test",
            slug="atl-extra-creation",
            workflow=CatalogWorkflow.FULL_DAY_SLOT,
            default_capacity=12,
        )
        cls.atl_level = CatalogLevel.objects.create(
            catalog_type=cls.atl, name="Grupo", slug="grupo"
        )
        cls.source = CatalogType.objects.create(
            name="Banho", slug="banho-extra-tests", workflow=CatalogWorkflow.FLEXIBLE
        )
        cls.old = create_offering(
            mode=OfferingMode.ONE_OFF,
            catalog_type=cls.source,
            level_name="",
            remote_id="existing-extra",
        ).catalog_offer
        cls.pending = create_offering(
            mode=OfferingMode.ONE_OFF,
            catalog_type=cls.source,
            level_name="",
            remote_id="pending-extra",
        ).catalog_offer
        cls.previous_assignment = AddOnAvailability.objects.create(
            target_type=cls.hotel,
            add_on=cls.old,
            created_by=cls.staff,
        )

    def setUp(self):
        self.client.force_login(self.staff)
        self.create_url = reverse("backoffice:catalog_extra_create")
        self.extras_url = reverse("backoffice:catalog_optional_services")
        self.hotel_target = f"type:{self.hotel.pk}"

    def review(self, **overrides):
        return self.client.post(
            self.create_url,
            {
                "action": "review",
                "name_pt": "Escovagem diária",
                "name_en": "",
                "unit_price_eur": "12.35",
                "tax_code": "NOR",
                "destinations": [self.hotel_target, f"level:{self.atl_level.pk}"],
                **overrides,
            },
        )

    def test_extras_landing_never_preselects_a_service(self):
        response = self.client.get(self.extras_url)

        self.assertIsNone(response.context["target_type"])
        self.assertEqual(response.context["form"]["target"].value(), "")
        self.assertContains(response, f'href="{self.create_url}"')
        self.assertNotContains(response, 'id="optional-service-picker"')

        creation = self.client.get(self.create_url)
        self.assertEqual(creation.context["form"]["destinations"].value(), [])

    def test_clean_contextual_creation_returns_to_the_actual_assignment(self):
        workspace = self.client.get(self.extras_url, {"target": self.hotel_target})
        begin = self.client.post(
            self.create_url,
            {
                "action": "begin",
                "target": self.hotel_target,
                "baseline": workspace.context["baseline_selection"],
                "add_on_ids": [self.old.pk],
            },
        )
        self.assertEqual(begin.context["draft"], "")
        self.assertEqual(begin.context["form"]["destinations"].value(), [self.hotel_target])

        target = f"level:{self.atl_level.pk}"
        review = self.review(return_target=self.hotel_target, destinations=[target])
        self.assertRedirects(
            self.client.post(
                self.create_url, {"action": "save", "review": review.context["review"]}
            ),
            extras_url(target),
        )

    def test_inactive_destination_never_opens_the_editor_for_another_service(self):
        CatalogType.objects.filter(pk=self.hotel.pk).update(is_active=False)
        inactive_url = extras_url(self.hotel_target)

        response = self.client.get(inactive_url)
        self.assertIsNone(response.context["target_type"])
        self.assertContains(response, "Choose a valid service destination.")
        self.assertNotContains(response, 'id="optional-service-picker"')
        self.assertNotContains(response, "Create a catalog type first")
        default = self.client.get(self.extras_url)
        self.assertIsNone(default.context["target_type"])

        service = self.client.get(reverse("backoffice:catalog_type_detail", args=[self.hotel.pk]))
        self.assertNotContains(service, inactive_url)

    def test_inactive_public_extra_remains_editable_but_is_marked_unavailable(self):
        CatalogOffer.objects.filter(pk=self.old.pk).update(is_active=False, is_public=True)
        response = self.client.get(extras_url(self.hotel_target))
        self.assertContains(response, "Unavailable")
        self.assertContains(
            response, reverse("backoffice:catalog_offer_edit", args=[self.source.pk, self.old.pk])
        )
        self.assertFalse(available_extras(self.stay).filter(pk=self.old.pk).exists())

    def test_staff_creates_extra_available_to_book_with_one_fiscal_item(self):
        review = self.review(
            destinations=[
                self.hotel_target,
                f"level:{self.hotel_level.pk}",
                f"level:{self.atl_level.pk}",
            ]
        )

        self.assertContains(review, "Review extra")
        self.assertFalse(
            CatalogOffer.objects.filter(catalog_type__slug=EXTRA_CATALOG_SLUG).exists()
        )
        self.assertEqual(
            review.context["form"].cleaned_data["destinations"],
            [self.hotel_target, f"level:{self.atl_level.pk}"],
        )

        response = self.client.post(
            self.create_url, {"action": "save", "review": review.context["review"]}
        )

        self.assertRedirects(response, extras_url(self.hotel_target))
        offer = CatalogOffer.objects.get(catalog_type__slug=EXTRA_CATALOG_SLUG)
        self.assertEqual(offer.name_pt, "Escovagem diária")
        self.assertEqual(offer.created_by, self.staff)
        self.assertFalse(offer.is_standalone)
        self.assertTrue(offer.is_public)
        self.assertEqual(offer.activity_offering.mode, OfferingMode.ONE_OFF)
        self.assertEqual(offer.catalog_item.origin, CatalogItemOrigin.WEBSITE)
        self.assertEqual(offer.catalog_item.unit_price_eur, Decimal("12.35"))
        self.assertEqual(offer.catalog_item.tax_code, "NOR")
        self.assertEqual(offer.catalog_item.sync_status, CatalogSyncStatus.PENDING)
        self.assertEqual(
            set(
                offer.add_on_availabilities.values_list("target_type", "target_level", "created_by")
            ),
            {
                (self.hotel.pk, None, self.staff.pk),
                (self.atl.pk, self.atl_level.pk, self.staff.pk),
            },
        )
        self.assertTrue(available_extras(self.stay).filter(pk=offer.pk).exists())
        self.assertNotContains(self.client.get(reverse("frontoffice:pricing")), offer.name_pt)
        self.assertNotContains(self.client.get(reverse("activities:offering_list")), offer.name_pt)

    def test_same_review_creates_one_extra_even_when_a_destination_later_closes(self):
        target = f"level:{self.atl_level.pk}"
        review = self.review(destinations=[target, self.hotel_target])
        confirmation = {"action": "save", "review": review.context["review"]}
        first = self.client.post(self.create_url, confirmation)
        self.assertRedirects(first, extras_url(target), fetch_redirect_response=False)
        self.atl_level.is_active = False
        self.atl_level.save(update_fields=("is_active",))

        replay = self.client.post(self.create_url, confirmation)

        self.assertRedirects(replay, first.url, fetch_redirect_response=False)
        offer = CatalogOffer.objects.get(catalog_type__slug=EXTRA_CATALOG_SLUG)
        self.assertEqual(offer.add_on_availabilities.count(), 2)
        self.assertEqual(CatalogItem.objects.filter(origin=CatalogItemOrigin.WEBSITE).count(), 1)

    def test_separate_reviews_can_create_two_extras_with_the_same_name(self):
        for _ in range(2):
            review = self.review()
            response = self.client.post(
                self.create_url, {"action": "save", "review": review.context["review"]}
            )
            self.assertEqual(response.status_code, 302)
        offers = CatalogOffer.objects.filter(catalog_type__slug=EXTRA_CATALOG_SLUG)
        self.assertEqual(offers.count(), 2)
        self.assertEqual(set(offers.values_list("name_pt", flat=True)), {"Escovagem diária"})
        self.assertEqual(offers.values("catalog_item_id").distinct().count(), 2)

    def test_stale_workspace_does_not_remove_an_extra_created_in_another_tab(self):
        initial = self.client.get(self.extras_url, {"target": self.hotel_target})
        baseline = initial.context["baseline_selection"]
        review = self.review(destinations=[self.hotel_target])
        self.client.post(self.create_url, {"action": "save", "review": review.context["review"]})
        offer = CatalogOffer.objects.get(catalog_type__slug=EXTRA_CATALOG_SLUG)

        refreshed = self.client.post(
            self.extras_url,
            {
                "target": self.hotel_target,
                "baseline": baseline,
                "add_on_ids": [self.old.pk, self.pending.pk],
            },
            follow=True,
        )

        self.assertRedirects(refreshed, extras_url(self.hotel_target))
        self.assertContains(refreshed, "This selection is out of date.")
        self.assertEqual(
            set(refreshed.context["saved_optional_service_ids"]), {self.old.pk, offer.pk}
        )
        self.assertFalse(AddOnAvailability.objects.filter(add_on=self.pending).exists())
        portuguese = self.client.post(
            self.extras_url,
            {"target": self.hotel_target, "add_on_ids": [self.old.pk]},
            follow=True,
            HTTP_ACCEPT_LANGUAGE="pt",
        )
        self.assertContains(portuguese, "Esta seleção está desatualizada.")
        self.assertTrue(AddOnAvailability.objects.filter(add_on=offer, is_active=True).exists())
        saved = self.client.post(
            self.extras_url,
            {
                "target": self.hotel_target,
                "baseline": refreshed.context["baseline_selection"],
                "add_on_ids": [self.old.pk, offer.pk, self.pending.pk],
            },
        )
        self.assertRedirects(saved, extras_url(self.hotel_target))
        self.assertTrue(
            AddOnAvailability.objects.filter(add_on=self.pending, is_active=True).exists()
        )

    def test_stale_level_selection_detects_a_change_to_inherited_extras(self):
        target = f"level:{self.hotel_level.pk}"
        initial = self.client.get(self.extras_url, {"target": target})
        review = self.review(destinations=[self.hotel_target])
        self.client.post(self.create_url, {"action": "save", "review": review.context["review"]})

        refreshed = self.client.post(
            self.extras_url,
            {
                "target": target,
                "baseline": initial.context["baseline_selection"],
                "add_on_ids": [self.pending.pk],
            },
            follow=True,
        )

        self.assertContains(refreshed, "This selection is out of date.")
        self.assertFalse(AddOnAvailability.objects.filter(target_level=self.hotel_level).exists())

    def test_destination_choices_start_with_service_and_hide_unusable_targets(self):
        reserved = CatalogType.objects.create(
            slug=EXTRA_CATALOG_SLUG,
            name="Reserved internal type",
            workflow=CatalogWorkflow.TIMED_SLOT,
        )
        inactive = CatalogType.objects.create(
            slug="inactive-extra-target",
            name="Inactive target",
            workflow=CatalogWorkflow.DATE_RANGE,
            is_active=False,
        )
        self.hotel_level.is_active = False
        self.hotel_level.save(update_fields=("is_active",))
        response = self.client.get(self.extras_url)
        choices = dict(
            value
            for _group, group_choices in response.context["form"].fields["target"].choices
            if isinstance(group_choices, (list, tuple))
            for value in group_choices
        )

        self.assertEqual(choices[self.hotel_target], f"{self.hotel.name} · Whole service")
        self.assertEqual(
            choices[f"level:{self.atl_level.pk}"], f"{self.atl.name} · {self.atl_level.name}"
        )
        for target in (
            f"type:{reserved.pk}",
            f"type:{inactive.pk}",
            f"type:{self.source.pk}",
            f"level:{self.hotel_level.pk}",
        ):
            self.assertNotIn(target, choices)
        invalid = self.review(destinations=[f"type:{reserved.pk}"])
        self.assertTrue(invalid.context["form"].errors.get("destinations"))

    def test_contextual_creation_restores_unsaved_changes_without_replacing_saved_extras(self):
        workspace = self.client.get(self.extras_url, {"target": self.hotel_target})
        before = AddOnAvailability.objects.get(pk=self.previous_assignment.pk)
        begin = self.client.post(
            self.create_url,
            {
                "action": "begin",
                "target": self.hotel_target,
                "baseline": workspace.context["baseline_selection"],
                "add_on_ids": [self.pending.pk],
            },
        )
        self.assertContains(begin, "Create extra")
        self.assertEqual(begin.context["form"]["destinations"].value(), [self.hotel_target])

        review = self.review(
            return_target=self.hotel_target,
            draft=begin.context["draft"],
            destinations=[f"level:{self.atl_level.pk}", self.hotel_target],
        )
        restored = self.client.post(
            self.create_url, {"action": "save", "review": review.context["review"]}, follow=True
        )

        self.assertTrue(restored.redirect_chain)
        after = AddOnAvailability.objects.get(pk=before.pk)
        self.assertTrue(after.is_active)
        self.assertEqual(after.updated_at, before.updated_at)
        self.assertFalse(
            AddOnAvailability.objects.filter(target_type=self.hotel, add_on=self.pending).exists()
        )
        selected_ids = {offer.pk for offer in restored.context["selected_optional_services"]}
        new = CatalogOffer.objects.get(catalog_type__slug=EXTRA_CATALOG_SLUG)
        self.assertEqual(selected_ids, {self.pending.pk, new.pk})
        self.assertEqual(
            set(restored.context["saved_optional_service_ids"]), {before.add_on_id, new.pk}
        )

    def test_requires_staff_and_signed_confirmation(self):
        self.client.force_login(self.customer)
        self.assertEqual(self.client.get(self.create_url).status_code, 403)
        self.client.force_login(self.staff)
        response = self.client.post(self.create_url, {"action": "save", "review": "incorrect"})

        self.assertContains(response, "Review the extra again before creating it.")
        self.assertFalse(
            CatalogOffer.objects.filter(catalog_type__slug=EXTRA_CATALOG_SLUG).exists()
        )

    def test_rejects_stale_destinations_and_rolls_back_partial_creation(self):
        review = self.review()
        self.atl_level.is_active = False
        self.atl_level.save(update_fields=["is_active"])
        response = self.client.post(
            self.create_url, {"action": "save", "review": review.context["review"]}
        )
        self.assertTrue(response.context["form"].errors.get("destinations"))
        self.assertFalse(CatalogType.objects.filter(slug=EXTRA_CATALOG_SLUG).exists())

        items_before = CatalogItem.objects.count()
        review = self.review(destinations=[self.hotel_target])
        with patch("catalog.models.AddOnAvailability.save", side_effect=IntegrityError):
            failed = self.client.post(
                self.create_url, {"action": "save", "review": review.context["review"]}
            )

        self.assertContains(failed, "The extra could not be created.")
        self.assertEqual(CatalogItem.objects.count(), items_before)
        self.assertFalse(CatalogType.objects.filter(slug=EXTRA_CATALOG_SLUG).exists())
        self.assertTrue(
            AddOnAvailability.objects.filter(
                pk=self.previous_assignment.pk, is_active=True
            ).exists()
        )


class ConcurrentCatalogExtraCreationTests(TransactionTestCase):
    def concurrent_posts(self, url, requests):
        cookies = self.client.cookies.output(header="", sep=";").strip()
        start = Barrier(len(requests))

        def submit(data):
            try:
                client = Client()
                client.cookies.load(cookies)
                start.wait(timeout=10)
                response = client.post(url, data)
                return response.status_code, response.headers.get("Location")
            finally:
                connections.close_all()

        with ThreadPoolExecutor(max_workers=len(requests)) as executor:
            submissions = [executor.submit(submit, data) for data in requests]
            return [submission.result(timeout=30) for submission in submissions]

    @skipUnlessDBFeature("has_select_for_update")
    def test_concurrent_posts_of_one_review_create_one_offer_item_and_assignment(self):
        staff = get_user_model().objects.create_user(username="concurrent-editor", is_staff=True)
        target = CatalogType.objects.create(
            name="Hotel",
            slug="concurrent-extra-target",
            workflow=CatalogWorkflow.DATE_RANGE,
            default_capacity=8,
        )
        self.client.force_login(staff)
        create_url = reverse("backoffice:catalog_extra_create")
        target_key = f"type:{target.pk}"
        review = self.client.post(
            create_url,
            {
                "action": "review",
                "name_pt": "Escovagem",
                "unit_price_eur": "12.35",
                "tax_code": "NOR",
                "destinations": [target_key],
            },
        )
        confirmation = {"action": "save", "review": review.context["review"]}
        results = self.concurrent_posts(create_url, [confirmation] * 4)

        self.assertEqual(results, [(302, extras_url(target_key))] * 4)
        self.assertEqual(
            CatalogOffer.objects.filter(catalog_type__slug=EXTRA_CATALOG_SLUG).count(), 1
        )
        self.assertEqual(CatalogItem.objects.filter(origin=CatalogItemOrigin.WEBSITE).count(), 1)
        self.assertEqual(AddOnAvailability.objects.filter(target_type=target).count(), 1)

    @skipUnlessDBFeature("has_select_for_update")
    def test_concurrent_saves_with_shared_baseline_only_apply_one_selection(self):
        staff = get_user_model().objects.create_user(username="selection-editor", is_staff=True)
        target = CatalogType.objects.create(
            name="Hotel",
            slug="concurrent-selection-target",
            workflow=CatalogWorkflow.DATE_RANGE,
            default_capacity=8,
        )
        offers = [
            create_offering(
                mode=OfferingMode.ONE_OFF,
                workflow=CatalogWorkflow.FLEXIBLE,
                remote_id=f"concurrent-selection-{index}",
            ).catalog_offer_id
            for index in range(2)
        ]
        self.client.force_login(staff)
        url = reverse("backoffice:catalog_optional_services")
        target_key = f"type:{target.pk}"
        baseline = self.client.get(url, {"target": target_key}).context["baseline_selection"]

        results = self.concurrent_posts(
            url,
            [
                {"target": target_key, "baseline": baseline, "add_on_ids": [offer]}
                for offer in offers
            ],
        )

        self.assertEqual(results, [(302, extras_url(target_key))] * 2)
        winning_assignment = AddOnAvailability.objects.get(target_type=target)
        self.assertIn(winning_assignment.add_on_id, offers)
        self.assertTrue(winning_assignment.is_active)
