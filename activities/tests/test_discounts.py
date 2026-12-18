from datetime import timedelta
from decimal import Decimal
from unittest.mock import patch

from django.test import TestCase
from django.utils import timezone

from activities.models import EntitlementStatus, OfferingMode, SubscriptionCycle
from activities.services.billing import (
    create_entitlement,
    process_activity_notification,
    reconcile_activity_payment,
)
from activities.services.discounts import activity_purchase_reference, offering_discount_line
from activities.services.subscriptions import terminate_subscription
from activities.tests.factories import create_catalog_type, create_offering
from catalog.models import CatalogWorkflow
from discounts.models import (
    DiscountSource,
    DiscountType,
    Promotion,
    RedemptionStatus,
    SaleChannel,
)
from hotel.services.payments import (
    PaymentGatewayError,
    PaymentGatewayUnavailable,
    PaymentLinkResult,
    SubscriptionResult,
)
from hotel.tests.factories import create_account, create_pet


class RecordingPurchaseClient:
    def create_single_payment_link(self, **payload):
        self.payload = payload
        return PaymentLinkResult(
            provider_link_id="discount-link",
            url="https://pay.example/discount-pack",
            qr_code_url="",
            expires_at=payload["expires_at"],
        )

    def create_subscription(self, **payload):
        self.payload = payload
        return SubscriptionResult(
            provider_subscription_id="discount-subscription",
            authorisation_url="https://pay.example/discount-subscription",
        )

    def cancel_subscription_authorisation(self, provider_subscription_id):
        self.cancelled_subscription_id = provider_subscription_id

    def get_subscription(self, provider_subscription_id, *, allow_not_found=False):
        if getattr(self, "cancelled_subscription_id", None) == provider_subscription_id:
            return None
        return {
            "id": provider_subscription_id,
            "key": self.payload["merchant_reference"],
            "value": str(self.payload["amount"]),
            "currency": "EUR",
            "method": {"status": "pending"},
        }


class DiscountedPackNotificationClient:
    def __init__(self, entitlement):
        self.entitlement = entitlement

    def get_payment(self, provider_id):
        self.payment_id = provider_id
        return {
            "id": provider_id,
            "key": self.entitlement.merchant_reference,
            "value": str(self.entitlement.total_price_eur),
            "currency": self.entitlement.currency_snapshot,
            "payment_status": "paid",
            "method": {"type": "MBW"},
            "captures": [{"id": "discount-capture", "status": "success"}],
        }

    def get_capture(self, capture_id):
        assert capture_id == "discount-capture"
        return {
            "id": capture_id,
            "payment_id": self.payment_id,
            "payment_type": "single",
            "transaction_key": self.entitlement.merchant_reference,
            "value": str(self.entitlement.total_price_eur),
            "status": "success",
            "refunds": [],
        }


class DiscountedSubscriptionNotificationClient:
    def __init__(self, entitlement):
        self.entitlement = entitlement

    def get_subscription(self, provider_id):
        return {
            "message": {
                "id": provider_id,
                "key": self.entitlement.merchant_reference,
                "value": str(self.entitlement.total_price_eur),
                "currency": self.entitlement.currency_snapshot,
                "method": {"type": "CC", "status": "active"},
                "transactions": [
                    {
                        "id": "discount-cycle-transaction",
                        "status": "success",
                        "capture": {"id": "discount-cycle-capture", "status": "success"},
                    }
                ],
            }
        }


