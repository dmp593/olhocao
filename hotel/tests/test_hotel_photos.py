from types import SimpleNamespace

from django.templatetags.static import static
from django.test import SimpleTestCase, TestCase

from hotel.templatetags.hotel_photos import hotel_offer_photo
from hotel.tests.factories import create_catalog_item, create_catalog_offer


class HotelPhotoTests(SimpleTestCase):
    def offer(self, code, *, kind="stay", image=None, level=None, type_image=None):
        return SimpleNamespace(
            catalog_item=SimpleNamespace(
                pk=1, item_code=code, booking_kind=kind, supersedes_id=None
            ),
            image=image,
            level_id=1 if level else None,
            level=level,
            catalog_type=SimpleNamespace(image=type_image),
            image_url="/media/configured.webp",
        )

    def test_only_confirmed_codes_receive_a_default_photo(self):
        for code, filename in (
            ("HOTEL-CI", "hotel-interior.webp"),
            ("HOTEL-CE", "hotel-stay.webp"),
            ("HOTEL-EF", "hotel-family.webp"),
        ):
            with self.subTest(code=code):
                self.assertEqual(
                    hotel_offer_photo(self.offer(code)), static(f"images/services/{filename}")
                )
        self.assertEqual(hotel_offer_photo(self.offer("UNKNOWN")), "")
        self.assertEqual(hotel_offer_photo(self.offer("HOTEL-CI", kind="other")), "")

    def test_configured_offer_level_or_type_image_takes_precedence(self):
        for offer in (
            self.offer("HOTEL-CI", image="photo.webp"),
            self.offer("HOTEL-CI", level=SimpleNamespace(image="photo.webp")),
            self.offer("HOTEL-CI", type_image="photo.webp"),
        ):
            with self.subTest(offer=offer):
                self.assertEqual(hotel_offer_photo(offer), "/media/configured.webp")

    def test_versioned_price_inherits_only_confirmed_photo(self):
        offer = self.offer("OC-S-00000001")
        offer.catalog_item.supersedes_id = 2
        offer.catalog_item.supersedes = SimpleNamespace(
            pk=2, item_code="HOTEL-CI", supersedes_id=None
        )
        self.assertEqual(hotel_offer_photo(offer), static("images/services/hotel-interior.webp"))


class HotelPhotoVersionIntegrationTests(TestCase):
    def test_published_successors_keep_their_confirmed_images(self):
        for original_code, filename in (
            ("HOTEL-CI", "hotel-interior.webp"),
            ("HOTEL-CE", "hotel-stay.webp"),
            ("HOTEL-EF", "hotel-family.webp"),
        ):
            with self.subTest(original_code=original_code):
                original = create_catalog_item(remote_id=original_code)
                successor = create_catalog_item(remote_id=f"OC-S-{original.pk:08d}")
                successor.supersedes = original
                successor.save(update_fields=("supersedes",))
                offer = create_catalog_offer(successor)
                self.assertEqual(hotel_offer_photo(offer), static(f"images/services/{filename}"))
