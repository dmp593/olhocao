import logging
from datetime import timedelta

from django.core.management.base import BaseCommand
from django.db import transaction
from django.db.models import F, Q
from django.utils import timezone

from activities.models import (
    EntitlementRefund,
    EntitlementStatus,
    OfferingMode,
    RefundStatus,
    ServiceEntitlement,
    ServiceFulfilmentStatus,
    SubscriptionCycle,
    SubscriptionCycleStatus,
    SubscriptionProviderOperation,
)
from activities.services.billing import (
    ACTIVITY_ACTIVATION_EMAIL,
    issue_activity_document_safely,
    reconcile_activity_payment,
)
from activities.services.fulfilments import (
    ServiceFulfilmentError,
    activate_paid_entitlement_fulfilments,
)
from activities.services.invoicing import (
    issue_activity_credit_note,
    issue_entitlement_refund_credit_note,
)
from activities.services.refunds import (
    reconcile_entitlement_refund,
    retry_entitlement_refund_request,
)
from activities.services.reservations import expire_finished_entitlements
from activities.services.subscriptions import (
    provider_operation_retry_interval,
    reconcile_subscription_cycle_refund,
    reconcile_subscription_provider_operation,
    request_subscription_cycle_refund,
)
from catalog.models import CatalogWorkflow
from hotel.models import BookingDocumentStatus
from hotel.services.payments import REFUND_REQUEST_REJECTED, EasypayClient, PaymentGatewayError
from olhocao.notifications import queue_notification

logger = logging.getLogger(__name__)


