from datetime import timedelta
from decimal import Decimal
from unittest.mock import patch

from django.conf import settings
from django.db import IntegrityError
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from discounts.models import (
    Promotion,
    PromotionChangeType,
    PromotionRedemption,
    PurchaseKind,
    SaleChannel,
)
from hotel.tests.factories import create_account, create_pet


class PromotionManagementViewTests(TestCase):
    def setUp(self):
        self.staff = create_account(username="promotion-staff", staff=True)
        self.customer = create_account(username="promotion-customer")
        self.list_url = reverse("discounts:promotion_list")

    def promotion_payload(self, **overrides):
        values = {
            "code": "summer-10",
            "name": "Summer care",
            "discount_type": "percentage",
            "value": "10",
            "eligible_sale_channels": [SaleChannel.DATE_RANGE],
            "eligible_breeds": "",
            "starts_at": "",
            "ends_at": "",
            "service_starts_on": "",
            "service_ends_on": "",
            "minimum_eligible_amount_eur": "",
            "max_redemptions": "",
            "max_redemptions_per_customer": "",
            "is_active": "on",
        }
        values.update(overrides)
        return values

    def existing_promotion(self, code="CARE", **overrides):
        values = {
            "code": code,
            "name": "Customer care",
            "discount_type": "percentage",
            "value": Decimal("10"),
            "eligible_sale_channels": [SaleChannel.DATE_RANGE],
        }
        return Promotion.objects.create(**(values | overrides))

    def test_status_filter_uses_the_same_availability_as_the_badges(self):
        self.client.force_login(self.staff.user)
        now = timezone.now()
        expired = self.existing_promotion("EXPIRED", ends_at=now - timedelta(days=1))
        scheduled = self.existing_promotion("SCHEDULED", starts_at=now + timedelta(days=1))
        enabled = self.existing_promotion("ACTIVE")
        inactive = self.existing_promotion("INACTIVE", is_active=False, ends_at=expired.ends_at)
        limited = self.existing_promotion("LIMITED", max_redemptions=1)
        PromotionRedemption.objects.create(
            promotion=limited,
            customer=self.customer,
            purchase_kind=PurchaseKind.HOTEL_BOOKING,
            purchase_reference="hotel-booking:test-status",
            active_purchase_reference="hotel-booking:test-status",
            subtotal_amount_eur=20,
            eligible_amount_eur=20,
            discount_amount_eur=2,
            code_snapshot=limited.code,
            name_snapshot=limited.name,
            discount_type_snapshot=limited.discount_type,
            value_snapshot=limited.value,
        )

        for state, expected in (
            ("expired", expired),
            ("scheduled", scheduled),
            ("active", enabled),
            ("inactive", inactive),
            ("exhausted", limited),
        ):
            with self.subTest(state=state):
                response = self.client.get(self.list_url, {"status": state})
                self.assertEqual(list(response.context["promotions"]), [expected])
                self.assertContains(response, f"promotion-badge-{state}")

    def test_listing_explains_each_configured_validity_boundary(self):
        self.client.force_login(self.staff.user)
        now = timezone.now()
        self.existing_promotion("START", starts_at=now)
        self.existing_promotion("END", ends_at=now + timedelta(days=1))
        self.existing_promotion("OPEN")
        response = self.client.get(self.list_url, HTTP_ACCEPT_LANGUAGE="en")
        self.assertContains(response, "<dt>Valid from</dt>", count=1, html=True)
        self.assertContains(response, "<dt>Valid until</dt>", count=1, html=True)

    def test_anonymous_user_is_redirected_to_login(self):
        response = self.client.get(self.list_url)

        self.assertEqual(response.status_code, 302)
        self.assertIn(reverse("accounts:login"), response.url)

    def test_customer_cannot_open_management(self):
        self.client.force_login(self.customer.user)

        response = self.client.get(self.list_url)

        self.assertEqual(response.status_code, 403)

    def test_audience_search_is_staff_only_and_matches_customer_details(self):
        search_url = reverse(
            "discounts:promotion_audience_search",
            args=("customers",),
        )
        self.client.force_login(self.customer.user)
        self.assertEqual(self.client.get(search_url).status_code, 403)

        self.client.force_login(self.staff.user)
        response = self.client.get(search_url, {"q": self.customer.user.email})

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["results"][0]["id"], self.customer.pk)
        self.assertEqual(
            response.json()["results"][0]["description"],
            self.customer.user.email,
        )

    def test_audience_search_paginates_large_customer_lists(self):
        for index in range(25):
            create_account(username=f"search-customer-{index:02d}")
        self.client.force_login(self.staff.user)

        response = self.client.get(
            reverse(
                "discounts:promotion_audience_search",
                args=("customers",),
            ),
            {"q": "search-customer", "page": 1},
        )

        payload = response.json()
        self.assertEqual(len(payload["results"]), 20)
        self.assertEqual(payload["next_page"], 2)

    def test_breed_search_returns_existing_breeds_without_case_duplicates(self):
        first_pet = create_pet(self.customer, name="First breed dog")
        first_pet.breed = "Border Collie"
        first_pet.save(update_fields=("breed", "updated_at"))
        second_customer = create_account(username="second-breed-owner")
        second_pet = create_pet(second_customer, name="Second breed dog")
        second_pet.breed = "border collie"
        second_pet.save(update_fields=("breed", "updated_at"))
        self.client.force_login(self.staff.user)

        response = self.client.get(
            reverse("discounts:promotion_audience_search", args=("breeds",)),
            {"q": "collie"},
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(response.json()["results"]), 1)
        self.assertEqual(response.json()["results"][0]["label"].casefold(), "border collie")

    def test_staff_can_create_an_audited_promotion(self):
        self.client.force_login(self.staff.user)

        response = self.client.post(
            reverse("discounts:promotion_create"),
            self.promotion_payload(),
        )

        promotion = Promotion.objects.get()
        self.assertRedirects(
            response,
            reverse("discounts:promotion_update", kwargs={"pk": promotion.pk}),
        )
        self.assertEqual(promotion.code, "SUMMER-10")
        event = promotion.change_events.get()
        self.assertEqual(event.change_type, PromotionChangeType.CREATED)
        self.assertEqual(event.actor, self.staff.user)

    def test_review_shows_the_exact_example_without_saving_then_can_confirm(self):
        self.client.force_login(self.staff.user)
        url = reverse("discounts:promotion_create")
        payload = self.promotion_payload(
            action="review",
            value="12.50",
            minimum_eligible_amount_eur="80.00",
            eligible_sale_channels=[SaleChannel.SUBSCRIPTION],
            customers=[self.customer.pk],
        )

        review = self.client.post(url, payload)

        self.assertContains(review, "Review discount")
        self.assertContains(review, "including renewals")
        self.assertEqual(review.context["example_total"], Decimal("70.00"))
        self.assertFalse(Promotion.objects.exists())
        payload["action"] = "save"
        self.client.post(url, payload)
        promotion = Promotion.objects.get()
        self.assertEqual(list(promotion.customers.all()), [self.customer])

    def test_no_script_audience_search_preserves_draft_without_saving(self):
        self.client.force_login(self.staff.user)
        url = reverse("discounts:promotion_create")

        response = self.client.post(
            url,
            self.promotion_payload(
                action="search:customers", **{"search-customers": self.customer.user.email}
            ),
        )

        self.assertContains(response, self.customer.user.email)
        self.assertEqual(response.context["form"]["value"].value(), "10")
        self.assertFalse(Promotion.objects.exists())

    def test_staff_update_preserves_a_change_history(self):
        promotion = Promotion.objects.create(
            code="CARE",
            name="Customer care",
            discount_type="fixed",
            value=Decimal("5.00"),
            eligible_sale_channels=[SaleChannel.DATE_RANGE],
        )
        self.client.force_login(self.staff.user)

        response = self.client.post(
            reverse("discounts:promotion_update", kwargs={"pk": promotion.pk}),
            self.promotion_payload(
                code="CARE",
                name="Updated customer care",
                discount_type="fixed",
                value="7.50",
                expected_updated_at=promotion.updated_at.isoformat(),
            ),
        )

        self.assertRedirects(
            response,
            reverse("discounts:promotion_update", kwargs={"pk": promotion.pk}),
        )
        event = promotion.change_events.get(change_type=PromotionChangeType.UPDATED)
        self.assertEqual(event.details["changes"]["name"]["from"], "Customer care")
        self.assertEqual(event.details["changes"]["name"]["to"], "Updated customer care")

    def test_staff_can_deactivate_without_deleting_history(self):
        promotion = Promotion.objects.create(
            code="PAUSE",
            name="Temporary offer",
            discount_type="fixed",
            value=Decimal("2.00"),
            eligible_sale_channels=[SaleChannel.DATE_RANGE],
        )
        self.client.force_login(self.staff.user)

        response = self.client.post(
            reverse("discounts:promotion_toggle", kwargs={"pk": promotion.pk}),
            {"state": "inactive", "expected_updated_at": promotion.updated_at.isoformat()},
        )

        self.assertRedirects(response, self.list_url)
        promotion.refresh_from_db()
        self.assertFalse(promotion.is_active)
        self.assertTrue(
            promotion.change_events.filter(
                change_type=PromotionChangeType.DEACTIVATED,
                actor=self.staff.user,
            ).exists()
        )

    def test_repeated_explicit_deactivation_does_not_reactivate_the_code(self):
        self.client.force_login(self.staff.user)
        self.client.post(reverse("discounts:promotion_create"), self.promotion_payload())
        promotion = Promotion.objects.get()
        url = reverse("discounts:promotion_toggle", kwargs={"pk": promotion.pk})

        data = {"state": "inactive", "expected_updated_at": promotion.updated_at.isoformat()}
        for _ in range(2):
            self.assertRedirects(self.client.post(url, data), self.list_url)

        promotion.refresh_from_db()
        self.assertFalse(promotion.is_active)
        self.assertEqual(
            promotion.change_events.filter(change_type=PromotionChangeType.DEACTIVATED).count(), 1
        )

    def test_stale_review_cannot_overwrite_a_more_recent_management_change(self):
        self.client.force_login(self.staff.user)
        self.client.post(reverse("discounts:promotion_create"), self.promotion_payload())
        promotion = Promotion.objects.get()
        url = reverse("discounts:promotion_update", kwargs={"pk": promotion.pk})
        old_version = promotion.updated_at.isoformat()
        self.client.post(
            reverse("discounts:promotion_toggle", kwargs={"pk": promotion.pk}),
            {"state": "inactive", "expected_updated_at": old_version},
        )

        response = self.client.post(
            url, self.promotion_payload(action="save", expected_updated_at=old_version)
        )

        self.assertContains(response, "This discount changed.")
        promotion.refresh_from_db()
        self.assertFalse(promotion.is_active)

    def test_database_code_conflict_is_inline_and_can_be_corrected_after_review(self):
        self.client.force_login(self.staff.user)
        self.client.cookies[settings.LANGUAGE_COOKIE_NAME] = "pt"
        url = reverse("discounts:promotion_create")
        payload = self.promotion_payload(action="review", customers=[self.customer.pk])
        self.assertTrue(self.client.post(url, payload).context["reviewing"])
        winning_promotion = self.existing_promotion("SUMMER-10")

        # A concurrent write can win after form validation and before the insert.
        payload["action"] = "save"
        with patch("discounts.forms.PromotionForm.validate_unique"):
            response = self.client.post(url, payload)

        self.assertContains(response, "Este código já está em uso. Escolha outro código.")
        self.assertTrue(response.context["form"].has_error("code", "unique"))
        self.assertEqual(list(Promotion.objects.all()), [winning_promotion])
        payload.update(action="review", code="summer-11")
        self.assertTrue(self.client.post(url, payload).context["reviewing"])
        payload["action"] = "save"
        new_promotion_url = self.client.post(url, payload).url
        promotion = Promotion.objects.get(code="SUMMER-11")
        self.assertEqual(
            new_promotion_url, reverse("discounts:promotion_update", args=[promotion.pk])
        )
        self.assertEqual(list(promotion.customers.all()), [self.customer])
        self.assertEqual(promotion.change_events.count(), 1)

    def test_update_code_conflict_preserves_draft_and_original_promotion(self):
        self.client.force_login(self.staff.user)
        promotion = self.existing_promotion()
        self.existing_promotion("SUMMER-10")
        url = reverse("discounts:promotion_update", args=[promotion.pk])
        payload = self.promotion_payload(
            action="save",
            name="Draft name",
            expected_updated_at=promotion.updated_at.isoformat(),
        )
        with patch("discounts.forms.PromotionForm.validate_unique"):
            response = self.client.post(url, payload)

        form = response.context["form"]
        self.assertContains(response, "This code is already in use. Choose a different code.")
        self.assertEqual(form["name"].value(), "Draft name")
        self.assertEqual(form["expected_updated_at"].value(), promotion.updated_at.isoformat())
        promotion.refresh_from_db()
        self.assertEqual((promotion.code, promotion.name), ("CARE", "Customer care"))
        self.assertFalse(promotion.change_events.exists())

    def test_unrelated_integrity_error_rolls_back_the_write(self):
        self.client.force_login(self.staff.user)
        with (
            patch(
                "discounts.views.PromotionChangeEvent.objects.create",
                side_effect=IntegrityError("unrelated integrity error"),
            ),
            self.assertRaises(IntegrityError),
        ):
            self.client.post(reverse("discounts:promotion_create"), self.promotion_payload())
        self.assertFalse(Promotion.objects.exists())

    def test_stale_activation_is_rejected_after_another_staff_edits_an_inactive_discount(self):
        self.client.force_login(self.staff.user)
        promotion = self.existing_promotion(is_active=False)
        edit_url = reverse("discounts:promotion_update", args=[promotion.pk])
        toggle_url = reverse("discounts:promotion_toggle", args=[promotion.pk])
        original_page = self.client.get(edit_url)
        version = original_page.context["form"]["expected_updated_at"].value()
        self.assertContains(original_page, f'name="expected_updated_at" value="{version}"', count=2)

        other_staff = create_account(username="promotion-other-staff", staff=True)
        self.client.force_login(other_staff.user)
        self.client.post(
            edit_url,
            self.promotion_payload(code=promotion.code, value="99", expected_updated_at=version),
        )
        self.client.force_login(self.staff.user)
        response = self.client.post(
            toggle_url, {"state": "active", "expected_updated_at": version}, follow=True
        )

        self.assertContains(response, "This discount changed.")
        promotion.refresh_from_db()
        self.assertFalse(promotion.is_active)
        self.assertEqual(promotion.value, Decimal("99"))
        self.assertFalse(
            promotion.change_events.filter(change_type=PromotionChangeType.ACTIVATED).exists()
        )

    def test_toggle_requires_an_explicit_state_and_a_version_for_either_direction(self):
        self.client.force_login(self.staff.user)
        promotion = self.existing_promotion()
        url = reverse("discounts:promotion_toggle", args=[promotion.pk])
        version = promotion.updated_at.isoformat()
        for payload in (
            {},
            {"state": "inactive"},
            {"expected_updated_at": version},
            {"state": "toggle", "expected_updated_at": version},
        ):
            with self.subTest(payload=payload):
                response = self.client.post(url, payload, follow=True)
                self.assertContains(response, "Reload this discount before making changes.")
        promotion.refresh_from_db()
        self.assertTrue(promotion.is_active)
        self.assertFalse(promotion.change_events.exists())

    def test_no_script_search_and_back_to_edit_preserve_the_original_version(self):
        self.client.force_login(self.staff.user)
        promotion = self.existing_promotion()
        url = reverse("discounts:promotion_update", args=[promotion.pk])
        version = self.client.get(url).context["form"]["expected_updated_at"].value()
        payload = self.promotion_payload(
            code=promotion.code, value="25", expected_updated_at=version
        )
        review = self.client.post(url, payload | {"action": "review"})
        self.assertContains(review, f'name="expected_updated_at" value="{version}"', count=1)

        promotion.name = "Changed elsewhere"
        promotion.save(update_fields=("name", "updated_at"))
        returned = self.client.post(url, payload | {"action": "edit"})
        searched = self.client.post(url, payload | {"action": "search:customers"})
        for response in (returned, searched):
            self.assertContains(response, f'name="expected_updated_at" value="{version}"', count=2)
            self.assertEqual(response.context["form"]["value"].value(), "25")
        stale = self.client.post(url, payload | {"action": "review"})
        self.assertContains(stale, "This discount changed.")
        self.assertFalse(stale.context.get("reviewing"))

    def test_edit_without_a_version_cannot_review_or_save(self):
        self.client.force_login(self.staff.user)
        promotion = self.existing_promotion()
        url = reverse("discounts:promotion_update", args=[promotion.pk])
        for action in ("search:customers", "edit", "review", "save"):
            with self.subTest(action=action):
                response = self.client.post(
                    url, self.promotion_payload(code=promotion.code, action=action)
                )
                self.assertFalse(response.context["form"]["expected_updated_at"].value())
                if action in ("review", "save"):
                    self.assertContains(response, "Reload this discount before making changes.")
        self.assertFalse(promotion.change_events.exists())
