from datetime import timedelta
from decimal import Decimal
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit
from uuid import uuid4

from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from discounts.models import DiscountType, Promotion, SaleChannel
from hotel.models import Booking
from hotel.tests.factories import (
    create_account,
    create_catalog_item,
    create_catalog_offer,
    create_pet,
)
from hotel.tests.test_payments import FakeLinkClient


@override_settings(EASYPAY_ENVIRONMENT="sandbox")
class HotelPromotionConfirmationTests(TestCase):
    def setUp(self):
        self.customer = create_account()
        self.pet = create_pet(self.customer)
        self.stay = create_catalog_offer(create_catalog_item(price="52.00"))
        start = timezone.localdate() + timedelta(days=14)
        self.selection = {
            "offer_id": self.stay.pk,
            "pet_ids": [str(self.pet.pk)],
            "start_date": start.isoformat(),
            "end_date": (start + timedelta(days=1)).isoformat(),
        }
        self.stay_url = reverse("hotel:booking_stay")
        self.extras_url = reverse("hotel:booking_services")
        self.review_url = reverse("hotel:booking_review")
        self.confirm_url = reverse("hotel:booking_confirm")
        self.client.force_login(self.customer.user)

    def start_draft(self):
        self.client.post(self.stay_url, self.selection)
        token = self.client.session["booking_data"]["intent_token"]
        response = self.client.post(self.extras_url, {"intent_token": token})
        self.assertRedirects(response, self.review_url)

    def promotion(self, **overrides):
        return Promotion.objects.create(
            **{
                "name": "Hotel promotion",
                "code": "PATAS10",
                "discount_type": DiscountType.PERCENTAGE,
                "value": 10,
                "eligible_sale_channels": [SaleChannel.DATE_RANGE],
                **overrides,
            }
        )

    def review(self, promotion_code=None):
        query = {"promotion_code": promotion_code} if promotion_code is not None else {}
        return self.client.get(self.review_url, query)

    def confirmation(self, review, **overrides):
        fields = ("intent_token", "draft_revision", "review_revision", "promotion_code")
        return {
            **{field: review.context[field] for field in fields},
            "terms_accepted": True,
            **overrides,
        }

    def test_missing_terms_keeps_the_reviewed_discount_and_replay_stays_idempotent(self):
        self.start_draft()
        promotion = self.promotion()
        body = self.confirmation(self.review("patas10"))
        self.assertEqual(body["promotion_code"], "PATAS10")

        rejected = self.client.post(
            self.confirm_url,
            {**body, "terms_accepted": "", "special_requests": "nome@example.invalid"},
        )
        self.assertRedirects(rejected, f"{self.review_url}?promotion_code=PATAS10")
        malformed_revision = self.client.post(
            self.confirm_url, {**body, "review_revision": "invalid"}
        )
        self.assertRedirects(malformed_revision, rejected.url)
        review = self.client.get(rejected.url)
        self.assertEqual(review.context["promotion_quote"].total_amount_eur, Decimal("46.80"))
        self.assertEqual(review.context["review_revision"], body["review_revision"])
        self.assertFalse(Booking.objects.exists())
        self.assertFalse(promotion.redemptions.exists())

        provider = FakeLinkClient()
        with patch("hotel.services.payments.EasypayClient", return_value=provider):
            confirmed = self.client.post(self.confirm_url, self.confirmation(review))
            self.assertRedirects(confirmed, provider.url, fetch_redirect_response=False)
            promotion.is_active = False
            promotion.save(update_fields=("is_active",))
            replay = self.client.post(self.confirm_url, self.confirmation(review))
        booking = Booking.objects.get()
        self.assertRedirects(replay, reverse("hotel:booking_retry", args=[booking.pk]))
        self.assertEqual(booking.total_price_eur, Decimal("46.80"))
        self.assertEqual(len(provider.created), 1)
        self.assertEqual(promotion.redemptions.count(), 1)

    def test_code_expiring_between_review_and_invalid_submission_is_revalidated(self):
        self.start_draft()
        promotion = self.promotion(ends_at=timezone.now() + timedelta(days=1))
        body = self.confirmation(self.review(promotion.code), terms_accepted="")
        promotion.ends_at = timezone.now() - timedelta(days=1)
        promotion.save(update_fields=("ends_at",))
        response = self.client.post(self.confirm_url, body, follow=True)
        self.assertRedirects(response, f"{self.review_url}?promotion_code=PATAS10")
        self.assertTrue(response.context["promotion_error"])
        self.assertEqual(response.context["review_revision"], "")
        self.assertIsNone(response.context["promotion_quote"])
        self.assertFalse(Booking.objects.exists())
        self.assertFalse(promotion.redemptions.exists())

    def test_rejected_codes_do_not_issue_a_review_even_if_submit_omits_the_code(self):
        self.start_draft()
        self.promotion(code="EXPIRED", ends_at=timezone.now() - timedelta(days=1))
        self.promotion(code="EXTRASONLY", eligible_sale_channels=[SaleChannel.ADD_ON])
        for code in ("UNKNOWN", "EXPIRED", "EXTRASONLY", "contact@example.invalid", "A" * 41):
            with self.subTest(code=code):
                review = self.review(code)
                self.assertEqual(review.status_code, 200)
                self.assertTrue(review.context["promotion_error"])
                self.assertEqual(review.context["review_revision"], "")
                widget = review.context["promotion_form"].fields["promotion_code"].widget
                self.assertEqual(widget.attrs["aria-invalid"], "true")
                self.assertEqual(widget.attrs["aria-describedby"], "promotion-code-error")
                with patch("hotel.booking_views.create_booking") as create:
                    response = self.client.post(
                        self.confirm_url, self.confirmation(review, promotion_code="")
                    )
                self.assertRedirects(response, self.review_url)
                create.assert_not_called()
        self.assertFalse(Booking.objects.exists())
        self.assertTrue(self.review().context["review_revision"])

    def test_rejected_unverified_post_values_are_never_copied_to_the_redirect(self):
        self.start_draft()
        body = self.confirmation(self.review(), terms_accepted="")
        for code in ("912345678", "contact@example.invalid", "A" * 41):
            with self.subTest(code=code):
                response = self.client.post(
                    self.confirm_url,
                    {**body, "promotion_code": code, "special_requests": "extra@example.invalid"},
                )
                self.assertEqual(
                    parse_qs(urlsplit(response.url).query), {"invalid_promotion": ["1"]}
                )
                rejected = self.client.get(response.url)
                self.assertTrue(rejected.context["promotion_error"])
                self.assertEqual(rejected.context["review_revision"], "")
        forged = self.client.post(
            self.confirm_url, {**body, "terms_accepted": True, "promotion_code": "NONEXISTENT"}
        )
        self.assertRedirects(forged, f"{self.review_url}?invalid_promotion=1")
        self.assertFalse(Booking.objects.exists())

    def test_code_from_stale_or_other_customer_draft_is_discarded(self):
        self.start_draft()
        self.promotion()
        body = self.confirmation(self.review("PATAS10"), terms_accepted="")
        response = self.client.post(self.confirm_url, {**body, "draft_revision": "a" * 64})
        self.assertRedirects(response, self.review_url)
        response = self.client.post(self.confirm_url, {**body, "intent_token": uuid4()})
        self.assertRedirects(response, self.review_url)

        staff = create_account(username="promotion-staff", staff=True)
        unrelated = create_account(username="promotion-other")
        self.client.force_login(staff.user)
        session = self.client.session
        session["assisted_customer_id"] = self.customer.pk
        session.save()
        self.start_draft()
        body = self.confirmation(self.review("PATAS10"), terms_accepted="")
        session = self.client.session
        session["assisted_customer_id"] = unrelated.pk
        session.save()
        response = self.client.post(self.confirm_url, body)
        self.assertRedirects(response, self.review_url, fetch_redirect_response=False)
        self.assertFalse(Booking.objects.exists())
