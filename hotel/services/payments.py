import hashlib
import json
import logging
import re
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from decimal import Decimal, InvalidOperation
from hmac import compare_digest
from uuid import uuid4

import requests
from django.conf import settings
from django.core.exceptions import ValidationError
from django.core.mail import send_mail
from django.db import transaction
from django.db.models import Q, Sum
from django.urls import reverse
from django.utils import timezone
from django.utils.translation import gettext as _
from django.utils.translation import override

from catalog.online_prices import MINIMUM_ONLINE_PAYMENT_EUR as MINIMUM_ONLINE_PAYMENT_EUR
from hotel.easypay_hosts import is_easypay_checkout_url
from hotel.models import (
    Booking,
    BookingDocumentStatus,
    BookingEvent,
    BookingEventType,
    BookingPaymentCompletion,
    BookingRefundStatus,
    BookingStatus,
    PaymentAttempt,
    PaymentEvent,
    PaymentStatus,
)
from hotel.services.checkout_prices import booking_checkout_total_error, booking_currency_error
from olhocao.notifications import (
    NotificationDisposition,
    deliver_notification,
    notification_recipient,
    queue_notification,
)
from olhocao.payment_language import (
    checkout_payment_language,
    default_payment_language,
    notification_payment_language,
)

logger = logging.getLogger(__name__)


class PaymentGatewayError(RuntimeError):
    """A safe, user-displayable payment gateway error."""


class PaymentGatewayUnavailable(PaymentGatewayError):
    """A retryable provider or network failure."""


class PaymentGatewayRejected(PaymentGatewayError):
    """The provider definitively rejected a request."""


@dataclass(frozen=True)
class PaymentLinkResult:
    provider_link_id: str
    url: str
    qr_code_url: str
    expires_at: datetime


@dataclass(frozen=True)
class SubscriptionResult:
    provider_subscription_id: str
    authorisation_url: str


@dataclass(frozen=True)
class PaymentCompletion:
    booking: Booking
    outcome: str


PAYMENT_CONFIRMED = "confirmed"
PAYMENT_AFTER_CANCELLATION = "after_cancellation"
PAYMENT_AFTER_PRICE_CHANGE = "after_price_change"
PAYMENT_AFTER_SERVICE_START = "after_service_start"
PAYMENT_WITHOUT_CAPACITY = "without_capacity"
PAYMENT_WITHOUT_PROMOTION = "without_promotion"
DUPLICATE_PAYMENT = "duplicate"
FAILED_PAYMENT_STATUSES = {"failed", "failure", "declined", "cancelled", "error"}
SINGLE_AUTHORISATION = "authorisation"
SINGLE_AUTHORISATION_STATUSES = {"success", "failed", "completed"}
_EASYPAY_RESOURCE_NOT_FOUND = object()


def subscription_details(response):
    """Return resource fields from either supported subscription response shape."""
    if not isinstance(response, dict):
        return {}
    message = response.get("message")
    return message if isinstance(message, dict) else response


class EasypayClient:
    def __init__(self, session=None):
        self.session = session or requests.Session()
        environment = settings.EASYPAY_ENVIRONMENT.lower()
        if environment not in {"sandbox", "production"}:
            raise PaymentGatewayError(_("Easypay environment is invalid."))
        self.base_url = (
            "https://api.prod.easypay.pt/2.0"
            if environment == "production"
            else "https://api.test.easypay.pt/2.0"
        )

    def create_payment_link(
        self,
        payment_attempt,
        *,
        customer,
        expires_at,
        notify_customer=True,
    ):
        return self.create_single_payment_link(
            amount=payment_attempt.amount_eur,
            merchant_reference=payment_attempt.merchant_reference,
            description=f"Olhocao booking {payment_attempt.booking_id}",
            customer=customer,
            expires_at=expires_at,
            notify_customer=notify_customer,
        )

    def create_single_payment_link(
        self,
        *,
        amount,
        merchant_reference,
        description,
        customer,
        expires_at,
        notify_customer=True,
    ):
        payload = {
            "type": "SINGLE",
            "expiration_time": expires_at.isoformat().replace("+00:00", "Z"),
            "payment": {
                "single": {
                    "requested_amount": format(amount, ".2f"),
                },
                "methods": settings.EASYPAY_PAYMENT_METHODS,
                "capture": {
                    "descriptive": description[:255],
                    "key": merchant_reference,
                },
            },
            "customer": {
                field: customer[field]
                for field in ("name", "email", "phone", "language")
                if field in customer
            },
        }
        if notify_customer:
            payload["communication_channels"] = ["EMAIL"]

        data = self._request(
            "POST",
            "/link",
            json=payload,
            idempotency_key=merchant_reference,
        )
        provider_link_id = _payment_link_result_id(
            data.get("id") if isinstance(data, dict) else None
        )
        url = data.get("url") if isinstance(data, dict) else None

        return PaymentLinkResult(
            provider_link_id=provider_link_id,
            url=url if isinstance(url, str) else "",
            qr_code_url=str(data.get("image") or ""),
            expires_at=expires_at,
        )

    def create_subscription(
        self,
        *,
        amount,
        merchant_reference,
        description,
        frequency,
        customer,
        next_charge_at,
    ):
        payload = {
            "value": float(amount),
            "currency": "EUR",
            "method": "CC",
            "key": merchant_reference,
            "frequency": frequency,
            "start_time": next_charge_at.strftime("%Y-%m-%d %H:%M"),
            "unlimited_payments": True,
            "capture_now": True,
            "retries": 2,
            "failover": False,
            "customer": customer,
            "capture": {
                "descriptive": description[:255],
                "transaction_key": merchant_reference,
            },
        }
        response = self._request(
            "POST",
            "/subscription",
            json=payload,
            idempotency_key=merchant_reference,
        )
        data = subscription_details(response)
        provider_id = str(data.get("id") or "")
        method = data.get("method")
        authorisation_url = str(method.get("url") or "") if isinstance(method, dict) else ""
        if not provider_id or not authorisation_url:
            raise PaymentGatewayUnavailable(
                _("Easypay returned an incomplete subscription response.")
            )
        return SubscriptionResult(provider_id, authorisation_url)

    def get_subscription(self, provider_subscription_id, *, allow_not_found=False):
        response = self._request(
            "GET",
            f"/subscription/{provider_subscription_id}",
            allow_not_found=allow_not_found,
        )
        if response is _EASYPAY_RESOURCE_NOT_FOUND:
            return None
        if not isinstance(response, dict) or not response:
            raise PaymentGatewayUnavailable(_("The payment service returned an invalid response."))
        return response

    def list_subscriptions_by_key(self, merchant_reference):
        response = self._request("GET", "/subscription", params={"key": merchant_reference})
        if not isinstance(response, dict) or not isinstance(response.get("data"), list):
            raise PaymentGatewayUnavailable(_("The payment service returned an invalid response."))
        return response["data"]

    def list_subscription_cycles(self, provider_subscription_id):
        response = self._request("GET", f"/subscription/{provider_subscription_id}/cycle")
        if not isinstance(response, dict) or not isinstance(response.get("data"), list):
            raise PaymentGatewayUnavailable(
                _("The payment service returned an invalid subscription cycle response.")
            )
        return response["data"]

    def cancel_subscription_authorisation(self, provider_subscription_id):
        self._request(
            "DELETE",
            f"/subscription/{provider_subscription_id}",
            expect_json=False,
            allow_not_found=True,
        )

    def stop_subscription(self, provider_subscription_id, *, operation_id=None):
        return self._request(
            "PATCH",
            f"/subscription/{provider_subscription_id}",
            json={"status": "inactive"},
            idempotency_key=_provider_idempotency_key(
                "stop-subscription",
                provider_subscription_id,
                *((operation_id,) if operation_id else ()),
            ),
        )

    def resume_subscription(
        self, provider_subscription_id, *, frequency, start_at, operation_id=None
    ):
        return self._request(
            "PATCH",
            f"/subscription/{provider_subscription_id}",
            json={
                "status": "active",
                "frequency": frequency,
                "start_time": start_at.astimezone(UTC).strftime("%Y-%m-%d %H:%M"),
            },
            idempotency_key=_provider_idempotency_key(
                "resume-subscription",
                provider_subscription_id,
                start_at.isoformat(),
                *((operation_id,) if operation_id else ()),
            ),
        )

    def get_payment_link(self, provider_link_id):
        return self._request("GET", f"/link/{provider_link_id}")

    def get_payment(self, provider_payment_id):
        return self._request("GET", f"/single/{provider_payment_id}")

    def get_capture(self, provider_capture_id):
        return self._request("GET", f"/capture/{provider_capture_id}")

    def list_payments_by_key(self, merchant_reference):
        response = self._request(
            "GET",
            "/single",
            params={"key": merchant_reference},
        )
        if not isinstance(response, dict) or not isinstance(response.get("data"), list):
            raise PaymentGatewayUnavailable(_("The payment service returned an invalid response."))
        return response["data"]

    def cancel_payment_link(self, provider_link_id):
        self._request(
            "DELETE",
            f"/link/{provider_link_id}",
            expect_json=False,
            allow_not_found=True,
        )

    def create_refund(self, provider_capture_id, *, amount, reference):
        return self._request(
            "POST",
            f"/refund/{provider_capture_id}",
            json={
                "value": float(amount),
                "transaction_key": reference,
            },
            idempotency_key=reference,
        )

    def get_refund(self, provider_refund_id):
        return self._request("GET", f"/refund/{provider_refund_id}")

    def list_chargebacks(self, provider_capture_id):
        response = self._request(
            "GET",
            "/chargeback",
            params={"capture.id": provider_capture_id, "limit": 100},
        )
        chargebacks = response.get("data", []) if isinstance(response, dict) else []
        if not isinstance(chargebacks, list):
            raise PaymentGatewayUnavailable(
                _("The payment service returned an invalid chargeback response.")
            )
        return chargebacks

    def _request(
        self,
        method,
        path,
        *,
        json=None,
        params=None,
        expect_json=True,
        idempotency_key=None,
        allow_not_found=False,
    ):
        if not settings.EASYPAY_ACCOUNT_ID or not settings.EASYPAY_API_KEY:
            raise PaymentGatewayRejected(_("Easypay credentials are not configured."))

        headers = {
            "AccountId": settings.EASYPAY_ACCOUNT_ID,
            "ApiKey": settings.EASYPAY_API_KEY,
            "Accept": "application/json",
            "Content-Type": "application/json",
        }
        if method.upper() in {"POST", "PATCH"}:
            if not idempotency_key:
                raise PaymentGatewayError(_("A payment operation is missing its idempotency key."))
            headers["Idempotency-Key"] = _provider_idempotency_key(idempotency_key)

        try:
            response = self.session.request(
                method,
                f"{self.base_url}{path}",
                headers=headers,
                json=json,
                params=params,
                timeout=settings.EASYPAY_TIMEOUT,
                allow_redirects=False,
            )
        except requests.RequestException:
            raise PaymentGatewayUnavailable(
                _("The payment service is temporarily unavailable.")
            ) from None

        status_code = response.status_code
        if allow_not_found and status_code == 404:
            return _EASYPAY_RESOURCE_NOT_FOUND
        if not 200 <= status_code < 300:
            logger.warning(
                "Easypay request failed",
                extra={
                    "method": method,
                    "resource": path.split("/")[1],
                    "status_code": status_code,
                },
            )
            if 400 <= status_code < 500 and status_code not in {408, 409, 425, 429}:
                raise PaymentGatewayRejected(_("The payment service rejected the request."))
            raise PaymentGatewayUnavailable(_("The payment service is temporarily unavailable."))

        if not expect_json or response.status_code == 204:
            return {}

        try:
            return response.json()
        except ValueError:
            raise PaymentGatewayUnavailable(
                _("The payment service returned an invalid response.")
            ) from None


