from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal
from threading import Event
from unittest.mock import Mock

from django.contrib.admin import AdminSite
from django.db import connections, transaction
from django.test import TestCase, TransactionTestCase, skipUnlessDBFeature
from django.utils import timezone

from hotel.admin import CatalogItemAdmin
from hotel.models import (
    CatalogBookingKind,
    CatalogItem,
    CatalogItemOrigin,
    CatalogItemType,
    CatalogSyncStatus,
)
from hotel.services.catalog import (
    CATALOG_PUBLICATION_UNCERTAIN,
    CatalogSyncError,
    TocOnlineCatalogSynchronizer,
)
from hotel.tests.factories import (
    create_account,
    create_booking,
    create_catalog_item,
    create_catalog_offer,
)
from olhocao.integrations.toconline import TocOnlineGateway, TocOnlineGatewayError


class FakeCatalogClient:
    def __init__(
        self,
        *,
        services=None,
        products=None,
        families=None,
        fail_create=False,
    ):
        self.services = services or []
        self.products = products or []
        self.families = families or []
        self.fail_create = fail_create
        self.created = []

    def list_services(self):
        return self.services

    def list_products(self):
        return self.products

    def list_item_families(self):
        return self.families

    def find_catalog_item(self, item_type, *, item_code):
        items = self.services if item_type == CatalogItemType.SERVICE else self.products
        return next(
            (
                item
                for item in items
                if (item.get("attributes") or {}).get("item_code") == item_code
            ),
            None,
        )

    def create_catalog_item(self, item_type, **attributes):
        if self.fail_create:
            raise RuntimeError("TOConline unavailable")
        self.created.append((item_type, attributes))
        return {
            "id": f"published-{len(self.created)}",
            "attributes": {
                "item_code": attributes["item_code"],
                "item_description": attributes["item_description"],
                "sales_price": attributes["sales_price"],
                "sales_price_includes_vat": attributes["sales_price_includes_vat"],
                "tax_code": attributes["tax_code"],
            },
        }


def remote_item(
    remote_id,
    *,
    price="10.00",
    gross_price="12.30",
    name="Day care",
    active=True,
    family_id="family-1",
    item_code=None,
):
    return {
        "id": remote_id,
        "attributes": {
            "item_code": item_code or f"CODE-{remote_id}",
            "item_description": name,
            "notes": "Public description",
            "sales_price": price,
            "sales_price_vat_display": gross_price,
            "sales_price_includes_vat": False,
            "applied_tax_code": "NOR",
            "is_active": active,
        },
        "relationships": {
            "item_families": {"data": {"id": family_id}},
        },
    }


