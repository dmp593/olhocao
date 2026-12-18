"""Self-contained browser error pages that do not access sessions or the database."""

from django.conf import settings
from django.http import HttpResponse
from django.template import TemplateDoesNotExist
from django.template.loader import get_template
from django.utils.html import escape
from django.utils.translation import get_language
from django.utils.translation import gettext as _
from django.views import csrf, defaults

PAYMENT_ROUTES = frozenset(
    {
        "hotel:booking_confirm",
        "hotel:booking_retry",
        "activities:purchase",
        "activities:purchase_reservation_add_on",
    }
)
CSP = "default-src 'none'; style-src 'unsafe-inline'; base-uri 'none'; frame-ancestors 'none'"


def _machine_request(request):
    path = request.path_info
    destination = request.headers.get("Sec-Fetch-Dest", "")
    return (
        (bool(destination) and destination not in {"document", "iframe"})
        or request.content_type == "application/json"
        or path.startswith(("/api/", "/health/", "/hotel/webhooks/"))
        or "/webhooks/" in path
        or request.headers.get("X-Requested-With") == "XMLHttpRequest"
        or "application/json" in request.headers.get("Accept", "").lower()
    )


def _payment_request(request):
    match = getattr(request, "resolver_match", None)
    return request.method == "POST" and match is not None and match.view_name in PAYMENT_ROUTES


def _render_error(request, status, title, message):
    context = {
        "language": get_language() or "en",
        "status": status,
        "title": title,
        "message": message,
        "payment_warning": (
            _("Before paying again, check your account for the payment status.")
            if _payment_request(request)
            else ""
        ),
        "navigation_label": _("Helpful links"),
        "home_label": _("Home"),
        "account_label": _("Account"),
        "help_label": _("Contact us"),
    }
    try:
        body = get_template("errors/site_error.html").render(context)
    except TemplateDoesNotExist:
        # Last-resort response if deployment omitted the template itself.
        body = (
            '<!doctype html><html><meta charset="utf-8"><title>Olhó Cão</title>'
            f"<h1>{escape(title)}</h1><p>{escape(message)}</p>"
            f"<p>{escape(context['payment_warning'])}</p>"
            f'<a href="/">{escape(context["home_label"])}</a>'
            f' <a href="/accounts/">{escape(context["account_label"])}</a>'
            f' <a href="/contact-us/">{escape(context["help_label"])}</a></html>'
        )
    response = HttpResponse(body, status=status, content_type="text/html; charset=utf-8")
    response["Cache-Control"] = "private, no-store"
    response["Content-Security-Policy"] = CSP
    response["X-Content-Type-Options"] = "nosniff"
    response["Referrer-Policy"] = "no-referrer"
    return response


def bad_request(request, exception):
    if _machine_request(request):
        return defaults.bad_request(request, exception)
    return _render_error(request, 400, _("Bad request"), _("We could not understand this request."))


def permission_denied(request, exception):
    if _machine_request(request):
        return defaults.permission_denied(request, exception)
    return _render_error(
        request, 403, _("Access unavailable"), _("You do not have permission to view this page.")
    )


def page_not_found(request, exception):
    if _machine_request(request):
        return defaults.page_not_found(request, exception)
    return _render_error(
        request, 404, _("Page not found"), _("This page is unavailable or may have moved.")
    )


def server_error(request):
    if _machine_request(request):
        return defaults.server_error(request)
    return _render_error(
        request,
        500,
        _("Something went wrong"),
        _("We could not complete your request. Please contact the team if the problem continues."),
    )


def csrf_failure(request, reason=""):
    if settings.DEBUG or _machine_request(request):
        return csrf.csrf_failure(request, reason=reason)
    return _render_error(
        request,
        403,
        _("Security check needed"),
        _("The security check expired or could not be completed. Reopen the page to continue."),
    )