def normalize_portuguese_phone(phone):
    from hotel.services.billing_identity import normalize_payment_phone

    try:
        return normalize_payment_phone(phone)
    except ValidationError as exc:
        raise PaymentGatewayError(exc.messages[0]) from None


def create_payment_attempt(booking, *, client=None, notify_customer=True, reviewed_revision=None):
    from discounts.services import PromotionUnavailable
    from hotel.services.billing_identity import billing_snapshot, payment_billing_identity
    from hotel.services.bookings import BookingValidationError, ensure_booking_capacity_available
    from hotel.services.checkout_review import booking_payment_revision
    from hotel.services.invoicing import (
        FiscalSettlementPrecisionError,
        validate_booking_fiscal_lines,
    )
    from hotel.services.payment_lifecycle import (
        attempts_that_may_collect,
        booking_capture_requires_review,
        booking_sale_attempts,
    )
    from hotel.services.pricing import ensure_booking_promotion_is_held

    client = client or EasypayClient()
    booking = Booking.objects.get(pk=booking.pk)
    now = timezone.now()
    expires_at = now + timedelta(hours=settings.EASYPAY_PAYMENT_LINK_TTL_HOURS)
    if booking.status == BookingStatus.PENDING and not booking_capture_requires_review(booking):
        expired_links = attempts_that_may_collect(booking).filter(
            Q(expires_at__lte=now) | Q(status__in=(PaymentStatus.EXPIRED, PaymentStatus.CANCELLED)),
        )[:25]
        for expired_link in expired_links:
            refresh_payment_attempt(expired_link, client=client)

    with transaction.atomic():
        locked_booking = Booking.objects.select_for_update().get(pk=booking.pk)
        paid_attempt = (
            booking_sale_attempts(locked_booking, require_capture=False)
            .filter(status=PaymentStatus.PAID)
            .first()
        )
        if paid_attempt:
            return paid_attempt
        if booking_capture_requires_review(locked_booking):
            raise PaymentGatewayError(_("The refund requires financial review."))
        if locked_booking.status != BookingStatus.PENDING:
            raise PaymentGatewayError(_("This booking cannot be paid in its current state."))
        if error := booking_currency_error(locked_booking):
            raise PaymentGatewayError(error)
        if (
            locked_booking.earliest_start_date is not None
            and locked_booking.earliest_start_date < timezone.localdate()
        ):
            raise PaymentGatewayError(
                _("This booking can no longer be paid because its start date passed.")
            )
        try:
            ensure_booking_capacity_available(locked_booking)
        except BookingValidationError as exc:
            raise PaymentGatewayError(str(exc)) from exc

        locked_attempts = locked_booking.payment_attempts.select_for_update()
        existing_attempt = locked_attempts.filter(status=PaymentStatus.PENDING).first()
        if existing_attempt is None:
            existing_attempt = locked_attempts.filter(status=PaymentStatus.FAILED).first()
        if (
            existing_attempt
            and existing_attempt.status == PaymentStatus.FAILED
            and existing_attempt.provider_payment_id
            and not existing_attempt.provider_capture_id
        ):
            existing_attempt = None
        if reviewed_revision is not None:
            frozen_link = bool(
                existing_attempt
                and (existing_attempt.provider_link_id or existing_attempt.payment_url)
                and existing_attempt.expires_at
                and existing_attempt.expires_at > now
            )
            amount = existing_attempt.amount_eur if frozen_link else locked_booking.total_price_eur
            reviewed_billing = (
                locked_booking.billing_customer_snapshot
                if frozen_link
                else billing_snapshot(locked_booking.customer)
            )
            if not compare_digest(
                reviewed_revision,
                booking_payment_revision(locked_booking, amount, billing=reviewed_billing),
            ):
                raise PaymentGatewayError(
                    _("The amount or terms changed. Review the current payment before continuing.")
                )
        if existing_attempt:
            if existing_attempt.currency.upper() != "EUR":
                raise PaymentGatewayError(
                    _("The saved payment currency requires review before checkout.")
                )
            if existing_attempt.can_be_paid:
                return existing_attempt
            expired = existing_attempt.expires_at and existing_attempt.expires_at <= now
            if expired and not (
                existing_attempt.provider_link_id
                or existing_attempt.link_creation_started_at
                or existing_attempt.provider_payment_id
                or existing_attempt.payment_url
            ):
                existing_attempt.status = PaymentStatus.EXPIRED
                existing_attempt.save(update_fields=("status", "updated_at"))
                existing_attempt = None
            elif (
                not expired
                and existing_attempt.provider_link_id
                and is_easypay_checkout_url(existing_attempt.payment_url)
                and not existing_attempt.provider_payment_id
            ):
                # A failed card can leave the same hosted link active.
                existing_attempt.status = PaymentStatus.PENDING
                existing_attempt.save(update_fields=("status", "updated_at"))
                return existing_attempt
            elif existing_attempt.awaiting_provider_confirmation:
                raise PaymentGatewayUnavailable(
                    _("The payment link is being verified. Check the booking before retrying.")
                )

        if attempts_that_may_collect(locked_booking).exists():
            raise PaymentGatewayUnavailable(
                _("A previous payment is still being verified. Check the booking before retrying.")
            )
        amount = locked_booking.total_price_eur
        if error := booking_checkout_total_error(amount):
            raise PaymentGatewayError(error)
        if existing_attempt and existing_attempt.amount_eur != amount:
            raise PaymentGatewayError(
                _("The saved payment amount requires review before checkout.")
            )
        try:
            ensure_booking_promotion_is_held(locked_booking)
        except PromotionUnavailable:
            _cancel_booking_for_unavailable_promotion(locked_booking)
            payment_attempt = None
        else:
            try:
                validate_booking_fiscal_lines(locked_booking)
            except FiscalSettlementPrecisionError as exc:
                raise PaymentGatewayError(str(exc)) from exc
            language = (
                existing_attempt and existing_attempt.payment_language
            ) or checkout_payment_language()
            try:
                snapshot, customer = payment_billing_identity(
                    locked_booking.customer,
                    language=language,
                )
            except ValidationError as exc:
                raise PaymentGatewayError(exc.messages[0]) from None
            locked_booking.billing_customer_snapshot = snapshot
            locked_booking.save(update_fields=("billing_customer_snapshot",))
            if existing_attempt is None:
                payment_attempt = PaymentAttempt.objects.create(
                    booking=locked_booking,
                    merchant_reference=f"booking-{booking.pk}-{uuid4().hex[:16]}",
                    amount_eur=amount,
                    expires_at=expires_at,
                )
            else:
                payment_attempt = existing_attempt
                expires_at = payment_attempt.expires_at or expires_at
            payment_attempt.expires_at = expires_at
            payment_attempt.status = PaymentStatus.PENDING
            payment_attempt.payment_language = language
            payment_attempt.link_creation_started_at = timezone.now()
            payment_attempt.save(
                update_fields=(
                    "expires_at",
                    "status",
                    "payment_language",
                    "link_creation_started_at",
                    "updated_at",
                )
            )

    if payment_attempt is None:
        raise PaymentGatewayError(
            _(
                "The original discount or price is no longer available. "
                "Start a new booking to review the current price."
            )
        )

    try:
        result = client.create_payment_link(
            payment_attempt,
            customer=customer,
            expires_at=expires_at,
            notify_customer=False,
        )
        provider_link_id = _payment_link_result_id(getattr(result, "provider_link_id", ""))
    except PaymentGatewayError as exc:
        changes = {"last_error": str(exc), "updated_at": timezone.now()}
        if not isinstance(exc, PaymentGatewayUnavailable):
            changes.update(status=PaymentStatus.FAILED, link_creation_started_at=None)
        PaymentAttempt.objects.filter(pk=payment_attempt.pk, status=PaymentStatus.PENDING).update(
            **changes
        )
        raise

    checkout_url = getattr(result, "url", "")
    trusted_url = is_easypay_checkout_url(checkout_url)
    close_link = False
    with transaction.atomic():
        locked_booking = Booking.objects.select_for_update().get(pk=booking.pk)
        payment_attempt = PaymentAttempt.objects.select_for_update().get(pk=payment_attempt.pk)
        payment_attempt.provider_link_id = provider_link_id
        payment_attempt.link_creation_started_at = None
        fields = ["provider_link_id", "link_creation_started_at", "updated_at"]
        if not trusted_url:
            payment_attempt.payment_url = ""
            payment_attempt.qr_code_url = ""
            fields += ["payment_url", "qr_code_url"]
            if payment_attempt.status in {PaymentStatus.PENDING, PaymentStatus.FAILED}:
                payment_attempt.last_error = _(
                    "The payment link is being verified. Check the booking before retrying."
                )
                fields.append("last_error")
        elif (
            locked_booking.status == BookingStatus.PENDING
            and payment_attempt.status in {PaymentStatus.PENDING, PaymentStatus.FAILED}
            and payment_attempt.amount_eur == locked_booking.total_price_eur
            and result.expires_at > timezone.now()
            and not booking_currency_error(locked_booking)
        ):
            payment_attempt.payment_url = checkout_url
            payment_attempt.qr_code_url = result.qr_code_url
            payment_attempt.expires_at = result.expires_at
            payment_attempt.status = PaymentStatus.PENDING
            payment_attempt.last_error = ""
            fields += ["payment_url", "qr_code_url", "expires_at", "status", "last_error"]
        else:
            close_link = True
            if payment_attempt.status in {PaymentStatus.PENDING, PaymentStatus.FAILED}:
                payment_attempt.status = PaymentStatus.CANCELLED
                fields.append("status")
        payment_attempt.save(update_fields=fields)
    if payment_attempt.status == PaymentStatus.PAID:
        return payment_attempt
    if payment_attempt.can_be_paid:
        if notify_customer:
            try:
                send_booking_payment_link_email(payment_attempt)
            except PaymentGatewayError:
                # The customer may still use the verified link when mail is unavailable.
                pass
        return payment_attempt
    if not close_link:
        raise PaymentGatewayUnavailable(
            _("The payment link is being verified. Check the booking before retrying.")
        )
    try:
        client.cancel_payment_link(provider_link_id)
    except PaymentGatewayError:
        logger.error(
            "Could not cancel an Easypay link created after the booking changed",
            extra={"payment_attempt_id": payment_attempt.pk},
        )
    raise PaymentGatewayError(_("This booking cannot be paid in its current state."))


def _cancel_booking_for_unavailable_promotion(booking):
    booking.status = BookingStatus.CANCELLED
    booking.save(update_fields=("status", "updated_at"))
    BookingEvent.objects.create(
        booking=booking,
        event_type=BookingEventType.PROMOTION_REVALIDATION_FAILED,
    )


def send_booking_payment_link_email(payment_attempt):
    """Resend an existing hosted link without exposing it to backoffice staff."""
    payment_attempt = PaymentAttempt.objects.select_related("booking__customer__user").get(
        pk=payment_attempt.pk
    )
    if not payment_attempt.can_be_paid:
        raise PaymentGatewayError(_("This payment link is no longer available."))

    booking = payment_attempt.booking
    if error := booking_currency_error(booking):
        raise PaymentGatewayError(error)
    if payment_attempt.currency.upper() != "EUR":
        raise PaymentGatewayError(_("The saved payment currency requires review before checkout."))
    user = booking.customer.user
    if not user.email:
        raise PaymentGatewayError(_("An email address is required to send the payment link."))
    try:
        with override(notification_payment_language(payment_attempt.payment_language)):
            delivered = send_mail(
                _("Complete payment for booking #%(booking_id)s") % {"booking_id": booking.pk},
                (
                    _(
                        "Hello %(name)s,\n\n"
                        "Use this secure link to pay for booking #%(booking_id)s:\n"
                        "%(payment_url)s\n\n"
                        "If you did not request this booking, contact Olhó Cão."
                    )
                    % {
                        "name": user.get_full_name() or user.username,
                        "booking_id": booking.pk,
                        "payment_url": payment_attempt.payment_url,
                    }
                ),
                settings.DEFAULT_FROM_EMAIL,
                [user.email],
                using="default",
            )
        if delivered == 0:
            raise RuntimeError("The mail backend did not accept the payment link.")
    except Exception as exc:
        logger.exception(
            "Could not resend booking payment link",
            extra={"booking_id": booking.pk, "payment_attempt_id": payment_attempt.pk},
        )
        raise PaymentGatewayError(
            _("The payment link could not be emailed. Please try again.")
        ) from exc


