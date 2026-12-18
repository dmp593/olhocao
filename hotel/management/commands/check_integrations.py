import os
import re
from ipaddress import ip_address
from urllib.parse import urlsplit
from uuid import uuid4

from django.conf import settings
from django.core.exceptions import ValidationError
from django.core.management.base import BaseCommand, CommandError
from django.core.validators import URLValidator, validate_email
from django.db import DatabaseError
from django.http.request import validate_host
from django.urls import NoReverseMatch, reverse
from requests import HTTPError, Session
from toconline.api.resources import ResourceCollection
from toconline.services import TocOnlineAuthenticationError, TocOnlineCredentials

from hotel.checks import ALLOWED_EASYPAY_METHODS
from hotel.services.payments import EasypayClient, PaymentGatewayRejected
from olhocao.integrations.toconline_oauth import SerializedTocOnline

EASYPAY_SANDBOX_URL = "https://api.test.easypay.pt/2.0"
EASYPAY_API_SETTINGS = ("EASYPAY_ACCOUNT_ID", "EASYPAY_API_KEY")
TOCONLINE_OAUTH_SETTINGS = ("TOCONLINE_OAUTH_CLIENT_ID", "TOCONLINE_OAUTH_CLIENT_SECRET")
REQUIRED_SECRETS = (
    *EASYPAY_API_SETTINGS,
    "EASYPAY_WEBHOOK_USERNAME",
    "EASYPAY_WEBHOOK_PASSWORD",
    *TOCONLINE_OAUTH_SETTINGS,
)
PLACEHOLDER = re.compile(
    r"^(?:placeholder(?:[-_ ].*)?|changeme|change[-_ ]me|replace[-_ ].*|"
    r"your[-_ ].*|todo|example|dummy|none|null|unset|<.*>|\$\{.*}|\{\{.*}})$",
    re.IGNORECASE,
)
validate_http_url = URLValidator(schemes=["http", "https"])
NON_DELIVERING_MAIL_BACKENDS = {
    f"django.core.mail.backends.{backend}.EmailBackend"
    for backend in ("console", "dummy", "filebased", "locmem")
}
SMTP_BACKEND = "django.core.mail.backends.smtp.EmailBackend"


