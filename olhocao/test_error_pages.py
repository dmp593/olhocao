from types import SimpleNamespace
from unittest.mock import patch

from django.core.exceptions import PermissionDenied, SuspiciousOperation
from django.http import Http404, HttpResponse
from django.test import Client, RequestFactory, SimpleTestCase, override_settings
from django.urls import include, path
from django.utils import translation

from olhocao import error_views


def bad_view(request):
    raise SuspiciousOperation("PRIVATE_ERROR_DETAIL")


def denied_view(request):
    raise PermissionDenied("PRIVATE_ERROR_DETAIL")


def missing_view(request):
    raise Http404("PRIVATE_ERROR_DETAIL")


def broken_view(request):
    raise RuntimeError("PRIVATE_ERROR_DETAIL")


def post_view(request, pk=None):
    return HttpResponse("unexpected")


handler400 = error_views.bad_request
handler403 = error_views.permission_denied
handler404 = error_views.page_not_found
handler500 = error_views.server_error

activity_patterns = ([path("offers/<int:pk>/purchase/", post_view, name="purchase")], "activities")
urlpatterns = [
    path("test-bad/", bad_view),
    path("test-denied/", denied_view),
    path("test-missing/", missing_view),
    path("test-broken/", broken_view),
    path("api/csrf/", post_view),
    path("api/broken/", broken_view),
    path("accounts/login/", post_view),
    path("activities/", include(activity_patterns, namespace="activities")),
]


@override_settings(
    DEBUG=False,
    ROOT_URLCONF="olhocao.test_error_pages",
    ALLOWED_HOSTS=["testserver"],
    SECURE_SSL_REDIRECT=False,
)
class ErrorPageTests(SimpleTestCase):
    def setUp(self):
        self.client = Client(enforce_csrf_checks=True, raise_request_exception=False)

    def assert_private_page(self, response, status):
        self.assertEqual(response.status_code, status)
        self.assertIn("private", response["Cache-Control"])
        self.assertIn("no-store", response["Cache-Control"])
        self.assertIn("default-src 'none'", response["Content-Security-Policy"])
        self.assertIn("frame-ancestors 'none'", response["Content-Security-Policy"])
        self.assertNotContains(response, "PRIVATE_ERROR_DETAIL", status_code=status)
        self.assertNotContains(response, "token-SECRET-123", status_code=status)
        self.assertContains(response, "Olhó Cão", status_code=status)
        self.assertContains(response, 'href="/accounts/"', status_code=status)
        self.assertContains(response, 'href="/contact-us/"', status_code=status)
        self.assertNotContains(response, "<script", status_code=status)

    def test_errors_in_both_languages_without_database_or_private_details(self):
        cases = (
            ("/test-bad/?token=token-SECRET-123", 400, "Pedido inválido", "Bad request"),
            (
                "/test-denied/?token=token-SECRET-123",
                403,
                "Acesso indisponível",
                "Access unavailable",
            ),
            (
                "/test-missing/?token=token-SECRET-123",
                404,
                "Página não encontrada",
                "Page not found",
            ),
            (
                "/test-broken/?token=token-SECRET-123",
                500,
                "Ocorreu um problema",
                "Something went wrong",
            ),
        )
        for path_value, status, pt, en in cases:
            for language, text in (("pt", pt), ("en", en)):
                with self.subTest(path=path_value, language=language):
                    response = self.client.get(path_value, HTTP_ACCEPT_LANGUAGE=language)
                    self.assert_private_page(response, status)
                    self.assertContains(response, text, status_code=status)
                    self.assertNotContains(response, "paying again", status_code=status)

    def test_csrf_failure_is_friendly_and_payment_warning_is_contextual(self):
        login = self.client.post("/accounts/login/", {}, HTTP_ACCEPT_LANGUAGE="pt")
        self.assert_private_page(login, 403)
        self.assertContains(login, "verificação de segurança", status_code=403)
        self.assertNotContains(login, "Antes de voltar a pagar", status_code=403)
        payment = self.client.post("/activities/offers/5/purchase/", {}, HTTP_ACCEPT_LANGUAGE="pt")
        self.assert_private_page(payment, 403)
        self.assertContains(payment, "Antes de voltar a pagar", status_code=403)
        self.assertNotContains(payment, "offers/5", status_code=403)
        self.assertNotContains(payment, "<form", status_code=403)

    def test_payment_500_warns_and_plain_500_does_not(self):
        request = RequestFactory().post("/private/token-SECRET-123")
        request.resolver_match = SimpleNamespace(view_name="hotel:booking_confirm")
        with translation.override("en"):
            response = error_views.server_error(request)
        self.assert_private_page(response, 500)
        self.assertContains(response, "Before paying again", status_code=500)
        request.resolver_match = SimpleNamespace(view_name="frontoffice:contact_us")
        response = error_views.server_error(request)
        self.assertNotContains(response, "Before paying again", status_code=500)

    def test_machine_requests_keep_djangos_existing_error_handling(self):
        for path_value, headers in (
            ("/api/unknown/", {}),
            ("/test-missing/", {"HTTP_ACCEPT": "application/json"}),
        ):
            with self.subTest(path=path_value):
                response = self.client.get(path_value, **headers)
                self.assertEqual(response.status_code, 404)
                self.assertNotContains(response, "Olhó Cão", status_code=404)
        for path_value, status in (("/api/csrf/", 403), ("/api/broken/", 500)):
            with self.subTest(path=path_value):
                response = (
                    self.client.post(path_value, {}, HTTP_ACCEPT="application/json")
                    if status == 403
                    else self.client.get(path_value, HTTP_ACCEPT="application/json")
                )
                self.assertEqual(response.status_code, status)
                self.assertNotContains(response, "Olhó Cão", status_code=status)
        response = self.client.post("/hotel/webhooks/easypay/", {}, HTTP_ACCEPT="application/json")
        self.assertEqual(response.status_code, 404)
        self.assertNotContains(response, "Olhó Cão", status_code=404)

    def test_missing_error_template_still_returns_safe_page(self):
        request = RequestFactory().get("/private/token-SECRET-123")
        with patch(
            "olhocao.error_views.get_template",
            side_effect=error_views.TemplateDoesNotExist("missing"),
        ):
            response = error_views.server_error(request)
        self.assert_private_page(response, 500)