def process_payment_notification(payload, *, client=None):
    client = client or EasypayClient()
    validate_payment_notification(payload)
    reference = payload.get("key") or ""
    if not reference:
        raise PaymentGatewayError("Payment notification has no merchant reference.")

    transaction_data = payload.get("transaction") or {}
    event_type = str(payload.get("type") or transaction_data.get("type") or "capture").lower()
    if event_type == "refund":
        from hotel.models import BookingRefund, BookingRefundRetry

        booking_refund = (
            BookingRefund.objects.select_related("payment_attempt__booking")
            .filter(refund_reference=reference)
            .first()
        )
        if booking_refund is None:
            retry = (
                BookingRefundRetry.objects.select_related("refund__payment_attempt__booking")
                .filter(reference=reference)
                .first()
            )
            if retry:
                booking_refund = retry.refund
        if booking_refund is not None:
            return _process_booking_refund_notification(
                booking_refund,
                payload,
                reference=reference,
                client=client,
            )
    reference_field = "refund_reference" if event_type == "refund" else "merchant_reference"
    payment_attempt = (
        PaymentAttempt.objects.select_related("booking")
        .filter(**{reference_field: reference})
        .first()
    )
    if payment_attempt is None:
        raise PaymentGatewayError("Unknown payment notification reference.")

    if event_type == SINGLE_AUTHORISATION:
        return _record_single_authorisation(payment_attempt, payload, client=client)

    fingerprint = _notification_fingerprint(payload)
    previous_event = PaymentEvent.objects.filter(fingerprint=fingerprint).first()
    if previous_event and (
        event_type != "refund" or payment_attempt.status == PaymentStatus.REFUNDED
    ):
        if event_type == "refund":
            issue_confirmed_booking_credit_note(payment_attempt)
            return payment_attempt
        if (
            previous_event.event_type == "capture"
            and previous_event.provider_status not in FAILED_PAYMENT_STATUSES
            and payment_attempt.provider_payment_id == payload.get("id")
        ):
            work = _queue_booking_payment_completion(
                payment_attempt, _existing_payment_outcome(payment_attempt)
            )
            process_booking_payment_completion(work.pk, client=client)
        return payment_attempt

    if event_type == "refund":
        confirmed_attempt = _process_refund_notification(
            payment_attempt,
            payload,
            fingerprint=fingerprint,
            client=client,
        )
        issue_confirmed_booking_credit_note(confirmed_attempt)
        return confirmed_attempt

    if event_type == "chargeback":
        return _process_chargeback_notification(
            payment_attempt,
            payload,
            fingerprint=fingerprint,
            client=client,
        )

    if event_type != "capture":
        raise PaymentGatewayError("Unsupported Easypay notification type.")
    provider_payment_id = _provider_id(payload.get("id"))
    payment = client.get_payment(provider_payment_id)
    _verify_payment_identity(payment_attempt, payment, provider_payment_id=provider_payment_id)
    if not _provider_payment_is_paid(payment):
        provider_status = _provider_payment_status(payment)
        if provider_status in {"deleted", "expired"}:
            return refresh_payment_attempt(payment_attempt, client=client)
        if provider_status in FAILED_PAYMENT_STATUSES:
            return _record_failed_payment_notification(
                payment_attempt,
                payload,
                fingerprint=fingerprint,
            )
        if provider_status in {"pending", "waiting"}:
            raise PaymentGatewayUnavailable("Easypay has not settled this payment yet.")
        raise PaymentGatewayError("Easypay has not confirmed this payment.")
    verified = _verified_paid_payment(
        payment_attempt,
        payment,
        provider_payment_id=provider_payment_id,
        notified_payload=payload,
    )
    return _record_verified_payment(
        payment_attempt,
        provider_payment_id,
        verified,
        fingerprint=fingerprint,
        event_type="capture",
        client=client,
    )


def _record_single_authorisation(payment_attempt, payload, *, client):
    provider_id, notification_status, fingerprint = single_authorisation_notification(
        payload, payment_attempt.provider_payment_id
    )
    if payment_attempt.events.filter(fingerprint=fingerprint).exists():
        return payment_attempt
    provider_status = verify_single_authorisation(
        client,
        provider_id=provider_id,
        reference=payment_attempt.merchant_reference,
        amount=payment_attempt.amount_eur,
        currency=payment_attempt.currency,
    )
    with transaction.atomic():
        locked = PaymentAttempt.objects.select_for_update().get(pk=payment_attempt.pk)
        validate_single_authorisation_binding(provider_id, locked.provider_payment_id)
        PaymentEvent.objects.get_or_create(
            fingerprint=fingerprint,
            defaults={
                "payment_attempt": locked,
                "event_type": SINGLE_AUTHORISATION,
                "provider_event_id": provider_id,
                "provider_status": provider_status,
                "details": {"notification_status": notification_status},
            },
        )
    return locked


def single_authorisation_notification(payload, known_payment_id):
    if str(payload.get("type") or "").lower() != SINGLE_AUTHORISATION:
        raise PaymentGatewayError("Expected an Easypay Generic authorisation notification.")
    provider_id = _provider_id(payload.get("id"))
    validate_single_authorisation_binding(provider_id, known_payment_id)
    notification_status = str(payload.get("status") or "").lower()
    if notification_status not in SINGLE_AUTHORISATION_STATUSES:
        raise PaymentGatewayError("Unsupported Easypay authorisation notification status.")
    canonical = json.dumps(
        [SINGLE_AUTHORISATION, provider_id, payload["key"], notification_status],
        separators=(",", ":"),
    )
    return provider_id, notification_status, hashlib.sha256(canonical.encode()).hexdigest()


def validate_single_authorisation_binding(provider_id, known_payment_id):
    if known_payment_id and known_payment_id != provider_id:
        raise PaymentGatewayError("The authorisation refers to a different provider payment.")


def verify_single_authorisation(client, *, provider_id, reference, amount, currency):
    payment = client.get_payment(provider_id)
    _verify_single_payment_identity(
        payment,
        provider_payment_id=provider_id,
        reference=reference,
        amount=amount,
        currency=currency,
    )
    provider_status = _provider_payment_status(payment)
    if provider_status not in FAILED_PAYMENT_STATUSES | {
        "active",
        "authorised",
        "authorized",
        "canceled",
        "deleted",
        "expired",
        "paid",
        "pending",
        "voided",
        "waiting",
    }:
        raise PaymentGatewayUnavailable("Easypay returned an unrecognised Single payment status.")
    # Authorisation notifications are informational even if the payment was captured later.
    return provider_status


def _process_booking_refund_notification(booking_refund, payload, *, reference, client):
    """Handle a refund against a valid sale, independently of capture corrections."""

    from hotel.models import BookingRefundStatus
    from hotel.services.refunds import confirm_booking_refund

    provider_refund_id = _provider_id(payload.get("id"))

    fingerprint = _notification_fingerprint(payload)
    confirmed = confirm_booking_refund(
        booking_refund,
        provider_refund_id=provider_refund_id,
        reference=reference,
        client=client,
    )
    if confirmed.status in {
        BookingRefundStatus.REFUNDED,
        BookingRefundStatus.FAILED,
    }:
        PaymentEvent.objects.get_or_create(
            fingerprint=fingerprint,
            defaults={
                "payment_attempt": confirmed.payment_attempt,
                "event_type": "booking_refund",
                "provider_event_id": provider_refund_id,
                "provider_status": str(payload.get("status") or ""),
                "details": {"booking_refund_id": confirmed.pk},
            },
        )
    return confirmed.payment_attempt


def refresh_payment_attempt(payment_attempt, *, client=None):
    from hotel.services.payment_lifecycle import record_provider_checkout_closed

    client = client or EasypayClient()
    payment_attempt.refresh_from_db()
    if not (
        payment_attempt.provider_link_id
        or payment_attempt.provider_payment_id
        or payment_attempt.link_creation_started_at
        or payment_attempt.payment_url
    ):
        return payment_attempt

    payment_ids = []
    finalized_payment_id = ""
    closed_link_status = ""
    terminal_status = None
    use_reference_search = not payment_attempt.provider_link_id
    if payment_attempt.provider_link_id:
        link = client.get_payment_link(payment_attempt.provider_link_id)
        use_reference_search = _verify_payment_link(payment_attempt, link)
        provider_status = str(link.get("status") or "").upper()
        if provider_status == "ACTIVE" and (
            payment_attempt.status == PaymentStatus.CANCELLED
            or payment_attempt.booking.status == BookingStatus.CANCELLED
        ):
            client.cancel_payment_link(payment_attempt.provider_link_id)
            link = client.get_payment_link(payment_attempt.provider_link_id)
            use_reference_search = _verify_payment_link(payment_attempt, link)
            provider_status = str(link.get("status") or "").upper()
        if provider_status == "ACTIVE" and not use_reference_search:
            _refresh_verified_active_checkout_url(payment_attempt, link)

        terminal_status = {
            "EXPIRED": PaymentStatus.EXPIRED,
            "DISABLED": PaymentStatus.CANCELLED,
            "CANCELLED": PaymentStatus.CANCELLED,
        }.get(provider_status)
        if terminal_status:
            closed_link_status = provider_status.lower()
            use_reference_search = True

        finalized = provider_status == "FINALIZED"
        if finalized or terminal_status:
            link_payment = link.get("payment") or {}
            if finalized or link_payment.get("id"):
                payment_ids = [_provider_id(link_payment.get("id"))]
                if finalized:
                    finalized_payment_id = payment_ids[0]
    elif payment_attempt.provider_payment_id:
        payment_ids = [payment_attempt.provider_payment_id]

    if use_reference_search:
        payment_ids = list(
            dict.fromkeys(
                [
                    *payment_ids,
                    *_payment_ids_by_reference(client, payment_attempt.merchant_reference),
                ]
            )
        )

    verified_payments = []
    unresolved = False
    finalized_empty_status = ""
    reference_terminal_status = ""
    for provider_payment_id in payment_ids:
        payment = client.get_payment(provider_payment_id)
        try:
            _verify_payment_identity(
                payment_attempt, payment, provider_payment_id=provider_payment_id
            )
            if _provider_payment_is_paid(payment):
                verified_payments.append(
                    (
                        provider_payment_id,
                        _verified_paid_payment(
                            payment_attempt, payment, provider_payment_id=provider_payment_id
                        ),
                    )
                )
                continue

            status = _provider_payment_status(payment)
            is_empty_terminal = _provider_payment_closed_without_capture(payment, status)
            unresolved = unresolved or not is_empty_terminal
            if is_empty_terminal and not payment_attempt.provider_link_id:
                reference_terminal_status = status
            if provider_payment_id == finalized_payment_id:
                if is_empty_terminal:
                    finalized_empty_status = status
                    # Check older provider attempts that share the same checkout reference.
                    payment_ids.extend(
                        other_id
                        for other_id in dict.fromkeys(
                            _payment_ids_by_reference(client, payment_attempt.merchant_reference)
                        )
                        if other_id not in payment_ids
                    )
                else:
                    PaymentAttempt.objects.filter(
                        pk=payment_attempt.pk,
                        status__in=(PaymentStatus.PENDING, PaymentStatus.FAILED),
                        provider_payment_id__in=("", provider_payment_id),
                    ).update(provider_payment_id=provider_payment_id, updated_at=timezone.now())
                    payment_attempt.refresh_from_db()
        except PaymentGatewayError:
            if not use_reference_search and provider_payment_id == finalized_payment_id:
                raise
            unresolved = True
            logger.warning(
                "Ignoring an unrelated or invalid Easypay payment search result",
                extra={"payment_attempt_id": payment_attempt.pk},
            )

    if len(verified_payments) > 1 and not payment_attempt.paid_at:
        logger.error(
            "Multiple captured Easypay payments found for one booking reference",
            extra={"payment_attempt_id": payment_attempt.pk},
        )
        raise PaymentGatewayError("Multiple payments for this reference require financial review.")

    for provider_payment_id, verified in verified_payments:
        fingerprint = hashlib.sha256(
            f"reconciliation:{provider_payment_id}:paid".encode()
        ).hexdigest()
        payment_attempt = _record_verified_payment(
            payment_attempt,
            provider_payment_id,
            verified,
            fingerprint=fingerprint,
            event_type="reconciliation",
            client=client,
        )

    verified_closed_status = closed_link_status or finalized_empty_status
    if payment_attempt.expires_at and payment_attempt.expires_at <= timezone.now():
        verified_closed_status = verified_closed_status or reference_terminal_status
    if not verified_payments and not unresolved and verified_closed_status:
        return record_provider_checkout_closed(
            payment_attempt,
            provider_status=verified_closed_status,
            terminal_status=terminal_status or PaymentStatus.EXPIRED,
        )
    return payment_attempt


