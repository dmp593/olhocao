import logging
from collections.abc import Mapping
from dataclasses import dataclass
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from urllib.parse import urlsplit, urlunsplit

import requests
from django.conf import settings
from django.core.exceptions import ValidationError
from pydantic import BaseModel
from toconline.api.resources import Resource, ResourceCollection

from .toconline_customer_identity import (
    CustomerIdentityReview,
    customer_identity_key,
    local_tax_identity,
    toconline_tax_identity,
)
from .toconline_oauth import toconline_transport

logger = logging.getLogger(__name__)

CATALOG_PAGE_SIZE = 1000
MAX_CATALOG_PAGES = 1000


class TocOnlineGatewayError(RuntimeError):
    """Raised when TOConline returns data that cannot be used safely."""


class FiscalSubmissionUncertain(TocOnlineGatewayError):
    """A submitted fiscal document has not been verified yet."""


class TocOnlineRateLimited(TocOnlineGatewayError):
    """TOConline temporarily declined a fiscal lookup."""


class FiscalSubmissionRateLimited(FiscalSubmissionUncertain):
    """A rate limit interrupted a submission or its verification."""


class FiscalSubmissionRejected(TocOnlineGatewayError):
    """TOConline unambiguously rejected the creation request as invalid."""


class FiscalLinesMismatch(TocOnlineGatewayError):
    """A fiscal document has unverified lines and requires reconciliation."""


FISCAL_SUBMISSION_UNCERTAIN = "A submitted fiscal document is awaiting verification."
FISCAL_SUBMISSION_REJECTED = "TOConline rejected this fiscal document. Manual review is required."
FISCAL_LINES_MISMATCH = "TOConline fiscal document lines could not be verified."
FISCAL_RATE_LIMITED = "TOConline temporarily limited fiscal document requests (HTTP 429)."
CENT = Decimal("0.01")


@dataclass(frozen=True)
class FiscalLine:
    item_type: str
    item_id: str
    item_code: str
    tax_code: str
    quantity: Decimal
    unit_price: Decimal
    amount: Decimal
    tax_percentage: Decimal | None = None
    may_omit_item_id: bool = False

    def matches_item(self, observed, *, allow_missing_id=False):
        if self.item_id and observed.item_id:
            if self.item_id != observed.item_id:
                return False
        elif self.item_id and not (self.may_omit_item_id or allow_missing_id):
            return False
        elif observed.item_id and not (self.item_code and self.item_code == observed.item_code):
            return False
        if not self.tax_code and not (
            (self.item_id and self.item_id == observed.item_id)
            or (self.item_code and self.item_code == observed.item_code)
        ):
            return False
        return (
            (not observed.item_type or self.item_type == observed.item_type)
            and (
                not self.item_code or not observed.item_code or self.item_code == observed.item_code
            )
            and (not self.tax_code or self.tax_code == observed.tax_code)
            and (self.tax_percentage is None or self.tax_percentage == observed.tax_percentage)
            and self.unit_price == observed.unit_price
        )


@dataclass(frozen=True)
class FiscalDocumentIdentity:
    reference: str
    document_type: str
    amount: Decimal | None
    parent_reference: str = ""
    customer_id: str = ""
    tax_number: str = ""
    customer_name: str = ""
    maximum_amount: Decimal | None = None
    verify_empty_tax_number: bool = False
    excluded_document_id: str = ""
    customer_country: str = ""
    lines: tuple[FiscalLine, ...] | None = None
    allow_legacy_lines: bool = False


