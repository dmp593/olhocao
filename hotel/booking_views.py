import base64
import binascii
import hmac
import json
import logging
import re
from collections.abc import Mapping
from decimal import Decimal
from urllib.parse import urlencode, urlsplit
from uuid import NAMESPACE_URL, UUID, uuid4, uuid5

from django.conf import settings
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.contrib.auth.mixins import LoginRequiredMixin
from django.core.paginator import Paginator
from django.db import DatabaseError
from django.db.models import Max, prefetch_related_objects
from django.http import Http404, HttpResponse, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.utils.crypto import salted_hmac
from django.utils.decorators import method_decorator
from django.utils.html import format_html
from django.utils.http import url_has_allowed_host_and_scheme
from django.utils.translation import gettext_lazy as _
from django.views.decorators.csrf import csrf_exempt
from django.views.generic import DetailView, FormView, TemplateView, View

from accounts.models import CustomerProfile
from discounts.models import Promotion
from discounts.services import PromotionUnavailable
from olhocao.integrations.toconline import toconline_gateway
from olhocao.views import fiscal_document_pdf_response, fiscal_document_pdf_unavailable
from pets.models import Pet

from . import forms, models
from .customer_bookings import customer_booking_payment, with_customer_booking_payment
from .services.billing_identity import (
    billing_correction_needed,
    billing_details_for_review,
    snapshot_billing_customer,
)
from .services.bookings import (
    BookingCapacityUnavailable,
    BookingOfferUnavailable,
    BookingValidationError,
    available_extras,
    available_stays,
    booking_promotion_service_dates,
    build_booking_review,
    cancel_booking,
    create_booking,
    ensure_pets_have_no_overlapping_stays,
    ensure_stay_capacity_available,
    quote_booking_cancellation,
    reschedule_booking,
)
from .services.checkout_prices import (
    booking_checkout_total_error,
    booking_currency_error,
)
from .services.checkout_review import (
    booking_cancellation_revision,
    booking_payment_revision,
    booking_reschedule_revision,
    booking_review_revision,
    valid_checkout_revision,
)
from .services.invoicing import (
    booking_legacy_credit_reference,
    booking_refund_reference,
    booking_sale_identity,
    credit_identity,
    legacy_refund_amount,
    mark_credit_notes_awaiting_verification,
)
from .services.payment_lifecycle import (
    booking_capture_requires_review,
    booking_sale_attempts,
    booking_sale_requires_review,
    payment_attempts_for_verification,
)
from .services.payments import (
    PaymentGatewayError,
    PaymentGatewayUnavailable,
    create_payment_attempt,
    send_booking_payment_link_email,
    verify_booking_payment_if_due,
)
from .services.pricing import (
    BookingPriceChangeError,
    preview_booking_promotion,
    set_booking_final_price,
)
from .services.refunds import (
    REFUND_RETRY_REVIEW,
    REFUND_RETRY_UNCERTAIN,
    booking_refund_retry_review,
    reconcile_booking_refund,
    refundable_booking_balance,
    request_booking_refund,
    retry_booking_refund_request,
    retry_failed_booking_refund,
    sign_booking_refund_retry_review,
)
from .services.webhooks import receive_easypay_webhook

logger = logging.getLogger(__name__)
MAX_EASYPAY_WEBHOOK_BYTES = 64 * 1024


def get_booking_customer(request):
    if request.user.is_staff:
        customer_id = request.session.get("assisted_customer_id")
        if not customer_id:
            return None
        customer = (
            CustomerProfile.objects.select_related("user")
            .filter(pk=customer_id, user__is_active=True, user__is_staff=False)
            .first()
        )
        if customer is None:
            request.session.pop("assisted_customer_id", None)
        return customer
    return getattr(request.user, "customer_profile", None)


def get_owned_booking(request, **lookup):
    if not request.user.is_staff:
        customer = get_booking_customer(request)
        if customer is None:
            raise Http404(_("Customer profile not found."))
        lookup["customer"] = customer
    return get_object_or_404(models.Booking, **lookup)


def _active_booking_draft(request, customer):
    draft = request.session.get("booking_data")
    if not draft or customer is None or draft.get("customer_id") not in (None, customer.pk):
        raise Http404(_("Booking Session Expired"))
    return draft


def _booking_intent_consumed(token):
    if not token:
        return False
    try:
        intent = UUID(str(token))
    except (ValueError, TypeError, AttributeError):
        return True
    return models.Booking.objects.filter(intent_token=intent).exists()


def _booking_draft_revision(draft):
    value = json.dumps(draft, sort_keys=True, separators=(",", ":"))
    return salted_hmac("hotel.booking.draft", value, algorithm="sha256").hexdigest()


def _booking_draft_token(request, draft):
    if draft.get("intent_token"):
        return UUID(draft["intent_token"])
    # Pre-existing drafts need a stable identity across workers without a session write.
    return uuid5(
        NAMESPACE_URL,
        f"hotel-booking:{request.session.session_key}:{_booking_draft_revision(draft)}",
    )


def _is_promotion_code(value):
    return re.fullmatch(r"[A-Za-z0-9_-]{1,40}", value) is not None


def _redirect_to_booking_review(promotion_code=""):
    url = reverse("hotel:booking_review")
    if not promotion_code:
        return redirect(url)

    canonical_code = None
    if _is_promotion_code(promotion_code):
        canonical_code = (
            Promotion.objects.filter(code__iexact=promotion_code)
            .values_list("code", flat=True)
            .first()
        )
    # Keep a rejection visible without copying unsolicited form values to the URL.
    params = {"invalid_promotion": "1"}
    if canonical_code and _is_promotion_code(canonical_code):
        params = {"promotion_code": canonical_code}
    return redirect(f"{url}?{urlencode(params)}")


