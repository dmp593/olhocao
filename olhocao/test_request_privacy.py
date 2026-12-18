import logging
from types import SimpleNamespace
from unittest.mock import Mock

from django.conf import settings
from django.http import HttpResponse, HttpResponseRedirect
from django.test import Client, RequestFactory, SimpleTestCase, TestCase, override_settings
from django.urls import reverse
from django.utils.functional import SimpleLazyObject

from hotel.tests.factories import create_account
from olhocao.middleware import BrowserSecurityHeadersMiddleware, RequestContextMiddleware


class RequestPrivacyMiddlewareTests(SimpleTestCase):
    def setUp(self):
        self.factory = RequestFactory()

    def test_authentication_headers_preserve_stricter_cache_directives(self):
        request = self.factory.get("/accounts/", secure=True)
        request.user = SimpleNamespace(is_authenticated=True)
        response = HttpResponse(headers={"Cache-Control": "public, max-age=0, must-revalidate"})
        result = BrowserSecurityHeadersMiddleware(lambda request: response)(request)
        directives = set(result.headers["Cache-Control"].split(", "))
        self.assertEqual(directives, {"private", "no-store", "max-age=0", "must-revalidate"})

    def test_pages_with_lazy_auth_and_static_responses_need_no_session_lookup(self):
        resolve_user = Mock(side_effect=AssertionError("Authentication must stay lazy."))
        for path, session_key, has_user in (
            ("/static/site.css", None, False),
            ("/", None, True),
            ("/", "unresolved_session", True),
        ):
            with self.subTest(path=path, session_key=session_key):
                request = self.factory.get(path, secure=True)
                if has_user:
                    request.user = SimpleLazyObject(resolve_user)
                    request.session = SimpleNamespace(session_key=session_key)
                response = BrowserSecurityHeadersMiddleware(
                    lambda request: HttpResponse(
                        headers={"Cache-Control": "public, max-age=31536000"}
                    )
                )(request)
                if session_key:
                    self.assertIn("no-store", response.headers["Cache-Control"])
                else:
                    self.assertEqual(response.headers["Cache-Control"], "public, max-age=31536000")
        resolve_user.assert_not_called()

    def test_authenticated_checkout_redirect_is_private(self):
        request = self.factory.post("/hotel/book-now/confirm/", secure=True)
        request.user = SimpleNamespace(is_authenticated=True)
        redirect = HttpResponseRedirect("https://checkout.example.test/private-checkout")
        response = BrowserSecurityHeadersMiddleware(lambda request: redirect)(request)
        self.assertEqual(response.status_code, 302)
        self.assertEqual(response.headers["Cache-Control"], "private, no-store")

    def test_django_development_log_removes_token_and_query_parameters(self):
        RequestContextMiddleware(lambda request: HttpResponse())
        with self.assertLogs("django.server", "INFO") as logs:
            logging.getLogger("django.server").info(
                '"%s" %s %s',
                "GET /accounts/%72eset/private-user/private-reset/?code=private-auth HTTP/1.1",
                "302",
                "0",
            )
        self.assertIn("GET /accounts/reset/[redacted]/ HTTP/1.1", logs.output[0])
        self.assertNotIn("private-", logs.output[0])


@override_settings(
    STORAGES={
        **settings.STORAGES,
        "staticfiles": {"BACKEND": "django.contrib.staticfiles.storage.StaticFilesStorage"},
    },
    SECURE_SSL_REDIRECT=True,
)
class RequestPrivacyIntegrationTests(TestCase):
    def test_dashboard_profile_documents_and_staff_pages_are_private_over_https(self):
        customer = create_account(username="cache-customer")
        operator = create_account(username="cache-operator", staff=True)
        for user, pages in (
            (
                customer.user,
                ("accounts:dashboard", "accounts:user_change", "activities:documents"),
            ),
            (operator.user, ("backoffice:users_list", "backoffice:payments")),
        ):
            self.client.force_login(user)
            for name in pages:
                with self.subTest(name=name):
                    response = self.client.get(reverse(name), secure=True)
                    self.assertEqual(response.status_code, 200)
                    self.assertIn("private", response.headers["Cache-Control"])
                    self.assertIn("no-store", response.headers["Cache-Control"])

    def test_structured_and_django_error_logs_do_not_contain_reset_credentials(self):
        reset = reverse("accounts:password_reset_confirm", args=("private-uid", "private-token"))
        with self.assertLogs("olhocao.request", "INFO") as completed:
            response = self.client.get(
                reset + "?code=secret-query", secure=True, headers={"X-Request-ID": "qa-17"}
            )
        self.assertEqual(response.headers["X-Request-ID"], "qa-17")
        self.assertEqual(completed.records[0].path, "/accounts/reset/<uidb64>/<token>/")

        missing = reset + "extra/"
        with (
            self.assertLogs("django.request", "WARNING") as django_logs,
            self.assertLogs("olhocao.request", "INFO") as request_logs,
        ):
            response = self.client.get(missing, secure=True)
        self.assertEqual(response.status_code, 404)
        self.assertIn("/accounts/reset/[redacted]/", django_logs.output[0])
        self.assertNotIn("private-", django_logs.output[0])
        self.assertEqual(request_logs.records[0].path, "/accounts/reset/[redacted]/")

    def test_csrf_rejection_does_not_log_the_reset_token(self):
        reset = reverse("accounts:password_reset_confirm", args=("private-uid", "private-token"))
        with self.assertLogs("django.security.csrf", "WARNING") as logs:
            response = Client(enforce_csrf_checks=True).post(reset, secure=True)
        self.assertEqual(response.status_code, 403)
        self.assertIn("/accounts/reset/[redacted]/", logs.output[0])
        self.assertNotIn("private-", logs.output[0])
