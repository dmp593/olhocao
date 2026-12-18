import json
import os
from io import StringIO
from unittest.mock import Mock, patch

import requests
from django.conf import settings
from django.core.management import call_command
from django.core.management.base import CommandError
from django.db import connections
from django.test import SimpleTestCase, TransactionTestCase, override_settings
from toconline.models import TocOnlineToken
from toconline.services import TocOnlineCredentials

from hotel.management.commands.check_integrations import EASYPAY_SANDBOX_URL
from hotel.models import TocOnlineOAuthBinding
from olhocao.integrations.toconline_oauth import OAUTH_DB_ALIAS, SerializedTocOnline

ACCOUNT_ID = "sandbox-account-test-fixture"
API_KEY = "local-fictional-api-key"
OAUTH_SECRET = "local-fictional-oauth-secret"
WEBHOOK_PASSWORD = "local-fictional-webhook-password"
OAUTH_ACCESS = "private-fake-access-token"
OAUTH_REFRESH = "private-fake-refresh-token"


PREFLIGHT_SETTINGS = dict(
    DEBUG=False,
    SECRET_KEY="local-fictional-django-secret-for-the-check-suite",
    EASYPAY_ENVIRONMENT="sandbox",
    EASYPAY_ACCOUNT_ID=ACCOUNT_ID,
    EASYPAY_API_KEY=API_KEY,
    EASYPAY_WEBHOOK_USERNAME="sandbox-webhook-user",
    EASYPAY_WEBHOOK_PASSWORD=WEBHOOK_PASSWORD,
    PUBLIC_BASE_URL="https://checkout.test.example",
    ALLOWED_HOSTS=["checkout.test.example", "localhost"],
    CSRF_TRUSTED_ORIGINS=["https://checkout.test.example"],
    TOCONLINE_BASE_URL="https://fiscal.test.example",
    TOCONLINE_OAUTH_BASE_URL=None,
    TOCONLINE_OAUTH_CLIENT_ID="local-fictional-oauth-client",
    TOCONLINE_OAUTH_CLIENT_SECRET=OAUTH_SECRET,
    TOCONLINE_OAUTH_REDIRECT_URI="https://oauth.pstmn.io/v1/callback",
    SESSION_COOKIE_SECURE=True,
    CSRF_COOKIE_SECURE=True,
    SECURE_SSL_REDIRECT=True,
    SECURE_PROXY_SSL_HEADER=None,
    MAILERS={"default": {"BACKEND": "django.core.mail.backends.smtp.EmailBackend"}},
)