class BookingStayListView(LoginRequiredMixin, FormView):
    template_name = "hotel/booking_stay_list.html"
    form_class = forms.BookingStayForm

    def dispatch(self, request, *args, **kwargs):
        if not request.user.is_authenticated:
            return self.handle_no_permission()
        if get_booking_customer(request) is None:
            if request.user.is_staff:
                messages.info(request, _("Select a customer before starting an assisted booking."))
                return redirect("backoffice:users_list")
            messages.error(
                request,
                _("Your customer profile is incomplete. Please contact support."),
            )
            return redirect("frontoffice:home")
        return super().dispatch(request, *args, **kwargs)

    def get_pets(self):
        return Pet.objects.select_related("species").filter(
            owner=get_booking_customer(self.request),
            deleted_at__isnull=True,
        )

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context.update(
            {
                "stays": available_stays(),
                "pets": self.get_pets(),
                "today": timezone.localdate(),
            }
        )
        if not context["pets"]:
            selected_id = forms.parse_offer_id(str(context["form"]["offer_id"].value() or ""))
            selected = (
                context["stays"].filter(pk=selected_id).first()
                if selected_id and self.request.GET.get("choose") != "1"
                else None
            )
            context["selected_stay"] = selected
            context["no_pet_stays"] = (selected,) if selected else context["stays"]
        return context

    def get_initial(self):
        initial = super().get_initial()
        customer = get_booking_customer(self.request)
        draft = self.request.session.get("booking_data", {})
        if (
            self.request.method == "GET"
            and draft.get("customer_id") == customer.pk
            and _booking_intent_consumed(draft.get("intent_token"))
        ):
            self.request.session.pop("booking_data", None)
            draft = {}
        if draft.get("customer_id") == customer.pk:
            initial.update(
                {
                    key: draft[key]
                    for key in ("offer_id", "pet_ids", "start_date", "end_date", "intent_token")
                    if key in draft
                }
            )
            allowed_pets = {str(pet.pk) for pet in self.get_pets()}
            initial["pet_ids"] = [
                str(pk) for pk in initial.get("pet_ids", ()) if str(pk) in allowed_pets
            ]
        offer_id = forms.parse_offer_id(self.request.GET.get("offer", ""))
        if offer_id and available_stays().filter(pk=offer_id).exists():
            offer_id = str(offer_id)
            if str(initial.get("offer_id", "")) != offer_id:
                initial = {}
            initial["offer_id"] = offer_id
        return initial

    def get_form_kwargs(self):
        kwargs = super().get_form_kwargs()
        kwargs["pets"] = self.get_pets()
        kwargs["stays"] = available_stays()
        return kwargs

    def form_valid(self, form):
        intent_token = form.cleaned_data.get("intent_token") or uuid4()
        if _booking_intent_consumed(intent_token):
            form.add_error(
                None,
                _("This booking was already created. Start a new booking to choose new dates."),
            )
            form.intent_consumed = True
            return self.form_invalid(form)
        try:
            ensure_pets_have_no_overlapping_stays(
                (pet_id, form.cleaned_data["start_date"], form.cleaned_data["end_date"])
                for pet_id in form.cleaned_data["pet_ids"]
            )
        except BookingValidationError as exc:
            form.add_error(None, str(exc))
            return self.form_invalid(form)
        stay = form.selected_stay
        requested_dogs = len(form.cleaned_data["pet_ids"])
        if stay.effective_capacity and requested_dogs > stay.effective_capacity:
            form.add_error(
                None,
                _(
                    "This accommodation cannot hold all selected dogs. "
                    "Choose another accommodation or select fewer dogs."
                ),
            )
            return self.form_invalid(form)
        try:
            ensure_stay_capacity_available(
                stay,
                start_date=form.cleaned_data["start_date"],
                end_date=form.cleaned_data["end_date"],
                requested_dogs=requested_dogs,
            )
        except BookingValidationError as exc:
            form.add_error(None, f"{exc} {_('Choose different dates or accommodation.')}")
            return self.form_invalid(form)
        booking_data = {
            "offer_id": form.cleaned_data["offer_id"],
            "pet_ids": form.cleaned_data["pet_ids"],
            "start_date": form.cleaned_data["start_date"].isoformat(),
            "end_date": form.cleaned_data["end_date"].isoformat(),
            "customer_id": get_booking_customer(self.request).pk,
            "intent_token": str(intent_token),
        }
        previous = self.request.session.get("booking_data", {})
        if (
            previous.get("customer_id") == booking_data["customer_id"]
            and previous.get("intent_token") == booking_data["intent_token"]
        ):
            services = {str(service.pk): service for service in available_extras(stay)}
            pets = {
                str(pet.pk): pet
                for pet in self.get_pets()
                if str(pet.pk) in booking_data["pet_ids"]
            }
            duration = (form.cleaned_data["end_date"] - form.cleaned_data["start_date"]).days
            preserved = {}
            for pet_id, selections in previous.get("pets_services", {}).items():
                if pet_id not in pets or not isinstance(selections, dict):
                    continue
                for service_id, selection in selections.items():
                    if service_id not in services or not isinstance(selection, dict):
                        continue
                    prefix = forms.PetServiceForm.field_prefix(pet_id, service_id)
                    candidate = forms.PetServiceForm(
                        data={
                            f"{prefix}-quantity": selection.get("quantity"),
                            f"{prefix}-schedule": selection.get("schedule_preference"),
                            f"{prefix}-date": selection.get("preferred_date"),
                            f"{prefix}-time": selection.get("preferred_time"),
                        },
                        pets=[pets[pet_id]],
                        services=[services[service_id]],
                        duration=duration,
                        start_date=form.cleaned_data["start_date"],
                        end_date=form.cleaned_data["end_date"],
                    )
                    if candidate.is_valid():
                        preserved.setdefault(pet_id, {}).update(
                            candidate.selected_services().get(pet_id, {})
                        )
            if preserved:
                booking_data["pets_services"] = preserved
        self.request.session["booking_data"] = booking_data
        return redirect("hotel:booking_services")


class BookingStayServiceListView(LoginRequiredMixin, FormView):
    template_name = "hotel/booking_stay_service_list.html"
    form_class = forms.PetServiceForm

    def dispatch(self, request, *args, **kwargs):
        try:
            return super().dispatch(request, *args, **kwargs)
        except BookingOfferUnavailable:
            messages.warning(
                request, _("This accommodation is no longer available. Please choose another.")
            )
            return redirect("hotel:booking_stay")
        except BookingValidationError as exc:
            messages.warning(request, str(exc))
            return redirect("hotel:booking_stay")

    def get_review(self):
        customer = get_booking_customer(self.request)
        booking_data = _active_booking_draft(self.request, customer)
        return build_booking_review(customer, booking_data)

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        review = self.get_review()
        context.update(
            {
                "services": available_extras(review.stay),
                "pets": review.pets,
                "start_date": review.start_date,
                "end_date": review.end_date,
                "duration": review.duration,
            }
        )
        return context

    def get_form_kwargs(self):
        kwargs = super().get_form_kwargs()
        review = self.get_review()
        booking_data = self.request.session["booking_data"]
        kwargs["initial"]["intent_token"] = _booking_draft_token(self.request, booking_data)
        for pet in review.pets:
            selections = booking_data.get("pets_services", {}).get(str(pet.pk), {})
            for service in available_extras(review.stay):
                selection = selections.get(str(service.pk))
                if not selection:
                    continue
                prefix = forms.PetServiceForm.field_prefix(pet.pk, service.pk)
                for field, key in (
                    ("quantity", "quantity"),
                    ("schedule", "schedule_preference"),
                    ("date", "preferred_date"),
                    ("time", "preferred_time"),
                ):
                    kwargs["initial"][f"{prefix}-{field}"] = selection.get(key)
        kwargs.update(
            {
                "pets": review.pets,
                "services": available_extras(review.stay),
                "duration": review.duration,
                "start_date": review.start_date,
                "end_date": review.end_date,
            }
        )
        return kwargs

    def form_valid(self, form):
        customer = get_booking_customer(self.request)
        booking_data = _active_booking_draft(self.request, customer)
        token = _booking_draft_token(self.request, booking_data)
        submitted_token = form.cleaned_data["intent_token"]
        legacy = not booking_data.get("intent_token") and submitted_token is None
        if submitted_token != token and not legacy:
            messages.error(self.request, _("This booking form has expired."))
            return redirect("hotel:booking_stay")
        if any(
            field.startswith("pet-")
            and field.endswith("-quantity")
            and field not in form.fields
            and value not in ("", "0")
            for field, value in self.request.POST.items()
        ):
            form.add_error(None, _("One or more selected services are unavailable."))
            return self.form_invalid(form)
        booking_data["pets_services"] = form.selected_services()
        booking_data["intent_token"] = str(token)
        booking_data["customer_id"] = customer.pk
        self.request.session["booking_data"] = booking_data
        if self.request.POST.get("action") == "back":
            return redirect("hotel:booking_stay")
        return redirect("hotel:booking_review")


