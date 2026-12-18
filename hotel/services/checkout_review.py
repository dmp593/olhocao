import json
import re

from django.conf import settings
from django.utils.crypto import salted_hmac

from backoffice.models import LegalDocument
from hotel.services.billing_identity import billing_details_for_review


def valid_checkout_revision(value):
    return re.fullmatch(r"[0-9a-f]{64}", value) is not None


def _revision(salt, values):
    return salted_hmac(
        salt,
        json.dumps(values, sort_keys=True, separators=(",", ":"), default=str),
        algorithm="sha256",
    ).hexdigest()


def legal_documents_revision():
    parts = []
    effective_documents = LegalDocument.currently_effective().prefetch_related("sections__items")
    for kind in (LegalDocument.DocumentType.TERMS, LegalDocument.DocumentType.PRIVACY):
        document = effective_documents.filter(doc_type=kind).first()
        if document:
            parts.append(
                (
                    kind,
                    document.pk,
                    document.updated_at,
                    document.name,
                    document.heading,
                    tuple(
                        (
                            section.pk,
                            section.title,
                            section.order,
                            tuple((item.pk, item.text, item.order) for item in section.items.all()),
                        )
                        for section in document.sections.all()
                    ),
                )
            )
    return _revision("checkout.legal", parts)


def booking_review_revision(review, promotion=None, *, billing=None):
    stay_item = review.stay.catalog_item
    lines = [
        (
            pet.pk,
            data["service"].pk,
            data["service"].name,
            data["unit_price"],
            data["quantity"],
            data["service"].catalog_item.currency,
        )
        for pet in review.pets
        for data in review.pets_services[str(pet.pk)]["services"]
    ]
    return _revision(
        "hotel.checkout.review",
        {
            "terms_version": 1,
            "legal_documents": legal_documents_revision(),
            "billing": billing_details_for_review(billing or {}),
            "stay": (
                review.stay.pk,
                review.stay.name,
                stay_item.unit_price_eur,
                stay_item.currency,
                review.start_date,
                review.end_date,
                sorted(pet.pk for pet in review.pets),
            ),
            "extras": sorted(lines),
            "total": review.pricing["grand_total"],
            "promotion": (
                (
                    promotion.promotion.pk,
                    promotion.promotion.code,
                    promotion.promotion.name,
                    promotion.promotion.discount_type,
                    promotion.promotion.value,
                    promotion.promotion.service_starts_on,
                    promotion.promotion.service_ends_on,
                    promotion.discount_amount_eur,
                    promotion.total_amount_eur,
                )
                if promotion
                else None
            ),
            "refund": settings.HOTEL_REFUND_PERCENTAGE,
            "link_hours": settings.EASYPAY_PAYMENT_LINK_TTL_HOURS,
        },
    )


def booking_payment_revision(booking, amount, *, billing=None):
    if billing is None:
        billing = booking.billing_customer_snapshot
    return _revision(
        "hotel.checkout.payment",
        (
            booking.pk,
            booking.customer_id,
            booking.earliest_start_date,
            booking.latest_end_date,
            amount,
            booking.gross_total_price_eur,
            booking.discount_amount_eur_snapshot,
            booking.discount_source,
            booking.promotion_code_snapshot,
            booking.refund_percentage.normalize(),
            settings.EASYPAY_PAYMENT_LINK_TTL_HOURS,
            legal_documents_revision(),
            billing_details_for_review(billing),
        ),
    )


def booking_cancellation_revision(booking, quote):
    return _revision(
        "hotel.checkout.cancel",
        (
            booking.pk,
            booking.earliest_start_date,
            quote.payment_id,
            quote.policy_percentage,
            quote.captured,
            quote.previously_reserved,
            quote.amount,
            quote.requires_review,
        ),
    )


def booking_reschedule_revision(booking, actor, *, stays=None):
    if stays is None:
        stays = booking.stays.all()
    return _revision(
        "hotel.booking.reschedule",
        (
            booking.pk,
            actor.pk,
            booking.status,
            booking.updated_at,
            sorted((stay.pk, stay.start_date, stay.end_date) for stay in stays),
        ),
    )
