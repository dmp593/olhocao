from datetime import timedelta
from decimal import Decimal
from unittest.mock import patch

from django.conf import settings
from django.test import Client, TestCase, override_settings
from django.urls import reverse
from django.utils import timezone, translation

from activities.models import ActivityPaymentEvent, EntitlementStatus, OfferingMode, RefundStatus
from activities.services.billing import (
    create_entitlement,
    process_activity_notification,
    reconcile_activity_payment,
    send_entitlement_payment_link_email,
)
from activities.tests.factories import create_offering
from activities.tests.test_billing import (
    FakePurchaseClient,
    FakeSubscriptionNotificationClient,
    FlatSubscriptionNotificationClient,
)
from hotel.services.payments import (
    PaymentGatewayError,
    PaymentGatewayUnavailable,
    PaymentLinkResult,
)
from hotel.tests.factories import create_account, create_pet


@override_settings(EASYPAY_ENVIRONMENT="sandbox")
class CustomerPaymentTests(TestCase):
    def setUp(self):
        self.customer = create_account()
        self.pet = create_pet(self.customer)
        self.client.force_login(self.customer.user)

    def purchase(self, mode=OfferingMode.PACK, *, client=None):
        entitlement = create_entitlement(
            customer=self.customer,
            pet=self.pet,
            offering=create_offering(mode=mode),
            actor=self.customer.user,
            client=client or FakePurchaseClient(),
        )
        return entitlement, reverse("activities:payment_return", args=(entitlement.pk,))

    def assert_payment_state(self, url, label, hidden_url=""):
        response = self.client.get(url)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(str(response.context["payment"].label), label)
        self.assertNotContains(response, "Payment is being confirmed")
        if hidden_url:
            self.assertNotContains(response, hidden_url)
        return response

    @patch("activities.services.billing.EasypayClient")
    def test_owner_sees_only_payable_checkout_and_get_never_contacts_provider(self, gateway):
        entitlement, url = self.purchase(OfferingMode.ONE_OFF)
        response = self.assert_payment_state(url, "Awaiting payment")
        self.assertContains(response, entitlement.item_name_snapshot)
        self.assertContains(response, self.pet.name)
        self.assertContains(response, "49.90 EUR")
        self.assertContains(response, "Checkout deadline")
        self.assertContains(response, f'href="{entitlement.payment_url}"')

        entitlement.payment_expires_at = timezone.now() - timedelta(days=2)
        entitlement.save(update_fields=("payment_expires_at",))
        response = self.assert_payment_state(
            url, "Waiting for payment confirmation", entitlement.payment_url
        )
        self.assertContains(response, "Check payment status")
        portal = self.client.get(reverse("activities:portal"))
        self.assertContains(portal, "Waiting for payment confirmation")
        self.assertContains(portal, "Check payment status")
        self.assertNotContains(portal, entitlement.payment_url)
        gateway.assert_not_called()

    @patch("activities.services.billing.send_mail")
    def test_refunded_first_subscription_charge_disables_checkout_and_keeps_cancellation(
        self, send
    ):
        entitlement, url = self.purchase(OfferingMode.SUBSCRIPTION)
        provider = FakeSubscriptionNotificationClient(entitlement)
        original_url = entitlement.payment_url
        agreement = provider.get_subscription(entitlement.provider_subscription_id)
        agreement["message"]["transactions"][0]["capture"]["status"] = "refunded"
        payload = {
            "id": entitlement.provider_subscription_id,
            "key": entitlement.merchant_reference,
            "type": "subscription_capture",
            "status": "success",
        }
        with patch.object(provider, "get_subscription", return_value=agreement):
            process_activity_notification(payload, client=provider)
            process_activity_notification(payload, client=provider)

        response = self.assert_payment_state(url, "Payment under review", original_url)
        self.assertTrue(response.context["entitlement"].customer_financial_review)
        self.assertContains(response, "Get payment help")
        self.assertNotContains(response, "Check payment status")
        with patch("activities.views.reconcile_activity_payment_if_due") as verify:
            self.assertEqual(self.client.post(url).status_code, 404)
        verify.assert_not_called()
        portal = self.client.get(reverse("activities:portal"))
        self.assertContains(portal, "Payment under review")
        self.assertContains(portal, "Cancel authorisation")
        self.assertNotContains(portal, original_url)
        with self.assertRaises(PaymentGatewayError):
            send_entitlement_payment_link_email(entitlement)
        send.assert_not_called()
        self.assertFalse(entitlement.subscription_cycles.exists())
        self.assertEqual(
            entitlement.payment_events.filter(details__provider_refunded=True).count(), 1
        )

        purchase_url = reverse("activities:purchase", args=(entitlement.offering_id,))
        review = self.client.post(purchase_url, {"pet": self.pet.pk, "action": "review"})
        self.assertRedirects(review, url, fetch_redirect_response=False)

        agreement["message"]["currency"] = "EUR"

        def stop_agreement(provider_id, *, operation_id):
            agreement["message"]["method"]["status"] = "inactive"

        with (
            patch("activities.services.subscriptions.EasypayClient", return_value=provider),
            patch.object(provider, "get_subscription", return_value=agreement),
            patch.object(provider, "stop_subscription", side_effect=stop_agreement, create=True),
        ):
            cancel_url = reverse("activities:cancel_subscription", args=(entitlement.pk,))
            cancelled = self.client.post(cancel_url)
        self.assertRedirects(cancelled, reverse("activities:portal"), fetch_redirect_response=False)
        entitlement.refresh_from_db()
        self.assertEqual(entitlement.status, EntitlementStatus.CANCELLED)

    @patch("activities.services.billing.issue_activity_document_safely", return_value=False)
    def test_historical_refund_does_not_hide_access_from_a_later_verified_capture(self, issue):
        entitlement, url = self.purchase(OfferingMode.SUBSCRIPTION)
        provider = FlatSubscriptionNotificationClient(entitlement)
        agreement = provider.get_subscription(entitlement.provider_subscription_id)
        original_capture = provider.get_capture("real-capture-old")
        later_capture = provider.get_capture("real-capture-new")

        with (
            patch.object(provider, "get_subscription", return_value=agreement),
            patch.object(
                provider,
                "get_capture",
                side_effect=lambda capture_id: {
                    "real-capture-old": {**original_capture, "status": "refunded"},
                    "real-capture-new": later_capture,
                }[capture_id],
            ),
        ):
            self.assertEqual(reconcile_activity_payment(entitlement, client=provider), 1)
            self.assertEqual(reconcile_activity_payment(entitlement, client=provider), 0)

        response = self.assert_payment_state(url, "Active", entitlement.payment_url)
        self.assertTrue(response.context["entitlement"].has_access)
        self.assertFalse(response.context["entitlement"].customer_financial_review)
        self.assertEqual(
            entitlement.subscription_cycles.get().provider_capture_id, "real-capture-new"
        )
        self.assertTrue(entitlement.payment_events.filter(details__provider_refunded=True).exists())
        self.assertFalse(provider.refund_requests)
        issue.assert_called_once()

    @patch("activities.services.billing.issue_activity_document_safely", return_value=False)
    def test_external_partial_renewal_is_visible_to_customer_without_extending_access(self, issue):
        entitlement, url = self.purchase(OfferingMode.SUBSCRIPTION)
        provider = FlatSubscriptionNotificationClient(entitlement)
        provider.first_capture_at = timezone.now() - timedelta(days=65)
        provider.last_capture_at = timezone.now() - timedelta(days=3)
        get_capture = provider.get_capture

        def capture_detail(capture_id):
            capture = get_capture(capture_id)
            if capture_id == "real-capture-new":
                capture["refunds"] = [
                    {"id": "external-partial", "value": "5.00", "status": "success"}
                ]
            return capture

        with patch.object(provider, "get_capture", side_effect=capture_detail):
            self.assertEqual(reconcile_activity_payment(entitlement, client=provider), 1)
            self.assertEqual(reconcile_activity_payment(entitlement, client=provider), 0)
        response = self.assert_payment_state(url, "Payment under review")
        self.assertFalse(response.context["entitlement"].has_access)
        self.assertNotContains(response, "Payment failed")
        self.assertEqual(
            entitlement.subscription_cycles.get().provider_capture_id, "real-capture-old"
        )
        review = entitlement.payment_events.get(details__external_refund_review=True).details
        self.assertEqual(review["capture_id"], "real-capture-new")
        self.assertEqual(review["amount_eur"], "49.90")
        self.assertEqual(review["refunded_amount_eur"], "5.00")
        self.assertFalse(provider.refund_requests)
        issue.assert_called_once()

    @patch("activities.services.billing.EasypayClient")
    def test_verification_is_csrf_protected_owner_only_and_rate_limited(self, gateway):
        entitlement, url = self.purchase()
        entitlement.payment_expires_at = timezone.now() - timedelta(days=2)
        entitlement.save(update_fields=("payment_expires_at",))
        external = gateway.return_value
        external.get_payment_link.return_value = {
            "id": entitlement.provider_link_id,
            "status": "FINALIZED",
            "payment": {"id": "multibanco", "capture": {"key": entitlement.merchant_reference}},
        }
        external.get_payment.return_value = {
            "id": "multibanco",
            "key": entitlement.merchant_reference,
            "payment_status": "pending",
            "method": {"type": "MB"},
            "captures": [{"id": "capture-mb", "status": "waiting"}],
            "value": str(entitlement.total_price_eur),
            "currency": "EUR",
        }

        browser = Client(enforce_csrf_checks=True)
        browser.force_login(self.customer.user)
        self.assertEqual(browser.post(url).status_code, 403)
        browser.get(url)
        csrf = browser.cookies["csrftoken"].value
        for _attempt in range(2):
            self.assertRedirects(browser.post(url, {"csrfmiddlewaretoken": csrf}), url)
        external.get_payment_link.assert_called_once_with(entitlement.provider_link_id)
        external.get_payment.assert_called_once_with("multibanco")
        external.create_single_payment_link.assert_not_called()
        external.create_subscription.assert_not_called()
        entitlement.refresh_from_db()
        self.assertEqual(entitlement.status, EntitlementStatus.PENDING)
        response = self.assert_payment_state(
            url, "Waiting for payment confirmation", entitlement.payment_url
        )
        self.assertContains(response, "Multibanco")

        other = create_account(username="other-payer")
        self.client.force_login(other.user)
        for method in (self.client.get, self.client.post):
            self.assertEqual(method(url).status_code, 404)

        staff = create_account(username="assisted-payment-staff", staff=True)
        self.client.force_login(staff.user)
        staff_session = self.client.session
        staff_session["assisted_customer_id"] = self.customer.pk
        staff_session.save()
        response = self.client.get(url)
        self.assertNotContains(response, entitlement.payment_url)
        self.assertNotContains(response, "Check payment status")
        self.assertEqual(self.client.post(url).status_code, 404)
        self.client.logout()
        self.assertEqual(self.client.get(url).status_code, 302)
        self.assertEqual(self.client.post(url).status_code, 302)
        external.get_payment_link.assert_called_once()

    @patch("activities.services.billing.EasypayClient")
    def test_missing_link_and_temporary_verification_failure_never_start_checkout(self, gateway):
        entitlement, url = self.purchase()
        entitlement.payment_url = ""
        entitlement.save(update_fields=("payment_url",))
        verify = gateway.return_value.get_payment_link
        verify.side_effect = PaymentGatewayUnavailable("temporary outage")
        response = self.client.post(url, follow=True)
        self.assertContains(response, "We could not verify the payment right now.")
        self.assertContains(response, "Check payment status")
        verify.assert_called_once()
        gateway.return_value.create_single_payment_link.assert_not_called()

    @patch("activities.services.billing.EasypayClient")
    def test_verification_recovers_the_provider_reference_without_a_hosted_link(self, gateway):
        entitlement, url = self.purchase()
        entitlement.payment_url = ""
        entitlement.provider_link_id = ""
        entitlement.save(update_fields=("payment_url", "provider_link_id"))
        provider = gateway.return_value
        provider.list_payments_by_key.return_value = [
            {"id": "multibanco", "key": entitlement.merchant_reference}
        ]
        provider.get_payment.return_value = {
            "id": "multibanco",
            "key": entitlement.merchant_reference,
            "value": str(entitlement.total_price_eur),
            "currency": "EUR",
            "payment_status": "pending",
        }
        response = self.client.post(url, follow=True)
        self.assertContains(response, "Waiting for payment confirmation")
        entitlement.refresh_from_db()
        self.assertEqual(entitlement.provider_payment_id, "multibanco")
        provider.list_payments_by_key.assert_called_once_with(entitlement.merchant_reference)
        provider.get_payment_link.assert_not_called()
        provider.create_single_payment_link.assert_not_called()

    def test_untrusted_or_cross_environment_checkout_urls_are_never_shown(self):
        entitlement, url = self.purchase()
        for untrusted in (
            "https://payment-page.easypay.pt/production",
            "https://easypay.pt/s/XStDvnMKZaN",
            "https://shortener.test.easypay.pt@other.example/",
            "https://shortener.test.easypay.pt.other.example/",
        ):
            with self.subTest(untrusted=untrusted):
                entitlement.payment_url = untrusted
                entitlement.save(update_fields=("payment_url",))
                self.assert_payment_state(url, "Waiting for payment confirmation", untrusted)

    @override_settings(EASYPAY_ENVIRONMENT="production")
    def test_production_checkout_rejects_sandbox_and_accepts_production_urls(self):
        entitlement, url = self.purchase()
        self.assert_payment_state(url, "Waiting for payment confirmation", entitlement.payment_url)

        for checkout in ("https://pay.easypay.pt/secure", "https://easypay.pt/s/XStDvnMKZaN"):
            with self.subTest(checkout=checkout):
                entitlement.payment_url = checkout
                entitlement.save(update_fields=("payment_url",))
                response = self.assert_payment_state(url, "Awaiting payment")
                self.assertContains(response, f'href="{checkout}"')

        for hidden in (
            "https://easypay.pt/support",
            "https://easypay.pt/s/checkout?redirect=offsite",
        ):
            with self.subTest(checkout=hidden):
                entitlement.payment_url = hidden
                entitlement.save(update_fields=("payment_url",))
                self.assert_payment_state(url, "Waiting for payment confirmation", hidden)

    @override_settings(EASYPAY_ENVIRONMENT="production")
    def test_new_pack_displays_the_production_short_link_returned_by_the_provider(self):
        checkout = "https://easypay.pt/s/XStDvnMKZaN"
        provider = FakePurchaseClient()
        with patch.object(
            provider,
            "create_single_payment_link",
            return_value=PaymentLinkResult(
                provider_link_id="pack-short-link",
                url=checkout,
                qr_code_url="",
                expires_at=timezone.now() + timedelta(hours=1),
            ),
        ):
            entitlement, url = self.purchase(client=provider)

        self.assertEqual(entitlement.payment_url, checkout)
        response = self.assert_payment_state(url, "Awaiting payment")
        self.assertContains(response, f'href="{checkout}"')

    def test_expired_link_status_and_action_are_available_in_portuguese(self):
        entitlement, url = self.purchase()
        entitlement.payment_expires_at = timezone.now() - timedelta(hours=1)
        entitlement.save(update_fields=("payment_expires_at",))
        self.client.cookies[settings.LANGUAGE_COOKIE_NAME] = "pt"

        initial_language = translation.get_language()
        with translation.override("pt"):
            response = self.client.get(url)

        self.assertEqual(translation.get_language(), initial_language)
        self.assertContains(response, "A aguardar confirmação do pagamento")
        self.assertContains(response, "Verificar estado do pagamento")
        self.assertNotContains(response, entitlement.payment_url)

    def test_pack_return_distinguishes_actual_states_and_confirmed_refunds(self):
        entitlement, url = self.purchase()
        for status, label in (
            (EntitlementStatus.EXPIRED, "Expired"),
            (EntitlementStatus.CANCELLED, "Cancelled"),
            (EntitlementStatus.ACTIVE, "Active"),
        ):
            entitlement.status = status
            entitlement.save(update_fields=("status",))
            self.assert_payment_state(url, label, entitlement.payment_url)

        entitlement.paid_at = timezone.now()
        entitlement.save(update_fields=("paid_at",))
        for name, amount in (("partial", Decimal("9.90")), ("rest", Decimal("40.00"))):
            entitlement.refunds.create(
                amount_eur=amount,
                status=RefundStatus.REFUNDED,
                reason="Test refund",
                refund_reference=f"customer-payment-test-{name}",
            )
            response = self.assert_payment_state(
                url, "Active" if name == "partial" else "Refunded", entitlement.payment_url
            )
            self.assertContains(response, "9.90 EUR" if name == "partial" else "49.90 EUR")
        self.assertContains(response, "View documents")
        self.assertContains(response, f'href="{reverse("activities:documents")}"')

    @patch("activities.services.billing.EasypayClient")
    def test_subscription_authorisation_does_not_open_checkout_again(self, gateway):
        entitlement, url = self.purchase(OfferingMode.SUBSCRIPTION)
        gateway.return_value.get_subscription.return_value = {
            "id": entitlement.provider_subscription_id,
            "key": entitlement.merchant_reference,
            "value": str(entitlement.total_price_eur),
            "currency": "EUR",
            "method": {"type": "CC", "status": "active"},
            "transactions": [],
        }
        self.assertRedirects(self.client.post(url), url)
        response = self.assert_payment_state(url, "Card authorised", entitlement.payment_url)
        self.assertContains(response, "Access starts after Easypay confirms the first charge.")
        self.assertContains(response, "Monthly")
        entitlement.refresh_from_db()
        self.assertEqual(entitlement.status, EntitlementStatus.PENDING)
        self.assertFalse(entitlement.has_access)

    def test_subscription_states_show_support_and_distinguish_ended_from_disputed(self):
        entitlement, url = self.purchase(OfferingMode.SUBSCRIPTION)
        entitlement.paid_at = timezone.now() - timedelta(days=21)
        entitlement.current_period_end = timezone.now() - timedelta(days=1)
        entitlement.save(update_fields=("paid_at", "current_period_end"))
        for status, label in (
            (EntitlementStatus.ACTIVE, "Payment failed"),
            (EntitlementStatus.PAST_DUE, "Payment failed"),
            (EntitlementStatus.CANCEL_AT_PERIOD_END, "Subscription ended"),
            (EntitlementStatus.SUSPENDED, "Suspended"),
        ):
            entitlement.status = status
            entitlement.save(update_fields=("status",))
            self.assert_payment_state(url, label, entitlement.payment_url)

        entitlement.access_blocked_at = timezone.now()
        entitlement.save(update_fields=("access_blocked_at",))
        self.assert_payment_state(url, "Access temporarily blocked")
        ActivityPaymentEvent.objects.create(
            entitlement=entitlement, fingerprint="verified-dispute", event_type="chargeback"
        )
        self.assert_payment_state(url, "Payment disputed")
