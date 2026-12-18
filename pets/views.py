from django.contrib import messages
from django.contrib.auth.mixins import LoginRequiredMixin
from django.http import HttpResponseRedirect
from django.urls import reverse, reverse_lazy
from django.utils import timezone
from django.utils.translation import gettext as _
from django.views import View
from django.views.generic import (
    CreateView,
    DeleteView,
    DetailView,
    ListView,
    UpdateView,
)

from accounts.models import CustomerProfile
from olhocao.management_navigation import is_profile_return, operation_return_label
from olhocao.views import private_image_response

from .forms import PetAdminForm, PetForm
from .models import Pet


class PetListView(LoginRequiredMixin, ListView):
    model = Pet
    context_object_name = "pets"

    def get_queryset(self):
        pets = Pet.objects.select_related("species", "owner__user")
        if self.request.user.is_staff:
            status = self.request.GET.get("status", "all")

            qs = pets

            if status == "active":
                qs = qs.filter(deleted_at__isnull=True)
            elif status == "deleted":
                qs = qs.filter(deleted_at__isnull=False)

            return qs

        return pets.filter(owner__user=self.request.user, deleted_at__isnull=True)

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        if self.request.user.is_staff:
            context["status"] = self.request.GET.get("status", "all")
        return context


class PetDetailView(LoginRequiredMixin, DetailView):
    model = Pet
    context_object_name = "pet"

    def get_queryset(self):
        if self.request.user.is_staff:
            return Pet.objects.select_related("owner__user", "species")

        return Pet.objects.filter(owner__user=self.request.user, deleted_at__isnull=True).all()

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        if self.request.user.is_staff:
            owner = reverse("backoffice:user_detail", args=(self.object.owner.user_id,))
            destination = self.request.GET.get("next", "")
            label = operation_return_label(destination)
            if label:
                back = destination
                owner_url = reverse(
                    "backoffice:user_detail",
                    args=(self.object.owner.user_id,),
                    query={"next": back},
                )
            else:
                back = destination if is_profile_return(destination, owner) else owner
                label = _("Back to customer")
                owner_url = back.partition("#")[0]
            profile_url = reverse("pets:detail", args=(self.object.pk,), query={"next": back})
            context.update(
                management_back_url=back,
                management_back_label=label,
                dog_customer_url=owner_url,
                dog_edit_url=reverse(
                    "pets:update", args=(self.object.pk,), query={"next": profile_url}
                ),
            )
        return context


class PetPhotoView(PetDetailView):
    def get(self, request, *args, **kwargs):
        return private_image_response(self.get_object().photo)


