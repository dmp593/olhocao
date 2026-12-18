from html.parser import HTMLParser

from django.templatetags.static import static
from django.test import TestCase
from django.urls import reverse


class VideoParser(HTMLParser):
    def __init__(self):
        super().__init__()
        self.videos = []
        self.headings = []

    def handle_starttag(self, tag, attrs):
        if tag == "video":
            self.videos.append(dict(attrs))
        if tag == "h2":
            self.headings.append(dict(attrs))


class FacilityVideoTests(TestCase):
    def test_video_uses_real_poster_and_does_not_preload_in_both_languages(self):
        for language in ("pt", "en"):
            with self.subTest(language=language):
                response = self.client.get(
                    reverse("frontoffice:about_us"), HTTP_ACCEPT_LANGUAGE=language
                )
                self.assertEqual(response.status_code, 200)
                parser = VideoParser()
                parser.feed(response.content.decode())
                self.assertEqual(len(parser.videos), 1)
                video = parser.videos[0]
                self.assertEqual(video["src"], static("frontoffice/about-us/facility.mp4"))
                self.assertEqual(
                    video["poster"], static("frontoffice/about-us/facility-poster.webp")
                )
                self.assertEqual(video["preload"], "none")
                self.assertIn("controls", video)
                self.assertIn("playsinline", video)
                self.assertNotIn("autoplay", video)
                self.assertEqual(video["aria-labelledby"], "facility-video-title")
                self.assertEqual(
                    sum(heading.get("id") == "facility-video-title" for heading in parser.headings),
                    1,
                )