class Command(BaseCommand):
    help = "Check integration settings with optional sandbox reads from Easypay and TOConline."
    requires_system_checks = []

    def add_arguments(self, parser):
        parser.add_argument("--mode", choices=("sandbox", "production"), required=True)
        parser.add_argument(
            "--probe", action="store_true", help="Opt in to one sandbox-only Easypay GET."
        )
        parser.add_argument(
            "--probe-toconline",
            action="store_true",
            help="Opt in to OAuth and one catalogue GET from the sandbox fiscal account.",
        )

    def handle(self, *args, **options):
        mode = options["mode"]
        configured_mode = str(settings.EASYPAY_ENVIRONMENT or "").lower()
        invalid_secrets = {name for name in REQUIRED_SECRETS if _missing_or_placeholder(name)}
        errors = [
            f"{name} is missing or looks like a placeholder." for name in sorted(invalid_secrets)
        ]
        warnings = []
        is_sandbox = mode == configured_mode == "sandbox"

        if configured_mode != mode:
            errors.append("EASYPAY_ENVIRONMENT does not match the requested --mode.")
        _check_webhook(errors, warnings, mode)
        fiscal_errors = []
        _check_fiscal_config(fiscal_errors, warnings, mode)
        errors.extend(fiscal_errors)
        _check_production_config(errors, warnings, mode)

        if options["probe"]:
            if not is_sandbox:
                errors.append(
                    "--probe requires both --mode sandbox and EASYPAY_ENVIRONMENT=sandbox."
                )
            elif (
                invalid_secrets.intersection(EASYPAY_API_SETTINGS) or settings.EASYPAY_TIMEOUT <= 0
            ):
                errors.append(
                    "The Easypay sandbox probe was skipped because API settings are invalid."
                )
            else:
                self._probe_sandbox(errors)
        else:
            self.stdout.write("Easypay authentication: not tested.")

        if options["probe_toconline"]:
            if not is_sandbox:
                errors.append(
                    "--probe-toconline requires --mode sandbox and EASYPAY_ENVIRONMENT=sandbox."
                )
            elif fiscal_errors or invalid_secrets.intersection(TOCONLINE_OAUTH_SETTINGS):
                errors.append(
                    "The TOConline sandbox probe was skipped because settings are invalid."
                )
            else:
                self._probe_toconline(errors)
        else:
            self.stdout.write("TOConline OAuth and catalogue read: not tested.")
        if not (options["probe"] or options["probe_toconline"]):
            self.stdout.write("No network requests were made.")

        for warning in warnings:
            self.stderr.write(self.style.WARNING(warning))
        for error in errors:
            self.stderr.write(self.style.ERROR(error))
        self.stdout.write(
            "Pending external checks: inbound webhook delivery and Basic Auth, fiscal issuance, "
            "and SMTP delivery."
        )
        if errors:
            raise CommandError(
                "Integration preflight found errors. Review the settings listed above."
            )
        self.stdout.write(self.style.SUCCESS("Local integration settings passed the preflight."))

    def _probe_sandbox(self, errors):
        try:
            client = EasypayClient()
            if client.base_url != EASYPAY_SANDBOX_URL:
                errors.append("The Easypay probe endpoint did not match the sandbox.")
                return
            results = client.list_payments_by_key(f"preflight-{uuid4().hex}")
        except PaymentGatewayRejected:
            errors.append(
                "Easypay sandbox rejected the GET. Verify API credentials "
                "and single-payment read permissions."
            )
        except Exception:
            errors.append("The Easypay sandbox GET could not be verified.")
        else:
            if results:
                errors.append(
                    "Easypay sandbox returned an unexpected result for the random reference."
                )
            else:
                self.stdout.write(
                    "Easypay sandbox authentication and single-payment GET passed. "
                    "Write permissions and production authentication remain untested."
                )

    def _probe_toconline(self, errors):
        try:
            with Session() as session:
                transport = SerializedTocOnline(
                    base_url=settings.TOCONLINE_BASE_URL,
                    oauth_base_url=settings.TOCONLINE_OAUTH_BASE_URL,
                    credentials=TocOnlineCredentials(
                        client_id=settings.TOCONLINE_OAUTH_CLIENT_ID,
                        client_secret=settings.TOCONLINE_OAUTH_CLIENT_SECRET,
                        redirect_uri=settings.TOCONLINE_OAUTH_REDIRECT_URI,
                    ),
                    timeout=settings.TOCONLINE_TIMEOUT,
                    http_client=session,
                )
                previous = _local_oauth_state(transport)
                services = transport.resources.catalog.list_services(params={"page[size]": 1})
                current = _local_oauth_state(transport)
        except DatabaseError:
            errors.append(
                "The TOConline OAuth token store is unavailable. Check sandbox migrations."
            )
        except TocOnlineAuthenticationError:
            errors.append("TOConline OAuth failed. Verify the authorised client and callback.")
        except HTTPError as exc:
            if exc.response is not None and exc.response.status_code in {401, 403}:
                errors.append("TOConline refused the catalogue GET. Verify catalogue permissions.")
            else:
                errors.append("The TOConline catalogue GET could not be verified.")
        except Exception:
            errors.append("The TOConline catalogue GET could not be verified.")
        else:
            if not isinstance(services, ResourceCollection) or services.raw.get("errors"):
                errors.append("TOConline returned an invalid services catalogue response.")
                return
            self.stdout.write("TOConline services catalogue GET passed for the configured account.")
            if current is None:
                self.stdout.write("No local OAuth token was observed after the catalogue read.")
            elif previous is None or previous[:2] != current[:2]:
                self.stdout.write("The local TOConline OAuth token was acquired during the check.")
            elif previous[2] != current[2]:
                self.stdout.write("The local TOConline OAuth token was renewed during the check.")
            else:
                self.stdout.write(
                    "The catalogue GET used an existing local OAuth token. No renewal was recorded."
                )


