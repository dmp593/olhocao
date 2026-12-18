from datetime import timedelta
from decimal import Decimal
from unittest.mock import patch

from django.test import TestCase
from django.urls import reverse
from django.utils import timezone
from django.utils.translation import override

from accounts.models import CustomerProfile, CustomerSyncStatus
from activities.models import (
    ActivityPaymentEvent,
    ActivityReservation,
    EntitlementRefund,
    EntitlementStatus,
    OfferingMode,
    RefundStatus,
    ServiceEntitlement,
    SubscriptionCycle,
    SubscriptionCycleStatus,
    SubscriptionManagementAction,
    SubscriptionManagementEvent,
    SubscriptionProviderOperation,
)
from activities.tests.factories import create_offering, create_session
from hotel.models import (
    Booking,
    BookingDocumentStatus,
    BookingRefund,
    BookingRefundStatus,
    BookingStatus,
    CatalogItem,
    CatalogSyncStatus,
    PaymentAttempt,
    PaymentEvent,
    PaymentStatus,
)
from hotel.tests.factories import (
    add_booking_extra,
    create_account,
    create_booking,
    create_catalog_item,
    create_pet,
)
from olhocao.integrations.toconline import FISCAL_SUBMISSION_UNCERTAIN


class PaymentRegisterTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.staff = create_account(username="finance-staff", staff=True).user
        cls.customer = create_account(username="finance-customer")
        cls.pet = create_pet(cls.customer, name="Copper")
        cls.stay_item = create_catalog_item()
        cls.now = timezone.now()

    def setUp(self):
        self.client.force_login(self.staff)
        self.url = reverse("backoffice:payments")

    def booking(self, **kwargs):
        return create_booking(self.customer, stay_item=self.stay_item, pet=self.pet, **kwargs)

    def attempt(self, booking, reference, **kwargs):
        return PaymentAttempt.objects.create(
            booking=booking, merchant_reference=reference, amount_eur=Decimal("70.00"), **kwargs
        )

    def purchase(self, mode, reference, *, pet=None, **kwargs):
        offering = create_offering(mode=mode, remote_id=reference)
        return offering.entitlements.create(
            customer=self.customer,
            pet=pet or self.pet,
            merchant_reference=reference,
            item_name_snapshot=f"Dog service {reference}",
            unit_price_eur_snapshot=Decimal("49.90"),
            **kwargs,
        )

    def movements(self, **filters):
        with override("en"):
            response = self.client.get(self.url, filters)
        self.assertEqual(response.status_code, 200)
        return response, response.context["rows"]

    def test_hotel_dashboard_count_matches_the_attention_register(self):
        awaiting, _ = self.booking()
        self.attempt(
            awaiting,
            "dashboard-awaiting-confirmation",
            expires_at=self.now - timedelta(days=1),
            provider_payment_id="unconfirmed-payment",
        )
        cancelled, _ = self.booking(status=BookingStatus.CANCELLED)
        self.attempt(
            cancelled,
            "dashboard-cancelled-with-link",
            payment_url="https://example.invalid/never-pay",
            expires_at=self.now + timedelta(days=1),
        )
        failed, _ = self.booking()
        self.attempt(failed, "dashboard-failed", status=PaymentStatus.FAILED)
        paid, _ = self.booking(status=BookingStatus.PAID)
        Booking.objects.filter(pk=paid.pk).update(document_status=BookingDocumentStatus.FAILED)
        self.attempt(paid, "dashboard-fiscal-failure", status=PaymentStatus.PAID)
        self.purchase(
            OfferingMode.ONE_OFF, "dashboard-activity-excluded", status=EntitlementStatus.PAST_DUE
        )

        with patch("backoffice.payments.activity_movements") as activity_movements, override("en"):
            dashboard = self.client.get(reverse("backoffice:dashboard"))
            register, rows = self.movements(type="hotel", state="attention")
        activity_movements.assert_not_called()
        self.assertCountEqual(
            [row["move_state"] for row in rows], ["overdue", "cancelled", "failed", "paid"]
        )
        self.assertEqual(
            dashboard.context["payment_attention_count"], register.context["paginator"].count
        )
        self.assertEqual(dashboard.context["document_attention_count"], 0)
        self.assertContains(dashboard, "4 hotel movements to review.")
        self.assertContains(dashboard, f'href="{self.url}?type=hotel&amp;state=attention"')

    def test_hotel_dashboard_uses_singular_copy_and_hides_an_empty_alert(self):
        pending, _ = self.booking()
        self.attempt(pending, "dashboard-normal-pending", expires_at=self.now + timedelta(days=1))
        with override("en"):
            empty = self.client.get(reverse("backoffice:dashboard"))
        register, _ = self.movements(type="hotel", state="attention")
        self.assertEqual(register.context["paginator"].count, 0)
        self.assertEqual(empty.context["payment_attention_count"], 0)
        self.assertNotContains(empty, "Financial attention required")
        self.assertNotContains(empty, f'href="{self.url}?type=hotel&amp;state=attention"')

        failed, _ = self.booking()
        self.attempt(failed, "dashboard-single-failure", status=PaymentStatus.FAILED)
        with override("en"):
            single = self.client.get(reverse("backoffice:dashboard"))
        register, _ = self.movements(type="hotel", state="attention")
        self.assertEqual(
            single.context["payment_attention_count"], register.context["paginator"].count
        )
        self.assertContains(single, "1 hotel movement to review.")

    def test_hotel_dashboard_preserves_document_errors_without_a_payment_movement(self):
        orphans = [self.booking(status=BookingStatus.PAID)[0] for _ in range(4)]
        Booking.objects.filter(pk__in=[booking.pk for booking in orphans]).update(
            document_status=BookingDocumentStatus.FAILED
        )
        with override("en"):
            dashboard = self.client.get(reverse("backoffice:dashboard"))
        self.assertEqual(dashboard.context["payment_attention_count"], 0)
        self.assertEqual(dashboard.context["document_attention_count"], 4)
        self.assertContains(dashboard, "4 hotel fiscal document errors have no matching movements.")
        self.assertNotContains(dashboard, f'href="{self.url}?type=hotel&amp;state=attention"')
        for booking in orphans[:3]:
            detail = reverse("hotel:booking_detail", args=[booking.pk])
            self.assertContains(dashboard, f'href="{detail}#booking-payment-title"')
        detail = reverse("hotel:booking_detail", args=[orphans[-1].pk])
        self.assertNotContains(dashboard, f'href="{detail}#booking-payment-title"')

    def test_integration_alerts_match_their_destinations_and_clear_after_resolution(self):
        items = [
            create_catalog_item(remote_id=f"catalog-{status}", name=f"Review {status}")
            for status in (
                CatalogSyncStatus.FAILED,
                CatalogSyncStatus.DIVERGED,
                CatalogSyncStatus.UNCERTAIN,
            )
        ]
        for item, status in zip(
            items,
            (CatalogSyncStatus.FAILED, CatalogSyncStatus.DIVERGED, CatalogSyncStatus.UNCERTAIN),
            strict=True,
        ):
            CatalogItem.objects.filter(pk=item.pk).update(sync_status=status)
        CustomerProfile.objects.filter(user__in=(self.customer.user, self.staff)).update(
            toconline_sync_status=CustomerSyncStatus.FAILED
        )
        purchase = self.purchase(
            OfferingMode.PACK,
            "dashboard-failed-activity-document",
            status=EntitlementStatus.ACTIVE,
            document_status=BookingDocumentStatus.FAILED,
        )
        subscription = self.purchase(OfferingMode.SUBSCRIPTION, "dashboard-failed-cycle-document")
        cycle = SubscriptionCycle.objects.create(
            entitlement=subscription,
            provider_cycle_id="dashboard-failed-cycle",
            status=SubscriptionCycleStatus.PAID,
            amount_eur=Decimal("29.90"),
            document_status=BookingDocumentStatus.FAILED,
        )

        projections_url = reverse("backoffice:catalog_projections")
        customers_url = reverse("backoffice:users_list")
        dashboard_url = reverse("backoffice:dashboard")
        with override("en"):
            dashboard = self.client.get(dashboard_url)
            projections = self.client.get(projections_url, {"state": "attention"})
            customers = self.client.get(customers_url, {"status": "sync_failed"})
            fiscal, fiscal_rows = self.movements(state="fiscal")
        self.assertContains(dashboard, "3 articles need synchronization review.")
        self.assertContains(dashboard, "1 customer has a synchronization error.")
        self.assertContains(dashboard, "2 activity documents failed.")
        self.assertContains(dashboard, "The fiscal register also lists other documents to review.")
        self.assertContains(dashboard, f'href="{projections_url}?state=attention"')
        self.assertContains(dashboard, f'href="{customers_url}?status=sync_failed"')
        self.assertContains(dashboard, f'href="{self.url}?state=fiscal"')
        self.assertEqual(projections.context["paginator"].count, 3)
        self.assertContains(projections, 'name="state" value="attention"')
        self.assertEqual(customers.context["paginator"].count, 1)
        self.assertContains(customers, self.customer.user.username)
        self.assertContains(customers, "Clear filters")
        self.assertEqual(fiscal.context["filter_form"]["state"].value(), "fiscal")
        self.assertCountEqual(
            [(row["move_source"], row["move_pk"]) for row in fiscal_rows],
            [("activity_charge", purchase.pk), ("cycle_charge", cycle.pk)],
        )

        CatalogItem.objects.filter(pk__in=[item.pk for item in items]).update(
            sync_status=CatalogSyncStatus.SYNCED
        )
        CustomerProfile.objects.filter(pk=self.customer.pk).update(
            toconline_sync_status=CustomerSyncStatus.SYNCED
        )
        ServiceEntitlement.objects.filter(pk=purchase.pk).update(
            document_status=BookingDocumentStatus.ISSUED
        )
        SubscriptionCycle.objects.filter(pk=cycle.pk).update(
            document_status=BookingDocumentStatus.ISSUED
        )
        with override("en"):
            resolved = self.client.get(dashboard_url)
        self.assertNotContains(resolved, "Integration reconciliation required")

    def test_external_partial_capture_review_is_searchable_with_verified_amount(self):
        entitlement = self.purchase(OfferingMode.SUBSCRIPTION, "provider-refund-review")
        ActivityPaymentEvent.objects.create(
            entitlement=entitlement,
            fingerprint="external-partial-renewal-review",
            event_type="subscription_capture",
            details={
                "external_refund_review": True,
                "requires_financial_review": True,
                "capture_id": "externally-refunded-capture",
                "refund_ids": ["outside-refund"],
                "amount_eur": "49.90",
                "refunded_amount_eur": "4.59",
            },
        )

        response, rows = self.movements(q="outside-refund", state="attention")

        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["move_amount"], Decimal("49.90"))
        self.assertEqual(rows[0]["move_issue"], "external_refund_review")
        self.assertContains(response, "External refund. Review the payment and fiscal documents.")
        self.assertContains(
            response, reverse("backoffice:subscription_detail", args=[entitlement.pk])
        )

    def test_staff_access_and_safe_links(self):
        booking, _ = self.booking(status=BookingStatus.PAID)
        Booking.objects.filter(pk=booking.pk).update(
            paid_at=self.now,
            document_status=BookingDocumentStatus.ISSUED,
            toconline_sale_document_id="private-document-id",
        )
        self.attempt(
            booking,
            "booking-paid",
            status=PaymentStatus.PAID,
            paid_at=self.now,
            payment_url="https://example.invalid/private-payment-link",
            last_error="private-provider-response",
        )
        response, rows = self.movements()
        self.assertEqual(len(rows), 1)
        self.assertContains(response, reverse("backoffice:subscriptions"))
        self.assertContains(response, reverse("hotel:booking_pdf", args=[booking.pk]))
        self.assertNotContains(response, "private-document-id")
        self.assertNotContains(response, "private-payment-link")
        self.assertNotContains(response, "private-provider-response")

        self.client.force_login(self.customer.user)
        self.assertEqual(self.client.get(self.url).status_code, 403)
        self.client.logout()
        self.assertEqual(self.client.get(self.url).status_code, 302)

    def test_charges_refunds_and_cycle_do_not_double_count(self):
        booking, stay = self.booking(status=BookingStatus.PAID)
        add_booking_extra(stay)
        PaymentAttempt.objects.create(
            booking=booking,
            merchant_reference="expired-link",
            amount_eur=Decimal("69.00"),
            status=PaymentStatus.EXPIRED,
        )
        capture = self.attempt(
            booking,
            "captured",
            status=PaymentStatus.PAID,
            paid_at=self.now,
        )
        BookingRefund.objects.create(
            payment_attempt=capture,
            amount_eur=Decimal("10.00"),
            reason="Customer requested",
            refund_reference="booking-refund",
            status=BookingRefundStatus.REFUNDED,
            refunded_at=self.now,
        )
        pack = self.purchase(
            OfferingMode.PACK,
            "pack",
            status=EntitlementStatus.ACTIVE,
            paid_at=self.now,
            discount_amount_eur_snapshot=Decimal("4.90"),
        )
        EntitlementRefund.objects.create(
            entitlement=pack,
            amount_eur=Decimal("7.50"),
            refund_reference="pack-refund",
            reason="Partial return",
        )
        self.purchase(OfferingMode.ONE_OFF, "one-off", status=EntitlementStatus.PENDING)
        subscription = self.purchase(
            OfferingMode.SUBSCRIPTION,
            "subscription",
            status=EntitlementStatus.ACTIVE,
            paid_at=self.now,
        )
        cycle = SubscriptionCycle.objects.create(
            entitlement=subscription,
            provider_cycle_id="cycle-1",
            status=SubscriptionCycleStatus.PAID,
            amount_eur=Decimal("44.90"),
            refund_status=RefundStatus.REFUNDED,
            refund_amount_eur=Decimal("11.00"),
            refunded_at=self.now,
            toconline_amend_document_id="credit-1",
        )
        _, rows = self.movements()
        self.assertCountEqual(
            [(row["move_source"], row["move_type"], row["move_amount"]) for row in rows],
            [
                ("hotel_charge", "hotel", Decimal("70.00")),
                ("hotel_refund", "hotel", Decimal("-10.00")),
                ("activity_charge", "one_off", Decimal("49.90")),
                ("activity_charge", "pack", Decimal("45.00")),
                ("activity_refund", "pack", Decimal("-7.50")),
                ("cycle_charge", "subscription", Decimal("44.90")),
                ("cycle_refund", "subscription", Decimal("-11.00")),
            ],
        )
        response, refunds = self.movements(type="refund")
        self.assertEqual(len(refunds), 3)
        self.assertContains(
            response, reverse("activities:subscription_cycle_credit_pdf", args=[cycle.pk])
        )
        _, subscription_rows = self.movements(type="subscription", state="paid")
        self.assertEqual([row["move_pk"] for row in subscription_rows], [cycle.pk])

    def test_attention_flags_cancelled_link_expiry_sending_dispute_and_fiscal_status(self):
        cancelled, _ = self.booking(status=BookingStatus.CANCELLED)
        active_link = self.attempt(
            cancelled,
            "cancelled-active-link",
            payment_url="https://example.invalid/never-pay",
            expires_at=self.now + timedelta(days=1),
        )
        expired, _ = self.booking()
        expired_link = self.attempt(
            expired,
            "expired",
            status=PaymentStatus.EXPIRED,
            expires_at=self.now - timedelta(days=1),
        )
        overdue, _ = self.booking()
        overdue_link = self.attempt(
            overdue,
            "overdue",
            expires_at=self.now - timedelta(days=1),
            provider_payment_id="private-multibanco-payment",
        )
        failed, _ = self.booking()
        sending_error = self.attempt(
            failed,
            "sending-error",
            status=PaymentStatus.FAILED,
            last_error="private-error",
        )
        missing, _ = self.booking(status=BookingStatus.PAID)
        Booking.objects.filter(pk=missing.pk).update(paid_at=self.now)
        missing_doc = self.attempt(
            missing, "missing-doc", status=PaymentStatus.PAID, paid_at=self.now
        )
        pending = self.purchase(
            OfferingMode.ONE_OFF,
            "pending-doc",
            status=EntitlementStatus.ACTIVE,
            paid_at=self.now,
            document_status=BookingDocumentStatus.PENDING,
        )
        ambiguous = self.purchase(
            OfferingMode.PACK,
            "ambiguous-doc",
            status=EntitlementStatus.ACTIVE,
            paid_at=self.now,
            document_status=BookingDocumentStatus.FAILED,
            document_error=FISCAL_SUBMISSION_UNCERTAIN,
        )
        disputed, _ = self.booking(status=BookingStatus.PAYMENT_DISPUTED)
        dispute = self.attempt(disputed, "disputed", status=PaymentStatus.DISPUTED)
        self.booking()
        response, attention = self.movements(state="attention")
        by_id = {(row["move_source"], row["move_pk"]): row for row in attention}
        self.assertEqual([row["move_rank"] for row in attention], [0, 0, 0, 1, 2, 2, 2, 2])
        self.assertEqual(by_id[("hotel_charge", active_link.pk)]["move_state"], "cancelled")
        self.assertEqual(by_id[("hotel_charge", active_link.pk)]["move_issue"], "cancelled_link")
        self.assertEqual(by_id[("hotel_charge", expired_link.pk)]["move_state"], "expired")
        self.assertEqual(by_id[("hotel_charge", overdue_link.pk)]["move_state"], "overdue")
        self.assertContains(response, "Past deadline, awaiting confirmation")
        self.assertNotContains(response, "private-multibanco-payment")
        self.assertEqual(by_id[("hotel_charge", sending_error.pk)]["move_issue"], "sending")
        self.assertEqual(by_id[("hotel_charge", dispute.pk)]["move_state"], "disputed")
        self.assertNotContains(response, "never-pay")
        self.assertNotContains(response, "private-error")
        _, fiscal = self.movements(state="fiscal")
        self.assertCountEqual(
            [(row["move_pk"], row["move_document"]) for row in fiscal],
            [(missing_doc.pk, "missing"), (pending.pk, "pending"), (ambiguous.pk, "ambiguous")],
        )

    def test_extra_and_pending_cycle_refund_use_the_actual_movement_and_detail(self):
        pack = self.purchase(OfferingMode.PACK, "parent-pack", status=EntitlementStatus.ACTIVE)
        reservation = ActivityReservation.objects.create(
            session=create_session(),
            entitlement=pack,
            pet=self.pet,
        )
        extra = self.purchase(
            OfferingMode.ONE_OFF,
            "activity-extra",
            source_activity_reservation=reservation,
        )
        _, rows = self.movements(type="extra")
        self.assertEqual(len(rows), 1)
        self.assertEqual(
            rows[0]["detail"],
            reverse(
                "backoffice:entitlement_detail",
                args=[extra.pk],
                query={"next": reverse("backoffice:payments", query={"type": "extra"})},
            ),
        )

        subscription = self.purchase(
            OfferingMode.SUBSCRIPTION,
            "older-subscription",
            status=EntitlementStatus.ACTIVE,
        )
        cycle = SubscriptionCycle.objects.create(
            entitlement=subscription,
            provider_cycle_id="pending-cycle-refund",
            status=SubscriptionCycleStatus.PAID,
            amount_eur=Decimal("49.90"),
            refund_status=RefundStatus.PENDING,
            refund_amount_eur=Decimal("20.00"),
            period_start=self.now - timedelta(days=30),
        )
        event = SubscriptionManagementEvent.objects.create(
            entitlement=subscription,
            action=SubscriptionManagementAction.REFUND_REQUESTED,
            from_status=EntitlementStatus.ACTIVE,
            to_status=EntitlementStatus.ACTIVE,
            reason="Requested refund",
            details={"cycle_id": cycle.pk},
        )
        _, rows = self.movements(type="refund", start=timezone.localdate().isoformat())
        self.assertEqual([row["move_at"] for row in rows], [event.created_at])
        self.assertEqual(rows[0]["move_amount"], Decimal("-20.00"))
        detail_url, anchor = rows[0]["detail"].split("#")
        self.assertContains(self.client.get(detail_url), f'id="{anchor}"')

    def test_hotel_payment_detail_returns_to_the_exact_filtered_register(self):
        booking, _ = self.booking(status=BookingStatus.PAYMENT_DISPUTED)
        attempt = self.attempt(booking, "register-disputed-hotel", status=PaymentStatus.DISPUTED)
        filters = {"type": "hotel", "state": "disputed", "q": attempt.merchant_reference}
        register = reverse("backoffice:payments", query=filters)
        _, rows = self.movements(**filters)
        self.assertEqual(len(rows), 1)
        detail = reverse(
            "hotel:booking_detail",
            args=(booking.pk,),
            query={"next": register},
            fragment="booking-payment-title",
        )
        self.assertEqual(rows[0]["detail"], detail)
        response = self.client.get(detail)
        self.assertEqual(response.context["payments_return_url"], register)
        self.assertContains(response, f'href="{register.replace("&", "&amp;")}"', count=2)

    def test_confirmed_capture_exceptions_surface_without_recording_a_second_sale(self):
        booking, _ = self.booking()
        old_attempt = self.attempt(booking, "old-attempt", status=PaymentStatus.FAILED)
        new_attempt = self.attempt(booking, "current-attempt")
        PaymentEvent.objects.create(
            payment_attempt=old_attempt,
            fingerprint="refunded-hotel-capture",
            event_type="provider_refunded_capture",
            details={"requires_fiscal_review": True},
        )
        paid, _ = self.booking(status=BookingStatus.PAID)
        Booking.objects.filter(pk=paid.pk).update(toconline_sale_document_id="paid-sale-document")
        paid_attempt = self.attempt(paid, "paid-booking", status=PaymentStatus.PAID)
        PaymentEvent.objects.create(
            payment_attempt=paid_attempt,
            fingerprint="unexpected-hotel-capture",
            event_type="unexpected_capture",
            details={"requires_fiscal_review": True},
        )
        pack = self.purchase(OfferingMode.PACK, "pack-with-issue")
        ActivityPaymentEvent.objects.create(
            entitlement=pack,
            fingerprint="refunded-pack-capture",
            event_type="capture",
            details={"requires_financial_review": True, "provider_refunded": True},
        )
        review_pack = self.purchase(OfferingMode.PACK, "unmatched-additional-pack-payment")
        ActivityPaymentEvent.objects.create(
            entitlement=review_pack,
            fingerprint="unexpected-pack-capture",
            event_type="capture",
            details={"requires_financial_review": True, "provider_refunded": None},
        )
        other_pack = self.purchase(OfferingMode.PACK, "normal-pack")
        ActivityPaymentEvent.objects.create(
            entitlement=other_pack,
            fingerprint="normal-pack-capture",
            event_type="capture",
            details={"requires_financial_review": False, "provider_refunded": False},
        )

        response, rows = self.movements(state="attention")
        self.assertCountEqual(
            [
                (
                    row["move_source"],
                    row["move_pk"],
                    row["move_state"],
                    row["move_issue"],
                    row["move_amount"],
                )
                for row in rows
            ],
            [
                ("hotel_charge", old_attempt.pk, "review_required", "refunded_capture", None),
                ("hotel_charge", paid_attempt.pk, "paid", "unexpected_capture", Decimal("70.00")),
                ("activity_charge", pack.pk, "review_required", "refunded_capture", None),
                ("activity_charge", review_pack.pk, "review_required", "unexpected_capture", None),
            ],
        )
        self.assertTrue(all(row["move_rank"] == 0 for row in rows))
        self.assertContains(response, "Capture already refunded. Review in Easypay.", count=2)
        self.assertContains(response, "Unexpected capture. Review the payment and documents.")
        _, history = self.movements(type="hotel")
        self.assertCountEqual(
            [row["move_pk"] for row in history], [old_attempt.pk, new_attempt.pk, paid_attempt.pk]
        )

    def test_subscription_review_is_linked_to_agreement_without_repeating_paid_cycles(self):
        subscription = self.purchase(
            OfferingMode.SUBSCRIPTION,
            "existing-subscription",
            status=EntitlementStatus.ACTIVE,
            paid_at=self.now,
        )
        first = self.purchase(
            OfferingMode.SUBSCRIPTION,
            "first-subscription",
            pet=create_pet(self.customer, name="Clover"),
        )
        for reference in ("current-cycle", "previous-cycle"):
            SubscriptionCycle.objects.create(
                entitlement=subscription,
                provider_cycle_id=reference,
                status=SubscriptionCycleStatus.PAID,
                amount_eur=Decimal("49.90"),
                toconline_sale_document_id=f"receipt-{reference}",
            )
        for entitlement in (subscription, first):
            ActivityPaymentEvent.objects.create(
                entitlement=entitlement,
                fingerprint=f"refunded-subscription-capture-{entitlement.pk}",
                event_type="subscription_capture",
                details={"provider_refunded": True, "capture_id": "refunded-subscription-psp"},
            )
        operation = SubscriptionProviderOperation.objects.create(
            entitlement=subscription,
            action=SubscriptionProviderOperation.Action.TERMINATE,
            reason="private provider operation reason",
        )

        response, attention = self.movements(type="subscription", state="attention")
        self.assertCountEqual(
            [
                (row["move_source"], row["move_state"], row["move_issue"], row["move_amount"])
                for row in attention
            ],
            [
                ("activity_charge", "review_required", "refunded_capture", None),
                ("subscription_capture_review", "review_required", "refunded_capture", None),
                ("subscription_operation", "awaiting_verification", "subscription_pending", None),
            ],
        )
        self.assertContains(
            response, reverse("backoffice:subscription_detail", args=[subscription.pk])
        )
        self.assertNotContains(response, operation.reason)
        self.assertNotContains(response, "refunded-subscription-psp")
        _, paid_cycles = self.movements(type="subscription", state="paid")
        self.assertEqual(
            [row["move_source"] for row in paid_cycles], ["cycle_charge", "cycle_charge"]
        )

        SubscriptionProviderOperation.objects.filter(pk=operation.pk).update(requires_review=True)
        _, review = self.movements(state="review_required", q=subscription.merchant_reference)
        self.assertCountEqual(
            [(row["move_issue"], row["move_rank"]) for row in review],
            [("refunded_capture", 0), ("subscription_review", 0)],
        )
        operation.delete()
        _, attention = self.movements(state="attention", q=subscription.merchant_reference)
        self.assertEqual([row["move_source"] for row in attention], ["subscription_capture_review"])

    def test_references_find_historical_payments_cycles_refunds_and_documents(self):
        booking, _ = self.booking(status=BookingStatus.PAID)
        Booking.objects.filter(pk=booking.pk).update(toconline_sale_document_id="erp-hotel-receipt")
        history = self.attempt(booking, "hotel-first-reference", status=PaymentStatus.EXPIRED)
        attempt = self.attempt(
            booking,
            "hotel-capture-reference",
            status=PaymentStatus.PAID,
            provider_payment_id="easypay-hotel-payment",
            payment_url="https://example.invalid/never-match-this-url",
        )
        hotel_refund = BookingRefund.objects.create(
            payment_attempt=attempt,
            refund_reference="hotel-refund-reference",
            provider_refund_id="easypay-hotel-refund",
            status=BookingRefundStatus.REFUNDED,
            toconline_amend_document_id="erp-hotel-credit",
            amount_eur=Decimal("10.00"),
        )
        pack = self.purchase(
            OfferingMode.PACK, "pack-purchase-reference", provider_payment_id="easypay-pack-payment"
        )
        ServiceEntitlement.objects.filter(pk=pack.pk).update(item_name_snapshot="Canine training")
        subscription = self.purchase(OfferingMode.SUBSCRIPTION, "subscription-purchase-reference")
        cycle = SubscriptionCycle.objects.create(
            entitlement=subscription,
            provider_cycle_id="subscription-cycle-reference",
            status=SubscriptionCycleStatus.PAID,
            amount_eur=Decimal("49.90"),
            toconline_sale_document_id="erp-cycle-receipt",
            refund_status=RefundStatus.REFUNDED,
            refund_amount_eur=Decimal("10.00"),
            provider_refund_id="easypay-cycle-refund",
            toconline_amend_document_id="erp-cycle-credit",
        )
        SubscriptionCycle.objects.create(
            entitlement=subscription,
            provider_cycle_id="unrelated-cycle",
            status=SubscriptionCycleStatus.PAID,
            amount_eur=Decimal("49.90"),
        )
        ActivityPaymentEvent.objects.create(
            entitlement=subscription,
            fingerprint="verified-cycle-payment",
            event_type="subscription_capture",
            details={"cycle_id": cycle.pk, "payment_id": "easypay-cycle-payment"},
        )
        for search, matches in (
            ("HOTEL-FIRST-REFERENCE", [("hotel_charge", history.pk)]),
            (
                "easypay-hotel-payment",
                [("hotel_charge", attempt.pk), ("hotel_refund", hotel_refund.pk)],
            ),
            ("erp-hotel-receipt", [("hotel_charge", attempt.pk)]),
            ("easypay-hotel-refund", [("hotel_refund", hotel_refund.pk)]),
            ("hotel-refund-reference", [("hotel_refund", hotel_refund.pk)]),
            ("erp-hotel-credit", [("hotel_refund", hotel_refund.pk)]),
            ("pack-purchase-reference", [("activity_charge", pack.pk)]),
            ("easypay-pack-payment", [("activity_charge", pack.pk)]),
            ("easypay-cycle-payment", [("cycle_charge", cycle.pk), ("cycle_refund", cycle.pk)]),
            ("erp-cycle-receipt", [("cycle_charge", cycle.pk)]),
            ("easypay-cycle-refund", [("cycle_refund", cycle.pk)]),
            ("erp-cycle-credit", [("cycle_refund", cycle.pk)]),
            ("never-match-this-url", []),
        ):
            with self.subTest(search=search):
                _, found = self.movements(q=search)
                self.assertCountEqual(
                    [(row["move_source"], row["move_pk"]) for row in found], matches
                )

    def test_filters_match_customer_dog_service_reference_and_date(self):
        booking, stay = self.booking()
        add_booking_extra(stay)
        older = self.purchase(OfferingMode.ONE_OFF, "ear-cleaning")
        older_date = self.now - timedelta(days=10)
        ServiceEntitlement.objects.filter(pk=older.pk).update(created_at=older_date)

        _, rows = self.movements(q="Test   Customer", start=timezone.localdate().isoformat())
        self.assertEqual([row["move_source"] for row in rows], ["hotel_quote"])
        self.assertEqual(rows[0]["move_amount"], Decimal("70.00"))
        for query in ("Copper", self.customer.user.email):
            _, rows = self.movements(q=query)
            self.assertEqual(len(rows), 2)
        _, rows = self.movements(q=f"#{booking.pk}", type="hotel", state="unissued")
        self.assertEqual(len(rows), 1)
        _, rows = self.movements(q="ear-cleaning")
        self.assertEqual([row["move_pk"] for row in rows], [older.pk])
        response, rows = self.movements(start="2026-02-02", end="2026-02-01")
        self.assertEqual(rows, [])
        self.assertTrue(response.context["filter_form"].errors.get("end"))

    def test_hotel_advanced_filters_are_closed_by_default_and_preserve_search(self):
        self.booking()
        url = reverse("backoffice:dashboard")
        response = self.client.get(url, {"q": "Test Customer", "date_mode": "overlap"})
        self.assertFalse(response.context["advanced_stay_filters"])
        self.assertRegex(response.content.decode(), r'<details class="management-stay-filters"\s*>')
        response = self.client.get(url, {"q": "Test Customer", "booking_status": "pending"})
        self.assertTrue(response.context["advanced_stay_filters"])
        self.assertContains(response, '<details class="management-stay-filters" open>')
        self.assertContains(response, f'href="{url}?view=all&amp;q=Test%20Customer"')
        self.assertEqual(response.context["paginator"].count, 1)

        cleared = self.client.get(f"{url}?view=all&q=Test%20Customer")
        self.assertEqual(cleared.context["hotel_view"], "all")
        self.assertFalse(cleared.context["advanced_stay_filters"])
        self.assertContains(cleared, 'value="Test Customer"')
        self.assertEqual(cleared.context["paginator"].count, 1)
