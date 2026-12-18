from django.conf import settings
from django.utils.translation import get_language

PAYMENT_LANGUAGES = (("en", "English"), ("pt", "Português"))


def _supported_language(value):
    code = str(value or "").lower().replace("_", "-").split("-", 1)[0]
    return code if code in {"en", "pt"} else ""


def default_payment_language():
    return _supported_language(settings.LANGUAGE_CODE) or "en"


def checkout_payment_language():
    return notification_payment_language(get_language())


def notification_payment_language(stored_language):
    return _supported_language(stored_language) or default_payment_language()