def verify_booking_payment_if_due(booking):
    """Reserve a manual check for the booking before contacting Easypay."""
    from hotel.services.payment_lifecycle import (
        booking_sale_requires_review,
        payment_attempts_for_verification,
    )

    with transaction.atomic():
        locked = Booking.objects.select_for_update().get(pk=booking.pk)
        if locked.status != BookingStatus.PENDING or booking_sale_requires_review(locked):
            return None
        current = payment_attempts_for_verification(locked).first()
        if current is None:
            return None
        now = timezone.now()
        if locked.payment_attempts.filter(
            last_reconciled_at__gt=now - timedelta(minutes=1)
        ).exists():
            return False
        PaymentAttempt.objects.filter(pk=current.pk).update(last_reconciled_at=now)

    refresh_payment_attempt(current)
    return True


def _payment_ids_by_reference(client, reference):
    candidates = client.list_payments_by_key(reference)
    if any(not isinstance(candidate, dict) for candidate in candidates):
        raise PaymentGatewayUnavailable("Easypay returned an invalid payment search result.")
    return [
        _provider_id(candidate.get("id"))
        for candidate in candidates
        if candidate.get("key") in (None, "", reference)
    ]


def _provider_payment_status(payment):
    return str(payment.get("payment_status") or payment.get("status") or "").lower()


def _provider_payment_closed_without_capture(payment, status):
    if status not in FAILED_PAYMENT_STATUSES | {"deleted", "expired"}:
        return False
    captures = payment.get("captures")
    if captures is None:
        return True
    return isinstance(captures, list) and all(
        isinstance(capture, dict)
        and str(capture.get("status") or "").lower()
        in FAILED_PAYMENT_STATUSES | {"deleted", "expired"}
        for capture in captures
    )


def _verify_payment_link(payment_attempt, link):
    if not isinstance(link, dict):
        raise PaymentGatewayUnavailable("Easypay returned an invalid payment link.")
    if "id" not in link and "payment" not in link:
        # Legacy status-only responses can be reconciled by searching the key.
        return True
    if link.get("id") != payment_attempt.provider_link_id:
        raise PaymentGatewayError("The payment link id does not match.")

    payment = link.get("payment")
    if payment is not None:
        if not isinstance(payment, dict):
            raise PaymentGatewayUnavailable("Easypay returned an invalid payment link.")
        capture = payment.get("capture") or {}
        single = payment.get("single") or {}
        if not isinstance(capture, dict) or not isinstance(single, dict):
            raise PaymentGatewayUnavailable("Easypay returned an invalid payment link.")
        if capture.get("key") not in (None, "", payment_attempt.merchant_reference):
            raise PaymentGatewayError("The payment link reference does not match.")
        requested_amount = _money(single.get("requested_amount"))
        if requested_amount is not None and requested_amount != payment_attempt.amount_eur:
            raise PaymentGatewayError("The payment link amount does not match.")
    return False


def _refresh_verified_active_checkout_url(payment_attempt, link):
    if "url" not in link:
        return
    payment = link.get("payment") or {}
    capture = payment.get("capture") or {}
    single = payment.get("single") or {}
    if (
        capture.get("key") != payment_attempt.merchant_reference
        or _money(single.get("requested_amount")) != payment_attempt.amount_eur
    ):
        return
    url = link["url"] if is_easypay_checkout_url(link["url"]) else ""
    if url == payment_attempt.payment_url:
        return
    PaymentAttempt.objects.filter(
        pk=payment_attempt.pk,
        provider_link_id=payment_attempt.provider_link_id,
        provider_payment_id="",
        provider_capture_id="",
        paid_at__isnull=True,
        status__in=(PaymentStatus.PENDING, PaymentStatus.FAILED),
        booking__status=BookingStatus.PENDING,
    ).update(
        payment_url=url,
        qr_code_url="",
        last_error=(
            ""
            if url
            else _("The payment link is being verified. Check the booking before retrying.")
        ),
        updated_at=timezone.now(),
    )
    payment_attempt.refresh_from_db()


def _record_verified_payment(
    payment_attempt,
    provider_payment_id,
    verified,
    *,
    fingerprint,
    event_type,
    client,
):
    refund_amount = Decimal("0.00")
    refunded_capture = verified["capture_refunded"]
    if not refunded_capture and not payment_attempt.provider_capture_id:
        capture_status, refunds = verified_capture_refunds(
            client,
            payment_attempt,
            capture_id=verified["capture_id"],
            payment_id=provider_payment_id,
        )
        refunded_capture = capture_status == "refunded"
        if not refunded_capture:
            if capture_status != "success":
                raise PaymentGatewayUnavailable("Easypay has not verified the capture yet.")
            refund_amount = _active_capture_refund_amount(refunds)

    with transaction.atomic():
        booking = Booking.objects.select_for_update().get(pk=payment_attempt.booking_id)
        locked_attempt = PaymentAttempt.objects.select_for_update().get(pk=payment_attempt.pk)
        locked_attempt.booking = booking
        if locked_attempt.provider_payment_id not in (
            "",
            provider_payment_id,
        ) or locked_attempt.provider_capture_id not in ("", verified["capture_id"]):
            fingerprint = hashlib.sha256(
                f"unexpected-capture:{locked_attempt.pk}:{provider_payment_id}:{verified['capture_id']}".encode()
            ).hexdigest()
            _, created = PaymentEvent.objects.get_or_create(
                fingerprint=fingerprint,
                defaults={
                    "payment_attempt": locked_attempt,
                    "event_type": "unexpected_capture",
                    "provider_event_id": provider_payment_id,
                    "provider_status": "paid",
                    "details": {
                        "capture_id": verified["capture_id"],
                        "amount_eur": str(locked_attempt.amount_eur),
                        "requires_fiscal_review": True,
                    },
                },
            )
            if created:
                logger.error(
                    "A different Easypay capture was paid for an already recorded booking payment",
                    extra={"payment_attempt_id": locked_attempt.pk},
                )
            return locked_attempt

        if refunded_capture:
            _record_provider_refunded_capture(
                locked_attempt, provider_payment_id, verified["capture_id"]
            )
            return locked_attempt

        if refund_amount and not locked_attempt.provider_capture_id:
            _record_provider_partial_refund(
                locked_attempt, provider_payment_id, verified["capture_id"], refund_amount
            )
            return locked_attempt

        PaymentEvent.objects.get_or_create(
            fingerprint=fingerprint,
            defaults={
                "payment_attempt": locked_attempt,
                "event_type": event_type,
                "provider_event_id": provider_payment_id,
                "provider_status": "paid",
            },
        )
        completion = _mark_payment_paid(
            locked_attempt,
            provider_payment_id=provider_payment_id,
            provider_capture_id=verified["capture_id"],
            provider_transaction_id=verified["transaction_id"],
            method=verified["method"],
        )
        work = _queue_booking_payment_completion(locked_attempt, completion.outcome)

    process_booking_payment_completion(work.pk, client=client)
    return locked_attempt


def _record_provider_refunded_capture(payment_attempt, provider_payment_id, capture_id):
    if payment_attempt.provider_capture_id == capture_id:
        confirmed_refunds = payment_attempt.booking_refunds.filter(
            status=BookingRefundStatus.REFUNDED
        ).aggregate(total=Sum("amount_eur"))["total"]
        if payment_attempt.status == PaymentStatus.REFUNDED or (
            confirmed_refunds is not None and confirmed_refunds >= payment_attempt.amount_eur
        ):
            return
    fingerprint = hashlib.sha256(
        f"provider-refunded-capture:{payment_attempt.pk}:{provider_payment_id}:{capture_id}".encode()
    ).hexdigest()
    _event, created = PaymentEvent.objects.get_or_create(
        fingerprint=fingerprint,
        defaults={
            "payment_attempt": payment_attempt,
            "event_type": "provider_refunded_capture",
            "provider_event_id": provider_payment_id,
            "provider_status": "refunded",
            "details": {"capture_id": capture_id, "requires_fiscal_review": True},
        },
    )
    if not payment_attempt.provider_capture_id and payment_attempt.status == PaymentStatus.PENDING:
        payment_attempt.provider_payment_id = provider_payment_id
        payment_attempt.last_error = _(
            "Easypay reports this payment was already refunded. Financial review is required."
        )
        payment_attempt.save(update_fields=("provider_payment_id", "last_error", "updated_at"))
    if created:
        logger.warning(
            "An already-refunded hotel capture needs financial and fiscal review",
            extra={"payment_attempt_id": payment_attempt.pk},
        )


def _record_provider_partial_refund(payment_attempt, provider_payment_id, capture_id, amount):
    fingerprint = hashlib.sha256(
        f"provider-partial-refund:{payment_attempt.pk}:{capture_id}:{amount}".encode()
    ).hexdigest()
    PaymentEvent.objects.get_or_create(
        fingerprint=fingerprint,
        defaults={
            "payment_attempt": payment_attempt,
            "event_type": "provider_partial_refund",
            "provider_event_id": provider_payment_id,
            "provider_status": "review_required",
            "details": {
                "capture_id": capture_id,
                "refund_amount_eur": str(amount),
                "requires_fiscal_review": True,
            },
        },
    )
    payment_attempt.provider_payment_id = provider_payment_id
    payment_attempt.last_error = _("The refund requires financial review.")
    payment_attempt.save(update_fields=("provider_payment_id", "last_error", "updated_at"))


REFUND_REQUEST_REJECTED = "Easypay rejected the refund request."
REFUND_CAPTURE_REVIEW = "Easypay capture refunds require financial review."


