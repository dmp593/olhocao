import logging
import re
import time
from urllib.parse import unquote
from uuid import uuid4

from django.utils.cache import patch_cache_control
from django.utils.functional import SimpleLazyObject, empty

from olhocao.logging import request_id_context

logger = logging.getLogger("olhocao.request")
VALID_REQUEST_ID = re.compile(r"^[A-Za-z0-9._-]{1,64}$")
PASSWORD_RESET_PATH = "/accounts/reset/"
PASSWORD_RESET_LOG_PATH = f"{PASSWORD_RESET_PATH}[redacted]/"


def redact_request_path(path):
    _, prefix, remainder = unquote(path).partition(PASSWORD_RESET_PATH)
    if prefix and remainder != "done/":
        return PASSWORD_RESET_LOG_PATH
    return path


def request_log_path(request):
    match = getattr(request, "resolver_match", None)
    # Route patterns keep diagnostic context without logging argument values.
    return f"/{match.route}" if match is not None else redact_request_path(request.path)


class PrivateRequestLogFilter(logging.Filter):
    """Keep credential URLs out of Django's own request and development logs."""

    def filter(self, record):
        if record.name == "django.server":
            # Django's development server logs the original HTTP request line.
            if isinstance(record.args, tuple) and record.args and isinstance(record.args[0], str):
                parts = record.args[0].split()
                if len(parts) == 3 and parts[2].startswith("HTTP/"):
                    method, target, protocol = parts
                    path = redact_request_path(target.partition("?")[0])
                    record.args = (f"{method} {path} {protocol}", *record.args[1:])
        else:
            path = getattr(getattr(record, "request", None), "path", "")
            safe_path = redact_request_path(path)
            if path != safe_path:
                record.msg = record.getMessage().replace(path, safe_path)
                record.args = ()
        return True


private_request_log_filter = PrivateRequestLogFilter()


def has_private_session(request):
    user = getattr(request, "user", None)
    if type(user) is SimpleLazyObject and user._wrapped is empty:
        # A session cookie may represent a signed-in user. Protect these
        # responses without loading a session the view never needed.
        session = getattr(request, "session", None)
        return session is not None and session.session_key is not None
    return user is not None and user.is_authenticated


class RequestContextMiddleware:
    """Add a safe correlation id to every request, response and application log."""

    def __init__(self, get_response):
        self.get_response = get_response
        for name in ("django.request", "django.security.csrf", "django.server"):
            logging.getLogger(name).addFilter(private_request_log_filter)

    def __call__(self, request):
        incoming_id = request.headers.get("X-Request-ID", "")
        request_id = incoming_id if VALID_REQUEST_ID.fullmatch(incoming_id) else uuid4().hex
        request.request_id = request_id
        token = request_id_context.set(request_id)
        started_at = time.monotonic()
        try:
            response = self.get_response(request)
            response["X-Request-ID"] = request_id
            logger.info(
                "request completed",
                extra={
                    "method": request.method,
                    "path": request_log_path(request),
                    "status_code": response.status_code,
                    "duration_ms": round((time.monotonic() - started_at) * 1000, 2),
                },
            )
            return response
        finally:
            request_id_context.reset(token)


class BrowserSecurityHeadersMiddleware:
    """Attach browser capability and authenticated cache restrictions."""

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        response = self.get_response(request)
        response.setdefault(
            "Permissions-Policy",
            "camera=(), geolocation=(), microphone=()",
        )
        if has_private_session(request):
            patch_cache_control(response, private=True, no_store=True)
        return response
