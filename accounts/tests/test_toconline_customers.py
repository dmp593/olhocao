from concurrent.futures import ThreadPoolExecutor
from threading import Event
from unittest.mock import Mock

from django.db import connections
from django.test import TestCase, TransactionTestCase, skipUnlessDBFeature

from accounts.models import CustomerProfile, CustomerSyncStatus
from accounts.services.toconline_customers import synchronize_customer
from hotel.tests.factories import create_account
from olhocao.integrations.toconline_customer_identity import CustomerIdentityReview


class FakeCustomerClient:
    def __init__(self, *, fail=False, existing=None):
        self.fail = fail
        self.existing = existing
        self.created = []
        self.updated = []

    def find_customer(self, *, tax_country=None, **filters):
        if self.fail:
            raise RuntimeError("TOConline unavailable")
        if (
            tax_country
            and self.existing
            and self.existing["attributes"].get("country_iso_alpha_2") != tax_country
        ):
            return None
        if self.existing and all(
            self.existing["attributes"].get(field) == value for field, value in filters.items()
        ):
            return self.existing
        return None

    def create_customer(self, **attributes):
        self.created.append(attributes)
        return {"id": "customer-remote-1"}

    def update_customer(self, customer_id, **attributes):
        self.updated.append((customer_id, attributes))