class TocOnlineGateway:
    """Application-facing adapter for django-toconline's generated v2 client."""

    def __init__(self, transport=toconline_transport, *, http_get=requests.get):
        self.transport = transport
        self.http_get = http_get

    def find_customer(self, *, tax_country=None, **filters):
        fiscal_field = "tax_registration_number"
        if tax_country is not None:
            try:
                tax = toconline_tax_identity(filters.get(fiscal_field), tax_country)
            except ValidationError:
                raise CustomerIdentityReview("An exact fiscal identifier is required.") from None
            if not tax.number:
                raise CustomerIdentityReview("An exact fiscal identifier is required.")
        expected = {
            field: customer_identity_key(field, value)
            for field, value in filters.items()
            if field != fiscal_field or tax_country is None
        }
        if (not expected and tax_country is None) or any(not value for value in expected.values()):
            raise CustomerIdentityReview(
                "An exact identifying value is required to find a customer."
            )

        response = self.transport.resources.company.list_customers(
            params=_json_api_collection_params(filters, page_size=2)
        )
        if response is None:
            raise TocOnlineGatewayError("TOConline did not return a customer collection.")
        resources = _resource_list(response)
        payload = {}
        if isinstance(response, ResourceCollection):
            payload = response.raw
        elif not isinstance(response, (list, tuple)):
            payload = _as_mapping(response)
        links = payload.get("links") or {}
        meta = payload.get("meta") or {}
        if payload.get("errors") or not isinstance(links, Mapping) or not isinstance(meta, Mapping):
            raise TocOnlineGatewayError("TOConline returned an invalid customer collection.")
        pagination = meta.get("pagination") or {}
        if not isinstance(pagination, Mapping):
            raise TocOnlineGatewayError("TOConline returned invalid customer pagination.")
        totals = [
            str(page.get(field, ""))
            for page in (meta, pagination)
            for field in ("total", "total_count", "total_pages", "last_page")
        ]
        if (
            len(resources) > 1
            or links.get("next")
            or any(
                value.isascii() and value.isdigit() and value.lstrip("0") not in {"", "1"}
                for value in totals
            )
        ):
            raise CustomerIdentityReview(
                "TOConline returned several matching customers. Review the association."
            )
        if not resources:
            return None
        (customer,) = resources
        if not isinstance(customer, Mapping) or not customer.get("id"):
            raise CustomerIdentityReview("TOConline did not return a valid customer identifier.")
        attributes = customer.get("attributes") or customer
        if not isinstance(attributes, Mapping) or not all(
            value == customer_identity_key(field, attributes.get(field))
            for field, value in expected.items()
        ):
            raise CustomerIdentityReview(
                "TOConline returned a customer that did not match exactly. Review the association."
            )
        if tax_country is not None:
            try:
                actual = toconline_tax_identity(
                    attributes.get(fiscal_field), attributes.get("country_iso_alpha_2")
                )
            except ValidationError:
                actual = None
            if actual != tax:
                raise CustomerIdentityReview(
                    "TOConline returned a customer with a different fiscal identity."
                )
        return customer

    def get_customer(self, customer_id):
        response = self.transport.resources.company.get_customer(str(customer_id))
        return _single_resource(response)

    def create_customer(self, **attributes):
        if attributes.get("mobile_number") == "":
            attributes.pop("mobile_number")
        response = self.transport.resources.company.create_customer(attributes=attributes)
        return _required_resource(response, "customer creation")

    def update_customer(self, customer_id, **attributes):
        self.transport.resources.company.update_customer(
            body={
                "data": {
                    "id": str(customer_id),
                    "attributes": attributes,
                }
            }
        )

    def list_item_families(self):
        return list(_catalog_resources(self.transport.resources.auxiliaries.list_item_families))

    def list_services(self):
        return list(_catalog_resources(self._list_services_page, is_active=True))

    def _list_services_page(self, *, params):
        # The generated response model coerces booleans and prices. Keep the
        # wire types so an invalid VAT flag or amount cannot look legitimate.
        response = self.transport._request(
            "GET", self.transport._api_url("services"), params=params
        )
        try:
            return response.json()
        except ValueError:
            raise TocOnlineGatewayError("TOConline returned an invalid services page.") from None

    def list_products(self):
        return list(
            _catalog_resources(self.transport.resources.catalog.list_products, is_active=True)
        )

    def find_catalog_item(self, item_type, *, item_code):
        if item_type == "Service":
            list_items = self._list_services_page
        else:
            list_items = self.transport.resources.catalog.list_products
        matched = None
        for item in _catalog_resources(list_items, item_code=item_code):
            if item["attributes"].get("item_code") == item_code:
                if matched is not None:
                    raise TocOnlineGatewayError("TOConline returned duplicate catalog codes.")
                matched = item
        return matched

    def create_catalog_item(self, item_type, **attributes):
        resource_type = "services" if item_type == "Service" else "products"
        item_attributes = {
            "type": item_type,
            **attributes,
        }
        if item_type == "Service":
            response = self.transport.resources.catalog.create_service(
                body={
                    "data": [
                        {
                            "type": resource_type,
                            "attributes": item_attributes,
                        }
                    ]
                }
            )
        else:
            # The SDK's generated request schema coerces item_code to a float.
            # Send the site's alphanumeric fiscal identifier unchanged.
            response = self.transport._request(
                "POST",
                self.transport._api_url("products"),
                headers={"Content-Type": "application/vnd.api+json"},
                json={
                    "data": {
                        "type": resource_type,
                        "attributes": item_attributes,
                    }
                },
            ).json()
        return _required_created_resource(response, "catalog item creation")

    def find_sales_document(self, *, external_reference):
        # The v1 sales endpoint returns a flat list and ignores page parameters.
        response = self.transport.resources.sales.list_sales_documents()
        if response is None:
            raise TocOnlineGatewayError("TOConline did not return a sales document collection.")
        if isinstance(response, (Mapping, BaseModel, ResourceCollection)):
            payload = (
                response.raw if isinstance(response, ResourceCollection) else _as_mapping(response)
            )
            if payload.get("errors"):
                raise TocOnlineGatewayError("TOConline returned an invalid document collection.")
            links = payload.get("links")
            if links is not None and (not isinstance(links, Mapping) or links.get("next")):
                raise TocOnlineGatewayError("TOConline returned an incomplete document collection.")
        matching = None
        seen_ids = set()
        for document in _resource_list(response):
            document_id = _document_id(document)
            if document_id in seen_ids:
                raise TocOnlineGatewayError("TOConline repeated a fiscal document identifier.")
            seen_ids.add(document_id)
            attributes = sales_document_attributes(document)
            reference = attributes.get("external_reference")
            if reference is not None and not isinstance(reference, str):
                raise TocOnlineGatewayError("TOConline returned an invalid fiscal reference.")
            if reference == external_reference:
                if matching is not None:
                    raise TocOnlineGatewayError("TOConline returned duplicate fiscal references.")
                matching = document
        return matching

    def get_sales_document(self, document_id):
        response = self.transport.resources.sales.get_sales_document(str(document_id))
        return _required_resource(response, "sales document retrieval")

    def create_sales_document(self, **payload):
        response = self.transport.resources.sales.create_sales_document(body=payload)
        return _required_resource(response, "sales document creation")

    def download_sales_document(self, document_id):
        response = self.transport.api.documents.get_sales_document_print_url(
            str(document_id), params={"filter[type]": "Document", "filter[copies]": 1}
        )
        payload = _as_mapping(response)
        try:
            url_parts = payload["data"]["attributes"]["url"]
        except (KeyError, TypeError) as exc:
            raise TocOnlineGatewayError(
                "TOConline did not return a printable document URL."
            ) from exc

        document_url = _safe_document_url(url_parts)
        document_response = self.http_get(
            document_url,
            timeout=settings.TOCONLINE_TIMEOUT,
            allow_redirects=False,
            stream=True,
        )
        try:
            document_response.raise_for_status()
            return _read_pdf(document_response)
        finally:
            document_response.close()


