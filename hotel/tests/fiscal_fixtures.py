from decimal import ROUND_HALF_UP, Decimal


def total_fiscal_lines(lines):
    return sum(
        (
            (
                Decimal(str(line["unit_price"]))
                * line["quantity"]
                * (1 - Decimal(line.get("settlement_expression", "0")) / 100)
            ).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
            for line in lines
        ),
        Decimal("0.00"),
    )


def remote_fiscal_lines(lines):
    return [
        {
            **line,
            "tax_code": line.get("tax_code", "NOR"),
            "amount": str(total_fiscal_lines([line])),
            "settlement_expression": line.get("settlement_expression"),
            "settlement_percentage": float(line.get("settlement_expression", 0)),
        }
        for line in lines
    ]


def remote_fiscal_document(
    document_id,
    reference,
    amount,
    *,
    document_type="FR",
    parent_reference="",
    tax_number="123456789",
    customer_id=None,
    customer_name="Fiscal customer",
    customer_country="PT",
    lines=None,
):
    document = {
        "id": document_id,
        "document_no": f"{document_type} 2026/{document_id}",
        "external_reference": reference,
        "gross_total": str(amount),
        "document_type": document_type,
        "status": 3 if document_type == "FR" else 1,
        "currency_iso_code": "EUR",
        "parent_document_reference": parent_reference,
        "customer_id": customer_id,
        "customer_tax_registration_number": tax_number,
        "customer_business_name": customer_name,
        "customer_country": customer_country,
    }
    if lines is not None:
        document.update(vat_included_prices=True, lines=remote_fiscal_lines(lines))
    return document


class RecordingFiscalClient:
    def __init__(self):
        self.created = []
        self.documents = {}
        self.customers = {}
        self.final_consumer_id = None

    def get_customer(self, customer_id):
        return self.customers.get(customer_id)

    def find_sales_document(self, *, external_reference):
        return next(
            (
                document
                for document in self.documents.values()
                if document["external_reference"] == external_reference
            ),
            None,
        )

    def get_sales_document(self, document_id):
        return self.documents[document_id]

    def create_sales_document(self, **payload):
        self.created.append(payload)
        document_id = f"document-{len(self.created)}"
        tax_number = payload.get("customer_tax_registration_number", "")
        customer_id = payload.get("customer_id")
        if not tax_number and self.final_consumer_id:
            tax_number = "999999990"
            customer_id = customer_id or self.final_consumer_id
        self.documents[document_id] = remote_fiscal_document(
            document_id,
            payload["external_reference"],
            total_fiscal_lines(payload["lines"]),
            document_type=payload["document_type"],
            parent_reference=payload.get("parent_document_reference", ""),
            tax_number=tax_number,
            customer_id=customer_id,
            customer_name=payload.get("customer_business_name", ""),
            customer_country=payload.get("customer_country", "PT"),
            lines=payload["lines"],
        )
        return {"id": document_id}