class CatalogSynchronizationTests(TestCase):
    @staticmethod
    def create_website_item(**overrides):
        values = {
            "toconline_type": CatalogItemType.SERVICE,
            "item_code": "OC-S-00000001",
            "name": "ATL Gold",
            "unit_price_eur": Decimal("49.90"),
            "tax_code": "NOR",
            "origin": CatalogItemOrigin.WEBSITE,
            "sync_status": CatalogSyncStatus.PENDING,
            "booking_kind": CatalogBookingKind.OTHER,
        }
        values.update(overrides)
        return CatalogItem.objects.create(**values)

    def test_catalog_item_has_deterministic_fallback_artwork(self):
        stay = create_catalog_item()
        extra = create_catalog_item(
            remote_id="extra",
            booking_kind=CatalogBookingKind.EXTRA,
        )

        self.assertEqual(
            stay.fallback_image_static_path,
            "images/services/hotel-stay.webp",
        )
        self.assertEqual(
            extra.fallback_image_static_path,
            "images/services/training.webp",
        )

    def test_creates_projection_with_vat_included_price(self):
        client = FakeCatalogClient(
            services=[remote_item("10")],
            families=[{"id": "family-1", "attributes": {"name": "Hotel"}}],
        )

        result = TocOnlineCatalogSynchronizer(client).synchronize()

        item = CatalogItem.objects.get()
        self.assertEqual(result.created, 1)
        self.assertEqual(item.unit_price_eur, Decimal("12.30"))
        self.assertEqual(item.tax_code, "NOR")
        self.assertEqual(item.family_name, "Hotel")
        self.assertEqual(item.description, "Public description")
        self.assertEqual(item.booking_kind, CatalogBookingKind.OTHER)

    def test_synchronization_keeps_remote_items_from_later_pages_active(self):
        existing = create_catalog_item(remote_id="20")
        transport = Mock()
        transport.resources.auxiliaries.list_item_families.return_value = {"data": []}
        transport.resources.catalog.list_products.return_value = {"data": []}
        pages = [
            {"data": [{"type": "services", **remote_item("10")}]},
            {"data": [{"type": "services", **remote_item("20")}]},
            {"data": []},
        ]
        transport._request.side_effect = [Mock(json=Mock(return_value=page)) for page in pages]

        result = TocOnlineCatalogSynchronizer(TocOnlineGateway(transport)).synchronize()

        existing.refresh_from_db()
        self.assertTrue(existing.is_active)
        self.assertIsNone(existing.remote_deleted_at)
        self.assertEqual(result.deactivated, 0)

    def test_synchronization_leaves_local_catalog_untouched_when_a_page_fails(self):
        existing = create_catalog_item(remote_id="20")
        transport = Mock()
        transport.resources.auxiliaries.list_item_families.return_value = {"data": []}
        pages = [
            {"data": [{"type": "services", **remote_item("10")}]},
            None,
        ]
        transport._request.side_effect = [Mock(json=Mock(return_value=page)) for page in pages]

        with self.assertRaises(TocOnlineGatewayError):
            TocOnlineCatalogSynchronizer(TocOnlineGateway(transport)).synchronize()

        existing.refresh_from_db()
        self.assertTrue(existing.is_active)
        self.assertIsNone(existing.remote_deleted_at)
        self.assertFalse(CatalogItem.objects.filter(toconline_id="10").exists())

    def test_preserves_local_image_and_booking_classification_on_update(self):
        item = create_catalog_item(remote_id="10")
        item.image = "catalog/custom/image.png"
        item.is_public = True
        item.save(update_fields=("image", "is_public"))
        client = FakeCatalogClient(
            services=[remote_item("10", gross_price="25.00", name="New name")]
        )

        result = TocOnlineCatalogSynchronizer(client).synchronize()

        item.refresh_from_db()
        self.assertEqual(result.updated, 1)
        self.assertEqual(item.name, "New name")
        self.assertEqual(item.unit_price_eur, Decimal("25.00"))
        self.assertEqual(item.booking_kind, CatalogBookingKind.STAY)
        self.assertTrue(item.is_public)
        self.assertEqual(item.image.name, "catalog/custom/image.png")

    def test_invalid_remote_prices_preserve_the_price_of_a_public_offer(self):
        item = create_catalog_item(remote_id="20", price="12.30")
        offer = create_catalog_offer(item)
        for overrides in (
            {"sales_price_vat_display": None},
            {"sales_price_includes_vat": None},
            {"sales_price_includes_vat": "false"},
            {"sales_price_includes_vat": True, "sales_price": None},
            {"sales_price_vat_display": True},
            {"sales_price_vat_display": float("nan")},
            {"sales_price_vat_display": float("inf")},
            {"sales_price_vat_display": "-0.001"},
            {"sales_price_vat_display": "10000000000.00"},
        ):
            with self.subTest(overrides=overrides):
                remote = remote_item("20")
                remote["attributes"].update(overrides)
                client = FakeCatalogClient(services=[remote_item("new-item"), remote])

                with self.assertRaises(CatalogSyncError):
                    TocOnlineCatalogSynchronizer(client).synchronize()

                offer.refresh_from_db()
                item.refresh_from_db()
                self.assertEqual(item.unit_price_eur, Decimal("12.30"))
                self.assertTrue(offer.is_available)
                self.assertEqual(item.sync_status, CatalogSyncStatus.FAILED)
                self.assertIn("VAT", item.sync_error)
                self.assertFalse(CatalogItem.objects.filter(toconline_id="new-item").exists())

    def test_price_including_vat_and_explicit_zero_follow_the_flag(self):
        gross = remote_item("gross", price="40.00", gross_price="49.20")
        gross["attributes"]["sales_price_includes_vat"] = True
        free = remote_item("free", price="9.99", gross_price=0)

        TocOnlineCatalogSynchronizer(FakeCatalogClient(services=[gross, free])).synchronize()

        gross = CatalogItem.objects.get(toconline_id="gross")
        free = CatalogItem.objects.get(toconline_id="free")
        self.assertEqual(gross.unit_price_eur, Decimal("40.00"))
        self.assertEqual(free.unit_price_eur, Decimal("0.00"))

    def test_missing_remote_item_is_soft_deactivated(self):
        missing = create_catalog_item(remote_id="missing")
        client = FakeCatalogClient(services=[remote_item("present")])

        result = TocOnlineCatalogSynchronizer(client).synchronize()

        missing.refresh_from_db()
        self.assertEqual(result.deactivated, 1)
        self.assertFalse(missing.is_active)
        self.assertIsNotNone(missing.remote_deleted_at)

    def test_reappearing_remote_item_is_reactivated(self):
        item = create_catalog_item(remote_id="10")
        item.is_active = False
        item.remote_deleted_at = item.updated_at
        item.save(update_fields=("is_active", "remote_deleted_at"))

        TocOnlineCatalogSynchronizer(FakeCatalogClient(services=[remote_item("10")])).synchronize()

        item.refresh_from_db()
        self.assertTrue(item.is_active)
        self.assertIsNone(item.remote_deleted_at)

    def test_empty_remote_catalog_never_deactivates_local_items(self):
        item = create_catalog_item()

        with self.assertRaises(CatalogSyncError):
            TocOnlineCatalogSynchronizer(FakeCatalogClient()).synchronize()

        item.refresh_from_db()
        self.assertTrue(item.is_active)

    def test_an_empty_collection_does_not_deactivate_live_items_if_the_other_has_results(self):
        service = create_catalog_item(remote_id="missing-service")
        product = create_catalog_item(remote_id="missing-product")
        product.toconline_type = CatalogItemType.PRODUCT
        product.save(update_fields=("toconline_type",))
        for client in (
            FakeCatalogClient(services=[remote_item("new-service")]),
            FakeCatalogClient(products=[remote_item("new-product")]),
        ):
            with self.subTest(client=client):
                with self.assertRaisesMessage(CatalogSyncError, "active mappings"):
                    TocOnlineCatalogSynchronizer(client).synchronize()

        for item in (service, product):
            item.refresh_from_db()
            self.assertTrue(item.is_active)
            self.assertIsNone(item.remote_deleted_at)
        self.assertEqual(CatalogItem.objects.count(), 2)

    def test_booking_snapshot_survives_remote_update_and_deactivation(self):
        account = create_account()
        item = create_catalog_item(price="20.00")
        booking, _ = create_booking(account, stay_item=item, duration=2)
        original_total = booking.total_price_eur

        TocOnlineCatalogSynchronizer(
            FakeCatalogClient(
                services=[remote_item("other-service")],
                products=[remote_item("another-product")],
            )
        ).synchronize()

        item.refresh_from_db()
        booking.refresh_from_db()
        self.assertFalse(item.is_active)
        self.assertEqual(booking.total_price_eur, original_total)
        self.assertEqual(booking.total_price_eur, Decimal("40.00"))

    def test_product_and_service_with_same_remote_id_are_distinct(self):
        client = FakeCatalogClient(
            services=[remote_item("42", name="Service")],
            products=[remote_item("42", name="Product")],
        )

        TocOnlineCatalogSynchronizer(client).synchronize()

        self.assertTrue(
            CatalogItem.objects.filter(
                toconline_id="42",
                toconline_type=CatalogItemType.SERVICE,
            ).exists()
        )
        self.assertTrue(
            CatalogItem.objects.filter(
                toconline_id="42",
                toconline_type=CatalogItemType.PRODUCT,
            ).exists()
        )

    def test_website_item_is_published_with_reserved_code(self):
        item = self.create_website_item()
        client = FakeCatalogClient()

        result = TocOnlineCatalogSynchronizer(client).synchronize()

        item.refresh_from_db()
        self.assertTrue(item.is_available)
        self.assertEqual(result.published, 1)
        self.assertEqual(item.toconline_id, "published-1")
        self.assertEqual(item.sync_status, CatalogSyncStatus.SYNCED)
        self.assertEqual(client.created[0][1]["item_code"], "OC-S-00000001")

    def test_toconline_failure_does_not_disable_website_item(self):
        item = self.create_website_item()

        result = TocOnlineCatalogSynchronizer(FakeCatalogClient(fail_create=True)).synchronize()

        item.refresh_from_db()
        self.assertEqual(result.published, 0)
        self.assertTrue(item.is_available)
        self.assertEqual(item.sync_status, CatalogSyncStatus.UNCERTAIN)
        self.assertEqual(item.sync_error, CATALOG_PUBLICATION_UNCERTAIN)
        self.assertIsNotNone(item.sync_attempted_at)
        self.assertIsNotNone(item.publication_started_at)

    def test_failed_preflight_remains_retryable_without_recording_a_send(self):
        item = self.create_website_item()
        client = FakeCatalogClient()
        client.find_catalog_item = Mock(side_effect=[TimeoutError("lookup interrupted"), None])
        synchronizer = TocOnlineCatalogSynchronizer(client)

        synchronizer.synchronize()

        item.refresh_from_db()
        self.assertEqual(item.sync_status, CatalogSyncStatus.FAILED)
        self.assertIsNone(item.publication_started_at)
        self.assertEqual(client.created, [])
        synchronizer.synchronize()
        item.refresh_from_db()
        self.assertEqual(item.sync_status, CatalogSyncStatus.SYNCED)
        self.assertEqual(len(client.created), 1)

    def test_existing_remote_code_recovers_after_lost_create_response(self):
        item = self.create_website_item()
        client = FakeCatalogClient(
            services=[
                remote_item(
                    "recovered-1",
                    name=item.name,
                    gross_price="49.90",
                    item_code=item.item_code,
                )
            ]
        )

        result = TocOnlineCatalogSynchronizer(client).synchronize()

        item.refresh_from_db()
        self.assertEqual(result.published, 0)
        self.assertEqual(item.toconline_id, "recovered-1")
        self.assertEqual(item.sync_status, CatalogSyncStatus.SYNCED)
        self.assertEqual(client.created, [])

    def test_remote_divergence_never_overwrites_website_commercial_data(self):
        item = self.create_website_item(
            toconline_id="remote-1",
            sync_status=CatalogSyncStatus.SYNCED,
        )
        client = FakeCatalogClient(
            services=[
                remote_item(
                    "remote-1",
                    name="Manually changed in ERP",
                    gross_price="99.00",
                    item_code=item.item_code,
                )
            ]
        )

        result = TocOnlineCatalogSynchronizer(client).synchronize()

        item.refresh_from_db()
        self.assertEqual(result.diverged, 1)
        self.assertEqual(item.name, "ATL Gold")
        self.assertEqual(item.unit_price_eur, Decimal("49.90"))
        self.assertEqual(item.sync_status, CatalogSyncStatus.DIVERGED)

    def test_reserved_code_with_divergent_fiscal_terms_is_never_bound(self):
        item = self.create_website_item()
        client = FakeCatalogClient(
            services=[remote_item("unverified", name=item.name, item_code=item.item_code)]
        )

        result = TocOnlineCatalogSynchronizer(client).synchronize()

        item.refresh_from_db()
        self.assertEqual(result.diverged, 1)
        self.assertIsNone(item.toconline_id)
        self.assertEqual(item.sync_status, CatalogSyncStatus.DIVERGED)
        self.assertEqual(item.unit_price_eur, Decimal("49.90"))
        self.assertEqual(client.created, [])
        self.assertFalse(CatalogItem.objects.filter(toconline_id="unverified").exists())

    def test_reserved_code_with_different_casing_is_not_imported_or_bound(self):
        item = self.create_website_item()
        client = FakeCatalogClient(
            services=[
                remote_item(
                    "unverified",
                    name=item.name,
                    item_code=item.item_code.lower(),
                    gross_price="49.90",
                )
            ]
        )

        result = TocOnlineCatalogSynchronizer(client).synchronize()

        item.refresh_from_db()
        self.assertEqual(result.diverged, 1)
        self.assertIsNone(item.toconline_id)
        self.assertEqual(client.created, [])
        self.assertEqual(CatalogItem.objects.count(), 1)

    def test_unverified_creation_response_never_binds_a_website_item(self):
        item = self.create_website_item()
        client = FakeCatalogClient()
        client.create_catalog_item = Mock(return_value={"id": "unverified", "attributes": {}})

        result = TocOnlineCatalogSynchronizer(client).synchronize()

        item.refresh_from_db()
        self.assertEqual(result.published, 0)
        self.assertIsNone(item.toconline_id)
        self.assertEqual(item.unit_price_eur, Decimal("49.90"))
        self.assertEqual(item.sync_status, CatalogSyncStatus.UNCERTAIN)
        TocOnlineCatalogSynchronizer(client).synchronize()
        client.create_catalog_item.assert_called_once()

    def test_attempted_predecessor_is_recovered_by_exact_code_without_reactivation(self):
        previous = self.create_website_item(
            publication_started_at=timezone.now(), sync_status=CatalogSyncStatus.UNCERTAIN
        )
        successor = self.create_website_item(supersedes=previous, item_code="OC-S-00000002")
        client = FakeCatalogClient(
            services=[
                remote_item(
                    "old-recovered",
                    name=previous.name,
                    gross_price="49.90",
                    item_code=previous.item_code,
                )
            ]
        )

        TocOnlineCatalogSynchronizer(client).synchronize()

        previous.refresh_from_db()
        self.assertEqual(previous.toconline_id, "old-recovered")
        self.assertEqual(previous.sync_status, CatalogSyncStatus.SYNCED)
        self.assertFalse(previous.is_active)
        self.assertFalse(previous.is_public)
        self.assertEqual(
            [payload["item_code"] for _, payload in client.created], [successor.item_code]
        )

    def test_superseded_import_remains_inactive_when_seen_remotely(self):
        previous = create_catalog_item(remote_id="old", price="20.00")
        successor = self.create_website_item(
            supersedes=previous, toconline_id="new", sync_status=CatalogSyncStatus.SYNCED
        )
        offer = create_catalog_offer(successor)
        client = FakeCatalogClient(
            services=[
                remote_item("old", gross_price="99.00", name="Legacy terms changed"),
                remote_item(
                    "new", item_code=successor.item_code, name=successor.name, gross_price="49.90"
                ),
            ]
        )

        TocOnlineCatalogSynchronizer(client).synchronize()

        previous.refresh_from_db()
        offer.refresh_from_db()
        self.assertFalse(previous.is_active)
        self.assertEqual(previous.unit_price_eur, Decimal("20.00"))
        self.assertTrue(offer.is_available)