def sales_document_attributes(document):
    payload = _as_mapping(document)
    attributes = payload.get("attributes", payload)
    if not isinstance(attributes, Mapping):
        raise TocOnlineGatewayError("TOConline returned invalid fiscal document attributes.")
    return attributes


def verify_sales_document(client, document_id, identity):
    if identity.excluded_document_id and str(document_id) == identity.excluded_document_id:
        raise TocOnlineGatewayError("A credit note must have a different identifier from its sale.")
    document = _fiscal_read("verify_document", client.get_sales_document, document_id)
    values = sales_document_attributes(document)
    total = _document_total(values)
    number = values.get("document_no")
    status = values.get("status")
    if (
        _document_id(document) != str(document_id)
        or not isinstance(number, str)
        or not number.strip()
        or not ((type(status) is int and status in (1, 2, 3)) or status in ("1", "2", "3"))
        or values.get("external_reference") != identity.reference
        or values.get("document_type") != identity.document_type
        or values.get("currency_iso_code") != "EUR"
        or total <= 0
        or (identity.amount is not None and total != identity.amount)
        or (identity.maximum_amount is not None and total > identity.maximum_amount)
        or (values.get("parent_document_reference") or "") != identity.parent_reference
        or (identity.customer_id and str(values.get("customer_id")) != identity.customer_id)
        or not _matches_sales_tax_identity(values, identity)
        or (
            identity.customer_name
            and values.get("customer_business_name") != identity.customer_name
        )
    ):
        raise TocOnlineGatewayError("TOConline fiscal document identity could not be verified.")
    if identity.lines is not None:
        verify_fiscal_lines(values, identity.lines, allow_legacy=identity.allow_legacy_lines)
    return values


