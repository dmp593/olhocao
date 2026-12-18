from decimal import Decimal
from unittest.mock import Mock, call, patch

from django.test import SimpleTestCase, override_settings
from requests import HTTPError, Response
from toconline.api.resources import Resource, ResourceCollection
from toconline.services import toconline

from hotel.tests.fiscal_fixtures import remote_fiscal_document
from olhocao.integrations.toconline import (
    FiscalDocumentIdentity,
    TocOnlineGateway,
    TocOnlineGatewayError,
    TocOnlineRateLimited,
    download_verified_sales_document,
    verify_sales_document,
)
from olhocao.integrations.toconline_customer_identity import CustomerIdentityReview


def resource(resource_type, resource_id, **attributes):
    return Resource(
        {
            "type": resource_type,
            "id": resource_id,
            "attributes": attributes,
        }
    )


def collection(resource_type, *resource_ids):
    return ResourceCollection(
        {
            "data": [
                {
                    "type": resource_type,
                    "id": resource_id,
                    "attributes": {"name": f"Item {resource_id}"},
                }
                for resource_id in resource_ids
            ]
        }
    )


def one_page_pdf():
    objects = (
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
        b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 72 72] /Resources << >> /Contents 4 0 R >>",
        b"<< /Length 4 >>\nstream\nq\nQ\nendstream",
    )
    pdf = bytearray(b"%PDF-1.7\n")
    offsets = []
    for number, item in enumerate(objects, start=1):
        offsets.append(len(pdf))
        pdf += f"{number} 0 obj\n".encode() + item + b"\nendobj\n"
    xref_offset = len(pdf)
    pdf += b"xref\n0 5\n0000000000 65535 f \n"
    for offset in offsets:
        pdf += f"{offset:010d} 00000 n \n".encode()
    pdf += f"trailer\n<< /Size 5 /Root 1 0 R >>\nstartxref\n{xref_offset}\n%%EOF\n".encode()
    return bytes(pdf)


class FakeHttpResponse:
    def __init__(self, content, *, content_length=None):
        self.content = content
        self.headers = {}
        if content_length is not None:
            self.headers["Content-Length"] = str(content_length)
        self.closed = False

    def raise_for_status(self):
        return None

    def iter_content(self, chunk_size):
        for offset in range(0, len(self.content), chunk_size):
            yield self.content[offset : offset + chunk_size]

    def close(self):
        self.closed = True