class BookingReviewView(LoginRequiredMixin, TemplateView):
    template_name = "hotel/booking_review.html"

    def get(self, request, *args, **kwargs):
        try:
            return super().get(request, *args, **kwargs)
        except BookingValidationError:
            messages.warning(
                request,
                _(
                    "A booking choice is no longer available or is invalid. "
                    "Review your selection and try again."
                ),
            )
            return redirect("hotel:booking_stay")

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        customer = get_booking_customer(self.request)
        booking_data = _active_booking_draft(self.request, customer)

        review = build_booking_review(customer, booking_data)

        promotion_code = self.request.GET.get("promotion_code", "").strip()
        promotion_quote = None
        promotion_error = ""
        if promotion_code:
            if _is_promotion_code(promotion_code):
                try:
                    promotion_quote = preview_booking_promotion(
                        review, customer=customer, code=promotion_code
                    )
                    promotion_code = promotion_quote.promotion.code
                except PromotionUnavailable as exc:
                    promotion_error = str(exc)
                else:
                    if not _is_promotion_code(promotion_code):
                        promotion_quote = None
                        promotion_code = ""
                        promotion_error = _("This promotion code is not valid.")
            else:
                promotion_code = ""
                promotion_error = _("This promotion code is not valid.")
        elif self.request.GET.get("invalid_promotion") == "1":
            promotion_error = _("This promotion code is not valid.")

        promotion_form = forms.PromotionCodeForm(initial={"promotion_code": promotion_code})
        if promotion_error:
            promotion_form.fields["promotion_code"].widget.attrs.update(
                {"aria-invalid": "true", "aria-describedby": "promotion-code-error"}
            )

        draft_revision = _booking_draft_revision(booking_data)
        billing_snapshot = snapshot_billing_customer(customer.pk)
        review_revision = (
            ""
            if promotion_error
            else booking_review_revision(review, promotion_quote, billing=billing_snapshot)
        )
        amount_due = (
            promotion_quote.total_amount_eur if promotion_quote else review.pricing["grand_total"]
        )
        complimentary = bool(
            promotion_quote and promotion_quote.discount_amount_eur > 0 and amount_due == 0
        )
        checkout_price_error = (
            ""
            if self.request.user.is_staff
            else booking_checkout_total_error(amount_due, complimentary=complimentary)
        )
        context.update(
            {
                "booking_data": booking_data,
                "intent_token": _booking_draft_token(self.request, booking_data),
                "draft_revision": draft_revision,
                "review_revision": review_revision,
                "billing_details": billing_details_for_review(billing_snapshot),
                "billing_correction": (
                    billing_correction_needed(customer, self.request.user)
                    if amount_due > 0 and not self.request.user.is_staff
                    else None
                ),
                "stay": review.stay,
                "pets": review.pets,
                "pets_services": review.pets_services,
                "pricing": review.pricing,
                "refund_policy_percentage": (
                    (Decimal(str(settings.HOTEL_REFUND_PERCENTAGE)) * 100).normalize()
                    if amount_due > 0
                    else None
                ),
                "start_date": review.start_date,
                "end_date": review.end_date,
                "duration": review.duration,
                "is_assisted_booking": (
                    self.request.user.is_staff
                    and self.request.session.get("assisted_customer_id") is not None
                ),
                "promotion_form": promotion_form,
                "promotion_code": promotion_code if promotion_quote else "",
                "promotion_quote": promotion_quote,
                "promotion_error": promotion_error,
                "checkout_price_error": checkout_price_error,
                "complimentary": complimentary,
            }
        )
        return context


