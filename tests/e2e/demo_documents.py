"""Seed and serve two clearly marked documents in the offline demo only."""

from contextlib import contextmanager
from datetime import timedelta
from decimal import Decimal
from unittest.mock import patch

from django.db import transaction
from django.utils import timezone

from activities.models import (
    CreditLedgerEntry,
    EntitlementRefund,
    EntitlementStatus,
    LedgerReason,
    OfferingMode,
    RefundStatus,
    ServiceEntitlement,
)
from activities.services.invoicing import activity_refund_reference, activity_sale_identity
from hotel.models import BookingDocumentStatus
from olhocao.integrations.toconline import TocOnlineGatewayError, toconline_gateway
from scripts.demo_environment import require_isolated_demo

DEMO_USERNAME = "e2e-customer"
SOURCE_REFERENCE = "e2e-active-pack"
PURCHASE_REFERENCE = "olhocao-offline-demo-receipt"
REFUND_REFERENCE = "olhocao-offline-demo-refund"
SALE_ID = "olhocao-offline-demo-fr-v1"
CREDIT_ID = "olhocao-offline-demo-nc-v1"
SALE_LABEL = "EXEMPLO-FR"
CREDIT_LABEL = "EXEMPLO-NC"
AMOUNT = Decimal("49.90")
SERVICE = "ATL · cinco sessões"
CUSTOMER = "Cliente de demonstração"
CUSTOMER_ID = "olhocao-offline-demo-customer"
DISCLAIMER = "DEMONSTRAÇÃO · SEM VALOR FISCAL"


def seed_demo_documents(customer):
    require_isolated_demo()
    if customer.user.username != DEMO_USERNAME:
        raise RuntimeError("Demo documents require the seeded demo customer.")

    refunded_at = timezone.now() - timedelta(days=1)
    paid_at = refunded_at - timedelta(days=2)
    with transaction.atomic():
        source = ServiceEntitlement.objects.get(
            customer=customer,
            merchant_reference=SOURCE_REFERENCE,
            offering_mode_snapshot=OfferingMode.PACK,
        )
        purchase, _ = ServiceEntitlement.objects.get_or_create(
            merchant_reference=PURCHASE_REFERENCE,
            defaults={
                "customer": customer,
                "pet": source.pet,
                "offering": source.offering,
                "status": EntitlementStatus.CANCELLED,
                "paid_at": paid_at,
                "cancelled_at": refunded_at,
                "current_period_start": paid_at,
                "current_period_end": refunded_at,
                "item_name_snapshot": SERVICE,
                "commercial_names_snapshot": {"pt": SERVICE, "en": "Daycare · five sessions"},
                "item_code_snapshot": "DEMO-ATL",
                "unit_price_eur_snapshot": AMOUNT,
                "billing_customer_snapshot": {
                    "name": CUSTOMER,
                    "tax_number": "",
                    "customer_country": "PT",
                    "fiscal_customer_id": CUSTOMER_ID,
                },
                "provider_payment_id": "olhocao-offline-demo-payment",
                "provider_capture_id": "olhocao-offline-demo-capture",
                "toconline_sale_document_id": SALE_ID,
                "document_status": BookingDocumentStatus.ISSUED,
            },
        )
        if purchase.customer_id != customer.pk or purchase.toconline_sale_document_id != SALE_ID:
            raise RuntimeError("The demo purchase reference is already occupied.")

        refund, _ = EntitlementRefund.objects.get_or_create(
            refund_reference=REFUND_REFERENCE,
            defaults={
                "entitlement": purchase,
                "amount_eur": AMOUNT,
                "status": RefundStatus.REFUNDED,
                "reason": "Devolução integral da compra fictícia",
                "revoke_remaining_access": True,
                "provider_refund_id": "olhocao-offline-demo-refund-payment",
                "toconline_amend_document_id": CREDIT_ID,
                "refunded_at": refunded_at,
            },
        )
        if refund.entitlement_id != purchase.pk or refund.toconline_amend_document_id != CREDIT_ID:
            raise RuntimeError("The demo refund reference is already occupied.")

        for suffix, quantity, reason in (
            ("purchase", 5, LedgerReason.PURCHASE),
            ("refund", -5, LedgerReason.ADJUSTMENT),
        ):
            entry, _ = CreditLedgerEntry.objects.get_or_create(
                idempotency_key=f"{PURCHASE_REFERENCE}:{suffix}",
                defaults={"entitlement": purchase, "delta": quantity, "reason": reason},
            )
            if entry.entitlement_id != purchase.pk or entry.delta != quantity:
                raise RuntimeError("The demo credit reference is already occupied.")
    return purchase, refund


