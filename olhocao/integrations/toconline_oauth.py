"""Serialize the installed TOConline SDK's OAuth exchanges across workers."""

import json
from collections.abc import Mapping
from hashlib import sha256
from math import ceil
from threading import Lock

import requests
from django.conf import settings
from django.db import DEFAULT_DB_ALIAS, connections, transaction
from django.utils import timezone
from django.utils.crypto import salted_hmac
from toconline.models import TocOnlineToken
from toconline.services import (
    TocOnline,
    TocOnlineAuthenticationError,
    TocOnlineCredentials,
)

from hotel.models import TocOnlineOAuthBinding

OAUTH_DB_ALIAS = "toconline_oauth"
_local_oauth_lock = Lock()


class SerializedTocOnline(TocOnline):
    def _configuration_fingerprint(self):
        configuration = json.dumps(
            [
                self.base_url,
                self.oauth_base_url,
                self.credentials.client_id,
                self.credentials.client_secret,
                self.credentials.redirect_uri,
                settings.EASYPAY_ENVIRONMENT,
            ],
            separators=(",", ":"),
        )
        return salted_hmac(
            "olhocao.toconline-oauth-binding.v1", configuration, algorithm="sha256"
        ).hexdigest()

    def get_token(self) -> TocOnlineToken:
        fingerprint = self._configuration_fingerprint()
        observed = self._load_token(fingerprint=fingerprint)
        if observed and not observed.is_expiring_soon:
            return observed
        if connections[DEFAULT_DB_ALIAS].vendor != "mysql":
            with _local_oauth_lock:
                return self._renew_token(observed, fingerprint, DEFAULT_DB_ALIAS)

        connection = connections[OAUTH_DB_ALIAS]
        database = str(connection.settings_dict["NAME"])
        name = f"olhocao:toconline:{sha256(database.encode()).hexdigest()[:40]}"
        try:
            with connection.cursor() as cursor:
                cursor.execute("SELECT GET_LOCK(%s, %s)", [name, ceil(3 * self.timeout)])
                if cursor.fetchone()[0] != 1:
                    raise TocOnlineAuthenticationError("Timed out waiting for TOConline OAuth.")
            return self._renew_token(observed, fingerprint, OAUTH_DB_ALIAS)
        finally:
            # Closing the independent session releases its advisory lock, even on failure.
            connection.close()

    def _load_token(self, *, using=DEFAULT_DB_ALIAS, fingerprint=None):
        binding = (
            TocOnlineOAuthBinding.objects.using(using)
            .select_related("token")
            .filter(pk=fingerprint or self._configuration_fingerprint())
            .first()
        )
        return binding.token if binding else None

    def _renew_token(self, observed, fingerprint, alias):
        current = self._load_token(using=alias, fingerprint=fingerprint)
        if (
            current
            and not current.is_expired
            and (
                not current.is_expiring_soon
                or observed is None
                or (current.pk, current.refreshed_at) != (observed.pk, observed.refreshed_at)
            )
        ):
            return current

        refreshing = current and not current.is_expired
        try:
            if refreshing:
                response = self._refresh_access_token(current.refresh_token)
            else:
                response = self._get_access_token(self._get_authorization_code())
            fields = self._token_fields(response, current if refreshing else None)
        except (requests.RequestException, TocOnlineAuthenticationError):
            if current and not current.is_expired:
                return current
            raise TocOnlineAuthenticationError("TOConline OAuth could not be completed.") from None

        with transaction.atomic(using=alias):
            if current is None:
                current = TocOnlineToken.objects.using(alias).create(**fields)
                TocOnlineOAuthBinding.objects.using(alias).create(
                    fingerprint=fingerprint, token=current
                )
            else:
                for field, value in fields.items():
                    setattr(current, field, value)
                updated_fields = [*fields, "refreshed_at"]
                if not refreshing:
                    current.acquired_at = timezone.now()
                    updated_fields.append("acquired_at")
                current.save(using=alias, update_fields=updated_fields)
        return current

    @staticmethod
    def _token_fields(response, previous):
        error = TocOnlineAuthenticationError("TOConline returned invalid OAuth token fields.")
        if not isinstance(response, Mapping):
            raise error
        fields = {
            "access_token": response.get("access_token"),
            "refresh_token": response.get(
                "refresh_token", previous.refresh_token if previous else None
            ),
            "token_type": response.get("token_type", previous.token_type if previous else None),
        }
        for field, value in fields.items():
            limit = TocOnlineToken._meta.get_field(field).max_length
            if (
                not isinstance(value, str)
                or not value
                or len(value) > limit
                or any(char.isspace() for char in value)
            ):
                raise error
        expires_in = response.get("expires_in")
        if isinstance(expires_in, str) and expires_in.isascii() and expires_in.isdigit():
            expires_in = int(expires_in) if len(expires_in) <= 10 else None
        if type(expires_in) is not int or not 0 < expires_in <= 2_147_483_647:
            raise error
        return {**fields, "expires_in": expires_in}


toconline_transport = SerializedTocOnline(
    base_url=settings.TOCONLINE_BASE_URL,
    oauth_base_url=settings.TOCONLINE_OAUTH_BASE_URL,
    credentials=TocOnlineCredentials(
        client_id=settings.TOCONLINE_OAUTH_CLIENT_ID,
        client_secret=settings.TOCONLINE_OAUTH_CLIENT_SECRET,
        redirect_uri=settings.TOCONLINE_OAUTH_REDIRECT_URI,
    ),
    timeout=settings.TOCONLINE_TIMEOUT,
)
