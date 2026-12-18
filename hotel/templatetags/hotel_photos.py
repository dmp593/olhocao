"""Editorial images for the hotel options identified by the hotel team."""

from django import template
from django.templatetags.static import static

register = template.Library()

HOTEL_PHOTOS = {
    "HOTEL-CI": "images/services/hotel-interior.webp",
    "HOTEL-CE": "images/services/hotel-stay.webp",
    "HOTEL-EF": "images/services/hotel-family.webp",
}


@register.filter
def hotel_offer_photo(offer):
    """Use a configured image first; never guess for an unknown offer."""
    if offer.catalog_item.booking_kind != "stay":
        return ""
    if offer.image or (offer.level_id and offer.level.image) or offer.catalog_type.image:
        return offer.image_url
    item = offer.catalog_item
    visited = set()
    while item and item.pk not in visited:
        visited.add(item.pk)
        photo = HOTEL_PHOTOS.get(item.item_code)
        if photo:
            return static(photo)
        item = item.supersedes if item.supersedes_id else None
    return ""
