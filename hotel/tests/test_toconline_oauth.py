from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from threading import Barrier, Event, Lock
from unittest import skipUnless
from unittest.mock import patch

import requests
from django.db import connections, transaction
from django.test import TransactionTestCase, override_settings
from django.utils import timezone
from toconline.models import TocOnlineToken
from toconline.services import TocOnlineAuthenticationError, TocOnlineCredentials

from hotel.models import TocOnlineOAuthBinding
from olhocao.integrations.toconline import toconline_gateway
from olhocao.integrations.toconline_oauth import (
    OAUTH_DB_ALIAS,
    SerializedTocOnline,
    toconline_transport,
)


def token_fields(access_token="old-access", refresh_token="old-refresh", expires_in=3600):
    return {
        "access_token": access_token,
        "refresh_token": refresh_token,
        "expires_in": expires_in,
        "token_type": "Bearer",
    }


class TocOnlineOAuthTests(TransactionTestCase):
    databases = {"default", OAUTH_DB_ALIAS} & set(connections)

    def setUp(self):
        self.transport = self.make_transport()

    @staticmethod
    def make_transport(
        *,
        base_url="https://company-a.example.invalid",
        oauth_base_url="https://oauth-a.example.invalid",
        client_id="test-client",
        client_secret="test-secret",
        redirect_uri="https://callback.invalid",
    ):
        return SerializedTocOnline(
            base_url=base_url,
            oauth_base_url=oauth_base_url,
            credentials=TocOnlineCredentials(client_id, client_secret, redirect_uri),
            timeout=3,
        )

    def create_token(self, *, minutes_ago=0, transport=None, bound=True, **fields):
        token = TocOnlineToken.objects.create(**token_fields(**fields))
        if bound:
            TocOnlineOAuthBinding.objects.create(
                fingerprint=(transport or self.transport)._configuration_fingerprint(), token=token
            )
        if minutes_ago:
            TocOnlineToken.objects.filter(pk=token.pk).update(
                refreshed_at=timezone.now() - timedelta(minutes=minutes_ago)
            )
            token.refresh_from_db()
        return token

    def test_gateway_uses_the_app_transport_and_warm_lookup_skips_the_lock(self):
        self.assertIs(toconline_gateway.transport, toconline_transport)
        older = self.create_token(minutes_ago=2, bound=False)
        latest = self.create_token(access_token="valid-access")
        with patch("olhocao.integrations.toconline_oauth.connections") as database:
            self.assertEqual(self.transport.get_token().pk, latest.pk)
        database.__getitem__.assert_not_called()
        self.assertTrue(TocOnlineToken.objects.filter(pk=older.pk).exists())

    def test_failed_or_malformed_refresh_preserves_the_usable_token(self):
        token = self.create_token(expires_in=120)
        with (
            patch.object(self.transport, "_get_authorization_code") as authorize,
            patch.object(
                self.transport,
                "_refresh_access_token",
                side_effect=[
                    requests.Timeout(),
                    {"access_token": "replacement", "expires_in": True},
                ],
            ) as refresh,
        ):
            for _ in range(2):
                self.assertEqual(self.transport.get_token().access_token, "old-access")
        self.assertEqual(refresh.call_count, 2)
        authorize.assert_not_called()
        saved = TocOnlineToken.objects.get()
        self.assertEqual(saved.refresh_token, token.refresh_token)
        self.assertEqual(saved.refreshed_at, token.refreshed_at)

    def test_failed_authorization_preserves_bound_and_unbound_tokens(self):
        older = self.create_token(minutes_ago=200, bound=False)
        latest = self.create_token(minutes_ago=150, access_token="latest-expired")
        responses = [requests.Timeout(), token_fields("verified-access", "verified-refresh")]
        with (
            patch.object(self.transport, "_get_authorization_code", return_value="synthetic-code"),
            patch.object(self.transport, "_get_access_token", side_effect=responses),
        ):
            with self.assertRaises(TocOnlineAuthenticationError):
                self.transport.get_token()
            self.assertEqual(
                set(TocOnlineToken.objects.values_list("pk", flat=True)), {older.pk, latest.pk}
            )
            self.assertEqual(self.transport.get_token().access_token, "verified-access")
        self.assertEqual(
            TocOnlineOAuthBinding.objects.get().token.refresh_token, "verified-refresh"
        )
        older.refresh_from_db()
        self.assertEqual(older.access_token, "old-access")

    def test_refresh_response_can_keep_an_unrotated_refresh_token(self):
        current = self.create_token(expires_in=120)
        with patch.object(
            self.transport,
            "_refresh_access_token",
            return_value={
                "access_token": "refreshed-access",
                "expires_in": "3600",
            },
        ):
            verified = self.transport.get_token()
        self.assertEqual(verified.pk, current.pk)
        self.assertEqual(verified.refresh_token, current.refresh_token)
        self.assertEqual(verified.expires_in, 3600)
        self.assertGreater(verified.refreshed_at, current.refreshed_at)

    def test_new_company_authorizes_before_sending_a_bearer_token(self):
        token_a = self.create_token(access_token="company-a-access")
        company_b = self.make_transport(
            base_url="https://company-b.example.invalid", client_id="company-b-client"
        )
        with (
            patch.object(
                company_b, "_get_authorization_code", return_value="company-b-code"
            ) as auth,
            patch.object(
                company_b,
                "_get_access_token",
                side_effect=[
                    requests.Timeout(),
                    token_fields("company-b-access", "company-b-refresh"),
                ],
            ) as exchange,
            patch.object(company_b, "_refresh_access_token") as refresh,
        ):
            with self.assertRaises(TocOnlineAuthenticationError):
                _ = company_b.default_headers
            self.assertEqual(self.transport.get_token().pk, token_a.pk)
            self.assertEqual(TocOnlineOAuthBinding.objects.count(), 1)

            self.assertEqual(company_b.default_headers["Authorization"], "Bearer company-b-access")
            self.assertEqual(company_b.default_headers["Authorization"], "Bearer company-b-access")
        self.assertEqual(auth.call_count, 2)
        self.assertEqual(exchange.call_count, 2)
        refresh.assert_not_called()
        self.assertEqual(TocOnlineOAuthBinding.objects.count(), 2)
        self.assertEqual(self.transport.get_token().access_token, "company-a-access")

    def test_each_endpoint_and_credential_setting_limits_reuse(self):
        self.create_token()
        configurations = (
            {"base_url": "https://other.invalid"},
            {"oauth_base_url": "https://other.invalid"},
            {"client_id": "other-client"},
            {"client_secret": "other-secret"},
            {"redirect_uri": "https://other.invalid"},
        )
        for change in configurations:
            with self.subTest(field=next(iter(change))):
                self.assertIsNone(self.make_transport(**change)._load_token())
        with override_settings(EASYPAY_ENVIRONMENT="different-payment-environment"):
            self.assertIsNone(self.transport._load_token())
        self.assertIsNotNone(self.transport._load_token())

    def test_an_unbound_legacy_token_is_not_used_even_during_authorization_failure(self):
        legacy = self.create_token(bound=False, access_token="legacy-access")
        with (
            patch.object(self.transport, "_get_authorization_code", return_value="new-code"),
            patch.object(
                self.transport,
                "_get_access_token",
                side_effect=[
                    requests.Timeout(),
                    token_fields("new-access", "new-refresh"),
                ],
            ),
            patch.object(self.transport, "_refresh_access_token") as refresh,
        ):
            with self.assertRaises(TocOnlineAuthenticationError):
                self.transport.get_token()
            self.assertFalse(TocOnlineOAuthBinding.objects.exists())
            self.assertEqual(self.transport.get_token().access_token, "new-access")
        refresh.assert_not_called()
        legacy.refresh_from_db()
        self.assertEqual(legacy.access_token, "legacy-access")
        self.assertEqual(TocOnlineToken.objects.count(), 2)

    def test_failed_refresh_does_not_fall_back_to_another_company(self):
        company_b = self.make_transport(client_id="company-b-client")
        token_b = self.create_token(
            transport=company_b, access_token="company-b-access", expires_in=120
        )
        self.create_token(access_token="company-a-access")

        with patch.object(company_b, "_refresh_access_token", side_effect=requests.Timeout()):
            self.assertEqual(company_b.get_token().pk, token_b.pk)

        self.assertEqual(TocOnlineOAuthBinding.objects.count(), 2)
        self.assertEqual(self.transport.get_token().access_token, "company-a-access")

    def concurrent_tokens(self, *, issued_lifetime=3600):
        worker_count = 6
        start = Barrier(worker_count)
        returned = Barrier(worker_count)
        all_observed = Event()
        observed_lock = Lock()
        load_token = self.transport._load_token
        observed = 0

        def watch_load(*, using="default", fingerprint=None):
            nonlocal observed
            token = load_token(using=using, fingerprint=fingerprint)
            if using == "default":
                with observed_lock:
                    observed += 1
                    if observed == worker_count:
                        all_observed.set()
            return token

        def issue(_):
            self.assertTrue(all_observed.wait(5))
            return token_fields("verified-access", "verified-refresh", issued_lifetime)

        def worker():
            try:
                with transaction.atomic():
                    start.wait(timeout=10)
                    token = self.transport.get_token()
                    returned.wait(timeout=10)
                    return token.pk, token.access_token
            finally:
                connections.close_all()

        with (
            patch.object(self.transport, "_load_token", side_effect=watch_load),
            patch.object(
                self.transport, "_get_authorization_code", return_value="synthetic-code"
            ) as auth,
            patch.object(self.transport, "_get_access_token", side_effect=issue) as access,
            patch.object(self.transport, "_refresh_access_token", side_effect=issue) as refresh,
            ThreadPoolExecutor(max_workers=worker_count) as executor,
        ):
            submitted = [executor.submit(worker) for _ in range(worker_count)]
            results = [job.result(timeout=20) for job in submitted]
        saved = TocOnlineOAuthBinding.objects.get().token
        self.assertEqual(results, [(saved.pk, "verified-access")] * worker_count)
        return auth.call_count, access.call_count, refresh.call_count

    @skipUnless(OAUTH_DB_ALIAS in connections, "MariaDB advisory locks required")
    def test_cold_concurrent_requests_authorize_once_even_in_open_transactions(self):
        self.assertEqual(self.concurrent_tokens(), (1, 1, 0))

    @skipUnless(OAUTH_DB_ALIAS in connections, "MariaDB advisory locks required")
    def test_concurrent_requests_share_a_short_lived_rotated_token(self):
        self.create_token(expires_in=120)
        self.assertEqual(self.concurrent_tokens(issued_lifetime=120), (0, 0, 1))

    @skipUnless(OAUTH_DB_ALIAS in connections, "MariaDB advisory locks required")
    def test_expired_concurrent_requests_share_one_bound_token_among_legacy_rows(self):
        for minutes in (400, 300):
            self.create_token(minutes_ago=minutes, bound=False)
        self.create_token(minutes_ago=200)
        self.assertEqual(self.concurrent_tokens(), (1, 1, 0))
        self.assertEqual(TocOnlineToken.objects.count(), 3)