@override_settings(**PREFLIGHT_SETTINGS)
class IntegrationPreflightTests(SimpleTestCase):
    def run_check(self, *, mode="sandbox", probe=False, probe_toconline=False):
        stdout, stderr = StringIO(), StringIO()
        call_command(
            "check_integrations",
            mode=mode,
            probe=probe,
            probe_toconline=probe_toconline,
            stdout=stdout,
            stderr=stderr,
        )
        return stdout.getvalue(), stderr.getvalue()

    def assert_no_secrets(self, text):
        for value in (ACCOUNT_ID, API_KEY, OAUTH_SECRET, WEBHOOK_PASSWORD):
            self.assertNotIn(value, text)

    @patch("hotel.services.payments.requests.Session")
    @patch("hotel.management.commands.check_integrations.Session")
    def test_local_checks_make_no_network_calls_and_identify_pending_checks(self, fiscal, session):
        stdout, stderr = self.run_check()

        session.assert_not_called()
        fiscal.assert_not_called()
        self.assertIn("Easypay authentication: not tested", stdout)
        self.assertIn("No network requests were made", stdout)
        self.assertIn("inbound webhook delivery and Basic Auth", stdout)
        self.assertIn("TOConline OAuth", stdout)
        self.assertIn("fiscal issuance", stdout)
        self.assert_no_secrets(stdout + stderr)

    @override_settings(EASYPAY_PAYMENT_METHODS=["CC", "MBW", "MB"])
    @patch("hotel.services.payments.requests.Session")
    def test_multibanco_is_advisory_in_both_modes(self, session):
        for mode in ("sandbox", "production"):
            with (
                self.subTest(mode=mode),
                override_settings(EASYPAY_ENVIRONMENT=mode),
                patch.dict(os.environ, {"E2E_TESTING": "False"}),
                patch.dict(settings.DATABASES["default"], {"ENGINE": "django.db.backends.mysql"}),
            ):
                stdout, stderr = self.run_check(mode=mode)
                self.assertIn("passed the preflight", stdout)
                self.assertIn("Multibanco (MB) is enabled", stderr)
                self.assertIn("Confirm Single SPG", stderr)
                self.assertIn("CHECKDIGIT and FILE require SEPA bank details", stderr)
                self.assertIn("EASYPAY_PAYMENT_METHODS=CC,MBW for new links", stderr)
                self.assertEqual(settings.EASYPAY_PAYMENT_METHODS, ["CC", "MBW", "MB"])
        session.assert_not_called()

    @override_settings(
        EASYPAY_ENVIRONMENT="production",
        MAILERS={"default": {"BACKEND": "django.core.mail.backends.locmem.EmailBackend"}},
        SESSION_COOKIE_SECURE=False,
    )
    @patch("hotel.services.payments.requests.Session")
    @patch("hotel.management.commands.check_integrations.Session")
    def test_production_preflight_rejects_disabled_delivery_and_e2e(self, fiscal, session):
        stderr = StringIO()
        with (
            patch.dict(os.environ, {"E2E_TESTING": "True"}),
            self.assertRaises(CommandError),
        ):
            call_command("check_integrations", mode="production", stdout=StringIO(), stderr=stderr)

        for expected in (
            "SESSION_COOKIE_SECURE",
            "E2E_TESTING",
            "does not deliver email",
        ):
            self.assertIn(expected, stderr.getvalue())
        self.assert_no_secrets(stderr.getvalue())
        fiscal.assert_not_called()
        session.assert_not_called()

    @override_settings(EASYPAY_ENVIRONMENT="production")
    def test_production_warns_about_sqlite_without_blocking_offline_setup(self):
        with (
            patch.dict(os.environ, {"E2E_TESTING": "False"}),
            patch.dict(settings.DATABASES["default"], {"ENGINE": "django.db.backends.sqlite3"}),
        ):
            stdout, stderr = self.run_check(mode="production")

        self.assertIn("passed the preflight", stdout)
        self.assertIn("SQLite without row-level locking", stderr)

    @override_settings(EASYPAY_ENVIRONMENT="production")
    def test_production_accepts_direct_https_and_a_local_smtp_relay(self):
        with (
            patch.dict(os.environ, {"E2E_TESTING": "False"}),
            patch.dict(settings.DATABASES["default"], {"ENGINE": "django.db.backends.mysql"}),
            override_settings(MAILERS={"default": {"OPTIONS": {"host": "localhost", "port": 25}}}),
        ):
            stdout, stderr = self.run_check(mode="production")

        self.assertIn("passed the preflight", stdout)
        self.assertNotIn("USE_X_FORWARDED_PROTO", stderr)
        self.assertNotIn("SECURE_SSL_REDIRECT", stderr)

    @override_settings(
        EASYPAY_ENVIRONMENT="production",
        SECURE_SSL_REDIRECT=False,
        SECURE_PROXY_SSL_HEADER=("HTTP_X_FORWARDED_PROTO", "https"),
    )
    def test_production_accepts_proxy_redirects_with_advisory(self):
        with (
            patch.dict(os.environ, {"E2E_TESTING": "False"}),
            patch.dict(settings.DATABASES["default"], {"ENGINE": "django.db.backends.mysql"}),
        ):
            stdout, stderr = self.run_check(mode="production")

        self.assertIn("passed the preflight", stdout)
        self.assertIn("SECURE_SSL_REDIRECT is disabled", stderr)
        self.assertIn("trusted proxy must replace", stderr)

    @override_settings(EASYPAY_PAYMENT_METHODS=["CC", "MBW"])
    def test_mb_way_without_multibanco_does_not_trigger_the_warning(self):
        stdout, stderr = self.run_check()

        self.assertIn("passed the preflight", stdout)
        self.assertNotIn("Multibanco (MB)", stderr)

    @override_settings(EASYPAY_PAYMENT_METHODS=["CC", "MBW", "MB", "AP", "GP", "DD", "VI"])
    def test_all_implemented_payment_link_methods_pass_local_preflight(self):
        stdout, _ = self.run_check()
        self.assertIn("passed the preflight", stdout)

    @override_settings(PUBLIC_BASE_URL="http://localhost:8000")
    def test_http_localhost_is_allowed_as_a_sandbox_warning(self):
        stdout, stderr = self.run_check()

        self.assertIn("passed the preflight", stdout)
        self.assertIn("Sandbox PUBLIC_BASE_URL is local", stderr)

    @override_settings(
        EASYPAY_ENVIRONMENT="production",
        PUBLIC_BASE_URL="http://localhost:8000",
        EASYPAY_API_KEY="replace-with-a-provider-key",
        TOCONLINE_OAUTH_CLIENT_SECRET="<insert your client secret>",
        EASYPAY_WEBHOOK_USERNAME="invalid:username",
    )
    @patch("hotel.services.payments.requests.Session")
    def test_production_errors_report_keys_without_echoing_values(self, session):
        stdout, stderr = StringIO(), StringIO()
        with self.assertRaises(CommandError):
            call_command("check_integrations", mode="production", stdout=stdout, stderr=stderr)

        session.assert_not_called()
        output = stdout.getvalue() + stderr.getvalue()
        self.assertIn("PUBLIC_BASE_URL must use HTTPS", output)
        self.assertIn("EASYPAY_API_KEY is missing or looks like a placeholder", output)
        self.assertIn(
            "TOCONLINE_OAUTH_CLIENT_SECRET is missing or looks like a placeholder", output
        )
        self.assertIn("EASYPAY_WEBHOOK_USERNAME cannot contain a colon", output)
        self.assertNotIn("replace-with-a-provider-key", output)
        self.assertNotIn("<insert your client secret>", output)
        self.assertNotIn("invalid:username", output)
        self.assert_no_secrets(output)

    @override_settings(
        PUBLIC_BASE_URL="https://private-name:private-token@checkout.test.example",
        TOCONLINE_OAUTH_BASE_URL="http://fiscal.test.example/oauth",
        TOCONLINE_OAUTH_REDIRECT_URI="https://oauth.pstmn.io/v1/callback#private-fragment",
        CSRF_TRUSTED_ORIGINS=["http://checkout.test.example"],
    )
    def test_invalid_urls_are_reported_without_echoing_embedded_secrets(self):
        stdout, stderr = StringIO(), StringIO()
        with self.assertRaises(CommandError):
            call_command("check_integrations", mode="sandbox", stdout=stdout, stderr=stderr)

        output = stderr.getvalue()
        for setting in (
            "PUBLIC_BASE_URL",
            "TOCONLINE_OAUTH_BASE_URL",
            "TOCONLINE_OAUTH_REDIRECT_URI",
            "CSRF_TRUSTED_ORIGINS",
        ):
            self.assertIn(setting, output)
        self.assertNotIn("private-token", output)
        self.assertNotIn("private-fragment", output)

    @patch("hotel.services.payments.requests.Session")
    @override_settings(EASYPAY_ENVIRONMENT="production")
    def test_probe_never_contacts_production_or_a_mismatched_environment(self, session):
        for mode in ("sandbox", "production"):
            with self.subTest(mode=mode), self.assertRaises(CommandError):
                self.run_check(mode=mode, probe=True)
        session.assert_not_called()

    @patch("hotel.management.commands.check_integrations.Session")
    def test_fiscal_probe_never_contacts_production_or_a_mismatched_environment(self, session):
        for configured, requested in (
            ("sandbox", "production"),
            ("production", "production"),
            ("production", "sandbox"),
        ):
            with self.subTest(configured=configured, requested=requested):
                with (
                    override_settings(EASYPAY_ENVIRONMENT=configured),
                    self.assertRaises(CommandError),
                ):
                    self.run_check(mode=requested, probe_toconline=True)
        session.assert_not_called()

    @override_settings(TOCONLINE_OAUTH_BASE_URL="http://fiscal.test.example/oauth")
    @patch("hotel.management.commands.check_integrations.Session")
    def test_fiscal_probe_skips_invalid_fiscal_configuration(self, session):
        stderr = StringIO()
        with self.assertRaises(CommandError):
            call_command(
                "check_integrations",
                mode="sandbox",
                probe_toconline=True,
                stdout=StringIO(),
                stderr=stderr,
            )
        self.assertIn("TOCONLINE_OAUTH_BASE_URL", stderr.getvalue())
        self.assertIn("TOConline sandbox probe was skipped", stderr.getvalue())
        session.assert_not_called()

    def test_invalid_payment_methods_are_reported_without_echoing_values(self):
        for methods, problem in (
            ([], "include at least one"),
            (["CC", "CC"], "contains duplicate"),
            ([""], "empty or unsupported"),
            (["private-unsupported-code"], "empty or unsupported"),
            (["SW"], "unsupported method code for this app"),
            (["IPP"], "unsupported method code for this app"),
            ("CC,MBW", "must be a list"),
        ):
            with self.subTest(methods=methods):
                stderr = StringIO()
                with (
                    override_settings(EASYPAY_PAYMENT_METHODS=methods),
                    self.assertRaises(CommandError),
                ):
                    call_command(
                        "check_integrations", mode="sandbox", stdout=StringIO(), stderr=stderr
                    )
                self.assertIn(problem, stderr.getvalue())
                self.assertNotIn("private-unsupported-code", stderr.getvalue())

    @override_settings(EASYPAY_WEBHOOK_USERNAME="serviço", EASYPAY_WEBHOOK_PASSWORD="palavra-pássê")
    def test_local_webhook_validation_accepts_printable_utf8_credentials(self):
        stdout, _ = self.run_check()
        self.assertIn("passed the preflight", stdout)

    @patch("hotel.services.payments.requests.Session")
    def test_optional_probe_uses_one_real_client_get_per_run_with_fresh_random_key(self, session):
        response = Mock(status_code=200)
        response.json.return_value = {"data": []}
        request = session.return_value.request
        request.return_value = response

        first_stdout, first_stderr = self.run_check(probe=True)
        second_stdout, second_stderr = self.run_check(probe=True)
        references = []
        for call in request.call_args_list:
            self.assertEqual(call.args, ("GET", f"{EASYPAY_SANDBOX_URL}/single"))
            self.assertIsNone(call.kwargs["json"])
            self.assertFalse(call.kwargs["allow_redirects"])
            reference = call.kwargs["params"]["key"]
            self.assertRegex(reference, r"^preflight-[a-f0-9]{32}$")
            references.append(reference)
        self.assertEqual(len(references), 2)
        self.assertNotEqual(references[0], references[1])
        self.assertIn("sandbox authentication and single-payment GET passed", first_stdout)
        output = first_stdout + first_stderr + second_stdout + second_stderr
        self.assert_no_secrets(output)
        self.assertNotIn(references[0], output)
        self.assertNotIn(references[1], output)

    @patch("hotel.services.payments.requests.Session")
    def test_failed_probe_does_not_expose_provider_payload_or_exception(self, session):
        request = session.return_value.request
        unauthorized = Mock(status_code=403)
        unexpected = Mock(status_code=200)
        unexpected.json.return_value = {"data": [{"customer": "private-provider-data"}]}
        request.side_effect = [
            unauthorized,
            requests.Timeout("private exception value"),
            unexpected,
        ]
        for message in (
            "sandbox rejected the GET",
            "sandbox GET could not be verified",
            "sandbox returned an unexpected result",
        ):
            with self.subTest(message=message):
                stdout, stderr = StringIO(), StringIO()
                with self.assertRaises(CommandError):
                    call_command(
                        "check_integrations",
                        mode="sandbox",
                        probe=True,
                        stdout=stdout,
                        stderr=stderr,
                    )
                output = stdout.getvalue() + stderr.getvalue()
                self.assertIn(message, output)
                self.assertNotIn("private", output)
                self.assert_no_secrets(output)