class TocOnlineGatewayTests(SimpleTestCase):
    def setUp(self):
        self.transport = Mock()
        self.gateway = TocOnlineGateway(self.transport)

    def test_customer_operations_use_the_v2_company_namespace(self):
        self.transport.resources.company.list_customers.return_value = ResourceCollection(
            {
                "data": [resource("customers", "customer-1", email=" ANA@EXAMPLE.COM ").raw],
            }
        )
        self.transport.resources.company.get_customer.return_value = resource(
            "customers", "customer-1", business_name="Ana Silva"
        )
        self.transport.resources.company.create_customer.return_value = resource(
            "customers", "customer-2", business_name="Bruno Costa"
        )

        found = self.gateway.find_customer(email="ana@example.com")
        retrieved = self.gateway.get_customer("customer-1")
        created = self.gateway.create_customer(business_name="Bruno Costa")
        self.gateway.update_customer("customer-1", business_name="Ana Matos")

        self.assertEqual(found["id"], "customer-1")
        self.assertEqual(retrieved["attributes"]["business_name"], "Ana Silva")
        self.assertEqual(created["id"], "customer-2")
        self.transport.resources.company.list_customers.assert_called_once_with(
            params={"filter[email]": "ana@example.com", "page[size]": 2}
        )
        self.transport.resources.company.update_customer.assert_called_once_with(
            body={
                "data": {
                    "id": "customer-1",
                    "attributes": {"business_name": "Ana Matos"},
                }
            }
        )

    def test_customer_lookup_rejects_multiple_or_non_exact_matches(self):
        lookup = self.transport.resources.company.list_customers
        candidate = resource("customers", "one", phone_number="+351 912 345 678")
        lookup.return_value = ResourceCollection({"data": [candidate.raw]})
        self.assertEqual(self.gateway.find_customer(phone_number="912345678")["id"], "one")
        with self.assertRaises(CustomerIdentityReview):
            self.gateway.find_customer(phone_number="912345679")
        lookup.return_value = ResourceCollection(
            {
                "data": [candidate.raw, resource("customers", "two", phone_number="912345678").raw],
            }
        )
        with self.assertRaises(CustomerIdentityReview):
            self.gateway.find_customer(phone_number="912345678")
        lookup.return_value = ResourceCollection(
            {
                "data": [candidate.raw],
                "links": {"next": "https://example.test/next"},
            }
        )
        with self.assertRaises(CustomerIdentityReview):
            self.gateway.find_customer(phone_number="912345678")

    def test_foreign_tax_lookup_verifies_country_separately_from_filtered_number(self):
        lookup = self.transport.resources.company.list_customers
        lookup.return_value = ResourceCollection(
            {
                "data": [
                    resource(
                        "customers",
                        "ni-customer",
                        tax_registration_number="XI123456789",
                        country_iso_alpha_2="XI",
                        tax_country_region="UE",
                    ).raw
                ]
            }
        )

        self.assertEqual(
            self.gateway.find_customer(tax_registration_number="123456789", tax_country="XI")["id"],
            "ni-customer",
        )
        lookup.assert_called_once_with(
            params={
                "filter[tax_registration_number]": "123456789",
                "page[size]": 2,
            }
        )
        with self.assertRaises(CustomerIdentityReview):
            self.gateway.find_customer(tax_registration_number="123456789", tax_country="GB")

    def test_catalog_operations_return_plain_resource_mappings(self):
        for list_catalog, list_remote, resource_type, is_active in (
            (
                self.gateway.list_item_families,
                self.transport.resources.auxiliaries.list_item_families,
                "item_families",
                False,
            ),
            (
                self.gateway.list_products,
                self.transport.resources.catalog.list_products,
                "products",
                True,
            ),
        ):
            with self.subTest(resource_type=resource_type):
                list_remote.side_effect = [
                    collection(resource_type, "item-1"),
                    collection(resource_type, "item-2"),
                    {"data": []},
                ]
                self.assertEqual([item["id"] for item in list_catalog()], ["item-1", "item-2"])
                params = {"page[size]": 1000}
                if is_active:
                    params["filter[is_active]"] = "true"
                self.assertEqual(
                    list_remote.call_args_list,
                    [call(params={**params, "page[number]": page}) for page in (1, 2, 3)],
                )

    def test_find_catalog_item_requires_exact_code_across_pages(self):
        self.transport._api_url.return_value = "https://example.invalid/api/services"
        pages = [
            {"data": [resource("services", "one", item_code="oc-s-123").raw]},
            {"data": [resource("services", "two", item_code="OC-S-123").raw]},
            {"data": []},
        ]
        self.transport._request.side_effect = [Mock(json=Mock(return_value=page)) for page in pages]

        found = self.gateway.find_catalog_item("Service", item_code="OC-S-123")

        self.assertEqual(found["id"], "two")
        params = {"page[size]": 1000, "filter[item_code]": "OC-S-123"}
        self.assertEqual(
            self.transport._request.call_args_list,
            [
                call(
                    "GET",
                    "https://example.invalid/api/services",
                    params={**params, "page[number]": page},
                )
                for page in (1, 2, 3)
            ],
        )

    def test_services_listing_preserves_the_original_json_types(self):
        first = {
            "data": [
                resource(
                    "services", "service-1", sales_price=True, sales_price_includes_vat="false"
                ).raw
            ],
        }
        self.transport._request.side_effect = [
            Mock(json=Mock(return_value=first)),
            Mock(json=Mock(return_value={"data": []})),
        ]

        services = self.gateway.list_services()

        self.assertEqual(services, first["data"])
        self.assertEqual(
            self.transport._request.call_args_list[0].kwargs["params"]["filter[is_active]"],
            "true",
        )

    def test_catalog_lookup_rejects_duplicate_exact_codes_on_different_pages(self):
        self.transport.resources.catalog.list_products.side_effect = [
            {"data": [resource("products", "one", item_code="OC-P-123").raw]},
            {"data": [resource("products", "two", item_code="OC-P-123").raw]},
        ]

        with self.assertRaisesMessage(TocOnlineGatewayError, "duplicate catalog codes"):
            self.gateway.find_catalog_item("Product", item_code="OC-P-123")

    def test_find_catalog_item_returns_none_when_no_code_matches(self):
        list_products = self.transport.resources.catalog.list_products
        list_products.side_effect = [
            {"data": [resource("products", "one", item_code="OC-P-1234").raw]},
            {"data": []},
        ]

        self.assertIsNone(self.gateway.find_catalog_item("Product", item_code="OC-P-123"))

    def test_catalog_rejects_repeated_resources_across_pages(self):
        self.transport.resources.catalog.list_products.side_effect = [
            collection("products", "item-1", "item-2"),
            collection("products", "item-2", "item-3"),
        ]

        with self.assertRaisesMessage(TocOnlineGatewayError, "repeated resources"):
            self.gateway.list_products()

    def test_catalog_rejects_invalid_page_responses(self):
        list_products = self.transport.resources.catalog.list_products
        for invalid_page in (
            None,
            {"data": None},
            {"errors": [{"detail": "Temporary error"}], "data": []},
            {"data": [{"type": "products", "attributes": {"item_code": "OC-P-1"}}]},
        ):
            with self.subTest(invalid_page=invalid_page):
                list_products.side_effect = [collection("products", "product-1"), invalid_page]
                with self.assertRaises(TocOnlineGatewayError):
                    self.gateway.list_products()

    def test_catalog_rejects_empty_page_after_advertised_next_link(self):
        first_page = dict(collection("item_families", "family-1").raw)
        first_page["links"] = {"next": "?page%5Bnumber%5D=2"}
        self.transport.resources.auxiliaries.list_item_families.side_effect = [
            ResourceCollection(first_page),
            {"data": []},
        ]

        with self.assertRaisesMessage(TocOnlineGatewayError, "incomplete catalog"):
            self.gateway.list_item_families()

    def test_sales_lookup_matches_the_exact_reference_in_flat_v1_response(self):
        list_sales = self.transport.resources.sales.list_sales_documents
        matching = {"id": 3, "external_reference": "BOOKING-1"}
        list_sales.return_value = [
            {"id": 1, "external_reference": "BOOKING-10"},
            {"id": 2, "external_reference": "booking-1"},
            matching,
        ]

        self.assertEqual(self.gateway.find_sales_document(external_reference="BOOKING-1"), matching)
        list_sales.assert_called_once_with()

    def test_sales_lookup_rejects_duplicate_exact_references(self):
        self.transport.resources.sales.list_sales_documents.return_value = [
            {"id": 1, "external_reference": "BOOKING-1"},
            {"id": 2, "external_reference": "BOOKING-1"},
        ]

        with self.assertRaisesMessage(TocOnlineGatewayError, "duplicate fiscal references"):
            self.gateway.find_sales_document(external_reference="BOOKING-1")

    def test_sales_lookup_rejects_incomplete_or_invalid_collections(self):
        for response in (
            None,
            {"data": [], "links": {"next": "?page=2"}},
            {"data": [], "errors": [{"detail": "Temporary error"}]},
            [{"external_reference": "BOOKING-1"}],
        ):
            with self.subTest(response=response):
                self.transport.resources.sales.list_sales_documents.return_value = response
                with self.assertRaises(TocOnlineGatewayError):
                    self.gateway.find_sales_document(external_reference="BOOKING-1")

    def test_product_creation_preserves_alphanumeric_item_codes(self):
        self.transport._api_url.return_value = "https://example.invalid/api/products"
        self.transport._request.return_value.json.return_value = {"data": {"id": "p1"}}
        product = self.gateway.create_catalog_item("Product", item_code="OC-P-123")
        self.assertEqual(product["id"], "p1")
        payload = self.transport._request.call_args.kwargs["json"]
        self.assertEqual(payload["data"]["attributes"]["item_code"], "OC-P-123")

    def test_sales_operations_use_the_v2_sales_namespace(self):
        self.transport.resources.sales.list_sales_documents.return_value = ResourceCollection(
            {
                "data": [
                    {
                        "type": "commercial_sales_documents",
                        "id": "sale-1",
                        "attributes": {
                            "document_no": "FR 2026/1",
                            "external_reference": "BOOKING-1",
                        },
                    }
                ]
            }
        )
        self.transport.resources.sales.get_sales_document.return_value = resource(
            "commercial_sales_documents", "sale-1", document_no="FR 2026/1"
        )
        self.transport.resources.sales.create_sales_document.return_value = {"id": "sale-2"}

        found = self.gateway.find_sales_document(external_reference="BOOKING-1")
        retrieved = self.gateway.get_sales_document("sale-1")
        created = self.gateway.create_sales_document(document_type="FR", lines=[])

        self.assertEqual(found["id"], "sale-1")
        self.assertEqual(retrieved["attributes"]["document_no"], "FR 2026/1")
        self.assertEqual(created["id"], "sale-2")
        self.transport.resources.sales.list_sales_documents.assert_called_once_with()
        self.transport.resources.sales.create_sales_document.assert_called_once_with(
            body={"document_type": "FR", "lines": []}
        )

    def test_sales_document_requires_a_known_issued_wire_status(self):
        gateway = TocOnlineGateway(toconline)
        identity = FiscalDocumentIdentity("BOOKING-1", "FR", Decimal("12.30"))
        document = remote_fiscal_document("sale-1", "BOOKING-1", Decimal("12.30"))
        response = Mock(status_code=200, content=b"{}")

        with patch.object(toconline, "_request", return_value=response):
            for status in (1, 2, 3, "1", "2", "3"):
                with self.subTest(status=status):
                    response.json.return_value = {**document, "status": status}
                    self.assertEqual(
                        verify_sales_document(gateway, "sale-1", identity)["status"], status
                    )
            for status in (None, True, False, 0, 4, 5, "4", "draft", "cancelled", 1.0):
                with self.subTest(status=status):
                    response.json.return_value = {**document, "status": status}
                    with self.assertRaises(TocOnlineGatewayError):
                        verify_sales_document(gateway, "sale-1", identity)
            response.json.return_value = {
                key: value for key, value in document.items() if key != "status"
            }
            with self.assertRaises(TocOnlineGatewayError):
                verify_sales_document(gateway, "sale-1", identity)

    def test_sales_lookup_does_not_return_an_unrelated_document(self):
        self.transport.resources.sales.list_sales_documents.return_value = collection(
            "commercial_sales_documents", "unrelated-sale"
        )

        document = self.gateway.find_sales_document(external_reference="BOOKING-1")

        self.assertIsNone(document)

    @override_settings(TOCONLINE_DOCUMENT_MAX_BYTES=1024, TOCONLINE_TIMEOUT=7)
    def test_pdf_download_accepts_only_a_bounded_toconline_document(self):
        self.transport.api.documents.get_sales_document_print_url.return_value = {
            "data": {
                "attributes": {
                    "url": {
                        "scheme": "https",
                        "host": "integration.toconline.pt",
                        "port": 443,
                        "path": "/downloads/document-token",
                    }
                }
            }
        }
        document = one_page_pdf()
        response = FakeHttpResponse(document, content_length=len(document))
        http_get = Mock(return_value=response)
        gateway = TocOnlineGateway(self.transport, http_get=http_get)

        content = gateway.download_sales_document("sale-1")

        self.transport.api.documents.get_sales_document_print_url.assert_called_once_with(
            "sale-1", params={"filter[type]": "Document", "filter[copies]": 1}
        )
        self.assertEqual(content, document)
        self.assertTrue(response.closed)
        http_get.assert_called_once_with(
            "https://integration.toconline.pt:443/downloads/document-token",
            timeout=7,
            allow_redirects=False,
            stream=True,
        )

    def test_pdf_rate_limit_closes_stream_and_waits_for_a_new_request(self):
        limited_response = Response()
        limited_response.status_code = 429
        limited = HTTPError("private download token", response=limited_response)
        document = one_page_pdf()
        blocked_stream = Mock(spec=FakeHttpResponse)
        blocked_stream.raise_for_status.side_effect = limited
        healthy_stream = FakeHttpResponse(document, content_length=len(document))
        http_get = Mock(side_effect=(blocked_stream, healthy_stream))
        gateway = TocOnlineGateway(self.transport, http_get=http_get)
        self.transport.resources.sales.get_sales_document.return_value = remote_fiscal_document(
            "sale-1", "reference-1", Decimal("20.00")
        )
        print_url = self.transport.api.documents.get_sales_document_print_url
        print_location = {
            "data": {
                "attributes": {
                    "url": {
                        "scheme": "https",
                        "host": "integration.toconline.pt",
                        "path": "/downloads/document-token",
                    }
                }
            }
        }
        print_url.side_effect = (limited, print_location, print_location)
        identity = FiscalDocumentIdentity("reference-1", "FR", Decimal("20.00"))

        with self.assertRaises(TocOnlineRateLimited):
            download_verified_sales_document(gateway, "sale-1", identity)
        http_get.assert_not_called()
        with self.assertRaises(TocOnlineRateLimited):
            download_verified_sales_document(gateway, "sale-1", identity)
        http_get.assert_called_once()
        blocked_stream.close.assert_called_once()
        self.assertEqual(download_verified_sales_document(gateway, "sale-1", identity), document)
        self.assertEqual(print_url.call_count, 3)
        self.assertEqual(http_get.call_count, 2)

    def test_pdf_download_rejects_an_untrusted_host_without_requesting_it(self):
        self.transport.api.documents.get_sales_document_print_url.return_value = {
            "data": {
                "attributes": {
                    "url": {
                        "scheme": "https",
                        "host": "toconline.pt.attacker.example",
                        "path": "/public-file/document-token",
                    }
                }
            }
        }
        http_get = Mock()
        gateway = TocOnlineGateway(self.transport, http_get=http_get)

        with self.assertRaises(TocOnlineGatewayError):
            gateway.download_sales_document("sale-1")

        http_get.assert_not_called()

    def test_pdf_download_rejects_truncation_or_bytes_after_the_trailer(self):
        self.transport.api.documents.get_sales_document_print_url.return_value = {
            "data": {
                "attributes": {
                    "url": {
                        "scheme": "https",
                        "host": "integration.toconline.pt",
                        "path": "/downloads/document-token",
                    }
                }
            }
        }
        document = one_page_pdf()
        for invalid_pdf in (document.removesuffix(b"%%EOF\n"), document + b"unexpected"):
            with self.subTest(invalid_pdf=invalid_pdf):
                response = FakeHttpResponse(invalid_pdf, content_length=len(invalid_pdf))
                gateway = TocOnlineGateway(self.transport, http_get=Mock(return_value=response))
                with self.assertRaisesMessage(TocOnlineGatewayError, "invalid PDF"):
                    gateway.download_sales_document("sale-1")
                self.assertTrue(response.closed)

    @override_settings(TOCONLINE_DOCUMENT_MAX_BYTES=8)
    def test_pdf_download_closes_an_oversized_response(self):
        self.transport.api.documents.get_sales_document_print_url.return_value = {
            "data": {
                "attributes": {
                    "url": {
                        "scheme": "https",
                        "host": "integration.toconline.pt",
                        "path": "/public-file/document-token",
                    }
                }
            }
        }
        response = FakeHttpResponse(b"%PDF-too-large", content_length=14)
        gateway = TocOnlineGateway(self.transport, http_get=Mock(return_value=response))

        with self.assertRaises(TocOnlineGatewayError):
            gateway.download_sales_document("sale-1")

        self.assertTrue(response.closed)
