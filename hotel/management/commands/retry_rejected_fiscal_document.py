import re

from django.core.exceptions import ObjectDoesNotExist
from django.core.management.base import BaseCommand, CommandError

from activities.models import EntitlementRefund, ServiceEntitlement, SubscriptionCycle
from activities.services.invoicing import (
    issue_activity_credit_note,
    issue_activity_document,
    issue_entitlement_refund_credit_note,
)
from hotel.models import Booking, BookingRefund
from hotel.services.fiscal_recovery import resolve_fiscal_rejections, review_fiscal_rejection
from hotel.services.invoicing import (
    issue_booking_credit_note,
    issue_booking_document,
    issue_booking_refund_credit_note,
    legacy_refund_amount,
)
from olhocao.integrations.toconline import (
    FISCAL_RATE_LIMITED,
    FiscalSubmissionRateLimited,
    FiscalSubmissionRejected,
    FiscalSubmissionUncertain,
    TocOnlineRateLimited,
)


def _issue_cycle_document(cycle, *, rejection_id):
    return issue_activity_document(cycle.entitlement, cycle=cycle, rejection_id=rejection_id)


def _issue_legacy_booking_credit(booking, *, rejection_id):
    amount = legacy_refund_amount(booking)
    if not amount or not booking.total_price_eur:
        raise ValueError("The confirmed legacy booking refund is unavailable.")
    return issue_booking_credit_note(
        booking, amount / booking.total_price_eur, rejection_id=rejection_id
    )


FISCAL_ROUTES = (
    ("FR", r"OLHOCAO-BOOKING-(\d+)", Booking, issue_booking_document),
    ("FR", r"OLHOCAO-ACTIVITY-PURCHASE-(\d+)", ServiceEntitlement, issue_activity_document),
    ("FR", r"OLHOCAO-ACTIVITY-CYCLE-(\d+)", SubscriptionCycle, _issue_cycle_document),
    ("NC", r"OLHOCAO-BOOKING-(\d+)-REFUND", Booking, _issue_legacy_booking_credit),
    ("NC", r"OLHOCAO-BOOKING-REFUND-(\d+)", BookingRefund, issue_booking_refund_credit_note),
    (
        "NC",
        r"OLHOCAO-ACTIVITY-PURCHASE-REFUND-(\d+)",
        EntitlementRefund,
        issue_entitlement_refund_credit_note,
    ),
    ("NC", r"OLHOCAO-ACTIVITY-CYCLE-(\d+)-REFUND", SubscriptionCycle, issue_activity_credit_note),
)


class Command(BaseCommand):
    help = "Review one explicit TOConline validation rejection and reconcile or attempt it once"

    def add_arguments(self, parser):
        parser.add_argument("--rejection", type=int, required=True, metavar="ID")
        parser.add_argument("--administrator", required=True, metavar="USERNAME")
        parser.add_argument("--reason", required=True)
        parser.add_argument("--confirm-not-issued", action="store_true", required=True)

    def handle(self, *args, **options):
        if not options["confirm_not_issued"]:
            raise CommandError("Confirm manually that TOConline did not issue this document.")
        try:
            rejection = review_fiscal_rejection(
                options["rejection"], options["administrator"], options["reason"]
            )
        except ValueError as exc:
            raise CommandError(str(exc)) from None

        try:
            for kind, pattern, model, issue in FISCAL_ROUTES:
                match = re.fullmatch(pattern, rejection.reference, flags=re.ASCII)
                if match is not None and kind == rejection.document_type:
                    target = model.objects.get(pk=int(match[1]))
                    issue(target, rejection_id=rejection.pk)
                    break
            else:
                raise ValueError("Unsupported fiscal reference.")
        except FiscalSubmissionRejected:
            raise CommandError(
                "TOConline rejected the document. Check the latest fiscal rejection."
            ) from None
        except TocOnlineRateLimited:
            raise CommandError(FISCAL_RATE_LIMITED) from None
        except FiscalSubmissionRateLimited:
            raise CommandError(
                "TOConline limited requests (HTTP 429). The submission is awaiting verification."
            ) from None
        except FiscalSubmissionUncertain:
            raise CommandError("The fiscal submission is awaiting verification.") from None
        except (ValueError, ObjectDoesNotExist):
            raise CommandError(
                "The document or its underlying sale or refund could not be verified."
            ) from None
        except Exception:
            raise CommandError(
                "The fiscal document could not be verified. Review the integration."
            ) from None

        resolve_fiscal_rejections(rejection.reference)
        self.stdout.write(self.style.SUCCESS("Fiscal document verified. The review was recorded."))
