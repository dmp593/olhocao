"""Shared account email validation and a transactional guard for concurrent updates."""

from hashlib import sha256

from django.contrib.auth import get_user_model
from django.core.exceptions import ValidationError
from django.db import connection
from django.db.models import F
from django.db.models.functions import Trim
from django.utils.translation import gettext_lazy as _

from accounts.models import AccountEmailLock


def normalized_email(value):
    return str(value or "").strip().lower()


def available_email(value, *, user_id=None):
    email = normalized_email(value)
    users = (
        get_user_model()
        .objects.alias(stripped_email=Trim("email"))
        .filter(
            stripped_email__iexact=email,
        )
        .exclude(pk=user_id)
    )
    if any(normalized_email(value) == email for value in users.values_list("email", flat=True)):
        raise ValidationError(
            _("A user with this email address already exists."), code="duplicate_email"
        )
    return email


def lock_available_email(value, *, user_id=None):
    """Call inside the same transaction that writes the user."""
    email = normalized_email(value)
    key = sha256(email.encode()).digest()[0] % 64
    lock = AccountEmailLock.objects.filter(pk=key)
    if connection.features.has_select_for_update:
        lock.select_for_update().get()
    else:
        lock.update(key=F("key"))
    return available_email(email, user_id=user_id)
