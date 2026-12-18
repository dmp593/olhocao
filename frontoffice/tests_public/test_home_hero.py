from django.test import TestCase
from django.urls import reverse

from frontoffice.models import HomeSlide, HomeSlideKind


class HomeHeroTests(TestCase):
    def test_no_slides_has_a_visible_main_heading(self):
        HomeSlide.objects.update(is_active=False)
        response = self.client.get(reverse("frontoffice:home"), HTTP_ACCEPT_LANGUAGE="en")
        self.assertContains(
            response,
            '<h1 class="ui-title">Hotel, daycare and dog training in Leiria</h1>',
            html=True,
        )
        self.assertNotContains(response, 'class="slider-container')

    def test_one_slide_has_a_heading_without_carousel_controls(self):
        HomeSlide.objects.update(is_active=False)
        HomeSlide.objects.create(
            kind=HomeSlideKind.HERO,
            title="A dog's stay",
            description="Care and company.",
            image_alt="A dog",
            static_image_path="images/services/hotel-stay.webp",
        )
        response = self.client.get(reverse("frontoffice:home"), HTTP_ACCEPT_LANGUAGE="en")
        self.assertContains(
            response,
            '<h1 class="sr-only">Hotel, daycare and dog training in Leiria</h1>',
            html=True,
        )
        self.assertNotContains(response, 'class="slider-arrow')
        self.assertNotContains(response, 'class="slider-indicator')
        self.assertNotContains(response, 'class="slider-rotation')
