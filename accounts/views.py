from django.contrib import messages
from django.contrib.auth import get_user_model, login
from django.contrib.auth.mixins import LoginRequiredMixin
from django.contrib.auth.views import LoginView
from django.core.exceptions import ValidationError
from django.db.models import Case, IntegerField, Value, When
from django.shortcuts import redirect, render
from django.urls import reverse, reverse_lazy
from django.utils import timezone
from django.utils.http import url_has_allowed_host_and_scheme
from django.utils.translation import gettext_lazy as _
from django.views.generic import TemplateView, UpdateView

from accounts.forms import SignUpForm, UserChangeForm
from activities.customer_payments import customer_payment, with_customer_payment_history
from activities.models import ActivityReservation, ReservationStatus
from activities.services.booking_availability import partition_customer_plans, with_credit_balance
from hotel.customer_bookings import customer_booking_payment, with_customer_booking_payment


class RoleAwareLoginView(LoginView):
    template_name = "accounts/login.html"

    def get_success_url(self):
        requested_destination = self.get_redirect_url()
        if requested_destination:
            return requested_destination
        if self.request.user.is_staff:
            return reverse("backoffice:overview")
        return reverse("accounts:dashboard")


def get_safe_auth_redirect(request):
    """Return a same-origin post-authentication destination, when supplied."""
    destination = request.POST.get("next") or request.GET.get("next")
    if destination and url_has_allowed_host_and_scheme(
        destination,
        allowed_hosts={request.get_host()},
        require_https=request.is_secure(),
    ):
        return destination
    return ""


def signup_view(request):
    next_url = get_safe_auth_redirect(request)
    if request.method == "POST":
        form = SignUpForm(request.POST)
        if form.is_valid():
            try:
                user = form.save()
            except ValidationError as exc:
                form.add_error("email", exc)
            else:
                login(request, user)
                messages.success(request, _("Account created."))
                return redirect(next_url or reverse("accounts:dashboard"))
    else:
        form = SignUpForm()
    return render(request, "accounts/signup.html", {"form": form, "next": next_url})


class UserChangeView(LoginRequiredMixin, UpdateView):
    form_class = UserChangeForm
    template_name = "accounts/user_form.html"
    model = get_user_model()
    success_url = reverse_lazy("accounts:user_change_done")

    def get_object(self, queryset=None):
        return self.request.user

    def get_template_names(self):
        if self.request.user.is_staff:
            return ["backoffice/user_form.html"]
        return super().get_template_names()

    def get_initial(self):
        user = self.get_object()
        data = super().get_initial()

        if hasattr(user, "customer_profile"):
            data["vat"] = user.customer_profile.tax_number
            data["phone"] = user.customer_profile.billing_phone

        return data

    def form_valid(self, form):
        try:
            self.object = form.save()
        except ValidationError as exc:
            form.add_error("email", exc)
            return self.form_invalid(form)
        return redirect(self.get_success_url())


class UserChangeDoneView(LoginRequiredMixin, TemplateView):
    template_name = "accounts/user_change_done.html"

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context["title"] = _("Account Updated")
        context["message"] = _("Your account information has been successfully updated.")
        return context


class CustomerDashboardView(LoginRequiredMixin, TemplateView):
    template_name = "accounts/dashboard.html"

    def dispatch(self, request, *args, **kwargs):
        if request.user.is_authenticated and request.user.is_staff:
            return redirect("backoffice:overview")
        if request.user.is_authenticated and not hasattr(request.user, "customer_profile"):
            messages.info(request, _("Complete your account details to continue."))
            return redirect("accounts:user_change")
        return super().dispatch(request, *args, **kwargs)

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        customer = self.request.user.customer_profile

        plans = with_credit_balance(
            customer.service_entitlements.select_related(
                "customer",
                "pet",
                "offering__catalog_offer__catalog_type",
            ).order_by("-created_at", "-pk")
        )
        active_plans, other_plans = partition_customer_plans(
            with_customer_payment_history(plans), customer
        )
        services = (active_plans + other_plans)[:3]
        now = timezone.now()
        for service in services:
            service.customer_payment = customer_payment(service, self.request.user, now=now)

        bookings = list(
            with_customer_booking_payment(customer.bookings).order_by(
                Case(
                    When(status="pending", then=Value(0)),
                    default=Value(1),
                    output_field=IntegerField(),
                ),
                "-created_at",
            )[:3]
        )
        today = timezone.localdate(now)
        for booking in bookings:
            booking.customer_payment = customer_booking_payment(booking, today=today)

        next_reservation = (
            ActivityReservation.objects.filter(
                entitlement__customer=customer,
                status=ReservationStatus.BOOKED,
                session__starts_at__gt=now,
                session__is_cancelled=False,
            )
            .select_related("session", "pet")
            .order_by("session__starts_at", "pk")
            .first()
        )
        context.update(
            {
                "dogs": customer.pets.filter(deleted_at__isnull=True).order_by("name")[:4],
                "bookings": bookings,
                "services": services,
                "next_reservation": next_reservation,
            }
        )
        return context