def request_refund(payment_attempt, amount, *, client=None):
    from hotel.services.refunds import (
        BookingRefundRetryConflict,
        refundable_booking_balance,
        verify_capture_refund_balance,
    )

    client = client or EasypayClient()
    amount = _money(amount)

    with transaction.atomic():
        payment_attempt = PaymentAttempt.objects.select_for_update().get(pk=payment_attempt.pk)
        if amount is None or not Decimal("0.00") < amount <= payment_attempt.amount_eur:
            raise PaymentGatewayError("The refund amount is invalid.")
        if not payment_attempt.provider_capture_id:
            raise PaymentGatewayError(
                "The provider capture id is unavailable; reconcile the payment first."
            )
        if (
            payment_attempt.refund_amount_eur is not None
            and payment_attempt.refund_amount_eur != amount
        ):
            raise PaymentGatewayError("A refund retry must use the originally requested amount.")
        if payment_attempt.status == PaymentStatus.REFUNDED:
            return payment_attempt
        if payment_attempt.last_error == REFUND_CAPTURE_REVIEW:
            raise BookingRefundRetryConflict()
        if payment_attempt.status == PaymentStatus.DISPUTED:
            raise PaymentGatewayError(
                _("A disputed payment requires financial review before any refund action.")
            )
        if payment_attempt.status not in {
            PaymentStatus.PAID,
            PaymentStatus.REFUND_PENDING,
            PaymentStatus.REFUND_FAILED,
        }:
            raise PaymentGatewayError(_("This payment cannot be refunded in its current state."))
        if amount > refundable_booking_balance(payment_attempt, include_legacy=False):
            raise PaymentGatewayError(_("The refund amount exceeds the refundable balance."))

        if payment_attempt.provider_refund_id:
            return payment_attempt
        recover = bool(payment_attempt.refund_submission_started_at)
        if not recover:
            payment_attempt.status = PaymentStatus.REFUND_PENDING
            payment_attempt.refund_reference = payment_attempt.refund_reference or (
                f"refund-{payment_attempt.pk}-{uuid4().hex[:12]}"
            )
            payment_attempt.refund_amount_eur = amount
            payment_attempt.refund_submission_started_at = timezone.now()
            payment_attempt.last_error = ""
            payment_attempt.save(
                update_fields=(
                    "status",
                    "refund_reference",
                    "refund_amount_eur",
                    "refund_submission_started_at",
                    "last_error",
                    "updated_at",
                )
            )

    submitting = PaymentAttempt.objects.filter(
        pk=payment_attempt.pk,
        status=payment_attempt.status,
        provider_refund_id="",
        refund_submission_started_at=payment_attempt.refund_submission_started_at,
    )
    if recover:
        provider_refund_id = recover_provider_refund_id(
            client, payment_attempt, payment_attempt.refund_reference, amount
        )
    else:
        try:
            verify_capture_refund_balance(payment_attempt, amount, client=client)
        except PaymentGatewayUnavailable:
            submitting.update(refund_submission_started_at=None, updated_at=timezone.now())
            raise
        except PaymentGatewayError as exc:
            with transaction.atomic():
                Booking.objects.select_for_update().get(pk=payment_attempt.booking_id)
                if submitting.update(
                    status=PaymentStatus.REFUND_FAILED,
                    last_error=REFUND_CAPTURE_REVIEW,
                    refund_submission_started_at=None,
                    updated_at=timezone.now(),
                ):
                    BookingEvent.objects.create(
                        booking_id=payment_attempt.booking_id,
                        event_type=BookingEventType.REFUND_FAILED,
                        details={
                            "payment_attempt_id": payment_attempt.pk,
                            "requires_financial_review": True,
                        },
                    )
            raise BookingRefundRetryConflict() from exc
        if not submitting.exists():
            raise PaymentGatewayError(_("The provider capture is unavailable for refund."))
        try:
            response = client.create_refund(
                payment_attempt.provider_capture_id,
                amount=amount,
                reference=payment_attempt.refund_reference,
            )
            provider_refund_id = _submitted_refund_id(response)
        except PaymentGatewayError as exc:
            fields = {
                "last_error": REFUND_REQUEST_REJECTED
                if isinstance(exc, PaymentGatewayRejected)
                else str(exc),
                "updated_at": timezone.now(),
            }
            if not isinstance(exc, PaymentGatewayUnavailable):
                fields.update(status=PaymentStatus.REFUND_FAILED, refund_submission_started_at=None)
            submitting.update(**fields)
            raise

    submitting.update(
        status=PaymentStatus.REFUND_PENDING,
        provider_refund_id=provider_refund_id,
        refund_submission_started_at=None,
        last_error="",
        updated_at=timezone.now(),
    )
    payment_attempt.refresh_from_db()
    if (
        payment_attempt.provider_refund_id
        and payment_attempt.provider_refund_id != provider_refund_id
    ):
        logger.error(
            "Easypay returned a second refund id for one booking payment",
            extra={"payment_attempt_id": payment_attempt.pk},
        )
    return payment_attempt


def _process_refund_notification(payment_attempt, payload, *, fingerprint, client):
    provider_refund_id = _provider_id(payload.get("id"))
    return _apply_legacy_refund_status(
        payment_attempt,
        client.get_refund(provider_refund_id),
        provider_refund_id=provider_refund_id,
        fingerprint=fingerprint,
    )


def reconcile_pending_refund(payment_attempt, *, client=None):
    """Recover a verified provider refund when its webhook was not delivered."""
    client = client or EasypayClient()
    payment_attempt.refresh_from_db()
    if payment_attempt.status not in {PaymentStatus.REFUND_PENDING, PaymentStatus.REFUND_FAILED}:
        return payment_attempt
    provider_refund_id = _provider_id(payment_attempt.provider_refund_id)
    response = client.get_refund(provider_refund_id)
    provider_status = response.get("status") if isinstance(response, dict) else ""
    fingerprint = hashlib.sha256(
        f"refund-reconciliation:{provider_refund_id}:{provider_status}".encode()
    ).hexdigest()
    result = _apply_legacy_refund_status(
        payment_attempt,
        response,
        provider_refund_id=provider_refund_id,
        fingerprint=fingerprint,
    )
    issue_confirmed_booking_credit_note(result)
    return result


def _apply_legacy_refund_status(payment_attempt, response, *, provider_refund_id, fingerprint):
    from hotel.services.payment_lifecycle import release_unpaid_booking_promotion

    with transaction.atomic():
        booking = Booking.objects.select_for_update().get(pk=payment_attempt.booking_id)
        locked = PaymentAttempt.objects.select_for_update().get(pk=payment_attempt.pk)
        provider_status = verify_provider_refund(
            response,
            provider_refund_id=provider_refund_id,
            expected_refund_id=locked.provider_refund_id,
            reference=locked.refund_reference,
            amount=locked.refund_amount_eur,
            payment_attempt=locked,
        )
        if locked.status not in {PaymentStatus.REFUND_PENDING, PaymentStatus.REFUND_FAILED}:
            return locked

        if provider_status in {"pending", "waiting"}:
            locked.status = PaymentStatus.REFUND_PENDING
            locked.last_error = ""
        elif provider_status == "success":
            locked.status = PaymentStatus.REFUNDED
            locked.refunded_at = locked.refunded_at or timezone.now()
            locked.last_error = ""
        else:
            locked.status = PaymentStatus.REFUND_FAILED
            locked.last_error = "Easypay reported a failed refund."

        locked.provider_refund_id = provider_refund_id
        locked.refund_submission_started_at = None
        locked.save(
            update_fields=(
                "status",
                "provider_refund_id",
                "refund_submission_started_at",
                "refunded_at",
                "last_error",
                "updated_at",
            )
        )
        if provider_status not in {"pending", "waiting"}:
            PaymentEvent.objects.get_or_create(
                fingerprint=fingerprint,
                defaults={
                    "payment_attempt": locked,
                    "event_type": "refund",
                    "provider_event_id": provider_refund_id,
                    "provider_status": provider_status,
                },
            )
        if provider_status == "success":
            release_unpaid_booking_promotion(booking)
    return locked


def verify_provider_refund(
    response, *, provider_refund_id, expected_refund_id, reference, amount, payment_attempt
):
    if not isinstance(response, dict):
        raise PaymentGatewayUnavailable("Easypay returned an invalid refund response.")
    if expected_refund_id not in ("", provider_refund_id) or response.get("id") not in (
        None,
        "",
        provider_refund_id,
    ):
        raise PaymentGatewayError("The refund id does not match.")
    if not reference or response.get("transaction_key") != reference:
        raise PaymentGatewayError("The refund reference does not match.")
    if amount is None or _money(response.get("value")) != amount:
        raise PaymentGatewayError("The refund amount does not match.")
    if response.get("currency") not in (None, "", payment_attempt.currency):
        raise PaymentGatewayError("The refund currency does not match.")
    capture = response.get("capture")
    if capture is not None:
        _verify_refund_capture(capture, payment_attempt)

    status = str(response.get("status") or "").lower()
    if status not in {
        "pending",
        "waiting",
        "success",
        "failed",
        "failure",
        "error",
        "cancelled",
        "rejected",
    }:
        raise PaymentGatewayUnavailable("Easypay returned an unknown refund status.")
    return status


def _verify_refund_capture(capture, payment_attempt, *, capture_id=None, payment_id=None):
    if not isinstance(capture, dict):
        raise PaymentGatewayUnavailable("Easypay returned an invalid refund capture.")
    if capture.get("id") != (capture_id or payment_attempt.provider_capture_id):
        raise PaymentGatewayError("The refund capture id does not match.")
    payment_id = payment_id or payment_attempt.provider_payment_id
    if payment_id and capture.get("payment_id") not in (None, "", payment_id):
        raise PaymentGatewayError("The refund capture payment id does not match.")
    if capture.get("transaction_key") not in (None, "", payment_attempt.merchant_reference):
        raise PaymentGatewayError("The refund capture reference does not match.")
    if _money(capture.get("value")) not in (None, payment_attempt.amount_eur):
        raise PaymentGatewayError("The refund capture amount does not match.")
    if capture.get("currency") not in (None, "", payment_attempt.currency):
        raise PaymentGatewayError("The refund capture currency does not match.")


def verified_capture_refunds(client, payment_attempt, *, capture_id=None, payment_id=None):
    """Read the authoritative capture and its refunds from Easypay."""
    capture_id = capture_id or payment_attempt.provider_capture_id
    payment_id = payment_id or payment_attempt.provider_payment_id
    capture = client.get_capture(capture_id)
    _verify_refund_capture(capture, payment_attempt, capture_id=capture_id, payment_id=payment_id)
    if (
        capture.get("transaction_key") != payment_attempt.merchant_reference
        or (payment_id and capture.get("payment_id") != payment_id)
        or _money(capture.get("value")) != payment_attempt.amount_eur
    ):
        raise PaymentGatewayError("Easypay did not verify the capture identity and amount.")
    refunds = capture.get("refunds")
    if refunds is not None and not isinstance(refunds, list):
        raise PaymentGatewayUnavailable("Easypay returned an invalid list of capture refunds.")
    return str(capture.get("status") or "").lower(), refunds or []


def _active_capture_refund_amount(refunds):
    reserved = Decimal("0.00")
    seen = set()
    for refund in refunds:
        if not isinstance(refund, dict):
            raise PaymentGatewayUnavailable("Easypay returned an invalid capture refund.")
        status = str(refund.get("status") or "").lower()
        if status in {"failed", "failure", "error", "cancelled", "rejected"}:
            continue
        refund_id = _provider_id(refund.get("id"))
        amount = _money(refund.get("value"))
        if status not in {"pending", "waiting", "success"} or not amount or amount < 0:
            raise PaymentGatewayUnavailable("Easypay did not verify the capture refund amount.")
        if refund_id in seen:
            raise PaymentGatewayUnavailable("Easypay returned a duplicate capture refund.")
        seen.add(refund_id)
        reserved += amount
    return reserved


def recover_provider_refund_id(client, payment_attempt, reference, amount):
    capture = client.get_capture(payment_attempt.provider_capture_id)
    _verify_refund_capture(capture, payment_attempt)
    refunds = capture.get("refunds") or []
    if not isinstance(refunds, list):
        raise PaymentGatewayUnavailable("Easypay returned an invalid list of capture refunds.")
    matches = [
        refund
        for refund in refunds
        if isinstance(refund, dict) and refund.get("transaction_key") == reference
    ]
    if not matches:
        raise PaymentGatewayUnavailable(
            "Easypay has not identified the previously submitted refund."
        )
    if len(matches) != 1 or _money(matches[0].get("value")) != amount:
        raise PaymentGatewayError("The provider refunds require financial review.")
    return _provider_id(matches[0].get("id"))