def _document_metadata(document_id):
    if document_id not in {SALE_ID, CREDIT_ID}:
        raise TocOnlineGatewayError("This document is unavailable in the offline demo.")
    purchase = ServiceEntitlement.objects.get(
        customer__user__username=DEMO_USERNAME,
        merchant_reference=PURCHASE_REFERENCE,
        toconline_sale_document_id=SALE_ID,
    )
    if document_id == SALE_ID:
        identity = activity_sale_identity(purchase)
        amount = identity.amount
        reference = identity.reference
        title, label, parent, document_type = "Fatura-recibo de exemplo", SALE_LABEL, "", "FR"
        issued_at = purchase.paid_at
    else:
        refund = purchase.refunds.get(
            refund_reference=REFUND_REFERENCE,
            status=RefundStatus.REFUNDED,
            toconline_amend_document_id=CREDIT_ID,
        )
        amount = refund.amount_eur
        reference = activity_refund_reference(refund)
        title, label, parent, document_type = (
            "Nota de crédito de exemplo",
            CREDIT_LABEL,
            SALE_LABEL,
            "NC",
        )
        issued_at = refund.refunded_at
    return {
        "id": document_id,
        "document_no": label,
        "external_reference": reference,
        "gross_total": str(amount),
        "document_type": document_type,
        "status": 3,
        "currency_iso_code": "EUR",
        "parent_document_reference": parent,
        "customer_id": CUSTOMER_ID,
        "customer_tax_registration_number": "",
        "customer_business_name": CUSTOMER,
        "customer_country": "PT",
        "title": title,
        "issued_at": issued_at,
    }


@contextmanager
def demo_documents_gateway(*, allow_installed_database=False):
    require_isolated_demo(allow_installed_database=allow_installed_database)
    with (
        patch.object(toconline_gateway, "get_sales_document", _document_metadata),
        patch.object(toconline_gateway, "download_sales_document", _download_pdf),
    ):
        yield


def _download_pdf(document_id):
    document = _document_metadata(document_id)
    credit = document_id == CREDIT_ID
    amount = document["gross_total"].replace(".", ",") + " €"
    date = timezone.localtime(document["issued_at"]).strftime("%d/%m/%Y")
    relation = "Devolução integral de EXEMPLO-FR" if credit else "Pagamento de exemplo confirmado"

    def text(x, y, value, *, size=12, bold=False):
        value = value.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")
        font = "F2" if bold else "F1"
        return f"BT /{font} {size} Tf 1 0 0 1 {x} {y} Tm ({value}) Tj ET"

    stream = "\n".join(
        (
            "0.12 0.18 0.19 rg",
            text(48, 770, "OLHÓ CÃO  /  PORTAL DE EXEMPLO", size=11, bold=True),
            text(48, 724, document["title"], size=30, bold=True),
            "0.99 0.93 0.83 rg 48 647 499 43 re f",
            "0.46 0.20 0.09 rg",
            text(64, 664, DISCLAIMER, size=15, bold=True),
            "0.12 0.18 0.19 rg",
            text(48, 606, "DOCUMENTO", size=10, bold=True),
            text(48, 584, document["document_no"], size=15),
            text(336, 606, "DATA DO EXEMPLO", size=10, bold=True),
            text(336, 584, date, size=15),
            text(48, 535, "TITULAR FICTÍCIO", size=10, bold=True),
            text(48, 512, CUSTOMER, size=15),
            "0.87 0.90 0.89 RG 48 471 m 547 471 l S",
            text(48, 446, SERVICE, size=17, bold=True),
            text(48, 421, relation),
            "0.91 0.95 0.93 rg 48 302 499 72 re f",
            "0.12 0.18 0.19 rg",
            text(64, 330, "Montante devolvido" if credit else "Total pago", size=14, bold=True),
            text(410, 326, amount, size=25, bold=True),
            text(
                48,
                86,
                "Exemplo fictício para testar o portal. Documento sem valor fiscal.",
                size=11,
            ),
        )
    ).encode("cp1252")
    return _pdf_page(stream)


def _pdf_page(stream):
    objects = (
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
        b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 595 842] "
        b"/Resources << /Font << /F1 4 0 R /F2 5 0 R >> >> /Contents 6 0 R >>",
        b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica /Encoding /WinAnsiEncoding >>",
        b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica-Bold /Encoding /WinAnsiEncoding >>",
        f"<< /Length {len(stream)} >>\nstream\n".encode() + stream + b"\nendstream",
    )
    pdf = bytearray(b"%PDF-1.4\n%\xe2\xe3\xcf\xd3\n")
    offsets = []
    for number, item in enumerate(objects, start=1):
        offsets.append(len(pdf))
        pdf.extend(f"{number} 0 obj\n".encode() + item + b"\nendobj\n")
    xref = len(pdf)
    pdf.extend(f"xref\n0 {len(objects) + 1}\n0000000000 65535 f \n".encode())
    for offset in offsets:
        pdf.extend(f"{offset:010d} 00000 n \n".encode())
    pdf.extend(
        f"trailer\n<< /Size {len(objects) + 1} /Root 1 0 R >>\nstartxref\n{xref}\n%%EOF\n".encode()
    )
    return bytes(pdf)
