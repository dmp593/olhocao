import io
import random
import tempfile
from pathlib import Path
from unittest.mock import patch

from django.core.exceptions import ValidationError
from django.core.files.uploadedfile import SimpleUploadedFile
from django.templatetags.static import static
from django.test import SimpleTestCase, TestCase, override_settings
from PIL import Image, ImageCms

from backoffice.catalog_forms import CatalogLevelForm, CatalogOfferForm, CatalogTypeForm
from backoffice.forms import HomeSlideForm, TeamMemberForm, TestimonialForm
from frontoffice.models import TeamMember
from olhocao.public_image_fields import FrontofficePublicImageField, PublicImageField


def encoded_image(image, image_format, **kwargs):
    out = io.BytesIO()
    image.save(out, image_format, **kwargs)
    return out.getvalue()


def upload(filename, data):
    return SimpleUploadedFile(filename, data)


class PublicImageUploadTests(SimpleTestCase):
    def test_jpeg_rotates_and_strips_exif_preserving_icc(self):
        image = Image.new("RGB", (6, 4), "red")
        exif = Image.Exif()
        exif[274] = 6
        exif[270] = "private note"
        profile = ImageCms.ImageCmsProfile(ImageCms.createProfile("sRGB")).tobytes()
        result = PublicImageField().clean(
            upload("camera.jpg", encoded_image(image, "JPEG", exif=exif, icc_profile=profile))
        )
        self.assertEqual(result.name, "camera.webp")
        with Image.open(result) as saved:
            self.assertEqual(saved.format, "WEBP")
            self.assertEqual(saved.size, (4, 6))
            self.assertFalse(saved.getexif())
            self.assertEqual(saved.info.get("icc_profile"), profile)

    def test_transparency_and_native_dimensions_are_retained(self):
        image = Image.new("RGBA", (19, 13), (12, 24, 36, 0))
        result = PublicImageField().clean(upload("transparent.png", encoded_image(image, "PNG")))
        with Image.open(result) as saved:
            self.assertEqual(saved.size, (19, 13))
            self.assertEqual(saved.getpixel((0, 0))[3], 0)

    def test_palette_transparency_survives_conversion(self):
        image = Image.new("P", (7, 5), 0)
        image.putpalette([255, 0, 0] + [0, 0, 0] * 255)
        data = encoded_image(image, "PNG", transparency=0)
        result = PublicImageField().clean(upload("palette.png", data))
        with Image.open(result) as saved:
            self.assertEqual(saved.getpixel((0, 0))[3], 0)

    def test_valid_webp_is_not_recompressed_and_metadata_is_removed(self):
        image = Image.new("RGB", (10, 7), "blue")
        original = encoded_image(image, "WEBP", quality=92)
        result = PublicImageField().clean(upload("same.webp", original))
        self.assertEqual(result.read(), original)
        exif = Image.Exif()
        exif[270] = "private note"
        with_meta = encoded_image(image, "WEBP", quality=92, exif=exif, xmp=b"private xmp")
        cleaned = PublicImageField().clean(upload("photo.webp", with_meta)).read()
        self.assertNotIn(b"private note", cleaned)
        self.assertNotIn(b"private xmp", cleaned)
        with Image.open(io.BytesIO(cleaned)) as saved:
            self.assertEqual(saved.size, (10, 7))
            self.assertFalse(saved.getexif())

    def test_animated_gif_keeps_frames_timing_and_discards_comments(self):
        frames = [Image.new("RGB", (8, 8), color) for color in ("red", "blue")]
        data = encoded_image(
            frames[0],
            "GIF",
            save_all=True,
            append_images=frames[1:],
            duration=[100, 250],
            loop=0,
            comment=b"private comment",
        )
        result = PublicImageField().clean(upload("animation.gif", data))
        self.assertEqual(result.name, "animation.gif")
        self.assertNotIn(b"private comment", result.read())
        result.seek(0)
        with Image.open(result) as saved:
            self.assertEqual(saved.n_frames, 2)
            self.assertEqual(saved.info["loop"], 0)
            self.assertEqual(saved.info["duration"], 100)
            saved.seek(1)
            self.assertEqual(saved.info["duration"], 250)

    def test_animated_webp_keeps_frames_and_discards_metadata(self):
        frames = [Image.new("RGB", (8, 8), color) for color in ("red", "blue")]
        data = encoded_image(
            frames[0],
            "WEBP",
            save_all=True,
            append_images=frames[1:],
            duration=[100, 250],
            loop=0,
            xmp=b"private xmp",
        )
        result = PublicImageField().clean(upload("animation.webp", data))
        self.assertNotIn(b"private xmp", result.read())
        result.seek(0)
        with Image.open(result) as saved:
            self.assertEqual(saved.n_frames, 2)
            self.assertEqual(saved.info["loop"], 0)
            saved.seek(1)
            saved.load()

    def test_invalid_or_mismatched_images_fail_without_server_error(self):
        jpeg = encoded_image(Image.new("RGB", (4, 4)), "JPEG")
        for name, data in (("broken.jpg", jpeg[:40]), ("pretend.png", jpeg), ("evil.svg", b"x")):
            with self.subTest(name=name), self.assertRaises(ValidationError):
                PublicImageField().clean(upload(name, data))

    def test_limits_apply_to_input_and_result(self):
        rng = random.Random(21)
        raw = bytes(rng.randrange(256) for _ in range(128 * 128 * 3))
        image = Image.frombytes("RGB", (128, 128), raw)
        jpeg = encoded_image(image, "JPEG", quality=15)
        converted = PublicImageField().clean(upload("noise.jpg", jpeg)).read()
        self.assertGreater(len(converted), len(jpeg))
        with override_settings(CATALOG_IMAGE_MAX_UPLOAD_BYTES=len(jpeg) - 1):
            with self.assertRaises(ValidationError):
                PublicImageField().clean(upload("noise.jpg", jpeg))
        with override_settings(CATALOG_IMAGE_MAX_UPLOAD_BYTES=len(jpeg) + 1):
            with self.assertRaises(ValidationError):
                PublicImageField().clean(upload("noise.jpg", jpeg))

    def test_missing_webp_codec_has_a_useful_error(self):
        jpeg = encoded_image(Image.new("RGB", (4, 4)), "JPEG")
        with patch("olhocao.public_image_fields.features.check", return_value=False):
            with self.assertRaisesMessage(ValidationError, "WebP support is unavailable"):
                PublicImageField().clean(upload("photo.jpg", jpeg))

    def test_every_public_management_form_uses_the_field(self):
        for form in (HomeSlideForm, TeamMemberForm, TestimonialForm):
            self.assertIsInstance(form.base_fields["image"], FrontofficePublicImageField)
        for form in (CatalogTypeForm, CatalogLevelForm, CatalogOfferForm):
            self.assertIsInstance(form.base_fields["image"], PublicImageField)

    def test_team_portrait_fallback_does_not_override_uploaded_or_other_photos(self):
        for name in ("luis", "suse", "diogo"):
            member = TeamMember(static_image_path=f"frontoffice/about-us/trainers/{name}.jpg")
            self.assertEqual(
                member.public_image_url, static(f"frontoffice/about-us/trainers/{name}.webp")
            )
        member = TeamMember(static_image_path="images/services/training.webp")
        self.assertEqual(member.public_image_url, static("images/services/training.webp"))
        member.image.name = "custom/team.png"
        self.assertEqual(member.public_image_url, member.image.url)

    def test_team_portrait_uses_original_when_webp_is_missing_in_manifest(self):
        original = "frontoffice/about-us/trainers/luis.jpg"
        member = TeamMember(static_image_path=original)

        def resolve(path):
            if path.endswith(".webp"):
                raise ValueError("Missing manifest entry")
            return f"/static/{path}"

        with patch("frontoffice.models.static", side_effect=resolve):
            self.assertEqual(member.public_image_url, f"/static/{original}")

    def test_existing_file_is_not_read_or_replaced_when_editing_text(self):
        existing = object()
        self.assertIs(PublicImageField(required=False).clean(None, initial=existing), existing)

    def test_static_webp_with_exif_rotation_is_normalized(self):
        exif = Image.Exif()
        exif[274] = 6
        data = encoded_image(Image.new("RGB", (6, 4), "green"), "WEBP", exif=exif)
        result = PublicImageField().clean(upload("rotated.webp", data))
        with Image.open(result) as saved:
            self.assertEqual(saved.size, (4, 6))
            self.assertFalse(saved.getexif())

    def test_animated_webp_with_exif_rotation_requires_manual_correction(self):
        exif = Image.Exif()
        exif[274] = 6
        frames = [Image.new("RGB", (6, 4), color) for color in ("red", "blue")]
        data = encoded_image(
            frames[0],
            "WEBP",
            save_all=True,
            append_images=frames[1:],
            duration=100,
            exif=exif,
        )
        with self.assertRaisesMessage(ValidationError, "correct the orientation"):
            PublicImageField().clean(upload("rotated-animation.webp", data))

    def test_grayscale_alpha_is_preserved(self):
        data = encoded_image(Image.new("LA", (7, 5), (128, 0)), "PNG")
        result = PublicImageField().clean(upload("transparent.png", data))
        with Image.open(result) as saved:
            self.assertEqual(saved.getpixel((0, 0))[3], 0)

    def test_animation_resource_limit_is_enforced(self):
        frames = [Image.new("RGB", (8, 8), color) for color in ("red", "blue")]
        data = encoded_image(frames[0], "GIF", save_all=True, append_images=frames[1:])
        with patch("olhocao.public_image_fields.MAX_ANIMATION_FRAMES", 1):
            with self.assertRaises(ValidationError):
                PublicImageField().clean(upload("animation.gif", data))