def _submitted_refund_id(response):
    try:
        return _provider_id(response.get("id") if isinstance(response, dict) else None)
    except PaymentGatewayError:
        raise PaymentGatewayUnavailable("Easypay returned an incomplete refund response.") from None


def _mark_payment_paid(
    payment_attempt,
    *,
    method="",
    provider_payment_id="",
    provider_capture_id="",
    provider_transaction_id="",
):
    from discounts.services import PromotionUnavailable, consume_redemption
    from hotel.services.bookings import BookingValidationError, ensure_booking_capacity_available
    from hotel.services.payment_lifecycle import booking_sale_attempts
    from hotel.services.pricing import booking_purchase_reference, ensure_booking_promotion_is_held

    now = timezone.now()
    attempt_status_before_payment = payment_attempt.status
    payment_already_in_refund = payment_attempt.status in {
        PaymentStatus.REFUND_PENDING,
        PaymentStatus.REFUND_FAILED,
        PaymentStatus.REFUNDED,
        PaymentStatus.DISPUTED,
    }
    if not payment_already_in_refund:
        payment_attempt.status = PaymentStatus.PAID
    payment_attempt.payment_method = method or payment_attempt.payment_method
    payment_attempt.provider_payment_id = provider_payment_id or payment_attempt.provider_payment_id
    payment_attempt.provider_capture_id = provider_capture_id or payment_attempt.provider_capture_id
    payment_attempt.provider_transaction_id = (
        provider_transaction_id or payment_attempt.provider_transaction_id
    )
    payment_attempt.paid_at = payment_attempt.paid_at or now
    if not payment_already_in_refund:
        payment_attempt.last_error = ""
    payment_attempt.save(
        update_fields=(
            "status",
            "payment_method",
            "provider_payment_id",
            "provider_capture_id",
            "provider_transaction_id",
            "paid_at",
            "last_error",
            "updated_at",
        )
    )

    booking = payment_attempt.booking
    payment_was_confirmed_before_cancellation = BookingEvent.objects.filter(
        booking=booking,
        event_type=BookingEventType.PAYMENT_CONFIRMED,
        details__payment_attempt_id=payment_attempt.pk,
    ).exists()
    capacity_was_unavailable = BookingEvent.objects.filter(
        booking=booking,
        event_type=BookingEventType.PAYMENT_RECEIVED_WITHOUT_CAPACITY,
        details__payment_attempt_id=payment_attempt.pk,
    ).exists()
    promotion_was_unavailable = BookingEvent.objects.filter(
        booking=booking,
        event_type=BookingEventType.PAYMENT_RECEIVED_WITHOUT_PROMOTION,
        details__payment_attempt_id=payment_attempt.pk,
    ).exists()
    paid_by_another_attempt = booking_sale_attempts(booking).exclude(pk=payment_attempt.pk).exists()
    if payment_was_confirmed_before_cancellation:
        outcome = PAYMENT_CONFIRMED
        event_type = BookingEventType.PAYMENT_CONFIRMED
    elif capacity_was_unavailable:
        outcome = PAYMENT_WITHOUT_CAPACITY
        event_type = BookingEventType.PAYMENT_RECEIVED_WITHOUT_CAPACITY
    elif promotion_was_unavailable:
        outcome = PAYMENT_WITHOUT_PROMOTION
        event_type = BookingEventType.PAYMENT_RECEIVED_WITHOUT_PROMOTION
    elif paid_by_another_attempt:
        # A second capture is always a duplicate, even when the booking has
        # since been cancelled or its start date has passed. Treating it as a
        # new sale could create a credit note against the original receipt.
        outcome = DUPLICATE_PAYMENT
        event_type = BookingEventType.DUPLICATE_PAYMENT_RECEIVED
    elif booking.status == BookingStatus.CANCELLED:
        outcome = PAYMENT_AFTER_CANCELLATION
        event_type = BookingEventType.PAYMENT_RECEIVED_AFTER_CANCELLATION
    elif (
        attempt_status_before_payment == PaymentStatus.CANCELLED
        or booking.status == BookingStatus.COMPLIMENTARY
        or payment_attempt.amount_eur != booking.total_price_eur
    ):
        outcome = PAYMENT_AFTER_PRICE_CHANGE
        event_type = BookingEventType.PAYMENT_RECEIVED_AFTER_PRICE_CHANGE
    elif (
        booking.earliest_start_date is not None
        and booking.earliest_start_date < timezone.localdate()
    ):
        outcome = PAYMENT_AFTER_SERVICE_START
        event_type = BookingEventType.PAYMENT_RECEIVED_AFTER_SERVICE_START
    else:
        try:
            if booking.status != BookingStatus.PAID:
                ensure_booking_capacity_available(booking)
                ensure_booking_promotion_is_held(booking)
        except BookingValidationError:
            from discounts.services import release_redemption

            outcome = PAYMENT_WITHOUT_CAPACITY
            event_type = BookingEventType.PAYMENT_RECEIVED_WITHOUT_CAPACITY
            booking.status = BookingStatus.CANCELLED
            booking.document_status = BookingDocumentStatus.PENDING
            booking.save(update_fields=("status", "document_status", "updated_at"))
            release_redemption(booking_purchase_reference(booking))
            logger.error(
                "A hotel payment was captured after its accommodation became unavailable",
                extra={"booking_id": booking.pk, "payment_attempt_id": payment_attempt.pk},
            )
        except PromotionUnavailable:
            outcome = PAYMENT_WITHOUT_PROMOTION
            event_type = BookingEventType.PAYMENT_RECEIVED_WITHOUT_PROMOTION
            booking.status = BookingStatus.CANCELLED
            booking.document_status = BookingDocumentStatus.PENDING
            booking.save(update_fields=("status", "document_status", "updated_at"))
            logger.error(
                "A late hotel capture could not reuse its original promotion",
                extra={"booking_id": booking.pk, "payment_attempt_id": payment_attempt.pk},
            )
        else:
            outcome = PAYMENT_CONFIRMED
            event_type = BookingEventType.PAYMENT_CONFIRMED
            booking.status = BookingStatus.PAID
    if outcome == PAYMENT_CONFIRMED:
        consume_redemption(booking_purchase_reference(booking))
        booking.paid_at = booking.paid_at or now
        booking.confirmed_at = booking.confirmed_at or now
        if not booking.toconline_sale_document_id:
            booking.document_status = BookingDocumentStatus.PENDING
        booking.save(
            update_fields=(
                "status",
                "paid_at",
                "confirmed_at",
                "document_status",
                "updated_at",
            )
        )
    elif (
        outcome
        in {
            PAYMENT_AFTER_CANCELLATION,
            PAYMENT_AFTER_SERVICE_START,
            PAYMENT_WITHOUT_CAPACITY,
            PAYMENT_WITHOUT_PROMOTION,
        }
        and not booking.toconline_sale_document_id
        and booking.document_status == BookingDocumentStatus.NOT_REQUIRED
    ):
        booking.document_status = BookingDocumentStatus.PENDING
        booking.save(update_fields=("document_status", "updated_at"))
    if not BookingEvent.objects.filter(
        booking=booking,
        event_type=event_type,
        details__payment_attempt_id=payment_attempt.pk,
    ).exists():
        BookingEvent.objects.create(
            booking=booking,
            event_type=event_type,
            actor=booking.customer.user,
            details={
                "payment_attempt_id": payment_attempt.pk,
                "captured_amount_eur": str(payment_attempt.amount_eur),
                "current_booking_total_eur": str(booking.total_price_eur),
                "requires_fiscal_review": outcome
                in {
                    PAYMENT_AFTER_PRICE_CHANGE,
                    PAYMENT_AFTER_SERVICE_START,
                    PAYMENT_WITHOUT_CAPACITY,
                    PAYMENT_WITHOUT_PROMOTION,
                },
            },
        )
    payment_attempt.booking = booking
    return PaymentCompletion(booking=booking, outcome=outcome)


def _existing_payment_outcome(payment_attempt):
    from hotel.services.payment_lifecycle import booking_sale_attempts

    if outcome := _payment_email_outcome(payment_attempt):
        return outcome
    booking = payment_attempt.booking
    if BookingEvent.objects.filter(
        booking=booking,
        event_type=BookingEventType.PAYMENT_CONFIRMED,
        details__payment_attempt_id=payment_attempt.pk,
    ).exists():
        return PAYMENT_CONFIRMED
    if BookingEvent.objects.filter(
        booking=booking,
        event_type=BookingEventType.PAYMENT_RECEIVED_WITHOUT_CAPACITY,
        details__payment_attempt_id=payment_attempt.pk,
    ).exists():
        return PAYMENT_WITHOUT_CAPACITY
    if BookingEvent.objects.filter(
        booking=booking,
        event_type=BookingEventType.PAYMENT_RECEIVED_WITHOUT_PROMOTION,
        details__payment_attempt_id=payment_attempt.pk,
    ).exists():
        return PAYMENT_WITHOUT_PROMOTION
    if booking.status == BookingStatus.CANCELLED:
        return PAYMENT_AFTER_CANCELLATION
    if BookingEvent.objects.filter(
        booking=booking,
        event_type=BookingEventType.PAYMENT_RECEIVED_AFTER_PRICE_CHANGE,
        details__payment_attempt_id=payment_attempt.pk,
    ).exists():
        return PAYMENT_AFTER_PRICE_CHANGE
    if BookingEvent.objects.filter(
        booking=booking,
        event_type=BookingEventType.PAYMENT_RECEIVED_AFTER_SERVICE_START,
        details__payment_attempt_id=payment_attempt.pk,
    ).exists():
        return PAYMENT_AFTER_SERVICE_START
    if booking_sale_attempts(booking).exclude(pk=payment_attempt.pk).exists():
        return DUPLICATE_PAYMENT
    return PAYMENT_CONFIRMED


def due_booking_payment_completions(now):
    return BookingPaymentCompletion.objects.filter(completed_at__isnull=True).filter(
        Q(claimed_until__isnull=True) | Q(claimed_until__lte=now)
    )


@transaction.atomic
def _queue_booking_payment_completion(payment_attempt, outcome):
    work, created = BookingPaymentCompletion.objects.get_or_create(
        payment_attempt=payment_attempt, defaults={"outcome": outcome}
    )
    if created:
        queue_notification(payment_attempt, BOOKING_PAYMENT_EMAIL)
        if outcome == PAYMENT_WITHOUT_CAPACITY:
            queue_notification(payment_attempt, HOTEL_CAPACITY_EMAIL)
    return work


def process_booking_payment_completion(work_id, *, client=None):
    now = timezone.now()
    claim = now + timedelta(minutes=5)
    if (
        not due_booking_payment_completions(now)
        .filter(pk=work_id)
        .update(claimed_until=claim, updated_at=now)
    ):
        return False
    owned = BookingPaymentCompletion.objects.filter(pk=work_id, claimed_until=claim)
    try:
        work = owned.select_related("payment_attempt__booking").get()
        completed = _complete_payment_side_effects(
            PaymentCompletion(booking=work.payment_attempt.booking, outcome=work.outcome),
            work.payment_attempt,
            client=client,
        )
        if completed is False:
            return False
        finished_at = timezone.now()
        return bool(
            owned.update(completed_at=finished_at, claimed_until=None, updated_at=finished_at)
        )
    except Exception as exc:
        logger.warning(
            "Hotel payment completion will need retry",
            extra={"payment_attempt_id": work_id, "error_type": type(exc).__name__},
        )
        return False
    finally:
        owned.update(claimed_until=None, updated_at=timezone.now())