def download_verified_sales_document(client, document_id, identity):
    verify_sales_document(client, document_id, identity)
    return _fiscal_read("download_pdf", client.download_sales_document, document_id)


def _fiscal_read(operation, lookup, /, *args, **kwargs):
    try:
        return lookup(*args, **kwargs)
    except requests.HTTPError as exc:
        if not _is_rate_limited(exc):
            raise
        _log_rate_limit(operation)
        raise TocOnlineRateLimited(FISCAL_RATE_LIMITED) from None


def _is_rate_limited(error):
    return error.response is not None and error.response.status_code == 429


def _log_rate_limit(operation):
    logger.warning(
        "TOConline fiscal request rate limited during %s",
        operation,
        extra={"status_code": 429},
    )


def fiscal_payload_line(
    values, *, item_code="", item_id="", tax_percentage=None, may_omit_item_id=False
):
    quantity = _fiscal_decimal(values["quantity"])
    unit_price = _fiscal_decimal(values["unit_price"])
    discount = _fiscal_decimal(values.get("settlement_expression", 0))
    return FiscalLine(
        values["item_type"],
        str(item_id or values.get("item_id") or ""),
        item_code,
        values.get("tax_code", ""),
        quantity,
        unit_price,
        _settled_amount(unit_price * quantity, discount),
        tax_percentage,
        may_omit_item_id,
    )


def verify_fiscal_lines(values, expected_lines, *, allow_legacy=False):
    if allow_legacy and "lines" not in values:
        if "vat_included_prices" in values and values["vat_included_prices"] is not True:
            raise FiscalLinesMismatch(FISCAL_LINES_MISMATCH)
        return ()
    observed_lines = read_fiscal_lines(values, allow_legacy=allow_legacy)
    if len(observed_lines) != len(expected_lines):
        raise FiscalLinesMismatch(FISCAL_LINES_MISMATCH)
    unmatched = list(observed_lines)
    # Match the most specific lines first when a legacy document omits item identifiers.
    for expected in sorted(expected_lines, key=lambda line: not bool(line.item_id)):
        for observed in unmatched:
            if (
                expected.quantity == observed.quantity
                and expected.amount == observed.amount
                and expected.matches_item(observed, allow_missing_id=allow_legacy)
            ):
                unmatched.remove(observed)
                break
        else:
            raise FiscalLinesMismatch(FISCAL_LINES_MISMATCH)
    return observed_lines


def read_fiscal_lines(values, *, allow_legacy=False):
    if values.get("vat_included_prices") is not True and not (
        allow_legacy and "vat_included_prices" not in values
    ):
        raise FiscalLinesMismatch(FISCAL_LINES_MISMATCH)
    lines = values.get("lines")
    if not isinstance(lines, list) or not lines:
        raise FiscalLinesMismatch(FISCAL_LINES_MISMATCH)
    try:
        fiscal_lines = tuple(_read_fiscal_line(line, allow_legacy=allow_legacy) for line in lines)
    except (InvalidOperation, TypeError, ValueError):
        raise FiscalLinesMismatch(FISCAL_LINES_MISMATCH) from None
    if sum(line.amount for line in fiscal_lines) != _document_total(values):
        raise FiscalLinesMismatch(FISCAL_LINES_MISMATCH)
    return fiscal_lines


