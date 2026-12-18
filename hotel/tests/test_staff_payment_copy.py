from decimal import Decimal

from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import translation

from hotel.models import BookingStatus, PaymentStatus
from hotel.tests.factories import create_account, create_booking, create_catalog_item

HOSTED_CHECKOUT_URLS = {
    "sandbox": "https://shortener.test.easypay.pt/normal-payment",
    "production": "https://pay.easypay.pt/normal-payment",
}


@override_settings(EASYPAY_ENVIRONMENT="sandbox")
class StaffPaymentCopyTests(TestCase):
    def test_disputed_references_show_only_the_relevant_attempt_amounts_to_staff(self):
        customer = create_account(username="dispute-copy-customer")
        staff = create_account(username="dispute-copy-staff", staff=True)
        booking, _ = create_booking(customer, status=BookingStatus.PAYMENT_DISPUTED)
        detail_url = reverse("hotel:booking_detail", args=(booking.pk,))
        self.client.force_login(staff.user)
        empty = self.client.get(detail_url, HTTP_ACCEPT_LANGUAGE="en")
        self.assertContains(empty, "Confirm the outcome with Easypay")
        self.assertNotContains(empty, "Disputed payment attempts")
        for reference, amount, currency, status in (
            ("disputed-merchant-a", "23.45", "EUR", PaymentStatus.DISPUTED),
            ("disputed-merchant-b", "56.78", "GBP", PaymentStatus.DISPUTED),
            ("unrelated-merchant-c", "99.01", "EUR", PaymentStatus.FAILED),
        ):
            booking.payment_attempts.create(
                merchant_reference=reference,
                amount_eur=Decimal(amount),
                currency=currency,
                status=status,
                provider_payment_id="private-provider-id",
                payment_url="https://pay.easypay.pt/private-checkout-token",
                last_error="private-provider-error",
            )
        register = reverse("backoffice:payments", query={"state": "disputed"})
        for language, reference_label, amount_a, amount_b in (
            ("en", "Merchant reference", "23.45 €", "56.78 GBP"),
            ("pt", "Referência comercial", "23,45 €", "56,78 GBP"),
        ):
            with self.subTest(language=language):
                self.client.force_login(staff.user)
                response = self.client.get(
                    detail_url, {"next": register}, HTTP_ACCEPT_LANGUAGE=language
                )
                self.assertContains(response, reference_label, count=2)
                for visible in ("disputed-merchant-a", "disputed-merchant-b", amount_a, amount_b):
                    self.assertContains(response, visible)
                for private in (
                    "unrelated-merchant-c",
                    "private-provider-id",
                    "private-checkout-token",
                    "private-provider-error",
                ):
                    self.assertNotContains(response, private)
                self.assertNotContains(response, reverse("hotel:booking_retry", args=(booking.pk,)))

                self.client.force_login(customer.user)
                response = self.client.get(
                    detail_url, {"next": register}, HTTP_ACCEPT_LANGUAGE=language
                )
                self.assertNotContains(response, register)
                for private in ("disputed-merchant-a", "disputed-merchant-b", amount_a, amount_b):
                    self.assertNotContains(response, private)

    def test_staff_hotel_payment_return_rejects_external_and_other_paths(self):
        customer = create_account(username="dispute-return-customer")
        staff = create_account(username="dispute-return-staff", staff=True)
        booking, _ = create_booking(customer)
        detail_url = reverse("hotel:booking_detail", args=(booking.pk,))
        dashboard = reverse("backoffice:dashboard")
        register = reverse("backoffice:payments")
        self.client.force_login(staff.user)
        for destination in (
            "",
            f"https://example.invalid{register}",
            f"//example.invalid{register}",
            f"{register}extra/",
            "/accounts/",
        ):
            with self.subTest(destination=destination):
                response = self.client.get(detail_url, {"next": destination})
                self.assertEqual(response.context["hotel_management_url"], dashboard)
                self.assertNotIn("payments_return_url", response.context)
        dashboard_results = f"{dashboard}?q=Pingo#stay-results-title"
        response = self.client.get(detail_url, {"next": dashboard_results})
        self.assertEqual(response.context["hotel_management_url"], dashboard_results)
        self.assertNotIn("payments_return_url", response.context)

    def test_pending_payment_copy_matches_profile_and_never_exposes_link_to_staff(self):
        customer = create_account(username="copy-customer")
        booking, _ = create_booking(customer)
        hosted = "https://shortener.test.easypay.pt/customer-only"
        booking.payment_attempts.create(
            merchant_reference="copy-awaiting",
            amount_eur=booking.total_price_eur,
            provider_payment_id="payment-awaiting",
            payment_url=hosted,
        )
        staff = create_account(username="copy-staff", staff=True)
        verify_url = reverse("hotel:booking_payment_verify", args=[booking.pk])
        detail_url = reverse("hotel:booking_detail", args=[booking.pk])
        for lang in ("en", "pt"):
            with self.subTest(lang=lang), translation.override(lang):
                self.client.force_login(staff.user)
                for url in (
                    detail_url,
                    reverse("hotel:booking_retry", args=[booking.pk]),
                ):
                    response = self.client.get(url, HTTP_ACCEPT_LANGUAGE=lang)
                    self.assertContains(
                        response, "ainda não confirmou" if lang == "pt" else "has not yet confirmed"
                    )
                    self.assertContains(
                        response,
                        "Verificar estado do pagamento" if lang == "pt" else "Check payment status",
                    )
                    self.assertNotContains(response, hosted)
                    self.assertContains(response, f'action="{verify_url}"', count=1)
                    if url == detail_url:
                        self.assertContains(response, 'href="#booking-payment-title"', count=1)
                        self.assertContains(response, "abaixo" if lang == "pt" else "below")
                self.client.force_login(customer.user)
                response = self.client.get(
                    reverse("hotel:booking_detail", args=[booking.pk]), HTTP_ACCEPT_LANGUAGE=lang
                )
                self.assertContains(
                    response,
                    "O seu pagamento aguarda"
                    if lang == "pt"
                    else "Your payment is awaiting confirmation",
                )
                self.assertContains(response, f'action="{verify_url}"', count=1)

    def test_normal_pending_payment_keeps_the_customer_checkout_and_staff_link_action(self):
        customer = create_account(username="normal-payment-customer")
        staff = create_account(username="normal-payment-staff", staff=True)
        stay_item = create_catalog_item()
        for environment, hosted in HOSTED_CHECKOUT_URLS.items():
            with (
                self.subTest(environment=environment),
                self.settings(EASYPAY_ENVIRONMENT=environment),
            ):
                booking, _ = create_booking(customer, stay_item=stay_item)
                booking.payment_attempts.create(
                    merchant_reference=f"copy-normal-{environment}",
                    amount_eur=booking.total_price_eur,
                    provider_link_id=f"test-hosted-link-{environment}",
                    payment_url=hosted,
                )
                detail_url = reverse("hotel:booking_detail", args=[booking.pk])
                verify_url = reverse("hotel:booking_payment_verify", args=[booking.pk])

                self.client.force_login(customer.user)
                customer_response = self.client.get(detail_url)
                self.assertContains(customer_response, f'href="{hosted}"')
                self.assertContains(customer_response, f'action="{verify_url}"', count=1)
                self.assertNotContains(customer_response, 'href="#booking-payment-title"')

                self.client.force_login(staff.user)
                staff_response = self.client.get(detail_url)
                self.assertContains(staff_response, "Send link for payment")
                self.assertNotContains(staff_response, hosted)
                self.assertContains(staff_response, f'action="{verify_url}"', count=1)
                self.assertNotContains(staff_response, 'href="#booking-payment-title"')

    def test_pending_payment_does_not_reuse_a_link_from_another_environment(self):
        customer = create_account(username="mismatched-payment-customer")
        booking, _ = create_booking(customer)
        detail_url = reverse("hotel:booking_detail", args=[booking.pk])
        verify_url = reverse("hotel:booking_payment_verify", args=[booking.pk])
        self.client.force_login(customer.user)

        payment = booking.payment_attempts.create(
            merchant_reference="copy-wrong-environment",
            amount_eur=booking.total_price_eur,
            provider_link_id="test-hosted-link",
        )
        for environment, other in (("production", "sandbox"), ("sandbox", "production")):
            with (
                self.subTest(environment=environment),
                self.settings(EASYPAY_ENVIRONMENT=environment),
            ):
                hosted = HOSTED_CHECKOUT_URLS[other]
                payment.payment_url = hosted
                payment.save(update_fields=("payment_url",))

                response = self.client.get(detail_url)
                self.assertNotContains(response, hosted)
                self.assertContains(response, "Your payment is awaiting confirmation")
                self.assertContains(response, f'action="{verify_url}"', count=1)