def _complete_payment_side_effects(completion, payment_attempt, *, client=None):
    if completion.outcome == PAYMENT_CONFIRMED:
        from activities.services.fulfilments import activate_confirmed_booking_fulfilments

        if completion.booking.status == BookingStatus.PAID:
            activate_confirmed_booking_fulfilments(completion.booking)
        document_completed = _issue_document_without_reverting_payment(completion.booking)
        _send_payment_confirmation(payment_attempt)
        return document_completed

    document_completed = True
    if completion.outcome in {
        PAYMENT_AFTER_CANCELLATION,
        PAYMENT_AFTER_SERVICE_START,
        PAYMENT_WITHOUT_CAPACITY,
        PAYMENT_WITHOUT_PROMOTION,
    }:
        document_completed = _issue_document_without_reverting_payment(completion.booking)

    _request_unexpected_payment_refund(payment_attempt, client=client)
    _send_unexpected_payment_notice(payment_attempt, outcome=completion.outcome)
    if completion.outcome == PAYMENT_WITHOUT_CAPACITY:
        _send_capacity_conflict_to_team(payment_attempt)
    return document_completed


def _request_unexpected_payment_refund(payment_attempt, *, client=None):
    if payment_attempt.events.filter(event_type="provider_refunded_capture").exists():
        return
    if payment_attempt.status == PaymentStatus.REFUND_FAILED and payment_attempt.last_error in {
        REFUND_REQUEST_REJECTED,
        REFUND_CAPTURE_REVIEW,
    }:
        return
    try:
        request_refund(payment_attempt, payment_attempt.amount_eur, client=client)
    except PaymentGatewayError:
        logger.exception(
            "Could not request an automatic refund for an unexpected payment",
            extra={
                "booking_id": payment_attempt.booking_id,
                "payment_attempt_id": payment_attempt.pk,
            },
        )
        payment_attempt.refresh_from_db(fields=("refund_reference", "status"))
        if (
            not payment_attempt.refund_reference
            and payment_attempt.status != PaymentStatus.DISPUTED
        ):
            raise


def refund_requires_booking_credit_note(payment_attempt):
    """Return whether this refund corrects the booking's recorded sale.

    Duplicate captures and obsolete-price captures never created a sale of
    their own. They must therefore never amend the booking's original receipt.
    """
    from hotel.services.payment_lifecycle import booking_sale_attempts

    if (
        payment_attempt.status != PaymentStatus.REFUNDED
        or payment_attempt.refund_amount_eur is None
    ):
        return False
    return booking_sale_attempts(payment_attempt.booking).filter(pk=payment_attempt.pk).exists()


def issue_confirmed_booking_credit_note(payment_attempt):
    """Issue the corrective fiscal document only after a confirmed refund.

    Duplicate payments have no sale document of their own, so refunding one
    must never create a credit note against the booking's original receipt.
    """
    from hotel.services.invoicing import issue_booking_credit_note

    payment_attempt = PaymentAttempt.objects.select_related("booking").get(pk=payment_attempt.pk)
    if not refund_requires_booking_credit_note(payment_attempt):
        return ""

    refund_percentage = payment_attempt.refund_amount_eur / payment_attempt.amount_eur
    try:
        return issue_booking_credit_note(payment_attempt.booking, refund_percentage)
    except Exception:
        logger.exception(
            "TOConline credit note failed after a confirmed refund",
            extra={
                "booking_id": payment_attempt.booking_id,
                "payment_attempt_id": payment_attempt.pk,
            },
        )
        return ""


def _verified_paid_payment(payment_attempt, payment, *, provider_payment_id, notified_payload=None):
    if not _provider_payment_is_paid(payment):
        raise PaymentGatewayError("Easypay has not confirmed this payment.")
    if notified_payload:
        notified_amount = _money(notified_payload.get("value"))
        if notified_amount is not None and notified_amount != payment_attempt.amount_eur:
            raise PaymentGatewayError("The notified amount does not match the booking total.")
        notified_currency = notified_payload.get("currency")
        if notified_currency not in (None, "", payment_attempt.currency):
            raise PaymentGatewayError("The notified currency does not match the booking.")

    captures = payment.get("captures") or []
    if not isinstance(captures, list) or any(not isinstance(capture, dict) for capture in captures):
        raise PaymentGatewayUnavailable("Easypay returned an invalid capture response.")
    successful_captures = [
        capture
        for capture in captures
        if str(capture.get("status") or "").lower() in ("success", "refunded")
    ]
    if len(successful_captures) != 1:
        raise PaymentGatewayError("Easypay did not return exactly one successful capture.")
    capture = successful_captures[0]
    capture_id = _provider_id(capture.get("id"))
    capture_amount = _money(capture.get("value"))
    if capture_amount is not None and capture_amount != payment_attempt.amount_eur:
        raise PaymentGatewayError("The capture amount does not match the booking total.")
    if capture.get("currency") not in (None, "", payment_attempt.currency):
        raise PaymentGatewayError("The capture currency does not match the booking.")
    if capture.get("transaction_key") not in (None, "", payment_attempt.merchant_reference):
        raise PaymentGatewayError("The capture reference does not match.")
    if capture.get("payment_id") not in (None, "", provider_payment_id):
        raise PaymentGatewayError("The capture payment id does not match.")

    transactions = payment.get("transactions") or []
    method = payment.get("method") or {}
    if (
        not isinstance(transactions, list)
        or any(not isinstance(item, dict) for item in transactions)
        or not isinstance(method, dict)
    ):
        raise PaymentGatewayUnavailable("Easypay returned an invalid payment response.")
    provider_transaction_id = str(transactions[0].get("id") or "") if transactions else ""
    notified_transaction = (notified_payload or {}).get("transaction") or {}
    return {
        "capture_id": capture_id,
        "capture_refunded": str(capture.get("status") or "").lower() == "refunded",
        "transaction_id": provider_transaction_id or notified_transaction.get("id") or "",
        "method": str(method.get("type") or "").upper(),
    }


def _provider_payment_is_paid(payment):
    if not isinstance(payment, dict):
        return False
    return str(payment.get("payment_status") or payment.get("status") or "").lower() == "paid"


def _verify_payment_identity(payment_attempt, payment, *, provider_payment_id):
    _verify_single_payment_identity(
        payment,
        provider_payment_id=provider_payment_id,
        reference=payment_attempt.merchant_reference,
        amount=payment_attempt.amount_eur,
        currency=payment_attempt.currency,
    )


def _verify_single_payment_identity(payment, *, provider_payment_id, reference, amount, currency):
    if not isinstance(payment, dict):
        raise PaymentGatewayUnavailable("Easypay returned an invalid payment response.")
    if payment.get("id") != provider_payment_id:
        raise PaymentGatewayError("The provider payment id does not match.")
    if payment.get("key") != reference:
        raise PaymentGatewayError("The payment reference does not match.")
    if _money(payment.get("value")) != amount:
        raise PaymentGatewayError("The payment amount does not match the purchase.")
    if payment.get("currency") != currency:
        raise PaymentGatewayError("The payment currency does not match the purchase.")


def _record_failed_payment_notification(payment_attempt, payload, *, fingerprint):
    """Acknowledge a verified provider failure without confirming the booking."""
    with transaction.atomic():
        locked_attempt = PaymentAttempt.objects.select_for_update().get(pk=payment_attempt.pk)
        PaymentEvent.objects.get_or_create(
            fingerprint=fingerprint,
            defaults={
                "payment_attempt": locked_attempt,
                "event_type": str(payload.get("type") or "capture"),
                "provider_event_id": str(payload.get("id") or ""),
                "provider_status": "failed",
            },
        )
        if locked_attempt.status == PaymentStatus.PENDING:
            locked_attempt.status = PaymentStatus.FAILED
            locked_attempt.last_error = _(
                "The payment was not completed. You can safely try again."
            )
            locked_attempt.save(update_fields=("status", "last_error", "updated_at"))
    return locked_attempt


def _process_chargeback_notification(
    payment_attempt,
    payload,
    *,
    fingerprint,
    client,
):
    """Block a disputed booking without rewriting its financial history."""
    from hotel.services.payment_lifecycle import booking_sale_attempts

    if not payment_attempt.provider_capture_id:
        raise PaymentGatewayError("The disputed payment has no provider capture id.")

    chargebacks = verified_chargebacks_for_capture(
        client,
        capture_id=payment_attempt.provider_capture_id,
        payment_id=payment_attempt.provider_payment_id,
        maximum_amount=payment_attempt.amount_eur,
    )
    chargeback_ids = [str(chargeback["id"]) for chargeback in chargebacks]
    total_amount = sum(
        (_money(chargeback.get("amount", chargeback.get("value"))) for chargeback in chargebacks),
        Decimal("0.00"),
    )

    with transaction.atomic():
        booking = Booking.objects.select_for_update().get(pk=payment_attempt.booking_id)
        locked_attempt = PaymentAttempt.objects.select_for_update().get(pk=payment_attempt.pk)
        _payment_event, created = PaymentEvent.objects.get_or_create(
            fingerprint=fingerprint,
            defaults={
                "payment_attempt": locked_attempt,
                "event_type": "chargeback",
                "provider_event_id": chargeback_ids[-1],
                "provider_status": str(payload.get("status") or "received"),
                "details": {
                    "chargeback_ids": chargeback_ids,
                    "amount_eur": str(total_amount),
                    "capture_id": locked_attempt.provider_capture_id,
                    "requires_fiscal_review": True,
                },
            },
        )
        if not created:
            return locked_attempt

        locked_attempt.status = PaymentStatus.DISPUTED
        locked_attempt.last_error = _(
            "The payment was disputed. Financial and fiscal review is required."
        )
        locked_attempt.save(update_fields=("status", "last_error", "updated_at"))

        if (
            booking.status == BookingStatus.PAID
            and booking_sale_attempts(booking).filter(pk=locked_attempt.pk).exists()
        ):
            booking.status = BookingStatus.PAYMENT_DISPUTED
            booking.save(update_fields=("status", "updated_at"))
        BookingEvent.objects.get_or_create(
            booking=booking,
            event_type=BookingEventType.PAYMENT_DISPUTED,
            details__payment_attempt_id=locked_attempt.pk,
            defaults={
                "details": {
                    "payment_attempt_id": locked_attempt.pk,
                    "chargeback_ids": chargeback_ids,
                    "amount_eur": str(total_amount),
                    "requires_fiscal_review": True,
                }
            },
        )
        locked_attempt.booking = booking
    return locked_attempt


def verified_chargebacks_for_capture(
    client,
    *,
    capture_id,
    payment_id,
    maximum_amount,
):
    """Fetch and validate chargebacks before trusting a webhook notification."""
    chargebacks = client.list_chargebacks(capture_id)
    if not chargebacks:
        raise PaymentGatewayError("Easypay has not confirmed this chargeback.")

    maximum_amount = _money(maximum_amount)
    verified = []
    total_amount = Decimal("0.00")
    for chargeback in chargebacks:
        if not isinstance(chargeback, dict) or not chargeback.get("id"):
            raise PaymentGatewayError("Easypay returned an invalid chargeback record.")
        capture = chargeback.get("capture") or {}
        if str(capture.get("id") or "") != str(capture_id):
            raise PaymentGatewayError("The chargeback capture does not match.")
        provider_payment_id = str(capture.get("payment_id") or "")
        if payment_id and provider_payment_id and provider_payment_id != str(payment_id):
            raise PaymentGatewayError("The chargeback payment does not match.")
        amount = _money(chargeback.get("amount", chargeback.get("value")))
        if amount is None or amount <= Decimal("0.00"):
            raise PaymentGatewayError("The chargeback amount is invalid.")
        total_amount += amount
        verified.append(chargeback)

    if maximum_amount is None or total_amount > maximum_amount:
        raise PaymentGatewayError("The chargeback amount exceeds the captured payment.")
    return tuple(verified)