class BookingConfirmView(LoginRequiredMixin, FormView):
    form_class = forms.BookingPaymentForm

    def get(self, request, *args, **kwargs):
        return redirect("hotel:booking_review")

    def form_invalid(self, form):
        messages.error(
            self.request, _("Review the booking details and accept the terms to continue.")
        )
        promotion_code = form.cleaned_data.get("promotion_code", "")
        if not promotion_code:
            return redirect("hotel:booking_review")
        try:
            booking_data = _active_booking_draft(self.request, get_booking_customer(self.request))
        except Http404:
            return redirect("hotel:booking_review")
        if form.cleaned_data.get("intent_token") == _booking_draft_token(
            self.request, booking_data
        ) and hmac.compare_digest(
            form.cleaned_data.get("draft_revision", ""), _booking_draft_revision(booking_data)
        ):
            return _redirect_to_booking_review(promotion_code)
        return redirect("hotel:booking_review")

    def form_valid(self, form):
        request = self.request
        customer = get_booking_customer(request)
        submitted_token = form.cleaned_data["intent_token"]
        if submitted_token is not None:
            bookings = models.Booking.objects.filter(
                intent_token=submitted_token, created_by=request.user
            )
            if not request.user.is_staff:
                bookings = bookings.filter(customer=customer)
            existing = bookings.first()
            if existing is not None:
                return self._finish_booking(existing, start_payment=False)

        if customer is None and request.user.is_staff:
            messages.error(request, _("The assisted customer is no longer available."))
            return redirect("backoffice:users_list")
        booking_data = _active_booking_draft(request, customer)
        token = _booking_draft_token(request, booking_data)
        legacy = not booking_data.get("intent_token") and submitted_token is None
        if not legacy and (
            submitted_token != token
            or not hmac.compare_digest(
                form.cleaned_data["draft_revision"], _booking_draft_revision(booking_data)
            )
        ):
            messages.error(request, _("This booking form has expired. Review your selection."))
            return redirect("hotel:booking_review")

        existing = None
        if booking_data.get("id") and not booking_data.get("intent_token"):
            existing = models.Booking.objects.filter(
                pk=booking_data["id"], customer=customer
            ).first()
        if existing is not None:
            return self._finish_booking(existing, start_payment=False)

        promotion_code = form.cleaned_data["promotion_code"]
        reviewed_revision = form.cleaned_data["review_revision"]
        if not reviewed_revision:
            messages.error(request, _("Review the current price and terms before continuing."))
            return _redirect_to_booking_review(promotion_code)
        if promotion_code and not _is_promotion_code(promotion_code):
            return _redirect_to_booking_review(promotion_code)
        try:
            booking = create_booking(
                customer,
                booking_data,
                notes=form.cleaned_data.get("special_requests", ""),
                actor=request.user,
                promotion_code=promotion_code,
                intent_token=token,
                reviewed_revision=reviewed_revision,
            )
        except BookingCapacityUnavailable as exc:
            messages.error(
                request,
                format_html(
                    '{} <a class="font-bold underline" href="{}">{}</a>',
                    str(exc),
                    reverse("hotel:booking_stay"),
                    _("Change accommodation or dates"),
                ),
            )
            return _redirect_to_booking_review(promotion_code)
        except (BookingValidationError, PromotionUnavailable) as exc:
            messages.error(request, str(exc))
            return _redirect_to_booking_review(promotion_code)
        return self._finish_booking(booking)

    def _finish_booking(self, booking, *, start_payment=True):
        request = self.request
        if request.user.is_staff:
            draft = request.session.get("booking_data") or {}
            if request.session.get("assisted_customer_id") == booking.customer_id and draft.get(
                "intent_token"
            ) in (None, str(booking.intent_token)):
                request.session.pop("assisted_customer_id", None)
                request.session.pop("booking_data", None)
                if booking.status == models.BookingStatus.COMPLIMENTARY:
                    messages.success(
                        request, _("The complimentary booking was created and confirmed.")
                    )
                elif booking.status == models.BookingStatus.PENDING:
                    messages.success(
                        request,
                        _(
                            "The booking was created. Review its final price, then send "
                            "the payment link to the customer."
                        ),
                    )
            return redirect("hotel:booking_detail", pk=booking.pk)
        if booking.status in {models.BookingStatus.PAID, models.BookingStatus.COMPLIMENTARY}:
            return redirect("hotel:booking_success", booking_id=booking.pk)
        if booking.status != models.BookingStatus.PENDING:
            return redirect("hotel:booking_detail", pk=booking.pk)
        if not start_payment:
            return redirect("hotel:booking_retry", booking_id=booking.pk)

        try:
            payment = create_payment_attempt(
                booking,
                notify_customer=True,
                reviewed_revision=getattr(booking, "reviewed_payment_revision", None),
            )
        except PaymentGatewayError as exc:
            messages.error(request, str(exc))
            return redirect("hotel:booking_retry", booking_id=booking.pk)

        if payment.status == models.PaymentStatus.PAID:
            booking.refresh_from_db(fields=("status",))
            if booking.status == models.BookingStatus.PAID:
                return redirect("hotel:booking_success", booking_id=booking.pk)
            return redirect("hotel:booking_detail", pk=booking.pk)
        if not payment.can_be_paid:
            return redirect("hotel:booking_retry", booking_id=booking.pk)
        return redirect(payment.payment_url)


class BookingPaymentVerifyView(LoginRequiredMixin, View):
    def get(self, request, booking_id):
        booking = get_owned_booking(request, id=booking_id)
        return self._destination(booking)

    def post(self, request, booking_id):
        booking = get_owned_booking(request, id=booking_id)
        if booking_capture_requires_review(booking):
            return redirect("hotel:booking_detail", pk=booking.pk)
        try:
            checked = verify_booking_payment_if_due(booking)
        except PaymentGatewayError:
            logger.warning(
                "Could not verify a booking payment requested by the user",
                extra={"booking_id": booking.pk},
            )
            messages.warning(
                request, _("We could not verify the payment right now. Please try again shortly.")
            )
        else:
            if checked is True:
                messages.success(request, _("Payment status checked."))
            elif checked is False:
                messages.info(
                    request, _("The payment was checked recently. Please try again in a minute.")
                )
        booking.refresh_from_db(fields=("status",))
        return self._destination(booking)

    @staticmethod
    def _destination(booking):
        if booking.status in {models.BookingStatus.PAID, models.BookingStatus.COMPLIMENTARY}:
            return redirect("hotel:booking_success", booking_id=booking.pk)
        if booking.status != models.BookingStatus.PENDING or booking_capture_requires_review(
            booking
        ):
            return redirect("hotel:booking_detail", pk=booking.pk)
        return redirect("hotel:booking_retry", booking_id=booking.pk)


@method_decorator(csrf_exempt, name="dispatch")
class EasypayWebhookView(View):
    def post(self, request):
        if not valid_easypay_webhook_authorization(request):
            return HttpResponse(status=401)

        content_length = request.META.get("CONTENT_LENGTH")
        try:
            declared_size = int(content_length) if content_length else 0
        except (TypeError, ValueError):
            return JsonResponse({"error": "invalid content length"}, status=400)
        if declared_size < 0:
            return JsonResponse({"error": "invalid content length"}, status=400)
        if declared_size > MAX_EASYPAY_WEBHOOK_BYTES:
            return JsonResponse({"error": "payload too large"}, status=413)

        try:
            body = request.body
            if len(body) > MAX_EASYPAY_WEBHOOK_BYTES:
                return JsonResponse({"error": "payload too large"}, status=413)
            payload = json.loads(body.decode("utf-8"))
            if not isinstance(payload, Mapping):
                return JsonResponse({"error": "JSON object required"}, status=400)
            receive_easypay_webhook(payload)
        except (UnicodeDecodeError, json.JSONDecodeError):
            return JsonResponse({"error": "invalid JSON"}, status=400)
        except PaymentGatewayUnavailable:
            logger.warning("Easypay webhook verification is temporarily unavailable")
            return JsonResponse({"error": "temporarily unavailable"}, status=503)
        except DatabaseError:
            logger.error("Easypay webhook could not be stored")
            return JsonResponse({"error": "temporarily unavailable"}, status=503)
        except PaymentGatewayError as exc:
            logger.warning("Rejected Easypay webhook", extra={"error_type": type(exc).__name__})
            return JsonResponse({"error": str(exc)}, status=400)
        except Exception:
            logger.exception("Unexpected Easypay webhook failure")
            return JsonResponse({"error": "processing failed"}, status=500)
        return HttpResponse("OK", content_type="text/plain")


def valid_easypay_webhook_authorization(request):
    expected_username = settings.EASYPAY_WEBHOOK_USERNAME
    expected_password = settings.EASYPAY_WEBHOOK_PASSWORD
    if not expected_username or not expected_password:
        return False

    header = request.headers.get("Authorization", "")
    if not header.startswith("Basic "):
        return False
    try:
        decoded = base64.b64decode(header[6:], validate=True)
        username, password = decoded.split(b":", 1)
    except (binascii.Error, ValueError):
        return False
    username_matches = hmac.compare_digest(username, expected_username.encode("utf-8"))
    password_matches = hmac.compare_digest(password, expected_password.encode("utf-8"))
    return username_matches and password_matches


