from urllib.parse import parse_qs, urlsplit

from django.urls import Resolver404, resolve
from django.utils.http import url_has_allowed_host_and_scheme
from django.utils.translation import gettext_lazy as _

OPERATION_LABELS = {
    "backoffice:users_list": _("Customers and dogs"),
    "backoffice:activity_session_detail": _("Back to session"),
    "backoffice:dashboard": _("Back to hotel bookings"),
    "backoffice:overview": _("Back to today"),
    "hotel:booking_detail": _("Back to booking"),
    "backoffice:subscriptions": _("Back to subscriptions"),
    "backoffice:subscription_detail": _("Back to subscription"),
    "backoffice:entitlement_detail": _("Back to purchase"),
}
OPERATION_PARENTS = {
    "backoffice:activity_session_detail": {
        "backoffice:calendar",
        "backoffice:activities_dashboard",
        "backoffice:overview",
    },
    "hotel:booking_detail": {"backoffice:dashboard", "backoffice:overview", "backoffice:payments"},
    "backoffice:subscription_detail": {"backoffice:subscriptions", "backoffice:payments"},
    "backoffice:entitlement_detail": {"backoffice:payments"},
}


def _local_origin(destination):
    if (
        not destination.startswith("/")
        or len(destination) > 4096
        or any(ord(char) < 32 or ord(char) == 127 for char in destination)
        or not url_has_allowed_host_and_scheme(destination, allowed_hosts=set())
    ):
        return None
    parts = urlsplit(destination)
    if "\\" in parts.path:
        return None
    try:
        route = resolve(parts.path).view_name
    except Resolver404:
        return None
    parents = parse_qs(parts.query, keep_blank_values=True).get("next", [])
    if len(parents) > 1:
        return None
    return parts.path, route, parents[0] if parents else None


def operation_return_label(destination):
    """Find a management page that can safely serve as a profile's return link."""
    origin = _local_origin(destination)
    if not origin:
        return None
    _, route, parent = origin
    label = OPERATION_LABELS.get(route)
    if not label or parent is None:
        return label
    parent_origin = _local_origin(parent)
    if parent_origin:
        _, parent_route, grandparent = parent_origin
        if parent_route in OPERATION_PARENTS.get(route, ()) and grandparent is None:
            return label
    return None


def is_profile_return(destination, profile_path, *, owner_path=""):
    """Accept an exact profile URL and one contextual origin, including its anchor."""
    origin = _local_origin(destination)
    if not origin:
        return False
    path, _, parent = origin
    if path != profile_path:
        return False
    return (
        parent is None
        or operation_return_label(parent) is not None
        or bool(owner_path and is_profile_return(parent, owner_path))
    )