class ActivityPromotionTests(TestCase):
    def setUp(self):
        self.customer = create_account(username="activity-discount-customer")
        self.pet = create_pet(self.customer)

    def test_expired_multibanco_checkout_reserves_code_until_provider_closes(self):
        offering = create_offering()
        promotion = self.create_promotion(sale_channel=SaleChannel.PACK)
        client = RecordingPurchaseClient()
        purchase = {
            "customer": self.customer,
            "pet": self.pet,
            "offering": offering,
            "actor": self.customer.user,
            "client": client,
            "promotion_code": promotion.code,
        }
        entitlement = create_entitlement(**purchase)
        entitlement.payment_expires_at = timezone.now() - timedelta(days=2)
        entitlement.save(update_fields=("payment_expires_at",))
        link = {
            "id": entitlement.provider_link_id,
            "status": "FINALIZED",
            "payment": {"id": "multibanco", "capture": {"key": entitlement.merchant_reference}},
        }
        single = {
            "id": "multibanco",
            "key": entitlement.merchant_reference,
            "currency": "EUR",
            "value": str(entitlement.total_price_eur),
            "payment_status": "pending",
            "method": {"type": "MB"},
            "captures": [{"id": "capture-mb", "status": "waiting"}],
        }
        with (
            patch.object(client, "get_payment_link", return_value=link, create=True),
            patch.object(client, "get_payment", return_value=single, create=True),
            patch.object(
                client, "create_single_payment_link", wraps=client.create_single_payment_link
            ) as create_link,
        ):
            with self.assertRaises(PaymentGatewayUnavailable):
                create_entitlement(**purchase)
            create_link.assert_not_called()
            entitlement.refresh_from_db()
            self.assertEqual(entitlement.status, EntitlementStatus.PENDING)
            self.assertEqual(entitlement.provider_payment_id, "multibanco")
            self.assertEqual(promotion.redemptions.get().status, RedemptionStatus.RESERVED)

            single["payment_status"] = "deleted"
            self.assertEqual(reconcile_activity_payment(entitlement, client=client), 0)
            entitlement.refresh_from_db()
            self.assertEqual(entitlement.status, EntitlementStatus.PENDING)
            single["captures"] = []

            for field, invalid in (("id", "another"), ("value", "1.00"), ("currency", "USD")):
                with self.subTest(field=field):
                    saved = single[field]
                    single[field] = invalid
                    with self.assertRaises(PaymentGatewayError):
                        reconcile_activity_payment(entitlement, client=client)
                    single[field] = saved
                    self.assertEqual(promotion.redemptions.get().status, RedemptionStatus.RESERVED)

            self.assertEqual(reconcile_activity_payment(entitlement, client=client), 0)
            self.assertEqual(reconcile_activity_payment(entitlement, client=client), 0)
            entitlement.refresh_from_db()
            self.assertEqual(entitlement.status, EntitlementStatus.EXPIRED)
            self.assertEqual(
                entitlement.payment_events.filter(event_type="checkout_closed").count(), 1
            )
            self.assertEqual(promotion.redemptions.get().status, RedemptionStatus.RELEASED)

            replacement = create_entitlement(**purchase)
            self.assertNotEqual(entitlement.pk, replacement.pk)
            create_link.assert_called_once()
            self.assertEqual(
                promotion.redemptions.get(
                    purchase_reference=activity_purchase_reference(replacement)
                ).status,
                RedemptionStatus.RESERVED,
            )

    def create_promotion(self, *, sale_channel, value="10", catalog_type=None):
        promotion = Promotion.objects.create(
            code=f"SAVE{value.replace('.', '')}",
            name="Customer care promotion",
            discount_type=DiscountType.PERCENTAGE,
            value=Decimal(value),
            eligible_sale_channels=[sale_channel],
        )
        if catalog_type:
            promotion.catalog_types.add(catalog_type)
        return promotion

    def test_capability_mapping_does_not_depend_on_the_commercial_name(self):
        offering = create_offering()
        offering.catalog_item.name = "GOLD FREEPASS"
        offering.catalog_item.save(update_fields=("name", "updated_at"))

        sale_channel = offering_discount_line(offering, self.pet).sale_channel

        self.assertEqual(sale_channel, SaleChannel.PACK)

    def test_pack_uses_discounted_amount_and_consumes_code_after_capture(self):
        offering = create_offering()
        promotion = self.create_promotion(sale_channel=SaleChannel.PACK)
        client = RecordingPurchaseClient()

        entitlement = create_entitlement(
            customer=self.customer,
            pet=self.pet,
            offering=offering,
            actor=self.customer.user,
            client=client,
            promotion_code=promotion.code,
        )

        self.assertEqual(client.payload["amount"], Decimal("44.91"))
        self.assertEqual(entitlement.discount_source, DiscountSource.PROMOTION)
        self.assertEqual(entitlement.promotion_code_snapshot, promotion.code)
        self.assertEqual(entitlement.discount_amount_eur_snapshot, Decimal("4.99"))
        self.assertEqual(promotion.redemptions.get().status, RedemptionStatus.RESERVED)

        with (
            patch("activities.services.billing.issue_activity_document_safely"),
            patch("activities.services.billing._send_activation_email"),
        ):
            process_activity_notification(
                {
                    "id": "discount-pack-payment",
                    "key": entitlement.merchant_reference,
                    "type": "capture",
                    "status": "success",
                },
                client=DiscountedPackNotificationClient(entitlement),
            )

        entitlement.refresh_from_db()
        self.assertEqual(entitlement.status, EntitlementStatus.ACTIVE)
        self.assertEqual(entitlement.credit_balance, 5)
        self.assertEqual(promotion.redemptions.get().status, RedemptionStatus.CONSUMED)

    def test_subscription_uses_the_same_discount_on_every_provider_cycle(self):
        offering = create_offering(mode=OfferingMode.SUBSCRIPTION)
        promotion = self.create_promotion(sale_channel=SaleChannel.SUBSCRIPTION)
        purchase_client = RecordingPurchaseClient()
        entitlement = create_entitlement(
            customer=self.customer,
            pet=self.pet,
            offering=offering,
            actor=self.customer.user,
            client=purchase_client,
            promotion_code=promotion.code,
        )

        self.assertEqual(purchase_client.payload["amount"], Decimal("44.91"))

        with (
            patch("activities.services.billing.issue_activity_document_safely"),
            patch("activities.services.billing._send_activation_email"),
        ):
            process_activity_notification(
                {
                    "id": entitlement.provider_subscription_id,
                    "key": entitlement.merchant_reference,
                    "type": "subscription_capture",
                    "status": "success",
                },
                client=DiscountedSubscriptionNotificationClient(entitlement),
            )

        cycle = SubscriptionCycle.objects.get()
        self.assertEqual(cycle.amount_eur, Decimal("44.91"))
        self.assertEqual(promotion.redemptions.get().status, RedemptionStatus.CONSUMED)

    def test_incompatible_catalog_type_is_rejected_before_provider_creation(self):
        offering = create_offering()
        other_type = create_catalog_type(
            workflow=CatalogWorkflow.TIMED_SLOT,
            slug="promotion-other-type",
            name="Other scheduled service",
        )
        promotion = self.create_promotion(
            sale_channel=SaleChannel.PACK,
            catalog_type=other_type,
        )
        client = RecordingPurchaseClient()

        with self.assertRaisesMessage(PaymentGatewayError, "does not apply"):
            create_entitlement(
                customer=self.customer,
                pet=self.pet,
                offering=offering,
                actor=self.customer.user,
                client=client,
                promotion_code=promotion.code,
            )

        self.assertFalse(hasattr(client, "payload"))
        self.assertFalse(offering.entitlements.exists())
        self.assertFalse(promotion.redemptions.exists())

    def test_discount_below_provider_minimum_rolls_back_the_purchase_and_reservation(self):
        offering = create_offering()
        promotion = self.create_promotion(sale_channel=SaleChannel.PACK, value="100")

        with self.assertRaisesMessage(
            PaymentGatewayError, "This promotion would reduce the service below the minimum"
        ):
            create_entitlement(
                customer=self.customer,
                pet=self.pet,
                offering=offering,
                actor=self.customer.user,
                client=RecordingPurchaseClient(),
                promotion_code=promotion.code,
            )

        self.assertFalse(offering.entitlements.exists())
        self.assertFalse(promotion.redemptions.exists())

    def test_discount_without_fiscal_representation_never_creates_a_payment_link(self):
        offering = create_offering()
        item = offering.catalog_item
        item.unit_price_eur = Decimal("100000.00")
        item.save(update_fields=("unit_price_eur",))
        promotion = Promotion.objects.create(
            code="FISCALPRECISION",
            name="Fixed discount",
            discount_type=DiscountType.FIXED,
            value=Decimal("99995.51"),
            eligible_sale_channels=[SaleChannel.PACK],
        )
        client = RecordingPurchaseClient()

        with self.assertRaisesMessage(PaymentGatewayError, "settlement precision"):
            create_entitlement(
                customer=self.customer,
                pet=self.pet,
                offering=offering,
                actor=self.customer.user,
                client=client,
                promotion_code=promotion.code,
            )

        self.assertFalse(hasattr(client, "payload"))
        self.assertFalse(offering.entitlements.exists())
        self.assertFalse(promotion.redemptions.exists())

    def test_terminating_an_unpaid_subscription_releases_the_reserved_use(self):
        offering = create_offering(
            mode=OfferingMode.SUBSCRIPTION,
        )
        promotion = self.create_promotion(sale_channel=SaleChannel.SUBSCRIPTION)
        client = RecordingPurchaseClient()
        entitlement = create_entitlement(
            customer=self.customer,
            pet=self.pet,
            offering=offering,
            actor=self.customer.user,
            client=client,
            promotion_code=promotion.code,
        )

        terminate_subscription(
            entitlement,
            actor=self.customer.user,
            reason="Customer abandoned authorisation",
            client=client,
        )

        redemption = promotion.redemptions.get(
            purchase_reference=activity_purchase_reference(entitlement)
        )
        self.assertEqual(redemption.status, RedemptionStatus.RELEASED)
        self.assertIsNone(redemption.active_purchase_reference)

    def test_terminal_subscription_reconciliation_releases_coupon_only_after_bound_evidence(self):
        offering = create_offering(mode=OfferingMode.SUBSCRIPTION)
        promotion = self.create_promotion(sale_channel=SaleChannel.SUBSCRIPTION)
        client = RecordingPurchaseClient()
        entitlement = create_entitlement(
            customer=self.customer,
            pet=self.pet,
            offering=offering,
            actor=self.customer.user,
            client=client,
            promotion_code=promotion.code,
        )
        verified = {
            "id": entitlement.provider_subscription_id,
            "key": entitlement.merchant_reference,
            "value": str(entitlement.total_price_eur),
            "currency": "EUR",
            "transactions": [],
        }
        cases = (
            {},
            {**verified, "status": "inactive", "method": {"status": "inactive"}},
            {
                **verified,
                "status": "paused",
                "method": {"status": "inactive"},
                "expiration_time": (timezone.now() - timedelta(hours=1)).isoformat(),
            },
            {**verified, "status": "pending", "method": {"status": "authorized"}},
            {**verified, "status": "failed", "method": {"status": "failed"}},
        )
        for state in cases:
            with (
                self.subTest(state=state),
                patch.object(client, "get_subscription", return_value=state),
            ):
                self.assertEqual(reconcile_activity_payment(entitlement, client=client), 0)
                entitlement.refresh_from_db()
                self.assertEqual(entitlement.status, EntitlementStatus.PENDING)
                self.assertEqual(promotion.redemptions.get().status, RedemptionStatus.RESERVED)
        with patch.object(
            client, "get_subscription", side_effect=PaymentGatewayUnavailable("timeout")
        ):
            with self.assertRaises(PaymentGatewayUnavailable):
                reconcile_activity_payment(entitlement, client=client)
        self.assertEqual(promotion.redemptions.get().status, RedemptionStatus.RESERVED)

        with patch.object(
            client,
            "get_subscription",
            return_value={**verified, "status": "cancelled", "currency": "USD"},
        ):
            with self.assertRaises(PaymentGatewayError):
                reconcile_activity_payment(entitlement, client=client)
        with patch.object(
            client, "get_subscription", return_value={**verified, "status": "cancelled"}
        ):
            self.assertEqual(reconcile_activity_payment(entitlement, client=client), 0)
            self.assertEqual(reconcile_activity_payment(entitlement, client=client), 0)

        entitlement.refresh_from_db()
        self.assertEqual(entitlement.status, EntitlementStatus.CANCELLED)
        self.assertEqual(promotion.redemptions.get().status, RedemptionStatus.RELEASED)
        self.assertEqual(entitlement.management_events.count(), 1)

    def test_inactive_subscription_with_verified_past_authorisation_expiry_expires(self):
        offering = create_offering(mode=OfferingMode.SUBSCRIPTION)
        client = RecordingPurchaseClient()
        entitlement = create_entitlement(
            customer=self.customer,
            pet=self.pet,
            offering=offering,
            actor=self.customer.user,
            client=client,
        )
        response = {
            "id": entitlement.provider_subscription_id,
            "key": entitlement.merchant_reference,
            "value": str(entitlement.total_price_eur),
            "currency": "EUR",
            "method": {"status": "inactive"},
            "transactions": [],
            "expiration_time": (timezone.now() - timedelta(hours=1)).isoformat(),
        }
        with patch.object(client, "get_subscription", return_value=response):
            reconcile_activity_payment(entitlement, client=client)

        entitlement.refresh_from_db()
        self.assertEqual(entitlement.status, EntitlementStatus.EXPIRED)
