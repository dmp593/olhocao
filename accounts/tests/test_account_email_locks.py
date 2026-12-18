from io import StringIO
from unittest.mock import patch

from django.apps import apps
from django.contrib.auth import get_user_model
from django.core.management import call_command
from django.db import connection
from django.db.migrations.loader import MigrationLoader
from django.test import TestCase, TransactionTestCase

from accounts.apps import restore_account_email_locks
from accounts.forms import SignUpForm
from accounts.models import AccountEmailLock


class AccountEmailLockSignalTests(TestCase):
    def test_partial_migration_uses_the_historical_registry(self):
        historic = (
            MigrationLoader(connection)
            .project_state([("accounts", "0004_customer_toconline_sync_state")])
            .apps
        )
        AccountEmailLock.objects.all().delete()

        restore_account_email_locks(apps.get_app_config("accounts"), apps=historic, using="default")

        self.assertFalse(AccountEmailLock.objects.exists())

    def test_flush_at_a_partial_schema_does_not_assume_the_model_table_exists(self):
        table = AccountEmailLock._meta.db_table
        tables = [name for name in connection.introspection.table_names() if name != table]
        AccountEmailLock.objects.all().delete()

        with patch.object(connection.introspection, "table_names", return_value=tables):
            restore_account_email_locks(apps.get_app_config("accounts"), using="default")

        self.assertFalse(AccountEmailLock.objects.exists())


class AccountEmailLockFlushTests(TransactionTestCase):
    def test_flush_restores_exactly_64_locks_and_allows_signup(self):
        if connection.vendor != "sqlite" or not connection.creation.is_in_memory_db(
            connection.settings_dict["NAME"]
        ):
            self.skipTest("The flush regression requires an in-memory SQLite test database.")
        expected = list(range(64))
        get_user_model().objects.create_user(username="before-flush")

        call_command("flush", interactive=False, verbosity=0, stdout=StringIO())
        self.assertFalse(get_user_model().objects.filter(username="before-flush").exists())
        keys = AccountEmailLock.objects.order_by("pk").values_list("pk", flat=True)
        self.assertEqual(list(keys), expected)
        restore_account_email_locks(apps.get_app_config("accounts"), using="default")
        self.assertEqual(list(keys.all()), expected)

        form = SignUpForm(
            {
                "first_name": "Ana",
                "last_name": "Silva",
                "username": "after-flush",
                "email": "after-flush@example.com",
                "password1": "A-strong-test-password-123",
                "password2": "A-strong-test-password-123",
                "phone": "912345678",
                "vat": "123456789",
            }
        )
        self.assertTrue(form.is_valid(), form.errors)
        self.assertEqual(form.save().email, "after-flush@example.com")