class CustomerSynchronizationTests(TestCase):
    def test_pending_customer_is_created_from_local_billing_data(self):
        profile = create_account()
        client = FakeCustomerClient()

        synchronized = synchronize_customer(profile, client=client)

        self.assertEqual(synchronized.toconline_customer_id, "customer-remote-1")
        self.assertEqual(synchronized.toconline_sync_status, CustomerSyncStatus.SYNCED)
        self.assertEqual(client.created[0]["tax_registration_number"], "123456789")

    def test_international_phone_is_patched_as_text_and_retry_does_not_create_twice(self):
        profile = create_account()
        profile.billing_phone = "+12125550123"
        profile.save(update_fields=("billing_phone",))
        client = Mock()
        client.find_customer.return_value = None
        created = {
            "id": "new-remote",
            "attributes": {"tax_registration_number": profile.tax_number},
        }
        client.create_customer.return_value = created
        client.update_customer.side_effect = [RuntimeError("Temporary failure"), None]

        with self.assertRaises(RuntimeError):
            synchronize_customer(profile, client=client)

        self.assertNotIn("mobile_number", client.create_customer.call_args.kwargs)
        client.update_customer.assert_called_once_with("new-remote", mobile_number="+12125550123")
        profile.refresh_from_db()
        self.assertEqual(profile.toconline_customer_id, "new-remote")
        self.assertTrue(profile.toconline_creation_identity)
        client.get_customer.return_value = created
        client.find_customer.reset_mock()

        synchronized = synchronize_customer(profile, client=client)

        self.assertEqual(synchronized.toconline_customer_id, "new-remote")
        self.assertEqual(client.update_customer.call_args.kwargs["mobile_number"], "+12125550123")
        client.create_customer.assert_called_once()
        client.get_customer.assert_called_once_with("new-remote")
        client.find_customer.assert_not_called()
        self.assertFalse(synchronized.toconline_creation_identity)

    def test_creation_interrupted_after_send_never_posts_again_while_not_visible(self):
        profile = create_account()
        client = Mock()
        client.find_customer.return_value = None
        client.create_customer.side_effect = SystemExit

        with self.assertRaises(SystemExit):
            synchronize_customer(profile, client=client)

        profile.refresh_from_db()
        self.assertTrue(profile.toconline_creation_identity)
        self.assertIsNone(profile.toconline_customer_id)
        with self.assertRaisesMessage(CustomerIdentityReview, "creation is unconfirmed"):
            synchronize_customer(profile, client=client)
        client.create_customer.assert_called_once()
        client.update_customer.assert_not_called()

        client.find_customer.side_effect = [
            {
                "id": "confirmed-after-delay",
                "attributes": {"tax_registration_number": profile.tax_number},
            },
            None,
            None,
            None,
        ]
        synchronized = synchronize_customer(profile, client=client)
        self.assertEqual(synchronized.toconline_customer_id, "confirmed-after-delay")
        self.assertEqual(synchronized.toconline_sync_status, CustomerSyncStatus.SYNCED)
        self.assertFalse(synchronized.toconline_creation_identity)
        client.create_customer.assert_called_once()
        client.update_customer.assert_called_once()

    def test_creation_timeout_blocks_relinking_as_a_different_fiscal_identity(self):
        profile = create_account()
        client = Mock()
        client.find_customer.return_value = None
        client.create_customer.side_effect = TimeoutError("Private provider payload")
        with self.assertRaises(TimeoutError):
            synchronize_customer(profile, client=client)

        profile.refresh_from_db()
        original_claim = profile.toconline_creation_identity
        self.assertTrue(original_claim)
        self.assertNotIn("Private provider payload", profile.toconline_sync_error)
        profile.tax_number = "245716351"
        profile.save(update_fields=("tax_number",))
        client.find_customer.reset_mock()
        client.find_customer.return_value = {
            "id": "different-taxpayer",
            "attributes": {"tax_registration_number": profile.tax_number},
        }

        with self.assertRaisesMessage(CustomerIdentityReview, "Customer details changed"):
            synchronize_customer(profile, client=client)
        profile.refresh_from_db()
        self.assertEqual(profile.toconline_creation_identity, original_claim)
        self.assertIsNone(profile.toconline_customer_id)
        client.find_customer.assert_not_called()
        client.update_customer.assert_not_called()
        client.create_customer.assert_called_once()

    def test_failure_remains_retryable_without_changing_local_customer(self):
        profile = create_account()

        with self.assertRaises(RuntimeError):
            synchronize_customer(profile, client=FakeCustomerClient(fail=True))

        profile.refresh_from_db()
        self.assertEqual(profile.toconline_sync_status, CustomerSyncStatus.FAILED)
        self.assertIn("RuntimeError", profile.toconline_sync_error)
        self.assertEqual(profile.billing_phone, "912345678")
        self.assertFalse(profile.toconline_creation_identity)
        client = FakeCustomerClient()
        self.assertEqual(
            synchronize_customer(profile, client=client).toconline_customer_id, "customer-remote-1"
        )
        self.assertEqual(len(client.created), 1)

    def test_existing_remote_customer_is_reused_idempotently(self):
        profile = create_account()
        client = FakeCustomerClient(
            existing={
                "id": "existing-remote",
                "attributes": {"tax_registration_number": profile.tax_number},
            }
        )

        synchronized = synchronize_customer(profile, client=client)

        self.assertEqual(synchronized.toconline_customer_id, "existing-remote")
        self.assertEqual(client.created, [])
        self.assertEqual(client.updated[0][0], "existing-remote")

    def test_existing_foreign_taxpayer_is_matched_with_number_and_verified_country(self):
        profile = create_account()
        profile.tax_number = "EL123456789"
        profile.save(update_fields=("tax_number",))
        client = FakeCustomerClient(
            existing={
                "id": "greek-customer",
                "attributes": {
                    "tax_registration_number": "123456789",
                    "country_iso_alpha_2": "GR",
                    "tax_country_region": "UE",
                },
            }
        )

        synchronized = synchronize_customer(profile, client=client)

        self.assertEqual(synchronized.toconline_customer_id, "greek-customer")
        self.assertEqual(client.created, [])
        self.assertNotIn("tax_registration_number", client.updated[0][1])
        self.assertNotIn("country_iso_alpha_2", client.updated[0][1])

    def test_wrong_country_for_stored_foreign_binding_requires_review(self):
        profile = create_account()
        profile.tax_number = "XI123456789"
        profile.toconline_customer_id = "existing-remote"
        profile.save(update_fields=("tax_number", "toconline_customer_id"))
        client = Mock()
        client.get_customer.return_value = {
            "id": "existing-remote",
            "attributes": {
                "tax_registration_number": "123456789",
                "country_iso_alpha_2": "GB",
                "tax_country_region": "UE",
                "email": profile.user.email,
            },
        }

        with self.assertRaises(CustomerIdentityReview):
            synchronize_customer(profile, client=client)

        client.update_customer.assert_not_called()
        client.create_customer.assert_not_called()
        profile.refresh_from_db()
        self.assertEqual(profile.toconline_sync_status, CustomerSyncStatus.FAILED)

    def test_unmatched_foreign_taxpayer_does_not_create_default_portuguese_customer(self):
        profile = create_account()
        profile.tax_number = "DE123456789"
        profile.save(update_fields=("tax_number",))
        client = FakeCustomerClient()

        with self.assertRaisesMessage(CustomerIdentityReview, "No verified TOConline customer"):
            synchronize_customer(profile, client=client)

        self.assertEqual(client.created, [])
        self.assertEqual(client.updated, [])

    def test_already_synchronized_customer_is_not_sent_twice(self):
        profile = create_account()
        profile.toconline_customer_id = "existing-remote"
        profile.toconline_sync_status = CustomerSyncStatus.SYNCED
        profile.save(
            update_fields=(
                "toconline_customer_id",
                "toconline_sync_status",
            )
        )
        client = FakeCustomerClient()

        synchronized = synchronize_customer(profile, client=client)

        self.assertEqual(synchronized.toconline_customer_id, "existing-remote")
        self.assertEqual(client.created, [])
        self.assertEqual(client.updated, [])

    def test_shared_contact_does_not_overwrite_another_taxpayer(self):
        profile = create_account()
        client = Mock()
        client.find_customer.side_effect = [
            None,
            {"id": "other", "attributes": {"tax_registration_number": "999999990"}},
        ]
        with self.assertRaisesMessage(ValueError, "different tax number"):
            synchronize_customer(profile, client=client)
        client.update_customer.assert_not_called()
        client.create_customer.assert_not_called()
        profile.refresh_from_db()
        self.assertEqual(profile.toconline_sync_status, CustomerSyncStatus.FAILED)

    def test_existing_link_verifies_tax_number_before_remote_write(self):
        profile = create_account()
        profile.toconline_customer_id = "existing-remote"
        profile.save(update_fields=["toconline_customer_id"])
        client = Mock()
        client.get_customer.return_value = {
            "id": "existing-remote",
            "attributes": {"tax_registration_number": "999999990"},
        }
        with self.assertRaisesMessage(CustomerIdentityReview, "different tax number"):
            synchronize_customer(profile, client=client)
        client.get_customer.assert_called_once_with("existing-remote")
        client.update_customer.assert_not_called()
        client.create_customer.assert_not_called()
        profile.refresh_from_db()
        self.assertEqual(profile.toconline_customer_id, "existing-remote")

    def test_existing_local_owner_is_not_overwritten(self):
        profile = create_account()
        other = create_account(username="other", staff=False)
        other.tax_number = "987654321"
        other.toconline_customer_id = "existing-remote"
        other.save(update_fields=["tax_number", "toconline_customer_id"])
        client = Mock()
        client.find_customer.side_effect = [
            {
                "id": "existing-remote",
                "attributes": {"tax_registration_number": profile.tax_number},
            },
            None,
            None,
            None,
        ]
        with self.assertRaisesMessage(CustomerIdentityReview, "already associated"):
            synchronize_customer(profile, client=client)
        client.update_customer.assert_not_called()
        client.create_customer.assert_not_called()
        other.refresh_from_db()
        profile.refresh_from_db()
        self.assertEqual(other.toconline_customer_id, "existing-remote")
        self.assertIsNone(profile.toconline_customer_id)

    def test_association_is_written_before_updating_verified_resource(self):
        profile = create_account()
        client = Mock()
        client.find_customer.side_effect = [
            {"id": "verified", "attributes": {"tax_registration_number": "123 456 789"}},
            None,
            None,
            None,
        ]

        def update_remote(customer_id, **_attributes):
            profile.refresh_from_db()
            self.assertEqual(customer_id, "verified")
            self.assertEqual(profile.toconline_customer_id, "verified")

        client.update_customer.side_effect = update_remote
        synchronize_customer(profile, client=client)
        client.update_customer.assert_called_once()

    def test_unverified_contact_cannot_be_updated_or_replaced(self):
        profile = create_account()
        client = Mock()
        client.find_customer.side_effect = [
            None,
            {"id": "unknown", "attributes": {"email": profile.user.email}},
            None,
            None,
        ]
        with self.assertRaisesMessage(CustomerIdentityReview, "not enough matching"):
            synchronize_customer(profile, client=client)
        client.update_customer.assert_not_called()
        client.create_customer.assert_not_called()

    def test_existing_tax_number_is_preserved_when_local_record_has_none(self):
        profile = create_account()
        profile.toconline_customer_id = "verified"
        profile.tax_number = ""
        profile.save(update_fields=["tax_number", "toconline_customer_id"])
        client = Mock()
        client.get_customer.return_value = {
            "id": "verified",
            "attributes": {
                "tax_registration_number": "245716351",
                "email": profile.user.email.upper(),
                "phone_number": "+351 912 345 678",
            },
        }
        synchronize_customer(profile, client=client)
        self.assertNotIn("tax_registration_number", client.update_customer.call_args.kwargs)

    def test_raw_provider_errors_are_never_stored(self):
        profile = create_account()
        client = Mock()
        client.find_customer.side_effect = RuntimeError("Private data in a provider response")
        with self.assertRaises(RuntimeError):
            synchronize_customer(profile, client=client)
        profile.refresh_from_db()
        self.assertNotIn("Private data", profile.toconline_sync_error)

    def test_generic_and_invalid_legacy_values_are_never_used_for_remote_matching(self):
        profile = create_account()
        profile.tax_number = "PT 999.999.990"
        profile.billing_phone = "sem telefone"
        profile.save(update_fields=("tax_number", "billing_phone"))
        client = Mock()
        client.find_customer.return_value = None

        with self.assertRaisesMessage(CustomerIdentityReview, "before creating a fiscal customer"):
            synchronize_customer(profile, client=client)

        client.find_customer.assert_called_once_with(email=profile.user.email)
        client.create_customer.assert_not_called()
        profile.refresh_from_db()
        self.assertEqual(profile.tax_number, "PT 999.999.990")
        self.assertEqual(profile.billing_phone, "sem telefone")

    def test_contact_match_never_links_the_generic_final_consumer(self):
        profile = create_account()
        profile.tax_number = "999999990"
        profile.save(update_fields=("tax_number",))
        client = Mock()
        client.find_customer.return_value = {
            "id": "final-consumer",
            "attributes": {
                "email": profile.user.email,
                "phone_number": profile.billing_phone,
                "tax_registration_number": "999999990",
            },
        }

        with self.assertRaisesMessage(CustomerIdentityReview, "generic final-consumer"):
            synchronize_customer(profile, client=client)

        client.update_customer.assert_not_called()
        client.create_customer.assert_not_called()
        profile.refresh_from_db()
        self.assertIsNone(profile.toconline_customer_id)

    def test_existing_legacy_contact_can_be_verified_by_email_and_name(self):
        profile = create_account()
        profile.tax_number = ""
        profile.billing_phone = ""
        profile.toconline_customer_id = "verified"
        profile.save(update_fields=["tax_number", "billing_phone", "toconline_customer_id"])
        client = Mock()
        client.get_customer.return_value = {
            "id": "verified",
            "attributes": {"email": profile.user.email.upper(), "contact_name": " TEST  Customer "},
        }

        synchronize_customer(profile, client=client)

        self.assertNotIn("tax_registration_number", client.update_customer.call_args.kwargs)
        self.assertNotIn("mobile_number", client.update_customer.call_args.kwargs)
        client.create_customer.assert_not_called()