def _http_response(status=200, *, payload=None, headers=None):
    response = requests.Response()
    response.status_code = status
    response.url = "https://fiscal.test.example/api/services"
    response.headers.update({"Content-Type": "application/json", **(headers or {})})
    response._content = json.dumps(payload).encode()
    return response


@override_settings(**PREFLIGHT_SETTINGS)
class TocOnlinePreflightTests(TransactionTestCase):
    databases = {"default", OAUTH_DB_ALIAS} & set(connections)

    def call_probe(self, **options):
        stdout, stderr = StringIO(), StringIO()
        call_command(
            "check_integrations",
            mode="sandbox",
            probe_toconline=True,
            stdout=stdout,
            stderr=stderr,
            **options,
        )
        return stdout.getvalue() + stderr.getvalue()

    @staticmethod
    def stored_token(*, expires_in=3600, bound=True):
        token = TocOnlineToken.objects.create(
            access_token=OAUTH_ACCESS,
            refresh_token=OAUTH_REFRESH,
            token_type="Bearer",
            expires_in=expires_in,
        )
        if bound:
            transport = SerializedTocOnline(
                base_url=settings.TOCONLINE_BASE_URL,
                oauth_base_url=settings.TOCONLINE_OAUTH_BASE_URL,
                credentials=TocOnlineCredentials(
                    settings.TOCONLINE_OAUTH_CLIENT_ID,
                    settings.TOCONLINE_OAUTH_CLIENT_SECRET,
                    settings.TOCONLINE_OAUTH_REDIRECT_URI,
                ),
                http_client=Mock(),
            )
            TocOnlineOAuthBinding.objects.create(
                fingerprint=transport._configuration_fingerprint(), token=token
            )
        return token

    def assert_no_provider_data(self, output):
        for secret in (OAUTH_ACCESS, OAUTH_REFRESH, OAUTH_SECRET, "private catalogue item"):
            self.assertNotIn(secret, output)

    @patch("hotel.management.commands.check_integrations.Session")
    def test_existing_token_runs_one_services_get_without_catalogue_data_in_output(self, session):
        existing = self.stored_token()
        request = session.return_value.__enter__.return_value.request
        request.return_value = _http_response(
            payload={
                "data": [
                    {
                        "id": "1",
                        "type": "services",
                        "attributes": {"name": "private catalogue item"},
                    },
                ]
            }
        )

        output = self.call_probe()

        request.assert_called_once()
        self.assertEqual(
            request.call_args.args, ("GET", "https://fiscal.test.example/api/services")
        )
        self.assertEqual(request.call_args.kwargs["params"], {"page[size]": 1})
        self.assertIn("services catalogue GET passed", output)
        self.assertIn("existing local OAuth token. No renewal was recorded", output)
        self.assertIn("fiscal issuance", output)
        self.assertIn("Easypay authentication: not tested", output)
        self.assertNotIn("No network requests were made", output)
        self.assertEqual(TocOnlineToken.objects.get().refreshed_at, existing.refreshed_at)
        self.assert_no_provider_data(output)

    @patch("hotel.management.commands.check_integrations.Session")
    def test_first_probe_obtains_local_oauth_token_before_reading_catalogue(self, session):
        unbound = self.stored_token(bound=False)
        request = session.return_value.__enter__.return_value.request
        request.side_effect = [
            _http_response(302, headers={"Location": "https://oauth.test.example/?code=fake-code"}),
            _http_response(
                payload={
                    "access_token": OAUTH_ACCESS,
                    "refresh_token": OAUTH_REFRESH,
                    "token_type": "Bearer",
                    "expires_in": 3600,
                }
            ),
            _http_response(payload={"data": []}),
        ]

        output = self.call_probe()

        self.assertEqual(
            [call.args for call in request.call_args_list],
            [
                ("GET", "https://fiscal.test.example/oauth/auth"),
                ("POST", "https://fiscal.test.example/oauth/token"),
                ("GET", "https://fiscal.test.example/api/services"),
            ],
        )
        current = TocOnlineOAuthBinding.objects.get().token
        self.assertNotEqual(current.pk, unbound.pk)
        self.assertEqual(current.access_token, OAUTH_ACCESS)
        self.assertIn("local TOConline OAuth token was acquired", output)
        self.assertNotIn("fake-code", output)
        self.assert_no_provider_data(output)

    @patch("hotel.management.commands.check_integrations.Session")
    def test_expiring_local_token_is_renewed_with_the_sdk_only(self, session):
        existing = self.stored_token(expires_in=120)
        request = session.return_value.__enter__.return_value.request
        request.side_effect = [
            _http_response(payload={"access_token": OAUTH_ACCESS, "expires_in": 3600}),
            _http_response(payload={"data": []}),
        ]

        output = self.call_probe()

        self.assertEqual(
            [call.args for call in request.call_args_list],
            [
                ("POST", "https://fiscal.test.example/oauth/token"),
                ("GET", "https://fiscal.test.example/api/services"),
            ],
        )
        self.assertEqual(request.call_args_list[0].kwargs["data"]["grant_type"], "refresh_token")
        current = TocOnlineToken.objects.get()
        self.assertEqual(current.pk, existing.pk)
        self.assertEqual(current.acquired_at, existing.acquired_at)
        self.assertIn("local TOConline OAuth token was renewed", output)
        self.assert_no_provider_data(output)

    @override_settings(EASYPAY_ACCOUNT_ID="", EASYPAY_API_KEY="")
    @patch("hotel.management.commands.check_integrations.Session")
    def test_missing_easypay_credentials_do_not_prevent_isolated_fiscal_read(self, session):
        self.stored_token()
        request = session.return_value.__enter__.return_value.request
        request.return_value = _http_response(payload={"data": []})
        stdout, stderr = StringIO(), StringIO()

        with self.assertRaises(CommandError):
            call_command(
                "check_integrations",
                mode="sandbox",
                probe_toconline=True,
                stdout=stdout,
                stderr=stderr,
            )

        request.assert_called_once()
        self.assertIn("services catalogue GET passed", stdout.getvalue())
        self.assertIn("EASYPAY_ACCOUNT_ID is missing", stderr.getvalue())
        self.assertIn("EASYPAY_API_KEY is missing", stderr.getvalue())

    @patch("hotel.management.commands.check_integrations.EasypayClient")
    @patch("hotel.management.commands.check_integrations.Session")
    def test_explicit_probes_can_be_combined(self, session, easypay):
        self.stored_token()
        request = session.return_value.__enter__.return_value.request
        request.return_value = _http_response(payload={"data": []})
        easypay.return_value.base_url = EASYPAY_SANDBOX_URL
        easypay.return_value.list_payments_by_key.return_value = []

        output = self.call_probe(probe=True)

        request.assert_called_once()
        easypay.return_value.list_payments_by_key.assert_called_once()
        self.assertIn("Easypay sandbox authentication and single-payment GET passed", output)
        self.assertIn("TOConline services catalogue GET passed", output)

    @patch("hotel.management.commands.check_integrations.Session")
    def test_provider_errors_are_distinguished_without_echoing_payload_or_exception(self, session):
        request = session.return_value.__enter__.return_value.request
        for existing, response, diagnostic in (
            (False, _http_response(403), "TOConline OAuth failed"),
            (True, _http_response(403), "TOConline refused the catalogue GET"),
            (
                True,
                requests.Timeout("private catalogue item"),
                "catalogue GET could not be verified",
            ),
            (True, _http_response(payload={"data": "private catalogue item"}), "catalogue GET"),
            (
                True,
                _http_response(
                    payload={"data": [], "errors": [{"detail": "private catalogue item"}]}
                ),
                "catalogue",
            ),
        ):
            with self.subTest(existing=existing, diagnostic=diagnostic):
                TocOnlineToken.objects.all().delete()
                if existing:
                    self.stored_token()
                request.side_effect = [response]
                stdout, stderr = StringIO(), StringIO()
                with self.assertRaises(CommandError):
                    call_command(
                        "check_integrations",
                        mode="sandbox",
                        probe_toconline=True,
                        stdout=stdout,
                        stderr=stderr,
                    )
                self.assertIn(diagnostic, stderr.getvalue())
                self.assert_no_provider_data(stdout.getvalue() + stderr.getvalue())
