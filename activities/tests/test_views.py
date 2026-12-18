from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from unittest.mock import patch

from django.conf import settings
from django.core import mail, signing
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from activities.models import (
    CreditLedgerEntry,
    EntitlementStatus,
    LedgerReason,
    OfferingMode,
)
from activities.services.billing import send_entitlement_payment_link_email
from activities.services.invoicing import _activity_document_line
from activities.tests.factories import create_offering, create_session
from backoffice.models import LegalDocument
from hotel.services.payments import PaymentLinkResult
from hotel.tests.factories import create_account, create_pet


@override_settings(EASYPAY_ENVIRONMENT="sandbox")
class ActivityViewTests(TestCase):
    def setUp(self):
        self.customer = create_account()
        self.pet = create_pet(self.customer)
        self.offering = create_offering()

    def review_purchase(self, *, extra=None):
        url = reverse("activities:purchase", args=(self.offering.pk,))
        data = {"pet": self.pet.pk, **(extra or {})}
        response = self.client.post(url, {**data, "action": "review_purchase"})
        return {
            **data,
            "checkout_review": response.context["checkout_review"],
            "terms_accepted": True,
            "action": "purchase",
        }

    def set_distinct_commercial_and_fiscal_names(self):
        offer = self.offering.catalog_offer
        offer.name_pt = "Pack de quatro dias de férias"
        offer.name_en = "Four holiday days"
        offer.save(update_fields=("name_pt", "name_en"))
        item = offer.catalog_item
        item.name = "ATL 4 DIAS - TABELA EMPRESAS"
        item.save(update_fields=("name",))
        return offer, item

    @patch("activities.services.billing.EasypayClient")
    def test_commercial_names_are_localised_and_part_of_the_signed_review(self, gateway):
        self.client.force_login(self.customer.user)
        offer, item = self.set_distinct_commercial_and_fiscal_names()
        url = reverse("activities:purchase", args=(self.offering.pk,))
        for language, title in (("pt", offer.name_pt), ("en", offer.name_en)):
            with self.subTest(language=language):
                self.client.cookies[settings.LANGUAGE_COOKIE_NAME] = language
                entry = self.client.get(url)
                self.assertContains(entry, title)
                self.assertNotContains(entry, item.name)
                review = self.client.post(url, {"pet": self.pet.pk, "action": "review_purchase"})
                self.assertContains(review, title)
                self.assertNotContains(review, item.name)

        reviewed = self.review_purchase()
        offer.name_en = "Changed before confirmation"
        offer.save(update_fields=("name_en",))
        refused = self.client.post(url, reviewed)

        self.assertContains(refused, "The price or terms changed.")
        self.assertContains(refused, "Changed before confirmation")
        self.assertFalse(self.offering.entitlements.exists())
        gateway.return_value.create_single_payment_link.assert_not_called()

    @patch("activities.services.billing.EasypayClient")
    def test_pending_checkout_payment_email_and_documents_keep_the_purchased_names(self, gateway):
        self.client.force_login(self.customer.user)
        offer, item = self.set_distinct_commercial_and_fiscal_names()
        original_names = {"pt": offer.name_pt, "en": offer.name_en}
        url = reverse("activities:purchase", args=(self.offering.pk,))
        self.client.cookies[settings.LANGUAGE_COOKIE_NAME] = "pt"
        gateway.return_value.create_single_payment_link.return_value = PaymentLinkResult(
            provider_link_id="frozen-name-link",
            url="https://shortener.test.easypay.pt/frozen-name-link",
            qr_code_url="",
            expires_at=timezone.now() + timedelta(days=1),
        )
        response = self.client.post(url, self.review_purchase())
        self.assertEqual(response.status_code, 302)
        entitlement = self.offering.entitlements.get()
        self.assertEqual(entitlement.commercial_names_snapshot, original_names)
        self.assertEqual(entitlement.item_name_snapshot, item.name)
        self.assertIn(
            original_names["pt"],
            gateway.return_value.create_single_payment_link.call_args.kwargs["description"],
        )
        offer.name_pt = "Novo nome PT"
        offer.name_en = "New name EN"
        offer.save(update_fields=("name_pt", "name_en"))

        self.client.cookies[settings.LANGUAGE_COOKIE_NAME] = "en"
        pending = self.client.post(url, {"pet": self.pet.pk, "action": "review_purchase"})
        self.assertContains(pending, original_names["en"])
        self.assertNotContains(pending, offer.name_en)
        self.assertEqual(self.client.post(url, self.review_purchase()).status_code, 302)
        gateway.return_value.create_single_payment_link.assert_called_once()

        send_entitlement_payment_link_email(entitlement)
        self.assertIn(original_names["pt"], mail.outbox[0].subject)
        self.assertIn(original_names["pt"], mail.outbox[0].body)
        self.assertNotIn(item.name, mail.outbox[0].body)
        entitlement.status = EntitlementStatus.ACTIVE
        entitlement.paid_at = timezone.now()
        entitlement.save(update_fields=("status", "paid_at"))
        for view_name, args in (
            ("activities:portal", ()),
            ("activities:payment_return", (entitlement.pk,)),
            ("activities:documents", ()),
        ):
            with self.subTest(view_name=view_name):
                page = self.client.get(reverse(view_name, args=args))
                self.assertContains(page, original_names["en"])
                self.assertNotContains(page, item.name)
        self.assertIn(item.name, _activity_document_line(entitlement, item)["description"])

    @patch("activities.services.billing.EasypayClient")
    def test_privacy_effective_at_lisbon_midnight_invalidates_activity_checkout(self, gateway):
        LegalDocument.objects.create(
            doc_type=LegalDocument.DocumentType.PRIVACY,
            effective_date=date(2027, 5, 3),
        )
        with patch(
            "django.utils.timezone.now", return_value=datetime(2027, 5, 2, 22, 45, tzinfo=UTC)
        ):
            self.client.force_login(self.customer.user)
            reviewed = self.review_purchase()
        with patch(
            "django.utils.timezone.now", return_value=datetime(2027, 5, 2, 23, 10, tzinfo=UTC)
        ):
            rejected = self.client.post(
                reverse("activities:purchase", args=(self.offering.pk,)), reviewed
            )

        self.assertContains(rejected, "The price or terms changed.")
        self.assertFalse(self.offering.entitlements.exists())
        gateway.return_value.create_single_payment_link.assert_not_called()

    def test_public_offering_page_uses_local_catalog_item(self):
        response = self.client.get(reverse("activities:offering_list"))

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, self.offering.catalog_item.name)
        self.assertContains(response, "49.90")
        self.assertContains(response, "Buy")

    def test_purchase_review_links_to_profile_when_billing_data_is_invalid(self):
        self.client.force_login(self.customer.user)
        self.customer.billing_phone = "sem telefone"
        self.customer.save(update_fields=("billing_phone",))
        url = reverse("activities:purchase", args=(self.offering.pk,))
        review = self.client.post(url, {"pet": self.pet.pk, "action": "review_purchase"})

        self.assertContains(review, reverse("accounts:user_change"))
        self.assertContains(review, "Enter a valid phone number.")
        self.assertNotContains(review, "Confirm and continue to Easypay")
        response = self.client.post(
            url,
            {
                "pet": self.pet.pk,
                "action": "purchase",
                "terms_accepted": True,
                "checkout_review": review.context["checkout_review"],
            },
        )
        self.assertContains(response, "Correct the billing details")
        self.assertFalse(self.offering.entitlements.exists())

    def test_subscription_uses_subscribe_call_to_action(self):
        create_offering(mode=OfferingMode.SUBSCRIPTION, remote_id="subscription-offer")

        response = self.client.get(reverse("activities:offering_list"))

        self.assertContains(response, "Subscribe")

    def test_inactive_catalog_offer_is_not_public_or_purchasable(self):
        self.offering.catalog_offer.is_active = False
        self.offering.catalog_offer.save(update_fields=("is_active",))

        listing = self.client.get(reverse("activities:offering_list"))
        self.client.force_login(self.customer.user)
        checkout = self.client.get(reverse("activities:purchase", args=(self.offering.pk,)))

        self.assertNotContains(listing, self.offering.catalog_item.name)
        self.assertEqual(checkout.status_code, 404)

    def test_inactive_level_hides_new_sales_but_preserves_existing_purchases(self):
        level = self.offering.catalog_level
        level.is_active = False
        level.save(update_fields=("is_active",))
        unlevelled = create_offering(level_name="", remote_id="offer-without-level")
        self.offering.entitlements.create(
            customer=self.customer,
            pet=self.pet,
            status=EntitlementStatus.ACTIVE,
            item_name_snapshot="Purchased daycare plan",
            unit_price_eur_snapshot=self.offering.price_eur,
            merchant_reference="existing-daycare-plan",
        )
        self.client.force_login(self.customer.user)

        listing = self.client.get(reverse("activities:offering_list"))
        pricing = self.client.get(reverse("frontoffice:pricing"))
        checkout = self.client.get(reverse("activities:purchase", args=(self.offering.pk,)))
        portal = self.client.get(reverse("activities:portal"))

        self.assertNotIn(self.offering, listing.context["offerings"])
        self.assertIn(unlevelled, listing.context["offerings"])
        pricing_offers = [
            offer for family in pricing.context["families"] for offer in family["services"]
        ]
        self.assertNotIn(self.offering.catalog_offer, pricing_offers)
        self.assertIn(unlevelled.catalog_offer, pricing_offers)
        self.assertEqual(checkout.status_code, 404)
        self.assertContains(portal, "Purchased daycare plan")

    def test_anonymous_purchase_returns_to_checkout_after_authentication(self):
        purchase_url = reverse("activities:purchase", args=(self.offering.pk,))

        response = self.client.get(purchase_url)

        self.assertRedirects(
            response,
            f"{reverse('accounts:login')}?next={purchase_url}",
            fetch_redirect_response=False,
        )

    def test_customer_portal_does_not_expose_another_customer_service(self):
        another_customer = create_account(username="other")
        another_pet = create_pet(another_customer)
        self.offering.entitlements.create(
            customer=another_customer,
            pet=another_pet,
            status=EntitlementStatus.ACTIVE,
            item_name_snapshot="Private plan",
            unit_price_eur_snapshot=self.offering.price_eur,
            merchant_reference="activity-private",
        )
        self.client.force_login(self.customer.user)

        response = self.client.get(reverse("activities:portal"))

        self.assertEqual(response.status_code, 200)
        self.assertNotContains(response, "Private plan")

    def test_staff_portal_never_exposes_customer_payment_url(self):
        entitlement = self.offering.entitlements.create(
            customer=self.customer,
            pet=self.pet,
            status=EntitlementStatus.PENDING,
            item_name_snapshot=self.offering.catalog_item.name,
            unit_price_eur_snapshot=self.offering.price_eur,
            merchant_reference="staff-cannot-pay",
            payment_url="https://shortener.test.easypay.pt/customer-only",
            provider_link_id="link-private",
            payment_expires_at=timezone.now() + timedelta(hours=1),
        )
        staff = create_account(username="portal-staff", staff=True)
        self.client.force_login(staff.user)
        session = self.client.session
        session["assisted_customer_id"] = self.customer.pk
        session.save()

        response = self.client.get(reverse("activities:portal"))

        self.assertContains(response, "Awaiting payment")
        self.assertNotContains(response, entitlement.payment_url)

    @patch("activities.views.create_entitlement")
    def test_purchase_redirects_only_after_service_creates_provider_link(self, create):
        create.return_value = self.offering.entitlements.create(
            customer=self.customer,
            pet=self.pet,
            item_name_snapshot=self.offering.catalog_item.name,
            unit_price_eur_snapshot=self.offering.price_eur,
            merchant_reference="activity-checkout",
            payment_url="https://shortener.test.easypay.pt/secure",
            provider_link_id="link-verified",
            payment_expires_at=timezone.now() + timedelta(hours=1),
        )
        self.client.force_login(self.customer.user)

        response = self.client.post(
            reverse("activities:purchase", args=(self.offering.pk,)),
            self.review_purchase(),
        )

        self.assertRedirects(
            response,
            "https://shortener.test.easypay.pt/secure",
            fetch_redirect_response=False,
        )
        create.assert_called_once()

    @patch("activities.views.send_entitlement_payment_link_email")
    @patch("activities.views.create_entitlement")
    def test_staff_emails_activity_payment_link_instead_of_opening_checkout(
        self,
        create,
        send,
    ):
        entitlement = self.offering.entitlements.create(
            customer=self.customer,
            pet=self.pet,
            item_name_snapshot=self.offering.catalog_item.name,
            unit_price_eur_snapshot=self.offering.price_eur,
            merchant_reference="assisted-activity",
            payment_url="https://shortener.test.easypay.pt/customer-only",
            provider_link_id="link-assisted",
            payment_expires_at=timezone.now() + timedelta(hours=1),
        )
        create.return_value = entitlement
        staff = create_account(username="activity-staff", staff=True)
        self.client.force_login(staff.user)
        session = self.client.session
        session["assisted_customer_id"] = self.customer.pk
        session.save()

        response = self.client.post(
            reverse("activities:purchase", args=(self.offering.pk,)),
            self.review_purchase(),
        )

        self.assertRedirects(
            response,
            reverse("backoffice:user_detail", args=(self.customer.user_id,)),
        )
        self.assertNotIn("assisted_customer_id", self.client.session)
        send.assert_called_once_with(entitlement)
        self.assertFalse(create.call_args.kwargs["notify_customer"])

    @patch("activities.services.billing.EasypayClient")
    def test_activity_purchase_requires_re_review_after_catalog_price_changes(self, easypay):
        self.client.force_login(self.customer.user)
        url = reverse("activities:purchase", args=(self.offering.pk,))
        original = self.review_purchase()
        item = self.offering.catalog_item
        item.unit_price_eur = Decimal("59.90")
        item.save(update_fields=("unit_price_eur",))
        revised = self.review_purchase()

        rejected = self.client.post(url, original)

        self.assertContains(rejected, "The price or terms changed.")
        self.assertContains(rejected, "59.90")
        self.assertFalse(self.offering.entitlements.exists())
        easypay.return_value.create_single_payment_link.assert_not_called()

        easypay.return_value.create_single_payment_link.return_value = PaymentLinkResult(
            "link-verified",
            "https://shortener.test.easypay.pt/reviewed",
            "",
            timezone.now() + timedelta(days=1),
        )
        self.assertRedirects(
            self.client.post(url, revised),
            "https://shortener.test.easypay.pt/reviewed",
            fetch_redirect_response=False,
        )
        self.assertEqual(self.offering.entitlements.get().total_price_eur, Decimal("59.90"))

    @patch("activities.services.billing.EasypayClient")
    def test_activity_billing_change_requotes_without_putting_identity_in_the_token(self, easypay):
        self.client.force_login(self.customer.user)
        self.customer.user.first_name = "Original billing name"
        self.customer.user.save(update_fields=("first_name",))
        url = reverse("activities:purchase", args=(self.offering.pk,))
        review = self.client.post(url, {"pet": self.pet.pk, "action": "review_purchase"})
        self.assertContains(review, "Original billing name")
        self.assertContains(review, self.customer.tax_number)
        confirmation = review.context["checkout_review"]
        decoded = signing.loads(confirmation, salt="activity-checkout")
        self.assertNotIn("Original billing name", repr(decoded))
        self.assertNotIn(self.customer.tax_number, repr(decoded))
        self.customer.tax_number = "987654321"
        self.customer.save(update_fields=("tax_number",))

        rejected = self.client.post(
            url,
            {
                "pet": self.pet.pk,
                "action": "purchase",
                "terms_accepted": True,
                "checkout_review": confirmation,
            },
        )

        self.assertContains(rejected, "987654321")
        self.assertFalse(self.offering.entitlements.exists())
        easypay.return_value.create_single_payment_link.assert_not_called()

    @patch("activities.services.billing.EasypayClient")
    def test_frozen_link_and_paid_form_replay_do_not_create_a_new_purchase(self, easypay):
        self.client.force_login(self.customer.user)
        url = reverse("activities:purchase", args=(self.offering.pk,))
        gateway = easypay.return_value.create_single_payment_link
        gateway.side_effect = [
            PaymentLinkResult(
                "link-old",
                "https://shortener.test.easypay.pt/original",
                "",
                timezone.now() + timedelta(days=1),
            ),
            PaymentLinkResult(
                "link-new",
                "https://shortener.test.easypay.pt/new",
                "",
                timezone.now() + timedelta(days=1),
            ),
        ]
        original = self.review_purchase()
        self.client.post(url, original)
        entitlement = self.offering.entitlements.get()
        item = self.offering.catalog_item
        item.unit_price_eur = Decimal("59.90")
        item.save(update_fields=("unit_price_eur",))

        reused = self.review_purchase()
        self.assertRedirects(
            self.client.post(url, reused),
            "https://shortener.test.easypay.pt/original",
            fetch_redirect_response=False,
        )
        self.assertEqual(entitlement.checkout_intents.count(), 2)
        self.assertEqual(entitlement.total_price_eur, Decimal("49.90"))
        entitlement.status = EntitlementStatus.ACTIVE
        entitlement.paid_at = timezone.now()
        entitlement.save(update_fields=("status", "paid_at"))

        self.assertRedirects(self.client.post(url, reused), reverse("activities:portal"))
        gateway.assert_called_once()
        self.client.post(url, self.review_purchase())
        self.assertEqual(gateway.call_count, 2)
        self.assertEqual(self.offering.entitlements.count(), 2)

    def test_session_reservation_requires_owned_entitlement(self):
        entitlement = self.offering.entitlements.create(
            customer=self.customer,
            pet=self.pet,
            status=EntitlementStatus.ACTIVE,
            item_name_snapshot=self.offering.catalog_item.name,
            unit_price_eur_snapshot=self.offering.price_eur,
            merchant_reference="activity-owned",
            current_period_end=timezone.now() + timedelta(days=30),
        )
        CreditLedgerEntry.objects.create(
            entitlement=entitlement,
            delta=2,
            reason=LedgerReason.PURCHASE,
            idempotency_key="view-credits",
        )
        session = create_session()
        self.client.force_login(self.customer.user)

        response = self.client.post(
            reverse("activities:reserve", args=(session.pk,)),
            {"entitlement": entitlement.pk, "notes": "Calm introduction"},
        )

        self.assertRedirects(response, reverse("activities:portal"))
        self.assertEqual(entitlement.reservations.count(), 1)

    def test_reservation_form_hides_entitlement_outside_session_access_period(self):
        session = create_session(starts_in_days=10)
        entitlement = self.offering.entitlements.create(
            customer=self.customer,
            pet=self.pet,
            status=EntitlementStatus.ACTIVE,
            item_name_snapshot=self.offering.catalog_item.name,
            unit_price_eur_snapshot=self.offering.price_eur,
            merchant_reference="activity-period-not-started",
            current_period_start=session.starts_at + timedelta(days=1),
            current_period_end=session.starts_at + timedelta(days=30),
        )
        CreditLedgerEntry.objects.create(
            entitlement=entitlement,
            delta=2,
            reason=LedgerReason.PURCHASE,
            idempotency_key="future-period-credits",
        )
        self.client.force_login(self.customer.user)

        response = self.client.get(reverse("activities:reserve", args=(session.pk,)))

        self.assertNotContains(response, "activity-period-not-started")
        self.assertNotContains(response, f'value="{entitlement.pk}"')

    def test_reservation_form_hides_pack_without_remaining_credits(self):
        session = create_session()
        entitlement = self.offering.entitlements.create(
            customer=self.customer,
            pet=self.pet,
            status=EntitlementStatus.ACTIVE,
            item_name_snapshot=self.offering.catalog_item.name,
            unit_price_eur_snapshot=self.offering.price_eur,
            merchant_reference="activity-empty-pack",
            current_period_end=timezone.now() + timedelta(days=30),
        )
        self.client.force_login(self.customer.user)

        response = self.client.get(reverse("activities:reserve", args=(session.pk,)))

        self.assertNotContains(response, f'value="{entitlement.pk}"')
