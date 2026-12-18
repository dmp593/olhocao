"""Authorize a single fiscal resubmission after a verified validation rejection."""

from django.contrib.auth import get_user_model
from django.db import transaction
from django.utils import timezone

from hotel.models import FiscalSubmissionRejection
from olhocao.integrations.toconline import (
    FISCAL_SUBMISSION_REJECTED,
    FISCAL_SUBMISSION_UNCERTAIN,
    FiscalSubmissionRejected,
    FiscalSubmissionUncertain,
    submit_verified_sales_document,
)


def submit_tracked_fiscal_document(client, identity, payload):
    try:
        return submit_verified_sales_document(client, identity, payload)
    except FiscalSubmissionRejected:
        FiscalSubmissionRejection.objects.create(
            reference=identity.reference,
            document_type=identity.document_type,
        )
        raise


@transaction.atomic
def review_fiscal_rejection(rejection_id, administrator, reason):
    rejection = (
        FiscalSubmissionRejection.objects.select_for_update().filter(pk=rejection_id).first()
    )
    if rejection is None or rejection.resolved_at is not None:
        raise ValueError("An outstanding fiscal validation rejection is required.")
    if FiscalSubmissionRejection.objects.filter(
        reference=rejection.reference, pk__gt=rejection.pk
    ).exists():
        raise ValueError("Review the most recent validation rejection for this fiscal reference.")
    reason = reason.strip()
    if not 5 <= len(reason) <= 500:
        raise ValueError("Provide the reason for the review in 5 to 500 characters.")
    reviewer = (
        get_user_model()
        ._default_manager.filter(
            **{get_user_model().USERNAME_FIELD: administrator}, is_active=True, is_superuser=True
        )
        .first()
    )
    if reviewer is None:
        raise ValueError("The review requires an active administrator.")
    if rejection.reviewed_at is not None:
        if (rejection.reviewed_by_id, rejection.review_reason) != (reviewer.pk, reason):
            raise ValueError("This rejection already has a different recorded review.")
        return rejection
    rejection.reviewed_by = reviewer
    rejection.review_reason = reason
    rejection.reviewed_at = timezone.now()
    rejection.save(update_fields=("reviewed_by", "review_reason", "reviewed_at"))
    return rejection


def authorize_fiscal_resubmission(identity, rejection_id):
    """Consume an audited review while the caller owns the document submission lock."""
    open_rejection = FiscalSubmissionRejection.objects.filter(
        reference=identity.reference, document_type=identity.document_type, resolved_at__isnull=True
    ).order_by("-pk")
    latest = open_rejection.select_for_update().first() if rejection_id else open_rejection.first()
    if latest and latest.retry_started_at is None:
        if (
            latest.pk == rejection_id
            and latest.reviewed_at is not None
            and get_user_model()
            ._default_manager.filter(pk=latest.reviewed_by_id, is_active=True, is_superuser=True)
            .exists()
        ):
            latest.retry_started_at = timezone.now()
            latest.save(update_fields=("retry_started_at",))
            return
        raise FiscalSubmissionRejected(FISCAL_SUBMISSION_REJECTED)
    raise FiscalSubmissionUncertain(FISCAL_SUBMISSION_UNCERTAIN)


def resolve_fiscal_rejections(reference):
    FiscalSubmissionRejection.objects.filter(reference=reference, resolved_at__isnull=True).update(
        resolved_at=timezone.now()
    )