class Command(BaseCommand):
    help = "Reconcile activity payments, expire finished access and retry fiscal documents."

    def add_arguments(self, parser):
        parser.add_argument(
            "--payment-batch-size",
            type=int,
            default=40,
            help="Maximum number of payment agreements to consult per run. Use 0 to skip.",
        )

    def handle(self, *args, **options):
        reconciled_operations = self._reconcile_provider_operations(options["payment_batch_size"])
        recovered_capture_count = self._reconcile_captures(options["payment_batch_size"])
        expired_count = expire_finished_entitlements()
        self._recover_paid_fulfilments()
        retried_count = 0
        entitlements = ServiceEntitlement.objects.filter(
            offering_mode_snapshot__in=(OfferingMode.ONE_OFF, OfferingMode.PACK),
            paid_at__isnull=False,
            provider_capture_id__gt="",
            document_status__in=(BookingDocumentStatus.PENDING, BookingDocumentStatus.FAILED),
        )
        for entitlement in entitlements.iterator():
            issue_activity_document_safely(entitlement)
            retried_count += 1

        cycles = SubscriptionCycle.objects.filter(
            status=SubscriptionCycleStatus.PAID,
            provider_capture_id__gt="",
            document_status__in=(BookingDocumentStatus.PENDING, BookingDocumentStatus.FAILED),
        ).select_related("entitlement")
        for cycle in cycles.iterator():
            issue_activity_document_safely(cycle.entitlement, cycle=cycle)
            retried_count += 1

        refund_reconciliation_count = 0
        pending_refunds = SubscriptionCycle.objects.filter(
            refund_status=RefundStatus.PENDING,
            provider_refund_id__gt="",
            provider_submission_started_at__isnull=True,
        )
        for cycle in pending_refunds.iterator():
            try:
                result = reconcile_subscription_cycle_refund(cycle)
            except Exception:
                logger.exception(
                    "Easypay subscription refund reconciliation failed",
                    extra={"cycle_id": cycle.pk},
                )
            else:
                if result.refund_status == RefundStatus.REFUNDED:
                    refund_reconciliation_count += 1

        pending_purchase_refunds = EntitlementRefund.objects.filter(
            status=RefundStatus.PENDING,
            provider_refund_id__gt="",
            provider_submission_started_at__isnull=True,
        )
        for refund in pending_purchase_refunds.iterator():
            try:
                result = reconcile_entitlement_refund(refund)
            except Exception:
                logger.exception(
                    "Easypay activity purchase refund reconciliation failed",
                    extra={"refund_id": refund.pk},
                )
            else:
                if result.status == RefundStatus.REFUNDED:
                    refund_reconciliation_count += 1

        credit_note_retry_count = 0
        refunded_cycles = SubscriptionCycle.objects.filter(
            refund_status=RefundStatus.REFUNDED,
            toconline_amend_document_id="",
        )
        for cycle in refunded_cycles.iterator():
            try:
                issue_activity_credit_note(cycle)
            except Exception:
                logger.exception(
                    "TOConline subscription credit note retry failed",
                    extra={"cycle_id": cycle.pk},
                )
            else:
                credit_note_retry_count += 1

        refunded_purchases = EntitlementRefund.objects.filter(
            status=RefundStatus.REFUNDED,
            toconline_amend_document_id="",
        )
        for refund in refunded_purchases.iterator():
            try:
                issue_entitlement_refund_credit_note(refund)
            except Exception:
                logger.exception(
                    "TOConline activity purchase credit note retry failed",
                    extra={"refund_id": refund.pk},
                )
            else:
                credit_note_retry_count += 1

        refund_retry_count = 0
        failed_refunds = (
            SubscriptionCycle.objects.filter(
                Q(refund_status=RefundStatus.FAILED)
                | Q(refund_status=RefundStatus.PENDING, provider_refund_id="")
                | Q(
                    refund_status=RefundStatus.PENDING, provider_submission_started_at__isnull=False
                ),
                refund_amount_eur__isnull=False,
            )
            .exclude(
                Q(refund_error=REFUND_REQUEST_REJECTED) | Q(provider_refund_id=""),
                refund_status=RefundStatus.FAILED,
                provider_submission_started_at__isnull=True,
            )
            .select_related("entitlement")
        )
        for cycle in failed_refunds.iterator():
            try:
                request_subscription_cycle_refund(
                    cycle,
                    amount=cycle.refund_amount_eur,
                    actor=None,
                    reason="Automatic retry after a failed refund request",
                )
            except PaymentGatewayError as exc:
                self.stderr.write(f"Refund retry failed for cycle {cycle.pk}: {exc}")
            else:
                refund_retry_count += 1

        failed_purchase_refunds = (
            EntitlementRefund.objects.filter(
                Q(status=RefundStatus.FAILED)
                | Q(status=RefundStatus.PENDING, provider_refund_id="")
                | Q(status=RefundStatus.PENDING, provider_submission_started_at__isnull=False),
            )
            .exclude(
                Q(provider_error=REFUND_REQUEST_REJECTED) | Q(provider_refund_id=""),
                status=RefundStatus.FAILED,
                provider_submission_started_at__isnull=True,
            )
            .select_related("entitlement")
        )
        for refund in failed_purchase_refunds.iterator():
            try:
                retry_entitlement_refund_request(refund)
            except PaymentGatewayError as exc:
                self.stderr.write(f"Refund retry failed for purchase {refund.pk}: {exc}")
            else:
                refund_retry_count += 1

        self.stdout.write(
            self.style.SUCCESS(
                f"Recovered {recovered_capture_count} capture(s); "
                f"verified {reconciled_operations} subscription change(s); "
                f"expired {expired_count} entitlement(s); retried {retried_count} document(s); "
                f"reconciled {refund_reconciliation_count} refund(s); "
                f"retried {refund_retry_count} refund(s); "
                f"retried {credit_note_retry_count} credit note(s)."
            )
        )

    def _reconcile_provider_operations(self, batch_size):
        if batch_size <= 0:
            return 0
        due = timezone.now() - provider_operation_retry_interval()
        operations = (
            SubscriptionProviderOperation.objects.filter(
                Q(checked_at__isnull=True) | Q(checked_at__lte=due)
            )
            .select_related("entitlement")
            .order_by(F("checked_at").asc(nulls_first=True), "requested_at")[:batch_size]
        )
        client = EasypayClient()
        verified = 0
        for operation in operations:
            try:
                reconcile_subscription_provider_operation(operation.entitlement, client=client)
            except PaymentGatewayError:
                logger.warning(
                    "Subscription change still requires verification",
                    extra={"entitlement_id": operation.entitlement_id},
                )
            else:
                verified += 1
        return verified

    def _recover_paid_fulfilments(self):
        entitlements = ServiceEntitlement.objects.filter(
            Q(fulfilments__isnull=True)
            | Q(
                fulfilments__source_unit_number=1,
                fulfilments__status=ServiceFulfilmentStatus.AWAITING_PAYMENT,
            ),
            status=EntitlementStatus.ACTIVE,
            access_blocked_at__isnull=True,
            offering_mode_snapshot=OfferingMode.ONE_OFF,
            offering__catalog_offer__catalog_type__workflow=CatalogWorkflow.FLEXIBLE,
            provider_capture_id__gt="",
            paid_at__isnull=False,
        ).distinct()
        for entitlement in entitlements.iterator():
            try:
                with transaction.atomic():
                    fulfilments = activate_paid_entitlement_fulfilments(entitlement)
                    if (
                        fulfilments
                        and fulfilments[0].status != ServiceFulfilmentStatus.CANCELLED
                        and not entitlement.confirmation_sent_at
                    ):
                        queue_notification(entitlement, ACTIVITY_ACTIVATION_EMAIL)
            except ServiceFulfilmentError:
                logger.warning(
                    "Paid activity service still needs operational recovery",
                    extra={"entitlement_id": entitlement.pk},
                )

    def _reconcile_captures(self, batch_size):
        if batch_size <= 0:
            return 0
        recent_closure = timezone.now() - timedelta(days=7)
        agreements = (
            ServiceEntitlement.objects.filter(
                Q(
                    offering_mode_snapshot__in=(OfferingMode.ONE_OFF, OfferingMode.PACK),
                    provider_capture_id="",
                )
                | Q(
                    offering_mode_snapshot=OfferingMode.SUBSCRIPTION,
                )
            )
            .filter(
                Q(provider_link_id__gt="")
                | Q(provider_subscription_id__gt="")
                | Q(provider_submission_started_at__isnull=False)
                | Q(status=EntitlementStatus.PENDING, payment_expires_at__lte=timezone.now())
            )
            .filter(
                ~Q(status__in=(EntitlementStatus.CANCELLED, EntitlementStatus.EXPIRED))
                | Q(updated_at__gte=recent_closure)
            )
            .order_by(F("provider_synced_at").asc(nulls_first=True), "pk")[:batch_size]
        )
        client = EasypayClient()
        recovered = 0
        for entitlement in agreements.iterator():
            checked_at = timezone.now()
            try:
                recovered += reconcile_activity_payment(entitlement, client=client)
            except PaymentGatewayError:
                logger.exception(
                    "Could not reconcile an activity payment",
                    extra={"entitlement_id": entitlement.pk},
                )
            finally:
                # Rotate past failed requests as well so they cannot fill every future batch.
                ServiceEntitlement.objects.filter(pk=entitlement.pk).filter(
                    Q(provider_synced_at__isnull=True) | Q(provider_synced_at__lt=checked_at)
                ).update(provider_synced_at=checked_at)
        return recovered