class BookingRetryView(LoginRequiredMixin, TemplateView):
    template_name = "hotel/booking_retry.html"

    def dispatch(self, request, *args, **kwargs):
        self.booking = get_owned_booking(request, id=kwargs["booking_id"])
        if booking_sale_requires_review(self.booking):
            return redirect("hotel:booking_detail", pk=self.booking.pk)
        if (
            self.booking.earliest_start_date is not None
            and self.booking.earliest_start_date < timezone.localdate()
        ):
            messages.error(
                request,
                _("This booking can no longer be paid because its start date passed."),
            )
            return redirect("hotel:booking_list")
        if self.booking.status != models.BookingStatus.PENDING:
            return redirect("hotel:booking_detail", pk=self.booking.pk)
        return super().dispatch(request, *args, **kwargs)

    def get(self, request, *args, **kwargs):
        self.payment = self.booking.payment_attempts.filter(provider_capture_id="").first()
        return super().get(request, *args, **kwargs)

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context["booking"] = self.booking
        context["is_staff_payment_delivery"] = self.request.user.is_staff
        awaiting_verification = bool(self.payment and self.payment.awaiting_provider_confirmation)
        frozen_link = awaiting_verification or (
            self.payment
            and (self.payment.provider_link_id or self.payment.payment_url)
            and (self.payment.expires_at and self.payment.expires_at > timezone.now())
        )
        context["frozen_payment_link"] = frozen_link
        context["payment_expires_at"] = self.payment.expires_at if frozen_link else None
        context["checkout_amount"] = (
            self.payment.amount_eur if frozen_link else self.booking.total_price_eur
        )
        context["booking_currency_error"] = booking_currency_error(self.booking)
        if self.payment and self.payment.currency.upper() != "EUR":
            context["booking_currency_error"] = _(
                "The saved payment currency requires review before checkout."
            )
        context["checkout_price_error"] = context["booking_currency_error"] or (
            "" if frozen_link else booking_checkout_total_error(context["checkout_amount"])
        )
        snapshot = (
            self.booking.billing_customer_snapshot
            if frozen_link
            else snapshot_billing_customer(self.booking.customer_id)
        )
        context["billing_details"] = billing_details_for_review(snapshot)
        context["payment_review_revision"] = booking_payment_revision(
            self.booking, context["checkout_amount"], billing=snapshot
        )
        context["payment_url"] = (
            self.payment.payment_url
            if (
                self.payment
                and self.payment.can_be_paid
                and not self.request.user.is_staff
                and not context["checkout_price_error"]
            )
            else ""
        )
        context["payment_verification_pending"] = awaiting_verification
        context["can_verify_payment"] = payment_attempts_for_verification(self.booking).exists()
        if not frozen_link and not context["payment_verification_pending"]:
            context["billing_correction"] = billing_correction_needed(
                self.booking.customer, self.request.user
            )
        context["payment_retry_url"] = reverse(
            "hotel:booking_retry",
            kwargs={"booking_id": self.booking.pk},
        )
        context["support_email"] = settings.SUPPORT_EMAIL
        return context

    def post(self, request, *args, **kwargs):
        reviewed_revision = request.POST.get("payment_review_revision", "")
        if not valid_checkout_revision(reviewed_revision):
            messages.error(request, _("Review the current price and terms before continuing."))
            return redirect("hotel:booking_retry", booking_id=self.booking.pk)
        try:
            payment = create_payment_attempt(
                self.booking,
                notify_customer=not request.user.is_staff,
                reviewed_revision=reviewed_revision,
            )
            if payment.status == models.PaymentStatus.PAID:
                return redirect("hotel:booking_success", booking_id=self.booking.pk)
            if not payment.can_be_paid:
                return redirect("hotel:booking_retry", booking_id=self.booking.pk)
            if request.user.is_staff:
                send_booking_payment_link_email(payment)
        except PaymentGatewayError as exc:
            messages.error(request, str(exc))
            return redirect("hotel:booking_retry", booking_id=self.booking.pk)
        if request.user.is_staff:
            messages.success(request, _("The payment link was sent to the customer by email."))
            return redirect("hotel:booking_detail", pk=self.booking.pk)
        return redirect(payment.payment_url)


class BookingSuccessView(LoginRequiredMixin, TemplateView):
    template_name = "hotel/booking_success.html"

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        booking = get_owned_booking(
            self.request,
            id=kwargs["booking_id"],
            status__in=(
                models.BookingStatus.PAID,
                models.BookingStatus.COMPLIMENTARY,
            ),
        )
        context["booking"] = booking
        draft = self.request.session.get("booking_data") or {}
        if draft.get("intent_token") == str(booking.intent_token) or (
            not draft.get("intent_token") and draft.get("id") == booking.pk
        ):
            self.request.session.pop("booking_data", None)
        return context


class HotelBookingListView(LoginRequiredMixin, TemplateView):
    template_name = "hotel/booking_list.html"
    paginate_by = 9

    def dispatch(self, request, *args, **kwargs):
        if request.user.is_authenticated and request.user.is_staff:
            return redirect("backoffice:dashboard")
        if request.user.is_authenticated and get_booking_customer(request) is None:
            messages.info(request, _("Complete your account details to continue."))
            return redirect("accounts:user_change")
        return super().dispatch(request, *args, **kwargs)

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        today = timezone.localdate()
        status_filter = self.request.GET.get("status", "all")
        if status_filter not in {"all", "active", "upcoming", "past", "pending", "disputed"}:
            status_filter = "all"
        customer_bookings = models.Booking.objects.filter(
            customer=get_booking_customer(self.request)
        )
        bookings = with_customer_booking_payment(customer_bookings)

        if status_filter == "active":
            bookings = bookings.filter(
                status__in=models.CONFIRMED_BOOKING_STATUSES,
                stay__start_date__lte=today,
                stay__end_date__gt=today,
            ).distinct()
        elif status_filter == "upcoming":
            bookings = bookings.filter(
                status__in=models.CONFIRMED_BOOKING_STATUSES,
                stay__start_date__gt=today,
            ).distinct()
        elif status_filter == "past":
            bookings = bookings.annotate(last_checkout=Max("stay__end_date")).filter(
                last_checkout__lte=today
            )
        elif status_filter == "pending":
            bookings = bookings.filter(
                status=models.BookingStatus.PENDING,
                stay__end_date__gt=today,
                capture_under_review=False,
            ).distinct()
        elif status_filter == "disputed":
            bookings = bookings.filter(status=models.BookingStatus.PAYMENT_DISPUTED)

        paginator = Paginator(bookings.order_by("-created_at"), self.paginate_by)
        page_obj = paginator.get_page(self.request.GET.get("page"))
        page_obj.object_list = list(page_obj.object_list)
        for booking in page_obj:
            booking.customer_payment = customer_booking_payment(booking, today=today)
        context.update(
            {
                "page_obj": page_obj,
                "is_paginated": page_obj.has_other_pages(),
                "status_filter": status_filter,
                "current_date": today,
                "has_bookings": bool(page_obj.object_list)
                or (status_filter != "all" and customer_bookings.exists()),
            }
        )
        return context