def _read_fiscal_line(line, *, allow_legacy):
    if not isinstance(line, Mapping):
        raise ValueError
    item_type = line.get("item_type") or ""
    tax_code = line.get("tax_code")
    if (
        (item_type not in ("Service", "Product") and not (allow_legacy and not item_type))
        or not isinstance(tax_code, str)
        or not tax_code
    ):
        raise ValueError
    quantity = _fiscal_decimal(line.get("quantity"))
    unit_price = _fiscal_decimal(line.get("unit_price"))
    discount = line.get("settlement_expression") or line.get("settlement_percentage")
    if quantity <= 0 or unit_price < 0:
        raise ValueError
    gross = quantity * unit_price
    settlement_amount = line.get("settlement_amount")
    if allow_legacy and discount is None and line.get("amount") is not None:
        computed_amount = _fiscal_decimal(line["amount"])
    else:
        discount = _fiscal_decimal(discount if discount is not None else 0)
        if not 0 <= discount <= 100:
            raise ValueError
        computed_amount = _settled_amount(gross, discount)
    amount = _fiscal_decimal(line.get("amount", computed_amount if allow_legacy else None))
    if (
        not 0 <= amount <= gross
        or amount.quantize(CENT) != amount
        or amount != computed_amount
        or (settlement_amount is not None and _fiscal_decimal(settlement_amount) != gross - amount)
    ):
        raise ValueError
    if line.get("tax_amount") is not None and line.get("net_amount") is not None:
        tax = _fiscal_decimal(line["tax_amount"])
        net = _fiscal_decimal(line["net_amount"])
        if tax < 0 or net < 0 or tax + net != amount:
            raise ValueError
    percentage = line.get("tax_percentage")
    percentage = _fiscal_decimal(percentage) if percentage is not None else None
    if percentage is not None and not 0 <= percentage <= 100:
        raise ValueError
    return FiscalLine(
        item_type,
        str(line.get("item_id") or ""),
        str(line.get("item_code") or ""),
        tax_code,
        quantity,
        unit_price,
        amount,
        percentage,
    )


def _fiscal_decimal(value):
    decimal = Decimal(str(value))
    if not decimal.is_finite():
        raise ValueError
    return decimal


def _settled_amount(gross, discount):
    return (gross * (1 - discount / 100)).quantize(CENT, rounding=ROUND_HALF_UP)


def sales_document_fiscal_identity(values):
    try:
        return toconline_tax_identity(
            values.get("customer_tax_registration_number"),
            values.get("customer_country"),
            allow_final_consumer=True,
        )
    except ValidationError:
        raise TocOnlineGatewayError(
            "TOConline fiscal customer country could not be verified."
        ) from None


def _matches_sales_tax_identity(values, identity):
    if not (identity.tax_number or identity.verify_empty_tax_number or identity.customer_country):
        return True
    observed = sales_document_fiscal_identity(values)
    expected = local_tax_identity(identity.tax_number, identity.customer_country)
    observed_country = observed.country or "PT"  # TOConline's documented legacy default.
    return (
        observed.number == expected.number
        and (not expected.jurisdiction or (observed.jurisdiction or "PT") == expected.jurisdiction)
        and (not identity.customer_country or observed_country == expected.country)
    )


def find_verified_sales_document(client, identity):
    existing = _fiscal_read(
        "find_document", client.find_sales_document, external_reference=identity.reference
    )
    if existing is not None:
        document_id = _document_id(existing)
        verify_sales_document(client, document_id, identity)
        return document_id
    return None


def issue_verified_sales_document(client, identity, build_payload, *, can_create=True):
    existing_id = find_verified_sales_document(client, identity)
    if existing_id is not None:
        return existing_id
    if not can_create:
        raise FiscalSubmissionUncertain(FISCAL_SUBMISSION_UNCERTAIN)
    return submit_verified_sales_document(client, identity, build_payload())