class PublicImageFormIntegrationTests(TestCase):
    def test_catalog_upload_is_converted_once_and_text_edit_reuses_file(self):
        with tempfile.TemporaryDirectory() as directory, override_settings(MEDIA_ROOT=directory):
            data = {
                "name_pt": "Categoria de teste",
                "name_en": "Test category",
                "slug": "photos-test",
                "workflow": "flexible",
                "default_cancellation_notice_hours": "24",
                "order": "0",
                "is_active": "on",
            }
            original = encoded_image(Image.new("RGB", (6, 4), "red"), "JPEG")
            form = CatalogTypeForm(data, {"image": upload("original.jpg", original)})
            self.assertTrue(form.is_valid(), form.errors)
            item = form.save()
            self.assertTrue(item.image.name.endswith(".webp"))
            path = Path(item.image.path)
            self.assertTrue(path.is_file())
            stored = path.read_bytes()
            data["name_pt"] = "Categoria alterada"
            edit = CatalogTypeForm(data, instance=item)
            self.assertTrue(edit.is_valid(), edit.errors)
            edited = edit.save()
            self.assertEqual(Path(edited.image.path), path)
            self.assertEqual(path.read_bytes(), stored)
            self.assertEqual([p for p in Path(directory).rglob("*") if p.is_file()], [path])
            replacement = encoded_image(Image.new("RGB", (6, 4), "blue"), "PNG")
            edited_form = CatalogTypeForm(
                data, {"image": upload("new.png", replacement)}, instance=edited
            )
            self.assertTrue(edited_form.is_valid(), edited_form.errors)
            replaced = edited_form.save()
            self.assertNotEqual(Path(replaced.image.path), path)
            self.assertEqual(path.read_bytes(), stored)
            self.assertTrue(Path(replaced.image.path).is_file())