class HotelBookingDetailView(LoginRequiredMixin, DetailView):
    model = models.Booking
    template_name = "hotel/booking_detail.html"
    context_object_name = "booking"

    def get_queryset(self):
        queryset = (
            super()
            .get_queryset()
            .prefetch_related(
                "stays__services",
                "stays__pet__species",
                "stays__media",
                "payment_attempts",
                "payment_attempts__booking_refunds__requested_by",
            )
        )
        if not self.request.user.is_staff:
            customer = get_booking_customer(self.request)
            queryset = queryset.filter(customer=customer) if customer else queryset.none()
        return queryset

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        if self.request.user.is_staff:
            dashboard_url = reverse("backoffice:dashboard")
            overview_url = reverse("backoffice:overview")
            payments_url = reverse("backoffice:payments")
            destination = self.request.GET.get("next", "")
            if destination.startswith("/") and url_has_allowed_host_and_scheme(
                destination, allowed_hosts=set()
            ):
                path = urlsplit(destination).path
                if path == dashboard_url:
                    dashboard_url = destination
                elif path == overview_url:
                    context["overview_return_url"] = destination
                elif path == payments_url:
                    context["payments_return_url"] = destination
            context["hotel_management_url"] = dashboard_url
            context["disputed_payment_attempts"] = [
                attempt
                for attempt in self.object.payment_attempts.all()
                if attempt.status == models.PaymentStatus.DISPUTED
            ]
        sale_payments = list(booking_sale_attempts(self.object)[:2])
        sale_payment = sale_payments[0] if sale_payments else None
        payment = (
            sale_payment or self.object.payment_attempts.filter(provider_capture_id="").first()
        )
        context["payment"] = payment
        context["booking_currency_error"] = booking_currency_error(self.object)
        if self.object.status == models.BookingStatus.PENDING:
            context["checkout_price_error"] = context["booking_currency_error"] or (
                ""
                if payment and payment.can_be_paid
                else booking_checkout_total_error(self.object.total_price_eur)
            )
            if payment and payment.currency.upper() != "EUR":
                context["checkout_price_error"] = _(
                    "The saved payment currency requires review before checkout."
                )
        context["payment_refund_review"] = not sale_payment and booking_capture_requires_review(
            self.object
        )
        context["refunded_capture_review"] = (
            self.request.user.is_staff
            and self.object.payment_attempts.filter(
                events__event_type="provider_refunded_capture",
                events__details__requires_fiscal_review=True,
            ).exists()
        )
        booking_refunds = (
            payment.booking_refunds.select_related("requested_by").all() if payment else ()
        )
        booking_refunds = mark_credit_notes_awaiting_verification(
            booking_refunds,
            booking_refund_reference,
        )
        if self.request.user.is_staff:
            for refund in booking_refunds:
                refund.retry_conflict = refund.provider_error == REFUND_RETRY_REVIEW
                refund.retry_awaiting_verification = refund.provider_error == REFUND_RETRY_UNCERTAIN
        mark_credit_notes_awaiting_verification([self.object], booking_legacy_credit_reference)
        context["booking_refunds"] = booking_refunds
        context["latest_booking_refund"] = booking_refunds[0] if booking_refunds else None
        refundable_amount = (
            refundable_booking_balance(payment)
            if payment and payment.status == models.PaymentStatus.PAID
            else 0
        )
        context["refundable_amount"] = refundable_amount
        context["staff_can_request_refund"] = (
            self.request.user.is_staff
            and len(sale_payments) == 1
            and payment.status == models.PaymentStatus.PAID
            and refundable_amount > 0
            and self.object.status != models.BookingStatus.PAYMENT_DISPUTED
        )
        context["payment_url"] = (
            payment.payment_url
            if (
                self.object.status == models.BookingStatus.PENDING
                and payment
                and payment.can_be_paid
                and not self.request.user.is_staff
                and not context["payment_refund_review"]
                and not context.get("checkout_price_error")
            )
            else None
        )
        context["payment_retry_url"] = reverse(
            "hotel:booking_retry",
            kwargs={"booking_id": self.object.pk},
        )
        context["payment_verification_pending"] = bool(
            payment and payment.awaiting_provider_confirmation
        )
        context["can_verify_payment"] = (
            self.object.status == models.BookingStatus.PENDING
            and not context["payment_refund_review"]
            and payment_attempts_for_verification(self.object).exists()
        )
        if not self.request.user.is_staff:
            context["customer_payment"] = customer_booking_payment(
                self.object,
                today=timezone.localdate(),
                payment=payment,
                payment_refund_review=context["payment_refund_review"],
                checkout_price_error=context.get("checkout_price_error"),
                verification_pending=context["payment_verification_pending"],
            )
        context["discount_revalidation_failed"] = (
            self.object.status == models.BookingStatus.CANCELLED
            and self.object.events.filter(
                event_type__in=(
                    models.BookingEventType.PROMOTION_REVALIDATION_FAILED,
                    models.BookingEventType.PAYMENT_RECEIVED_WITHOUT_PROMOTION,
                )
            ).exists()
        )
        context["staff_can_manage_booking"] = (
            self.request.user.is_staff
            and self.object.status
            not in {
                models.BookingStatus.CANCELLED,
                models.BookingStatus.PAYMENT_DISPUTED,
            }
        )
        context["staff_can_adjust_price"] = (
            self.request.user.is_staff
            and not context["payment_refund_review"]
            and not context["booking_currency_error"]
            and self.object.status
            in {
                models.BookingStatus.PENDING,
                models.BookingStatus.COMPLIMENTARY,
            }
            and not self.object.toconline_sale_document_id
            and not self.object.payment_attempts.filter(
                status__in=(
                    models.PaymentStatus.PAID,
                    models.PaymentStatus.REFUND_PENDING,
                    models.PaymentStatus.REFUND_FAILED,
                    models.PaymentStatus.REFUNDED,
                    models.PaymentStatus.DISPUTED,
                )
            ).exists()
        )
        return context


