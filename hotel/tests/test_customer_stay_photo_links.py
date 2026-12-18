from copy import copy

from django.test import TestCase
from django.urls import reverse

from hotel.customer_bookings import with_customer_booking_payment
from hotel.models import BookingStatus, BookingStayMedia
from hotel.tests.factories import create_account, create_booking, create_pet


class CustomerStayPhotoLinkTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.customer = create_account(username="stay-photo-owner")
        cls.public_dog = create_pet(cls.customer, name="Tico")
        cls.no_photo_dog = create_pet(cls.customer, name="Pipa")
        cls.booking, cls.published_stay = create_booking(
            cls.customer,
            pet=cls.public_dog,
            status=BookingStatus.PAID,
        )
        cls.empty_stay = copy(cls.published_stay)
        cls.empty_stay.pk = None
        cls.empty_stay.pet = cls.no_photo_dog
        cls.empty_stay.save()
        BookingStayMedia.objects.create(
            stay=cls.published_stay, file="stay_media/example.webp", content_type="image/webp"
        )

    def test_booking_list_and_owner_home_only_link_the_dog_with_published_media(self):
        self.client.force_login(self.customer.user)
        booking_detail = reverse("hotel:booking_detail", args=(self.booking.pk,))
        published_url = f"{booking_detail}#stay-{self.published_stay.pk}-media"
        empty_url = f"{booking_detail}#stay-{self.empty_stay.pk}-media"
        for route in ("hotel:booking_list", "accounts:dashboard"):
            with self.subTest(route=route):
                response = self.client.get(reverse(route), HTTP_ACCEPT_LANGUAGE="en")
                self.assertContains(response, f'href="{published_url}"', count=1)
                self.assertContains(response, "Photos for Tico")
                self.assertNotContains(response, empty_url)
                self.assertNotContains(response, "Photos for Pipa")
        self.assertContains(
            self.client.get(published_url), f'id="stay-{self.published_stay.pk}-media"'
        )

        someone_else = create_account(username="another-stay-photo-owner")
        self.client.force_login(someone_else.user)
        self.assertNotContains(self.client.get(reverse("hotel:booking_list")), published_url)
        self.assertEqual(self.client.get(published_url).status_code, 404)

    def test_photo_availability_is_loaded_with_the_existing_booking_cards(self):
        booking = with_customer_booking_payment(self.customer.bookings.all()).get(
            pk=self.booking.pk
        )
        with self.assertNumQueries(0):
            self.assertEqual(
                {stay.pk: stay.has_published_media for stay in booking.stays.all()},
                {self.published_stay.pk: True, self.empty_stay.pk: False},
            )
