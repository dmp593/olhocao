import json
import re
from datetime import timedelta

from django.test import TestCase, override_settings
from django.urls import reverse

from activities.tests.factories import create_catalog_type, create_session
from frontoffice.models import SiteSettings
from hotel.models import BookingStatus
from hotel.tests.factories import create_account, create_booking


@override_settings(PUBLIC_BASE_URL="https://public.example")
class MetadataTests(TestCase):
    def test_public_metadata_uses_configured_origin_and_no_query(self):
        settings = SiteSettings.current()
        settings.primary_phone = '+351 "<123>'
        settings.save(update_fields=("primary_phone",))
        for name in (
            "frontoffice:home",
            "frontoffice:pricing",
            "hotel:public",
            "activities:offering_list",
        ):
            with self.subTest(name=name):
                path = reverse(name)
                response = self.client.get(path + "?secret=do-not-index", HTTP_ACCEPT_LANGUAGE="pt")
                self.assertEqual(response.status_code, 200)
                head = response.content.decode().split("</head>")[0]
                self.assertIn(f'<link rel="canonical" href="https://public.example{path}">', head)
                self.assertNotIn("do-not-index", head)
                self.assertNotIn("www.olhocao.pt", head)
                self.assertNotIn("cãopanheiro", head)
                self.assertIn('content="Hotel, ATL e treino para o seu cão em Leiria."', head)
                scripts = re.findall(
                    r'<script type="application/ld\+json"[^>]*>(.*?)</script>', head, re.S
                )
                self.assertEqual(len(scripts), 2)
                business = json.loads(scripts[0])
                self.assertEqual(business["telephone"], settings.primary_phone)
                self.assertTrue(business["image"].startswith("https://public.example/static/"))
                self.assertNotIn("<script>\u003c123\u003e", head)

    def test_private_and_password_reset_heads_never_publish_urls(self):
        for path in (
            reverse("accounts:login"),
            reverse("accounts:password_reset"),
            "/accounts/reset/MQ/secret-token/",
        ):
            response = self.client.get(path + "?next=secret-query")
            head = response.content.decode().split("</head>")[0]
            self.assertContains(response, 'name="robots" content="noindex, nofollow"')
            self.assertNotIn('rel="canonical"', head)
            self.assertNotIn('property="og:url"', head)
            self.assertNotIn("secret-token", head)
            self.assertNotIn("secret-query", head)

    def test_booking_and_session_titles_are_localized_without_customer_data(self):
        account = create_account(username="metadata-private-customer")
        booking, _ = create_booking(account, status=BookingStatus.PAID)
        self.client.force_login(account.user)
        session = self.client.session
        session["booking_data"] = {
            "customer_id": account.pk,
            "offer_id": str(booking.stays.first().catalog_offer_id),
            "pet_ids": [str(booking.stays.first().pet_id)],
            "start_date": str(booking.latest_end_date),
            "end_date": str(booking.latest_end_date + timedelta(days=1)),
        }
        session.save()
        activity = create_session(catalog_type=create_catalog_type(), starts_in_days=3)
        cases = (
            (reverse("hotel:booking_list"), "Hotel bookings", "Reservas de hotel"),
            (
                reverse("hotel:booking_detail", args=[booking.pk]),
                "Booking details",
                "Detalhes da reserva",
            ),
            (
                reverse("hotel:booking_cancel_confirm", args=[booking.pk]),
                "Cancel booking",
                "Cancelar reserva",
            ),
            (
                reverse("hotel:booking_modify", args=[booking.pk]),
                "Change booking dates",
                "Alterar datas da reserva",
            ),
            (reverse("hotel:booking_services"), "Add services", "Adicionar serviços"),
            (reverse("hotel:booking_review"), "Review your booking", "Rever a sua reserva"),
            (
                reverse("hotel:booking_success", args=[booking.pk]),
                "Booking confirmation",
                "Confirmação da reserva",
            ),
            (
                reverse("activities:reserve", args=[activity.pk]),
                "Reserve a session",
                "Reservar uma sessão",
            ),
        )
        for path, en, pt in cases:
            for lang, title in (("en", en), ("pt", pt)):
                with self.subTest(path=path, lang=lang):
                    response = self.client.get(path, HTTP_ACCEPT_LANGUAGE=lang)
                    self.assertContains(response, f"<title>{title} · Olhó Cão</title>", html=False)
                    self.assertNotContains(response, "metadata-private-customer</title>")
                    self.assertContains(response, 'name="robots" content="noindex, nofollow"')