class BookingRefundView(LoginRequiredMixin, FormView):
    template_name = "hotel/booking_refund.html"
    form_class = forms.BookingRefundForm

    def dispatch(self, request, *args, **kwargs):
        if not request.user.is_staff:
            raise Http404
        self.booking = get_object_or_404(
            models.Booking.objects.select_related("customer__user"),
            pk=kwargs["booking_id"],
        )
        if self.booking.status == models.BookingStatus.PAYMENT_DISPUTED:
            messages.error(request, _("A disputed payment requires financial review."))
            return redirect("hotel:booking_detail", pk=self.booking.pk)
        payments = list(booking_sale_attempts(self.booking)[:2])
        if len(payments) > 1:
            messages.error(request, _("The refund requires financial review."))
            return redirect("hotel:booking_detail", pk=self.booking.pk)
        if not payments or payments[0].status != models.PaymentStatus.PAID:
            messages.error(request, _("This booking has no confirmed payment to refund."))
            return redirect("hotel:booking_detail", pk=self.booking.pk)
        self.payment = payments[0]
        self.refundable_amount = refundable_booking_balance(self.payment)
        if self.refundable_amount <= 0 and request.method != "POST":
            messages.info(request, _("This payment has no refundable balance available."))
            return redirect("hotel:booking_detail", pk=self.booking.pk)
        return super().dispatch(request, *args, **kwargs)

    def get_form_kwargs(self):
        kwargs = super().get_form_kwargs()
        kwargs["refundable_amount"] = self.refundable_amount
        return kwargs

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context.update(
            booking=self.booking,
            payment=self.payment,
            refundable_amount=self.refundable_amount,
            already_refunded_amount=(self.payment.amount_eur - self.refundable_amount),
        )
        return context

    def form_valid(self, form):
        try:
            refund = request_booking_refund(
                self.payment,
                amount=form.cleaned_data["amount_eur"],
                actor=self.request.user,
                reason=form.cleaned_data["reason"],
                request_token=form.cleaned_data["request_token"],
            )
        except PaymentGatewayUnavailable:
            messages.warning(
                self.request,
                _("The refund was recorded and is awaiting verification by the payment service."),
            )
            return redirect("hotel:booking_detail", pk=self.booking.pk)
        except PaymentGatewayError as exc:
            form.add_error(None, str(exc))
            return self.form_invalid(form)
        if refund.status == models.BookingRefundStatus.REFUNDED:
            messages.success(self.request, _("The refund was confirmed."))
        elif refund.status == models.BookingRefundStatus.FAILED:
            messages.warning(self.request, _("The refund requires administrator attention."))
        else:
            messages.success(
                self.request, _("The refund was requested and is awaiting provider confirmation.")
            )
        return redirect("hotel:booking_detail", pk=self.booking.pk)


class BookingRefundRetryView(LoginRequiredMixin, View):
    @staticmethod
    def get_refund(request, booking_id, refund_id):
        if not request.user.is_staff:
            raise Http404
        return get_object_or_404(
            models.BookingRefund.objects.select_related("payment_attempt__booking"),
            pk=refund_id,
            payment_attempt__booking_id=booking_id,
        )

    def get(self, request, booking_id, refund_id):
        refund = self.get_refund(request, booking_id, refund_id)
        review = booking_refund_retry_review(refund, request.user)
        if review is None:
            return redirect("hotel:booking_detail", pk=booking_id)
        form = forms.BookingRefundRetryForm(
            initial={"review_token": sign_booking_refund_retry_review(review)}
        )
        return self.render_review(request, refund, review, form)

    def post(self, request, booking_id, refund_id):
        refund = self.get_refund(request, booking_id, refund_id)
        try:
            if request.POST.get("action") == "verify":
                refund = reconcile_booking_refund(refund)
            elif refund.provider_refund_id or "review_token" in request.POST:
                review = booking_refund_retry_review(refund, request.user)
                form = forms.BookingRefundRetryForm(request.POST)
                if review is None:
                    messages.warning(
                        request,
                        _("This refund review has changed. Open it again before confirming."),
                    )
                    return redirect("hotel:booking_detail", pk=booking_id)
                if not form.is_valid():
                    return self.render_review(request, refund, review, form)
                refund = retry_failed_booking_refund(
                    refund,
                    actor=request.user,
                    reason=form.cleaned_data["reason"],
                    review_token=form.cleaned_data["review_token"],
                )
            elif refund.status == models.BookingRefundStatus.FAILED:
                refund = retry_booking_refund_request(refund, actor=request.user)
            else:
                return redirect("hotel:booking_detail", pk=booking_id)
        except PaymentGatewayUnavailable:
            messages.warning(
                request,
                _("The refund could not be verified. Check its status before trying again."),
            )
        except PaymentGatewayError as exc:
            messages.error(request, str(exc))
        else:
            if refund.status == models.BookingRefundStatus.FAILED:
                messages.warning(request, _("The refund requires administrator attention."))
            elif refund.status == models.BookingRefundStatus.REFUNDED:
                messages.success(request, _("The refund was confirmed."))
            else:
                messages.success(
                    request, _("The refund was requested and is awaiting provider confirmation.")
                )
        return redirect("hotel:booking_detail", pk=booking_id)

    @staticmethod
    def render_review(request, refund, review, form):
        return render(
            request,
            "hotel/booking_refund_retry.html",
            {
                "booking": refund.payment_attempt.booking,
                "refund": refund,
                "review": review,
                "form": form,
            },
        )


class BookingPriceAdjustmentView(LoginRequiredMixin, FormView):
    template_name = "hotel/booking_price_adjustment.html"
    form_class = forms.BookingPriceAdjustmentForm

    def dispatch(self, request, *args, **kwargs):
        if not request.user.is_staff:
            raise Http404
        self.booking = get_object_or_404(
            models.Booking.objects.select_related("customer__user").prefetch_related(
                "stays__services",
                "price_adjustments__actor",
                "payment_attempts",
            ),
            pk=kwargs["booking_id"],
        )
        if booking_sale_requires_review(self.booking):
            messages.warning(
                request, _("The booking cannot be changed while its payment is under review.")
            )
            return redirect("hotel:booking_detail", pk=self.booking.pk)
        if error := booking_currency_error(self.booking):
            messages.warning(request, error)
            return redirect("hotel:booking_detail", pk=self.booking.pk)
        return super().dispatch(request, *args, **kwargs)

    def get_form_kwargs(self):
        kwargs = super().get_form_kwargs()
        kwargs["booking"] = self.booking
        return kwargs

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context["booking"] = self.booking
        context["adjustments"] = self.booking.price_adjustments.select_related("actor")
        return context

    def form_valid(self, form):
        try:
            booking = set_booking_final_price(
                self.booking,
                final_price_eur=form.cleaned_data["final_price_eur"],
                reason=form.cleaned_data["reason"],
                actor=self.request.user,
            )
        except (BookingPriceChangeError, PaymentGatewayError) as exc:
            form.add_error(None, str(exc))
            return self.form_invalid(form)
        if booking.status == models.BookingStatus.COMPLIMENTARY:
            messages.success(self.request, _("The booking is confirmed as complimentary."))
        else:
            messages.success(
                self.request,
                _("The final price was updated. A new payment link can now be sent."),
            )
        return redirect("hotel:booking_detail", pk=booking.pk)