class CustomerCreationConcurrencyTests(TransactionTestCase):
    @skipUnlessDBFeature("has_select_for_update")
    def test_competing_jobs_do_not_repeat_uncertain_customer_creation(self):
        profile = create_account()
        sent = Event()
        retry_started = Event()
        client = Mock()
        client.find_customer.return_value = None

        def interrupted_create(**_attributes):
            sent.set()
            if not retry_started.wait(5):
                raise AssertionError("The retry did not start")
            raise SystemExit

        def run_sync(*, retry=False):
            try:
                target = CustomerProfile.objects.get(pk=profile.pk)
                if retry:
                    retry_started.set()
                synchronize_customer(target, client=client)
            except (CustomerIdentityReview, SystemExit) as exc:
                return type(exc)
            finally:
                connections.close_all()

        client.create_customer.side_effect = interrupted_create
        with ThreadPoolExecutor(max_workers=2) as executor:
            first = executor.submit(run_sync)
            self.assertTrue(sent.wait(5))
            second = executor.submit(run_sync, retry=True)
            self.assertIs(first.result(timeout=10), SystemExit)
            self.assertIs(second.result(timeout=10), CustomerIdentityReview)

        client.create_customer.assert_called_once()
        profile.refresh_from_db()
        self.assertTrue(profile.toconline_creation_identity)
        self.assertIsNone(profile.toconline_customer_id)