class CatalogPublicationDurabilityTests(TransactionTestCase):
    def setUp(self):
        self.item = CatalogSynchronizationTests.create_website_item()
        self.client = FakeCatalogClient()
        self.synchronizer = TocOnlineCatalogSynchronizer(self.client)

    def assert_lost_response_reconciled_without_reposting(self, failure):
        send = Mock(side_effect=failure)
        self.client.create_catalog_item = send
        if isinstance(failure, Exception):
            self.synchronizer.synchronize()
        else:
            with self.assertRaises(type(failure)):
                self.synchronizer.synchronize()
        self.item.refresh_from_db()
        self.assertEqual(self.item.sync_status, CatalogSyncStatus.UNCERTAIN)
        self.assertIsNotNone(self.item.publication_started_at)

        self.synchronizer.synchronize()
        self.item.refresh_from_db()
        self.assertEqual(self.item.sync_status, CatalogSyncStatus.UNCERTAIN)
        self.assertIsNone(self.item.toconline_id)
        send.assert_called_once()

        self.client.services.append(
            remote_item(
                "remote-created",
                name=self.item.name,
                gross_price="49.90",
                item_code=self.item.item_code,
            )
        )
        self.synchronizer.synchronize()
        self.item.refresh_from_db()
        self.assertEqual(self.item.toconline_id, "remote-created")
        self.assertEqual(self.item.sync_status, CatalogSyncStatus.SYNCED)
        send.assert_called_once()

    def test_interruption_after_post_keeps_the_claim_until_remote_item_appears(self):
        self.assert_lost_response_reconciled_without_reposting(SystemExit())

    def test_timeout_after_post_keeps_the_claim_until_remote_item_appears(self):
        self.assert_lost_response_reconciled_without_reposting(TimeoutError())

    def test_outer_transaction_prevents_a_post_with_a_rollbackable_claim(self):
        with transaction.atomic():
            with self.assertRaisesMessage(RuntimeError, "durable atomic block cannot be nested"):
                self.synchronizer.publish_item(self.item)
        self.assertEqual(self.client.created, [])
        self.item.refresh_from_db()
        self.assertIsNone(self.item.publication_started_at)

    def test_late_timeout_does_not_replace_a_concurrently_verified_projection(self):
        def send(*args, **kwargs):
            self.client.services.append(
                remote_item(
                    "verified-before-response",
                    name=self.item.name,
                    gross_price="49.90",
                    item_code=self.item.item_code,
                )
            )
            self.synchronizer.synchronize()
            raise TimeoutError

        self.client.create_catalog_item = Mock(side_effect=send)
        self.synchronizer.synchronize()

        self.item.refresh_from_db()
        self.assertEqual(self.item.toconline_id, "verified-before-response")
        self.assertEqual(self.item.sync_status, CatalogSyncStatus.SYNCED)
        self.assertEqual(self.item.sync_error, "")
        self.client.create_catalog_item.assert_called_once()

    def test_saving_public_details_in_admin_preserves_a_recent_publication_claim(self):
        previous = CatalogItem.objects.get(pk=self.item.pk)
        self.client.create_catalog_item = Mock(side_effect=TimeoutError())
        self.synchronizer.synchronize()

        previous.is_public = True
        admin = CatalogItemAdmin(CatalogItem, AdminSite())
        admin.save_model(Mock(), previous, Mock(changed_data=["is_public"]), change=True)

        self.item.refresh_from_db()
        self.assertTrue(self.item.is_public)
        self.assertEqual(self.item.sync_status, CatalogSyncStatus.UNCERTAIN)
        self.assertIsNotNone(self.item.publication_started_at)

    @skipUnlessDBFeature("has_select_for_update")
    def test_concurrent_publication_can_read_but_cannot_send_the_same_code(self):
        first_sent = Event()
        permit_response = Event()
        create = self.client.create_catalog_item

        def send(*args, **kwargs):
            first_sent.set()
            if not permit_response.wait(10):
                raise TimeoutError
            return create(*args, **kwargs)

        self.client.create_catalog_item = Mock(side_effect=send)

        def publish():
            try:
                return self.synchronizer.publish_item(self.item).sync_status
            finally:
                connections.close_all()

        with ThreadPoolExecutor(max_workers=2) as executor:
            first = executor.submit(publish)
            try:
                self.assertTrue(first_sent.wait(10))
                second = executor.submit(publish)
                self.assertEqual(second.result(timeout=10), CatalogSyncStatus.UNCERTAIN)
            finally:
                permit_response.set()
            self.assertEqual(first.result(timeout=10), CatalogSyncStatus.SYNCED)

        self.client.create_catalog_item.assert_called_once()
        self.assertEqual(len(self.client.created), 1)