class HotelBookingModifyView(LoginRequiredMixin, FormView):
    template_name = "hotel/booking_modify.html"
    form_class = forms.BookingModifyForm

    def get_booking(self):
        if not hasattr(self, "booking"):
            self.booking = get_owned_booking(self.request, id=self.kwargs["booking_id"])
            prefetch_related_objects([self.booking], "stays")
        return self.booking

    def dispatch(self, request, *args, **kwargs):
        booking = self.get_booking()
        if booking_sale_requires_review(booking):
            messages.warning(
                request, _("The booking cannot be changed while its payment is under review.")
            )
            return redirect("hotel:booking_detail", pk=booking.pk)
        staff_can_modify = request.user.is_staff and booking.status not in {
            models.BookingStatus.CANCELLED,
            models.BookingStatus.PAYMENT_DISPUTED,
        }
        if not booking.can_modify and not staff_can_modify:
            messages.error(request, _("This booking can no longer be changed."))
            return redirect("hotel:booking_detail", pk=booking.pk)
        return super().dispatch(request, *args, **kwargs)

    def get_initial(self):
        booking = self.get_booking()
        return {
            "start_date": booking.earliest_start_date,
            "edit_revision": booking_reschedule_revision(booking, self.request.user),
        }

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        booking = self.get_booking()
        starts_on, ends_on = booking_promotion_service_dates(booking)
        context.update(
            booking=booking,
            booking_currency_error=booking_currency_error(booking),
            promotion_service_starts_on=starts_on,
            promotion_service_ends_on=ends_on,
        )
        return context

    def get_form_kwargs(self):
        kwargs = super().get_form_kwargs()
        booking = self.get_booking()
        kwargs.update(
            {
                "original_start": booking.earliest_start_date,
                "original_end": booking.latest_end_date,
                "enforce_customer_policy": not self.request.user.is_staff,
            }
        )
        return kwargs

    def form_valid(self, form):
        booking = self.get_booking()
        start_date = form.cleaned_data["start_date"]
        try:
            reschedule_booking(
                booking,
                start_date=start_date,
                end_date=form.cleaned_data["end_date"],
                actor=self.request.user,
                expected_revision=form.cleaned_data["edit_revision"],
            )
        except BookingValidationError as exc:
            form.add_error(None, str(exc))
            return self.form_invalid(form)
        if start_date == booking.earliest_start_date:
            messages.info(self.request, _("The booking dates are unchanged."))
        else:
            messages.success(self.request, _("Booking dates updated successfully."))
        return redirect("hotel:booking_detail", pk=booking.pk)


class HotelBookingCancelConfirmView(LoginRequiredMixin, TemplateView):
    template_name = "hotel/booking_cancel_confirm.html"

    def get_booking(self):
        if not hasattr(self, "booking"):
            self.booking = get_owned_booking(self.request, id=self.kwargs["booking_id"])
        return self.booking

    def dispatch(self, request, *args, **kwargs):
        booking = self.get_booking()
        staff_can_cancel = request.user.is_staff and booking.status not in {
            models.BookingStatus.CANCELLED,
            models.BookingStatus.PAYMENT_DISPUTED,
        }
        if not booking.can_cancel and not staff_can_cancel:
            messages.error(request, _("This booking can no longer be cancelled."))
            return redirect("hotel:booking_detail", pk=booking.pk)
        return super().dispatch(request, *args, **kwargs)

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context["booking"] = self.get_booking()
        context["booking_currency_error"] = booking_currency_error(context["booking"])
        context["cancellation_quote"] = quote_booking_cancellation(context["booking"])
        context["cancellation_revision"] = booking_cancellation_revision(
            context["booking"], context["cancellation_quote"]
        )
        return context


class HotelBookingCancelView(LoginRequiredMixin, View):
    def post(self, request, booking_id):
        booking = get_owned_booking(request, id=booking_id)
        if booking.status == models.BookingStatus.CANCELLED:
            messages.error(request, _("This booking has already been cancelled."))
            return redirect("hotel:booking_detail", pk=booking.pk)

        reviewed_revision = request.POST.get("cancellation_revision", "")
        if not valid_checkout_revision(reviewed_revision):
            messages.error(request, _("Review the cancellation before continuing."))
            return redirect("hotel:booking_cancel_confirm", booking_id=booking.pk)
        try:
            result = cancel_booking(
                booking,
                actor=request.user,
                enforce_customer_policy=not request.user.is_staff,
                reviewed_revision=reviewed_revision,
            )
        except (BookingValidationError, PaymentGatewayError, ValueError) as exc:
            messages.error(request, str(exc))
            return redirect("hotel:booking_cancel_confirm", booking_id=booking.pk)

        if result.payment_under_review:
            messages.warning(
                request,
                _("The booking was cancelled. Your payment is still under review."),
            )
        elif result.refund_error:
            messages.warning(
                request,
                _(
                    "The booking is cancelled, but part of the financial "
                    "processing requires administrator attention."
                ),
            )
        elif result.refund_requested:
            messages.success(
                request,
                _("The booking was cancelled and the refund was requested."),
            )
        else:
            messages.success(request, _("The booking was cancelled."))
        return redirect("hotel:booking_detail", pk=booking.pk)


@login_required
def download_sales_document_pdf(request, booking_id):
    booking = get_owned_booking(request, id=booking_id)
    if not booking.toconline_sale_document_id:
        messages.error(request, _("No sales document is available."))
        return redirect("hotel:booking_detail", pk=booking.pk)
    try:
        return fiscal_document_pdf_response(
            request,
            toconline_gateway,
            booking.toconline_sale_document_id,
            booking_sale_identity(booking),
            filename=f"olhocao-booking-{booking.pk}.pdf",
        )
    except Exception as exc:
        return fiscal_document_pdf_unavailable(request, exc, "hotel:booking_detail", pk=booking.pk)


@login_required
def download_booking_credit_pdf(request, booking_id):
    booking = get_owned_booking(request, id=booking_id)
    if not booking.toconline_amend_document_id:
        raise Http404
    try:
        identity = credit_identity(
            toconline_gateway,
            booking.toconline_sale_document_id,
            booking_sale_identity(booking),
            booking_legacy_credit_reference(booking),
            legacy_refund_amount(booking),
        )[0]
        return fiscal_document_pdf_response(
            request,
            toconline_gateway,
            booking.toconline_amend_document_id,
            identity,
            filename=f"olhocao-booking-credit-{booking.pk}.pdf",
        )
    except Exception as exc:
        return fiscal_document_pdf_unavailable(request, exc, "hotel:booking_detail", pk=booking.pk)


@login_required
def download_booking_refund_pdf(request, booking_id, refund_id):
    booking = get_owned_booking(request, id=booking_id)
    refund = get_object_or_404(
        models.BookingRefund,
        pk=refund_id,
        payment_attempt__booking=booking,
        status=models.BookingRefundStatus.REFUNDED,
    )
    if not refund.toconline_amend_document_id:
        messages.error(request, _("No refund document is available yet."))
        return redirect("hotel:booking_detail", pk=booking.pk)
    try:
        identity = credit_identity(
            toconline_gateway,
            booking.toconline_sale_document_id,
            booking_sale_identity(booking),
            booking_refund_reference(refund),
            refund.amount_eur,
        )[0]
        return fiscal_document_pdf_response(
            request,
            toconline_gateway,
            refund.toconline_amend_document_id,
            identity,
            filename=f"olhocao-booking-refund-{refund.pk}.pdf",
        )
    except Exception as exc:
        return fiscal_document_pdf_unavailable(request, exc, "hotel:booking_detail", pk=booking.pk)
