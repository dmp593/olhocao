import os
from pathlib import Path
from tempfile import TemporaryDirectory

from django.contrib.staticfiles.storage import StaticFilesStorage
from django.templatetags.static import static
from django.test import SimpleTestCase, override_settings


@override_settings(
    STATIC_URL="/static/",
    STORAGES={"staticfiles": {"BACKEND": "olhocao.static_storage.DevelopmentStaticFilesStorage"}},
)
class DevelopmentStaticFilesStorageTests(SimpleTestCase):
    def test_asset_versions_change_when_the_source_changes(self):
        names = ("css/styles.css", "js/components/slider.js", "images/services/park-play.webp")
        with TemporaryDirectory() as directory, override_settings(STATICFILES_DIRS=[directory]):
            for name in names:
                source = Path(directory) / name
                source.parent.mkdir(parents=True, exist_ok=True)
                source.write_text("first")

            original_urls = {name: static(name) for name in names}
            for name, url in original_urls.items():
                self.assertTrue(url.startswith(f"/static/{name}?v="))
                self.assertEqual(static(name), url)

            image = Path(directory) / names[-1]
            original_stat = image.stat()
            image.write_text("other")
            os.utime(image, ns=(original_stat.st_atime_ns, original_stat.st_mtime_ns + 1_000))
            self.assertNotEqual(static(names[-1]), original_urls[names[-1]])
            self.assertEqual(static(names[0]), original_urls[names[0]])

    def test_unmatched_paths_keep_the_standard_storage_url(self):
        for name in (
            "paws.svg",
            "css/missing.css",
            "css/../../outside.css",
            "https://example.com/css/external.css",
        ):
            with self.subTest(name=name):
                self.assertEqual(static(name), StaticFilesStorage().url(name))