def _local_oauth_state(transport):
    token = transport._load_token()
    return (token.pk, token.acquired_at, token.refreshed_at) if token is not None else None


def _missing_or_placeholder(name):
    value = getattr(settings, name, "")
    return (
        not isinstance(value, str)
        or not value.strip()
        or bool(PLACEHOLDER.fullmatch(value.strip()))
    )


def _url(value, *, origin=False, allow_query=False, wildcard=False):
    if not isinstance(value, str):
        return None
    if wildcard:
        value = value.replace("://*.", "://", 1)
    try:
        validate_http_url(value)
        parsed = urlsplit(value)
        if parsed.port == 0:
            return None
    except (ValueError, ValidationError):
        return None
    if (
        not parsed.hostname
        or parsed.username is not None
        or parsed.fragment
        or (not allow_query and parsed.query)
        or (origin and parsed.path not in ("", "/"))
    ):
        return None
    return parsed


def _is_loopback(hostname):
    if hostname == "localhost" or hostname.endswith(".localhost"):
        return True
    try:
        return ip_address(hostname).is_loopback
    except ValueError:
        return False


def _check_webhook(errors, warnings, mode):
    public_url = _url(settings.PUBLIC_BASE_URL, origin=True)
    if public_url is None:
        errors.append(
            "PUBLIC_BASE_URL must be an HTTP(S) origin without credentials or URL parameters."
        )
    else:
        hostname = public_url.hostname
        loopback = _is_loopback(hostname)
        if loopback and mode == "sandbox":
            warnings.append(
                "Sandbox PUBLIC_BASE_URL is local. Easypay requires a reachable HTTPS endpoint "
                "to deliver webhooks."
            )
        elif loopback or public_url.scheme != "https":
            errors.append(
                "PUBLIC_BASE_URL must use HTTPS on a non-loopback host for inbound webhooks."
            )
        allowed_host = f"[{hostname}]" if ":" in hostname else hostname
        if not validate_host(allowed_host, settings.ALLOWED_HOSTS):
            errors.append("ALLOWED_HOSTS does not accept the hostname in PUBLIC_BASE_URL.")

    for origin in settings.CSRF_TRUSTED_ORIGINS:
        parsed = _url(origin, origin=True, wildcard=True)
        if parsed is None or (
            parsed.scheme != "https" and (mode == "production" or not _is_loopback(parsed.hostname))
        ):
            errors.append("CSRF_TRUSTED_ORIGINS contains an invalid or insecure origin.")
            break

    try:
        webhook_path = reverse("hotel:easypay_webhook")
    except NoReverseMatch:
        errors.append("The Easypay webhook route is not registered.")
    else:
        if not webhook_path.startswith("/"):
            errors.append("The Easypay webhook must resolve to a local URL path.")

    username, password = settings.EASYPAY_WEBHOOK_USERNAME, settings.EASYPAY_WEBHOOK_PASSWORD
    for name, value in (
        ("EASYPAY_WEBHOOK_USERNAME", username),
        ("EASYPAY_WEBHOOK_PASSWORD", password),
    ):
        if not isinstance(value, str) or any(not character.isprintable() for character in value):
            errors.append(f"{name} must use printable characters.")
    if isinstance(username, str) and ":" in username:
        errors.append("EASYPAY_WEBHOOK_USERNAME cannot contain a colon.")

    if settings.EASYPAY_TIMEOUT <= 0 or settings.EASYPAY_PAYMENT_LINK_TTL_HOURS <= 0:
        errors.append("Easypay timeout and payment-link duration must be positive.")
    methods = settings.EASYPAY_PAYMENT_METHODS
    if not isinstance(methods, (list, tuple)):
        errors.append("EASYPAY_PAYMENT_METHODS must be a list of supported method codes.")
    elif not methods:
        errors.append("EASYPAY_PAYMENT_METHODS must include at least one payment method.")
    elif any(
        not isinstance(method, str) or method not in ALLOWED_EASYPAY_METHODS for method in methods
    ):
        errors.append(
            "EASYPAY_PAYMENT_METHODS contains an empty or unsupported method code for this app."
        )
    elif len(methods) != len(set(methods)):
        errors.append("EASYPAY_PAYMENT_METHODS contains duplicate method codes.")
    elif "MB" in methods:
        warnings.append(
            "Multibanco (MB) is enabled. Confirm Single SPG with Easypay and test a refund "
            "in the store's sandbox. CHECKDIGIT and FILE require SEPA bank details. "
            "Until verified, use EASYPAY_PAYMENT_METHODS=CC,MBW for new links."
        )


