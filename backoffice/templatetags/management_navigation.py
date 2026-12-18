from django import template

register = template.Library()


@register.simple_tag
def schedule_section(match):
    if match is None or match.namespace != "backoffice":
        return ""
    route = match.url_name or ""
    if route == "calendar" or route.startswith("activity_session_"):
        return "calendar"
    if route == "activities_dashboard" or route.startswith(
        ("activity_reservation_", "service_fulfilment_")
    ):
        return "reservations"
    if route.startswith("session_series"):
        return "series"
    if route.startswith("trainer"):
        return "trainers"
    if route.startswith("closure"):
        return "closures"
    return ""


@register.simple_tag
def management_section(match):
    if match is None:
        return ""
    if match.namespace == "hotel":
        return "hotel"
    if match.namespace in {"discounts", "pets"}:
        return "discounts" if match.namespace == "discounts" else "customers"
    if match.namespace != "backoffice":
        return ""
    route = match.url_name or ""
    if schedule_section(match):
        return "schedule"
    if route.startswith(("user", "customer_", "assisted_booking_")):
        return "customers"
    if route.startswith("catalog"):
        return "catalog"
    if route.startswith("subscription"):
        return "subscriptions"
    if route.startswith(("payment", "entitlement")):
        return "payments"
    if route.startswith(("site_content", "site_settings", "home_slide_")):
        return "website"
    if route.startswith("legal_document"):
        return "legal"
    if route in {"contacts_requests", "contactrequest_mark_read"}:
        return "contacts"
    if route == "dashboard":
        return "hotel"
    if route == "overview":
        return "today"
    return ""