def _issue_document_without_reverting_payment(booking):
    from hotel.services.invoicing import issue_booking_document

    try:
        issue_booking_document(booking)
    except Exception as exc:
        logger.warning(
            "TOConline document issuance failed after a confirmed payment",
            extra={"booking_id": booking.pk, "error_type": type(exc).__name__},
        )
        return False
    return True


BOOKING_PAYMENT_EMAIL = "payment_confirmation"
HOTEL_CAPACITY_EMAIL = "capacity_conflict_team"

_PAYMENT_EMAIL_OUTCOMES = {
    BookingEventType.PAYMENT_CONFIRMED: PAYMENT_CONFIRMED,
    BookingEventType.PAYMENT_RECEIVED_AFTER_CANCELLATION: PAYMENT_AFTER_CANCELLATION,
    BookingEventType.PAYMENT_RECEIVED_AFTER_PRICE_CHANGE: PAYMENT_AFTER_PRICE_CHANGE,
    BookingEventType.PAYMENT_RECEIVED_AFTER_SERVICE_START: PAYMENT_AFTER_SERVICE_START,
    BookingEventType.PAYMENT_RECEIVED_WITHOUT_CAPACITY: PAYMENT_WITHOUT_CAPACITY,
    BookingEventType.PAYMENT_RECEIVED_WITHOUT_PROMOTION: PAYMENT_WITHOUT_PROMOTION,
    BookingEventType.DUPLICATE_PAYMENT_RECEIVED: DUPLICATE_PAYMENT,
}


def _payment_email_outcome(payment_attempt):
    event = (
        payment_attempt.booking.events.filter(
            event_type__in=tuple(_PAYMENT_EMAIL_OUTCOMES),
            details__payment_attempt_id=payment_attempt.pk,
        )
        .order_by("pk")
        .values_list("event_type", flat=True)
        .first()
    )
    return _PAYMENT_EMAIL_OUTCOMES.get(event)


def _payment_email_record(payment_attempt):
    current = (
        PaymentAttempt.objects.select_related("booking__customer__user")
        .filter(
            pk=payment_attempt.pk,
            paid_at__isnull=False,
            provider_capture_id__gt="",
        )
        .first()
    )
    if current and current.status in {
        PaymentStatus.PAID,
        PaymentStatus.REFUND_PENDING,
        PaymentStatus.REFUND_FAILED,
        PaymentStatus.REFUNDED,
    }:
        return current
    return None


def _send_payment_confirmation(payment_attempt):
    return _deliver_booking_payment_email(payment_attempt, expected_outcome=PAYMENT_CONFIRMED)


def _send_unexpected_payment_notice(payment_attempt, *, outcome):
    return _deliver_booking_payment_email(payment_attempt, expected_outcome=outcome)


def retry_booking_payment_email(payment_attempt):
    return _deliver_booking_payment_email(payment_attempt, only_due=True)


def _deliver_booking_payment_email(payment_attempt, *, expected_outcome=None, only_due=False):
    from hotel.services.payment_lifecycle import booking_sale_attempts

    def send():
        current = _payment_email_record(payment_attempt)
        if current is None:
            return NotificationDisposition.DISCARD
        outcome = _payment_email_outcome(current)
        if outcome is None:
            return NotificationDisposition.DISCARD
        if expected_outcome is not None and outcome != expected_outcome:
            return NotificationDisposition.WAIT

        booking = current.booking
        if outcome == PAYMENT_CONFIRMED:
            if current.status != PaymentStatus.PAID or booking.status != BookingStatus.PAID:
                return NotificationDisposition.DISCARD
            if not booking_sale_attempts(booking).filter(pk=current.pk).exists():
                return NotificationDisposition.DISCARD
            if booking.latest_end_date and booking.latest_end_date <= timezone.localdate():
                return NotificationDisposition.DISCARD
            refunded = current.booking_refunds.filter(
                status=BookingRefundStatus.REFUNDED
            ).aggregate(
                total=Sum("amount_eur"),
            )["total"]
            if refunded is not None and refunded >= current.amount_eur:
                return NotificationDisposition.DISCARD

        user = booking.customer.user
        recipient = notification_recipient(user.email) if user.is_active else None
        if recipient is None:
            return NotificationDisposition.WAIT
        booking_url = (
            f"{settings.PUBLIC_BASE_URL}{reverse('hotel:booking_detail', args=(booking.pk,))}"
        )
        with override(notification_payment_language(current.payment_language)):
            if outcome == PAYMENT_CONFIRMED:
                subject = _email_subject(booking.pk)
                body = _(
                    "Hello %(name)s,\n\n"
                    "We received payment for booking #%(booking_id)s.\n"
                    "Booking details: %(booking_url)s\n\n"
                    "Thank you for choosing Olhó Cão."
                ) % {
                    "name": user.get_full_name() or user.username,
                    "booking_id": booking.pk,
                    "booking_url": booking_url,
                }
            else:
                subject, body = _unexpected_payment_email(
                    current, outcome=outcome, booking_url=booking_url
                )
            return send_mail(
                subject, body, settings.DEFAULT_FROM_EMAIL, [recipient], using="default"
            )

    try:
        return deliver_notification(
            payment_attempt,
            BOOKING_PAYMENT_EMAIL,
            send,
            sent_at_field="confirmation_sent_at",
            only_due=only_due,
        )
    except Exception as exc:
        logger.warning(
            "Could not send booking payment notification",
            extra={"payment_attempt_id": payment_attempt.pk, "error_type": type(exc).__name__},
        )
        return False


def _unexpected_payment_email(payment_attempt, *, outcome, booking_url):
    booking = payment_attempt.booking
    user = booking.customer.user
    if outcome == PAYMENT_AFTER_CANCELLATION:
        subject = _("Payment received after cancellation of booking #%(booking_id)s") % {
            "booking_id": booking.pk,
        }
        explanation = _("We received a payment after this booking had already been cancelled.")
    elif outcome == PAYMENT_AFTER_PRICE_CHANGE:
        subject = _("Obsolete payment detected for booking #%(booking_id)s") % {
            "booking_id": booking.pk,
        }
        explanation = _(
            "We received payment through an old link after the booking price changed. "
            "The booking was not charged again at the new price."
        )
    elif outcome == PAYMENT_AFTER_SERVICE_START:
        subject = _("Late payment detected for booking #%(booking_id)s") % {
            "booking_id": booking.pk,
        }
        explanation = _(
            "We received payment after the booking start date had passed, so the "
            "booking was not confirmed."
        )
    elif outcome == PAYMENT_WITHOUT_CAPACITY:
        subject = _("Accommodation unavailable for booking #%(booking_id)s") % {
            "booking_id": booking.pk,
        }
        explanation = _(
            "Payment arrived after the accommodation became unavailable. "
            "The booking was cancelled and the stay will not go ahead."
        )
    elif outcome == PAYMENT_WITHOUT_PROMOTION:
        subject = _("Discount no longer available for booking #%(booking_id)s") % {
            "booking_id": booking.pk,
        }
        explanation = _(
            "Payment arrived after the original discount became unavailable. "
            "The booking was cancelled. Start a new booking to review the current price."
        )
    else:
        subject = _("Duplicate payment detected for booking #%(booking_id)s") % {
            "booking_id": booking.pk,
        }
        explanation = _("We detected an additional payment for a booking already paid.")

    if payment_attempt.status == PaymentStatus.REFUNDED:
        refund_message = _("The refund was confirmed.")
    elif payment_attempt.status == PaymentStatus.REFUND_PENDING:
        refund_message = _(
            "The automatic refund was requested. It may take a few business days to appear."
        )
    else:
        refund_message = _(
            "The automatic refund could not be requested immediately. "
            "Our team has been alerted and will resolve it."
        )
    body = _(
        "Hello %(name)s,\n\n%(explanation)s\n%(refund_message)s\n\nBooking details: %(booking_url)s"
    ) % {
        "name": user.get_full_name() or user.username,
        "explanation": explanation,
        "refund_message": refund_message,
        "booking_url": booking_url,
    }
    return subject, body


def _send_capacity_conflict_to_team(payment_attempt, *, only_due=False):
    def send():
        current = _payment_email_record(payment_attempt)
        if current is None or _payment_email_outcome(current) != PAYMENT_WITHOUT_CAPACITY:
            return NotificationDisposition.DISCARD
        recipient = notification_recipient(settings.SUPPORT_EMAIL)
        if recipient is None:
            return NotificationDisposition.WAIT
        booking = current.booking
        booking_url = (
            f"{settings.PUBLIC_BASE_URL}{reverse('hotel:booking_detail', args=(booking.pk,))}"
        )
        with override(default_payment_language()):
            return send_mail(
                _("Payment received without accommodation for booking #%(booking_id)s")
                % {"booking_id": booking.pk},
                _(
                    "A payment arrived after accommodation became unavailable. "
                    "The booking was cancelled. Check the refund and fiscal documents "
                    "in the booking: %(booking_url)s"
                )
                % {"booking_url": booking_url},
                settings.DEFAULT_FROM_EMAIL,
                [recipient],
                using="default",
            )

    try:
        return deliver_notification(payment_attempt, HOTEL_CAPACITY_EMAIL, send, only_due=only_due)
    except Exception as exc:
        logger.warning(
            "Could not alert staff to a hotel payment captured without capacity",
            extra={"payment_attempt_id": payment_attempt.pk, "error_type": type(exc).__name__},
        )
        return False


def _email_subject(booking_id):
    return _("Your booking #%(booking_id)s is confirmed!") % {
        "booking_id": booking_id,
    }


def _notification_fingerprint(payload):
    canonical_payload = {
        "id": payload.get("id"),
        "key": payload.get("key"),
        "type": payload.get("type"),
        "status": payload.get("status"),
        "date": payload.get("date"),
        "transaction_id": (payload.get("transaction") or {}).get("id"),
    }
    serialized = json.dumps(canonical_payload, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(serialized.encode("utf-8")).hexdigest()


def validate_payment_notification(payload):
    if not isinstance(payload, dict):
        raise PaymentGatewayError("The payment notification must be a JSON object.")
    transaction_data = payload.get("transaction")
    if transaction_data is not None and not isinstance(transaction_data, dict):
        raise PaymentGatewayError("The payment notification transaction must be an object.")
    for data, limits in (
        (payload, {"id": 100, "key": 100, "type": 50, "status": 50}),
        (transaction_data or {}, {"id": 100, "type": 50}),
    ):
        for field, limit in limits.items():
            value = data.get(field)
            if value is not None and (not isinstance(value, str) or len(value) > limit):
                raise PaymentGatewayError("The payment notification contains an invalid field.")


def _provider_id(value):
    if not isinstance(value, str) or re.fullmatch(r"[a-zA-Z0-9_-]{1,100}", value) is None:
        raise PaymentGatewayError("Easypay provided an invalid resource id.")
    return value


def _payment_link_result_id(value):
    try:
        return _provider_id(value)
    except PaymentGatewayError:
        raise PaymentGatewayUnavailable(
            _("Easypay created an incomplete payment link response.")
        ) from None


def _provider_idempotency_key(*parts):
    value = "-".join(str(part) for part in parts if part not in (None, ""))
    if len(value) <= 50:
        return value
    return hashlib.sha256(value.encode("utf-8")).hexdigest()[:50]


def _money(value):
    if value in (None, ""):
        return None
    try:
        amount = Decimal(str(value))
        rounded = amount.quantize(Decimal("0.01"))
        if not amount.is_finite() or amount != rounded:
            raise InvalidOperation
        return rounded
    except (InvalidOperation, TypeError) as exc:
        raise PaymentGatewayError("The payment amount is invalid.") from exc
