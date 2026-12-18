from django.test import TestCase
from django.urls import reverse

from frontoffice.models import SiteSettings


class ContactLocationTests(TestCase):
    def test_editable_address_and_single_directions_link_render_without_iframe(self):
        settings = SiteSettings.current()
        settings.address_line_1 = "Rua de Exemplo, 12"
        settings.address_line_2 = "2400-000 Leiria"
        settings.directions_url = "https://maps.google.com/example"
        settings.save(update_fields=["address_line_1", "address_line_2", "directions_url"])
        for language in ("pt", "en"):
            with self.subTest(language=language):
                response = self.client.get(
                    reverse("frontoffice:contact_us"), HTTP_ACCEPT_LANGUAGE=language
                )
                self.assertContains(response, "Rua de Exemplo, 12")
                self.assertContains(response, "2400-000 Leiria")
                self.assertContains(response, 'href="https://maps.google.com/example"', count=1)
                self.assertContains(response, 'data-map-toggle aria-expanded="false"')
                self.assertNotContains(response, "<iframe")