def _check_fiscal_config(errors, warnings, mode):
    for name in ("TOCONLINE_BASE_URL", "TOCONLINE_OAUTH_BASE_URL"):
        value = getattr(settings, name)
        if name == "TOCONLINE_OAUTH_BASE_URL" and not value:
            continue
        parsed = _url(value)
        if parsed is None or parsed.scheme != "https" or _is_loopback(parsed.hostname):
            errors.append(
                f"{name} must be a non-loopback HTTPS URL without credentials or query parameters."
            )

    redirect = _url(settings.TOCONLINE_OAUTH_REDIRECT_URI, allow_query=True)
    if redirect is None:
        errors.append("TOCONLINE_OAUTH_REDIRECT_URI must be a valid HTTP(S) callback URL.")
    elif mode == "sandbox" and redirect.scheme == "http" and _is_loopback(redirect.hostname):
        warnings.append(
            "The sandbox TOConline callback is HTTP on localhost. Confirm the registered URI."
        )
    elif redirect.scheme != "https":
        errors.append("TOCONLINE_OAUTH_REDIRECT_URI must use HTTPS.")
    if settings.TOCONLINE_TIMEOUT <= 0:
        errors.append("TOCONLINE_TIMEOUT must be positive.")


def _check_production_config(errors, warnings, mode):
    if mode != "production":
        return
    if settings.DEBUG:
        errors.append("DEBUG must be disabled in production.")
    if _missing_or_placeholder("SECRET_KEY") or settings.SECRET_KEY.startswith("django-insecure-"):
        errors.append("SECRET_KEY must be configured with a production secret.")
    if "*" in settings.ALLOWED_HOSTS:
        warnings.append("ALLOWED_HOSTS accepts every hostname. Verify host filtering at the proxy.")
    if settings.DATABASES["default"]["ENGINE"] == "django.db.backends.sqlite3":
        warnings.append(
            "DATABASE_URL uses SQLite without row-level locking. Use MariaDB with "
            "the MySQL backend before accepting production payments."
        )
    if not settings.SECURE_SSL_REDIRECT:
        warnings.append(
            "SECURE_SSL_REDIRECT is disabled. Verify that every public HTTP request "
            "is redirected to HTTPS by the proxy."
        )
    if settings.SECURE_PROXY_SSL_HEADER:
        warnings.append(
            "USE_X_FORWARDED_PROTO trusts a proxy header. The trusted proxy must replace "
            "any client-supplied header and Gunicorn must be reachable only through that proxy."
        )
    if not settings.SESSION_COOKIE_SECURE or not settings.CSRF_COOKIE_SECURE:
        errors.append("SESSION_COOKIE_SECURE and CSRF_COOKIE_SECURE must be enabled in production.")
    if os.environ.get("E2E_TESTING") == "True":
        errors.append("E2E_TESTING must be disabled in production.")
    mailer = settings.MAILERS.get("default")
    if mailer is None:
        errors.append("MAILERS must configure a default production mailer.")
    elif mailer.get("BACKEND") in NON_DELIVERING_MAIL_BACKENDS:
        errors.append("The default mailer uses a backend that does not deliver email.")
    elif mailer.get("BACKEND", SMTP_BACKEND) == SMTP_BACKEND:
        options = mailer.get("OPTIONS", {})
        if options.get("use_tls") and options.get("use_ssl"):
            errors.append("EMAIL_USE_TLS and EMAIL_USE_SSL cannot both be enabled.")
    for name in ("DEFAULT_FROM_EMAIL", "SUPPORT_EMAIL"):
        try:
            validate_email(getattr(settings, name))
        except ValidationError:
            errors.append(f"{name} must be a valid email address.")