def submit_verified_sales_document(client, identity, payload):
    try:
        response = client.create_sales_document(**payload)
    except requests.HTTPError as exc:
        if _explicit_fiscal_validation_rejection(exc):
            raise FiscalSubmissionRejected(FISCAL_SUBMISSION_REJECTED) from None
        if _is_rate_limited(exc):
            _log_rate_limit("submit_document")
            raise FiscalSubmissionRateLimited(FISCAL_SUBMISSION_UNCERTAIN) from None
        raise FiscalSubmissionUncertain(FISCAL_SUBMISSION_UNCERTAIN) from None
    except Exception:
        raise FiscalSubmissionUncertain(FISCAL_SUBMISSION_UNCERTAIN) from None
    try:
        document_id = _document_id(response)
        verify_sales_document(client, document_id, identity)
        return document_id
    except TocOnlineRateLimited:
        raise FiscalSubmissionRateLimited(FISCAL_SUBMISSION_UNCERTAIN) from None
    except Exception:
        # A failed response can follow a successful remote write.
        raise FiscalSubmissionUncertain(FISCAL_SUBMISSION_UNCERTAIN) from None


def _explicit_fiscal_validation_rejection(error):
    response = error.response
    if response is None or response.status_code != 422:
        return False
    request = response.request
    if request is None or request.method != "POST" or not isinstance(request.url, str):
        return False
    try:
        path = urlsplit(request.url).path.rstrip("/")
        body = response.json()
    except ValueError:
        return False
    if not path.endswith("/api/v1/commercial_sales_documents") or not isinstance(body, Mapping):
        return False
    if body.get("data") is not None or body.get("id") is not None:
        return False
    errors = body.get("errors")
    return (
        isinstance(errors, list)
        and bool(errors)
        and all(
            isinstance(entry, Mapping)
            and str(entry.get("status", "422")) == "422"
            and any(
                isinstance(entry.get(field), str) and entry[field].strip()
                for field in ("code", "title", "detail")
            )
            for entry in errors
        )
    )


def _document_id(document):
    identifier = _as_mapping(document).get("id")
    if isinstance(identifier, bool) or not isinstance(identifier, (int, str)):
        raise TocOnlineGatewayError("TOConline returned an invalid fiscal document identifier.")
    identifier = str(identifier)
    if not identifier or identifier != identifier.strip():
        raise TocOnlineGatewayError("TOConline returned an invalid fiscal document identifier.")
    return identifier


def _document_total(values):
    try:
        total = Decimal(str(values.get("gross_total")))
    except (InvalidOperation, ValueError):
        raise TocOnlineGatewayError("TOConline returned an invalid fiscal total.") from None
    if not total.is_finite():
        raise TocOnlineGatewayError("TOConline returned an invalid fiscal total.")
    return total


def _as_mapping(value):
    if isinstance(value, Resource):
        return dict(value.raw)
    if isinstance(value, BaseModel):
        return value.model_dump(by_alias=True)
    if isinstance(value, Mapping):
        return dict(value)
    raise TocOnlineGatewayError("TOConline returned an unexpected response shape.")


def _single_resource(response):
    if response is None:
        return None
    payload = _as_mapping(response)
    data = payload.get("data")
    if isinstance(data, Mapping):
        return dict(data)
    return payload


def _required_resource(response, operation):
    resource = _single_resource(response)
    if not resource or not resource.get("id"):
        raise TocOnlineGatewayError(f"TOConline {operation} returned no resource id.")
    return resource


def _required_created_resource(response, operation):
    if isinstance(response, ResourceCollection):
        resources = [dict(resource.raw) for resource in response]
        resource = resources[0] if resources else None
        if resource and resource.get("id"):
            return resource
    payload = _as_mapping(response)
    data = payload.get("data", payload)
    if isinstance(data, list):
        data = data[0] if data else None
    if not isinstance(data, Mapping) or not data.get("id"):
        raise TocOnlineGatewayError(f"TOConline {operation} returned no resource id.")
    return dict(data)


def _resource_list(response):
    if response is None:
        return []
    if isinstance(response, ResourceCollection):
        return [dict(resource.raw) for resource in response]
    if isinstance(response, (list, tuple)):
        return [_single_resource(item) for item in response]

    payload = _as_mapping(response)
    data = payload.get("data", payload)
    if not isinstance(data, list):
        raise TocOnlineGatewayError("TOConline returned an unexpected collection shape.")
    return [_single_resource(item) for item in data]