class PetCreateView(LoginRequiredMixin, CreateView):
    model = Pet
    form_class = PetForm
    success_url = reverse_lazy("pets:list")

    def form_valid(self, form):
        owner_was_selected_by_staff = self.request.user.is_staff and isinstance(form, PetAdminForm)
        if not owner_was_selected_by_staff:
            form.instance.owner = self.request.user.customer_profile
        return super().form_valid(form)

    def get_form_class(self):
        if self.request.user.is_staff:
            return PetAdminForm
        return PetForm

    def get_initial(self):
        initial = super().get_initial()
        if self.request.user.is_staff:
            from hotel.forms import parse_offer_id

            owner_id = self.request.GET.get("owner") or self.request.session.get(
                "assisted_customer_id"
            )
            owner_id = parse_offer_id(str(owner_id))
            if owner_id:
                owner = CustomerProfile.objects.filter(pk=owner_id).first()
                if owner:
                    initial["owner"] = owner
        return initial

    def get_checkout_return_url(self):
        destination = self.request.GET.get("return")
        if destination not in {"hotel", "activity"}:
            return ""

        from hotel.forms import parse_offer_id

        offer_id = parse_offer_id(self.request.GET.get("offer", ""))
        if not offer_id:
            return ""
        if destination == "hotel":
            from hotel.services.bookings import available_stays

            if available_stays().filter(pk=offer_id).exists():
                return f"{reverse('hotel:booking_stay')}?offer={offer_id}"
        else:
            from activities.views import available_standalone_offerings

            if available_standalone_offerings().filter(pk=offer_id).exists():
                return reverse("activities:purchase", args=(offer_id,))
        return ""

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        if not self.request.user.is_staff:
            context["checkout_return_url"] = self.get_checkout_return_url()
            context["return_to_overview"] = self.request.GET.get("return") == "overview"
        return context

    def get_success_url(self):
        if not self.request.user.is_staff and self.request.GET.get("return") == "overview":
            messages.success(
                self.request,
                _("%(name)s's profile is ready. You can now book a service.")
                % {"name": self.object.name},
            )
            return reverse("accounts:dashboard")
        assisted_owner = self.request.session.get("assisted_customer_id")
        if not self.request.user.is_staff or str(assisted_owner) == str(self.object.owner_id):
            checkout_url = self.get_checkout_return_url()
            if checkout_url:
                return checkout_url
        if self.request.user.is_staff:
            if self.request.GET.get("return") == "customer":
                return reverse("backoffice:user_detail", args=(self.object.owner.user_id,))
            if self.request.session.get("assisted_customer_id"):
                return reverse_lazy("hotel:booking_stay")
        return super().get_success_url()


class PetUpdateView(LoginRequiredMixin, UpdateView):
    model = Pet
    form_class = PetForm
    success_url = reverse_lazy("pets:list")

    def get_queryset(self):
        queryset = Pet.objects.all()

        if self.request.user.is_staff:
            return queryset
        return queryset.filter(
            owner__user=self.request.user,
            deleted_at__isnull=True,
        )

    def get_success_url(self):
        if self.request.user.is_staff and (destination := self.management_return_url()):
            return destination
        if self.request.GET.get("from") == "profile" and not self.request.user.is_staff:
            return reverse("pets:detail", args=(self.object.pk,))
        return super().get_success_url()

    def management_return_url(self):
        destination = self.request.GET.get("next", "")
        profile = reverse("pets:detail", args=(self.object.pk,))
        owner = reverse("backoffice:user_detail", args=(self.object.owner.user_id,))
        if is_profile_return(destination, profile, owner_path=owner) or is_profile_return(
            destination, owner
        ):
            return destination
        return ""

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        if self.request.user.is_staff:
            context["management_return_url"] = self.management_return_url()
        return context

    def get_form_class(self):
        # Allow staff to reassign owner if needed
        if self.request.user.is_staff:
            return PetAdminForm
        return PetForm


class PetDeleteView(LoginRequiredMixin, DeleteView):
    model = Pet
    success_url = reverse_lazy("pets:list")

    def get_queryset(self):
        queryset = Pet.objects.all()

        if self.request.user.is_staff:
            return queryset

        return queryset.filter(
            owner__user=self.request.user,
            deleted_at__isnull=True,
        )

    def form_valid(self, form):
        success_url = self.get_success_url()

        # This is a soft delete approach.

        # Instead of deleting the object:
        #   self.object.delete()

        # We mark it as deleted, and save the deletion timestamp.
        self.object.deleted_at = timezone.now()
        self.object.save()

        return HttpResponseRedirect(success_url)


class PetRestoreView(LoginRequiredMixin, View):
    """Restore a soft-deleted pet (staff only)."""

    def post(self, request, pk):
        if not request.user.is_staff:
            return HttpResponseRedirect(reverse_lazy("pets:list"))

        try:
            pet = Pet.objects.get(pk=pk)
        except Pet.DoesNotExist:
            return HttpResponseRedirect(reverse_lazy("pets:list"))

        pet.deleted_at = None
        pet.save(update_fields=["deleted_at"])

        return HttpResponseRedirect(reverse_lazy("pets:list"))
