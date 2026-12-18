import re
from urllib.parse import urlsplit

from django.conf import settings
from django.utils.http import url_has_allowed_host_and_scheme

EASYPAY_FORM_ORIGINS = {
    "sandbox": (
        "https://shortener.test.easypay.pt",
        "https://payment-page.test.easypay.pt",
        "https://cc.test.easypay.pt",
    ),
    "production": (
        "https://pay.easypay.pt",
        "https://payment-page.easypay.pt",
        "https://cc.easypay.pt",
    ),
}
_PRODUCTION_SHORT_LINK_PREFIX = "https://easypay.pt/s/"
_SHORT_LINK_TOKEN = re.compile(r"[A-Za-z0-9_-]+")


def easypay_form_actions(environment):
    environment = environment.lower()
    actions = ["'self'", *EASYPAY_FORM_ORIGINS.get(environment, ())]
    if environment == "production":
        actions.append(_PRODUCTION_SHORT_LINK_PREFIX)
    return actions


def is_easypay_checkout_url(url):
    """Check that the hosted checkout belongs to the configured Easypay environment."""
    if not isinstance(url, str) or not url.startswith("https://"):
        return False
    environment = settings.EASYPAY_ENVIRONMENT.lower()
    if environment == "production" and url.startswith(_PRODUCTION_SHORT_LINK_PREFIX):
        token = url.removeprefix(_PRODUCTION_SHORT_LINK_PREFIX)
        return _SHORT_LINK_TOKEN.fullmatch(token) is not None
    origins = EASYPAY_FORM_ORIGINS.get(environment, ())
    return url_has_allowed_host_and_scheme(
        url, allowed_hosts={urlsplit(origin).netloc for origin in origins}, require_https=True
    )