def _catalog_resources(list_page, **filters):
    params = _json_api_collection_params(filters, page_size=CATALOG_PAGE_SIZE)
    seen_ids = set()
    expects_next_page = False
    for page_number in range(1, MAX_CATALOG_PAGES + 1):
        response = list_page(params={**params, "page[number]": page_number})
        payload = (
            response.raw if isinstance(response, ResourceCollection) else _as_mapping(response)
        )
        data = payload.get("data")
        if payload.get("errors") or not isinstance(data, list):
            raise TocOnlineGatewayError("TOConline returned an invalid catalog page.")
        links = payload.get("links")
        if links is not None and not isinstance(links, Mapping):
            raise TocOnlineGatewayError("TOConline returned invalid catalog page links.")

        if not data:
            if expects_next_page or (links and links.get("next")):
                raise TocOnlineGatewayError("TOConline returned an incomplete catalog.")
            return

        page_ids = _catalog_page_ids(data)
        if seen_ids.intersection(page_ids):
            raise TocOnlineGatewayError("TOConline repeated resources between catalog pages.")
        seen_ids.update(page_ids)
        expects_next_page = bool(links and links.get("next"))
        yield from data
        # TOConline can return a short page without pagination metadata.
        # Advance until an explicit empty page confirms the end.
    raise TocOnlineGatewayError("TOConline exceeded the catalog pagination limit.")


def _catalog_page_ids(data):
    page_ids = set()
    for item in data:
        if not isinstance(item, Mapping):
            raise TocOnlineGatewayError("TOConline returned an invalid catalog resource.")
        resource_id = item.get("id")
        if (
            not isinstance(resource_id, (str, int))
            or isinstance(resource_id, bool)
            or not str(resource_id).strip()
            or not isinstance(item.get("type"), str)
            or not isinstance(item.get("attributes"), Mapping)
        ):
            raise TocOnlineGatewayError("TOConline returned an invalid catalog resource.")
        if str(resource_id) in page_ids:
            raise TocOnlineGatewayError("TOConline repeated resources on a catalog page.")
        page_ids.add(str(resource_id))
    return page_ids


def _safe_document_url(url_parts):
    if not isinstance(url_parts, Mapping):
        raise TocOnlineGatewayError("TOConline returned an invalid printable URL.")

    scheme = str(url_parts.get("scheme") or "")
    host = str(url_parts.get("host") or "").lower().rstrip(".")
    path = str(url_parts.get("path") or "")
    port = url_parts.get("port")

    if scheme != "https" or not host.endswith(".toconline.pt"):
        raise TocOnlineGatewayError("TOConline returned an untrusted printable URL.")
    if not path.startswith(("/public-file/", "/downloads/")):
        raise TocOnlineGatewayError("TOConline returned an invalid printable path.")
    if port not in (None, 443, 443.0, "443"):
        raise TocOnlineGatewayError("TOConline returned an unsupported printable URL port.")

    netloc = host if port is None else f"{host}:443"
    return urlunsplit((scheme, netloc, path, "", ""))


def _json_api_collection_params(filters, *, page_size):
    params = {"page[size]": page_size}
    for name, value in filters.items():
        if isinstance(value, bool):
            value = str(value).lower()
        params[f"filter[{name}]"] = value
    return params


def _read_pdf(response):
    maximum_bytes = settings.TOCONLINE_DOCUMENT_MAX_BYTES
    content_length = response.headers.get("Content-Length")
    try:
        declared_bytes = int(content_length) if content_length is not None else None
    except (TypeError, ValueError):
        declared_bytes = None
    if declared_bytes is not None and declared_bytes > maximum_bytes:
        raise TocOnlineGatewayError("The TOConline PDF exceeds the configured size limit.")

    chunks = []
    received_bytes = 0
    for chunk in response.iter_content(chunk_size=65536):
        if not chunk:
            continue
        received_bytes += len(chunk)
        if received_bytes > maximum_bytes:
            raise TocOnlineGatewayError("The TOConline PDF exceeds the configured size limit.")
        chunks.append(chunk)

    content = b"".join(chunks)
    trailer = content[-1024:].rstrip(b"\x00\t\n\f\r ")
    if not content.startswith(b"%PDF-") or not trailer.endswith((b"\n%%EOF", b"\r%%EOF")):
        raise TocOnlineGatewayError("TOConline returned an invalid PDF document.")
    return content


toconline_gateway = TocOnlineGateway()
