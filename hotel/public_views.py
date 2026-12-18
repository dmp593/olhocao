from django.views.generic import TemplateView

from hotel.services.bookings import available_stays


class HotelPublicView(TemplateView):
    template_name = "hotel/public.html"

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        stays = list(available_stays())
        context["stays"] = stays
        context["pricing_family_slug"] = stays[0].catalog_type.slug if stays else ""
        return context
