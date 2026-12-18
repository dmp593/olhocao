from importlib import reload
from io import BytesIO
from pathlib import Path
from tempfile import TemporaryDirectory

from django.conf import settings
from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import connection
from django.test import TestCase, override_settings
from django.test.utils import CaptureQueriesContext
from django.urls import clear_url_caches, reverse
from django.utils import timezone
from PIL import Image

from activities.models import Trainer
from hotel.tests.factories import create_account, create_pet
from olhocao import urls
from pets.models import Pet


@override_settings(
    STORAGES={
        **settings.STORAGES,
        "staticfiles": {"BACKEND": "django.contrib.staticfiles.storage.StaticFilesStorage"},
    },
    SECURE_SSL_REDIRECT=False,
)
class PrivatePhotoTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.customer = create_account(username="photo-customer")
        cls.other = create_account(username="other-photo-customer")
        cls.staff = create_account(username="photo-staff", staff=True)
        cls.dog = create_pet(cls.customer, name="Noz")
        cls.dog.photo = "pets/sample.png"
        cls.dog.save(update_fields=["photo"])
        cls.trainer = Trainer.objects.create(
            name="Training example", image="activities/trainers/sample.png"
        )

    def setUp(self):
        self.storage = TemporaryDirectory()
        self.addCleanup(self.storage.cleanup)
        self.enterContext(self.settings(MEDIA_ROOT=self.storage.name))
        output = BytesIO()
        Image.new("RGB", (4, 4), "green").save(output, "PNG")
        self.image = output.getvalue()
        self.write_image(self.dog.photo.name)
        self.write_image(self.trainer.image.name)

    def write_image(self, name):
        path = Path(self.storage.name) / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(self.image)
        return path

    def assert_private_png(self, response):
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.headers["Content-Type"], "image/png")
        self.assertEqual(response.headers["Cache-Control"], "private, no-store")
        self.assertEqual(response.headers["X-Content-Type-Options"], "nosniff")
        self.assertEqual(b"".join(response.streaming_content), self.image)

    def test_pet_photo_is_available_only_to_owner_and_staff(self):
        url = reverse("pets:photo", args=(self.dog.pk,))
        self.assertEqual(self.client.get(url).status_code, 302)
        self.client.force_login(self.other.user)
        self.assertEqual(self.client.get(url).status_code, 404)
        for user in (self.customer.user, self.staff.user):
            self.client.force_login(user)
            self.assert_private_png(self.client.get(url))
        self.client.force_login(self.customer.user)
        Pet.objects.filter(pk=self.dog.pk).update(deleted_at=timezone.now())
        self.assertEqual(self.client.get(url).status_code, 404)
        self.client.force_login(self.staff.user)
        self.assert_private_png(self.client.get(url))

    def test_missing_and_invalid_photo_files_return_404(self):
        self.client.force_login(self.customer.user)
        url = self.dog.photo_url
        path = Path(self.storage.name) / self.dog.photo.name
        path.write_bytes(b"<svg xmlns='http://www.w3.org/2000/svg'></svg>")
        self.assertEqual(self.client.get(url).status_code, 404)
        path.unlink()
        self.assertEqual(self.client.get(url).status_code, 404)
        Pet.objects.filter(pk=self.dog.pk).update(photo="")
        self.assertEqual(self.client.get(url).status_code, 404)

    def test_trainer_photo_and_editor_are_staff_only(self):
        url = reverse("backoffice:trainer_photo", args=(self.trainer.pk,))
        self.client.force_login(self.customer.user)
        self.assertEqual(self.client.get(url).status_code, 403)
        self.client.force_login(self.staff.user)
        self.assert_private_png(self.client.get(url))
        list_url = reverse("backoffice:trainers")
        edit_url = reverse("backoffice:trainer_edit", args=(self.trainer.pk,))
        for page in (list_url, edit_url):
            response = self.client.get(page)
            self.assertContains(response, url)
            self.assertNotContains(response, "/media/activities/trainers/")

    def test_localized_pet_editor_and_private_photo_destination(self):
        self.client.force_login(self.customer.user)
        for language, heading in (("pt", "Editar cão"), ("en", "Edit dog")):
            with self.subTest(language=language):
                self.client.cookies[settings.LANGUAGE_COOKIE_NAME] = language
                response = self.client.get(reverse("pets:update", args=(self.dog.pk,)))
                self.assertContains(response, heading)
                self.assertContains(response, self.dog.photo_url)
                self.assertNotContains(response, "/media/pets/")

    def test_owner_can_replace_and_remove_a_photo_in_the_editor(self):
        self.client.force_login(self.customer.user)
        edit_url = reverse("pets:update", args=(self.dog.pk,))
        detail_url = reverse("pets:detail", args=(self.dog.pk,))
        dog_details = {
            "name": self.dog.name,
            "breed": self.dog.breed,
            "gender": self.dog.gender,
            "birthdate": self.dog.birthdate.isoformat(),
        }
        response = self.client.post(
            edit_url,
            {**dog_details, "photo": SimpleUploadedFile("new.png", self.image, "image/png")},
        )
        self.assertRedirects(response, reverse("pets:list"))
        dog = Pet.objects.get(pk=self.dog.pk)
        self.assertNotEqual(dog.photo.name, self.dog.photo.name)
        self.assert_private_png(self.client.get(dog.photo_url))
        response = self.client.post(edit_url, {**dog_details, "photo-clear": "on"})
        self.assertRedirects(response, reverse("pets:list"))
        self.assertNotContains(self.client.get(detail_url), dog.photo_url)
        self.assertEqual(self.client.get(dog.photo_url).status_code, 404)

    def test_images_on_portal_staff_and_booking_pages_add_no_per_dog_queries(self):
        def query_count(url, user):
            self.client.force_login(user)
            with CaptureQueriesContext(connection) as captured:
                response = self.client.get(url)
            self.assertContains(response, self.dog.photo_url)
            return len(captured)

        pages = (
            (reverse("accounts:dashboard"), self.customer.user),
            (reverse("hotel:booking_stay"), self.customer.user),
            (reverse("backoffice:user_detail", args=(self.customer.user_id,)), self.staff.user),
        )
        initial = [query_count(url, user) for url, user in pages]
        for name in ("Bola", "Nuvem"):
            dog = create_pet(self.customer, name=name)
            dog.photo = self.dog.photo.name
            dog.save(update_fields=["photo"])
        self.assertEqual([query_count(url, user) for url, user in pages], initial)

    def test_debug_media_urls_serve_only_public_directories(self):
        for directory in ("catalog", "frontoffice", "stay_media", "tmp"):
            self.write_image(f"{directory}/sample.png")
        try:
            with self.settings(DEBUG=True):
                reload(urls)
                clear_url_caches()
                for path in (
                    self.dog.photo.name,
                    self.trainer.image.name,
                    "stay_media/sample.png",
                    "tmp/sample.png",
                ):
                    self.assertEqual(self.client.get(f"/media/{path}").status_code, 404)
                for path in ("catalog/sample.png", "frontoffice/sample.png"):
                    self.assertEqual(self.client.get(f"/media/{path}").status_code, 200)
        finally:
            reload(urls)
            clear_url_caches()
