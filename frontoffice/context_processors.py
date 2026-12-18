from urllib.parse import urljoin

from django.conf import settings
from django.templatetags.static import static

from .models import Partner, SiteSettings, SocialLink


def public_site_content(request):
    """Expose the small shared public-content set used by the footer and pages."""

    user = getattr(request, "user", None)
    is_customer = bool(user and user.is_authenticated and not user.is_staff)
    route = getattr(request, "resolver_match", None)
    customer_service_section = (
        CUSTOMER_SERVICE_SECTIONS.get(route.view_name) if is_customer and route else None
    )
    return {
        "site_settings": SiteSettings.current(),
        "site_partners": Partner.objects.filter(is_active=True).order_by("order", "id"),
        "site_social_links": SocialLink.objects.filter(is_active=True).order_by("order", "id"),
        "is_customer": is_customer,
        "customer_service_section": customer_service_section,
    }


CUSTOMER_SERVICE_SECTIONS = {
    "hotel:public": "hotel",
    "hotel:booking_stay": "hotel",
    "hotel:booking_services": "hotel",
    "hotel:booking_review": "hotel",
    "hotel:booking_confirm": "hotel",
    "activities:offering_list": "activities",
    "activities:purchase": "activities",
}


PUBLIC_SEO_ROUTES = frozenset(
    {
        "frontoffice:home",
        "frontoffice:pricing",
        "frontoffice:about_us",
        "frontoffice:contact_us",
        "frontoffice:terms_and_conditions",
        "frontoffice:privacy_policy",
        "hotel:public",
        "activities:offering_list",
    }
)


def public_metadata(request):
    """Index only explicitly public routes and never include a query in metadata."""
    match = request.resolver_match
    public = bool(match and match.view_name in PUBLIC_SEO_ROUTES)
    base = settings.PUBLIC_BASE_URL.rstrip("/")
    return {
        "seo_public": public,
        "seo_canonical_url": f"{base}{request.path}" if public else "",
        "seo_base_url": f"{base}/" if public else "",
        "seo_image_url": urljoin(f"{base}/", static("images/services/park-play.webp"))
        if public
        else "",
    }
