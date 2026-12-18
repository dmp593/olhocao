import base64
import io
import struct
import tempfile
import zlib
from pathlib import Path
from unittest.mock import patch
from uuid import uuid4

from django.core.files.base import File
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import SimpleTestCase, TestCase, override_settings
from django.urls import reverse
from PIL import Image

from hotel.media_views import _video_range_response
from hotel.models import BookingStayMedia
from hotel.tests.factories import create_account, create_booking


def png_bytes():
    output = io.BytesIO()
    Image.new("RGB", (2, 2), color="blue").save(output, format="PNG")
    return output.getvalue()


class StayMediaUploadTests(TestCase):
    def setUp(self):
        self.temporary_media = tempfile.TemporaryDirectory()
        self.override = override_settings(
            MEDIA_ROOT=self.temporary_media.name,
            STAY_MEDIA_MAX_UPLOAD_BYTES=1024,
        )
        self.override.enable()
        self.customer = create_account()
        self.staff = create_account(username="staff", staff=True)
        self.booking, self.stay = create_booking(self.customer)
        self.url = reverse("hotel:stay_media_upload", kwargs={"pk": self.stay.pk})

    def tearDown(self):
        self.override.disable()
        self.temporary_media.cleanup()

    def upload(
        self, content, *, filename="photo.png", content_type="image/png", declared_size=None
    ):
        return self.client.post(
            self.url,
            {
                "chunk": SimpleUploadedFile("chunk", content),
                "upload_id": str(uuid4()),
                "chunk_index": "0",
                "total_chunks": "1",
                "size": str(len(content) if declared_size is None else declared_size),
                "filename": filename,
                "content_type": content_type,
            },
        )

    def store_video(self, content):
        relative = f"stay_media/{self.stay.pk}/sample.mp4"
        path = Path(self.temporary_media.name) / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(content)
        media = BookingStayMedia.objects.create(
            stay=self.stay,
            file=relative,
            content_type="video/mp4",
            original_filename="sample.mp4",
            size=len(content),
            created_by=self.staff.user,
        )
        return media, reverse(
            "hotel:stay_media_download", kwargs={"pk": self.stay.pk, "media_id": media.pk}
        )

    def test_only_staff_can_upload(self):
        self.client.force_login(self.customer.user)

        response = self.upload(png_bytes())

        self.assertEqual(response.status_code, 403)
        self.assertEqual(BookingStayMedia.objects.count(), 0)

    def test_valid_image_content_is_stored_under_generated_name(self):
        self.client.force_login(self.staff.user)

        response = self.upload(png_bytes(), filename="../../customer-photo.png")

        self.assertEqual(response.status_code, 200)
        media = BookingStayMedia.objects.get()
        self.assertEqual(media.original_filename, "customer-photo.png")
        self.assertTrue(media.file.name.startswith(f"stay_media/{self.stay.pk}/"))
        self.assertNotIn("..", media.file.name)
        self.assertTrue(Path(media.file.path).is_file())

    def test_declared_image_with_invalid_bytes_is_rejected(self):
        self.client.force_login(self.staff.user)

        response = self.upload(b"this is not an image")

        self.assertEqual(response.status_code, 400)
        self.assertEqual(BookingStayMedia.objects.count(), 0)

    def test_corrupt_png_checksum_is_rejected_with_translated_message_and_cleaned_up(self):
        self.client.force_login(self.staff.user)
        corrupt_png = base64.b64decode(
            "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/"
            "x8AAwMCAO+/rYkAAAAASUVORK5CYII="
        )
        response = self.client.post(
            self.url,
            {
                "chunk": SimpleUploadedFile("chunk", corrupt_png),
                "upload_id": str(uuid4()),
                "chunk_index": "0",
                "total_chunks": "1",
                "size": str(len(corrupt_png)),
                "filename": "damaged.png",
                "content_type": "image/png",
            },
            HTTP_ACCEPT_LANGUAGE="pt",
        )
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.json()["code"], "invalid_content")
        self.assertEqual(
            response.json()["error"],
            "O ficheiro é inválido ou está danificado. Escolha outro ficheiro.",
        )
        self.assertEqual(BookingStayMedia.objects.count(), 0)
        self.assertFalse(any(Path(self.temporary_media.name).rglob("*.png")))

    def test_image_with_enormous_claimed_dimensions_is_rejected(self):
        self.client.force_login(self.staff.user)
        png = bytearray(png_bytes())
        png[16:24] = struct.pack(">II", 40_000, 40_000)
        png[29:33] = struct.pack(">I", zlib.crc32(png[12:29]))
        response = self.upload(bytes(png))
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.json()["code"], "invalid_content")
        self.assertFalse(BookingStayMedia.objects.exists())
        self.assertFalse(any(Path(self.temporary_media.name).rglob("*.png")))

    def test_truncated_jpeg_that_can_be_opened_is_rejected(self):
        self.client.force_login(self.staff.user)
        output = io.BytesIO()
        Image.new("RGB", (4, 4), color="blue").save(output, format="JPEG")
        truncated = output.getvalue()[:-2]
        # Pillow can identify and verify the header without decoding the truncated pixels.
        with Image.open(io.BytesIO(truncated)) as image:
            image.verify()
        response = self.upload(truncated, filename="photo.jpg", content_type="image/jpeg")
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.json()["code"], "invalid_content")
        self.assertFalse(BookingStayMedia.objects.exists())
        self.assertFalse(any(Path(self.temporary_media.name).rglob("*.jpg")))

    def test_video_upload_shorter_than_declared_is_rejected(self):
        self.client.force_login(self.staff.user)
        response = self.upload(
            b"\x00\x00\x00\x18ftypisom",
            filename="video.mp4",
            content_type="video/mp4",
            declared_size=24,
        )
        self.assertEqual(response.status_code, 400)
        self.assertFalse(BookingStayMedia.objects.exists())
        self.assertFalse(any(Path(self.temporary_media.name).rglob("*.mp4")))
        self.assertFalse(any(Path(self.temporary_media.name).rglob("*.part")))

    def test_extension_and_declared_content_type_must_match(self):
        self.client.force_login(self.staff.user)

        response = self.upload(
            png_bytes(),
            filename="photo.jpg",
            content_type="image/png",
        )

        self.assertEqual(response.status_code, 400)

    def test_declared_size_above_limit_is_rejected_before_writing(self):
        self.client.force_login(self.staff.user)
        content = b"x" * 1025

        response = self.upload(content)

        self.assertEqual(response.status_code, 400)
        self.assertEqual(BookingStayMedia.objects.count(), 0)

    def test_only_staff_can_delete_media(self):
        media = BookingStayMedia.objects.create(
            stay=self.stay,
            file=f"stay_media/{self.stay.pk}/photo.png",
            content_type="image/png",
            original_filename="photo.png",
            size=10,
            created_by=self.staff.user,
        )
        delete_url = reverse(
            "hotel:stay_media_delete",
            kwargs={"pk": self.stay.pk, "media_id": media.pk},
        )
        self.client.force_login(self.customer.user)
        self.assertEqual(self.client.post(delete_url).status_code, 403)
        self.client.force_login(self.staff.user)

        response = self.client.post(delete_url)

        self.assertEqual(response.status_code, 200)
        self.assertFalse(BookingStayMedia.objects.filter(pk=media.pk).exists())

    def test_booking_owner_can_download_media_but_another_customer_cannot(self):
        media_path = Path(self.temporary_media.name) / "stay_media" / str(self.stay.pk)
        media_path.mkdir(parents=True)
        (media_path / "photo.png").write_bytes(png_bytes())
        media = BookingStayMedia.objects.create(
            stay=self.stay,
            file=f"stay_media/{self.stay.pk}/photo.png",
            content_type="image/png",
            original_filename="photo.png",
            size=len(png_bytes()),
            created_by=self.staff.user,
        )
        download_url = reverse(
            "hotel:stay_media_download",
            kwargs={"pk": self.stay.pk, "media_id": media.pk},
        )
        self.client.force_login(self.customer.user)

        response = self.client.get(download_url, headers={"Range": "bytes=0-1"})

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response["Cache-Control"], "private, no-store")
        self.assertNotIn("Content-Range", response)
        self.assertNotIn("Accept-Ranges", response)
        self.assertEqual(b"".join(response.streaming_content), png_bytes())

        other_customer = create_account(username="other-customer")
        self.client.force_login(other_customer.user)
        self.assertEqual(self.client.get(download_url).status_code, 404)

    def test_private_video_single_byte_ranges_include_only_the_requested_data(self):
        video = bytes(range(256))
        _, url = self.store_video(video)
        self.client.force_login(self.customer.user)
        for header, start, end in (
            ("bytes=0-63", 0, 63),
            ("bytes=0-0", 0, 0),
            ("bytes=128-", 128, 255),
            ("bytes=-16", 240, 255),
            ("bytes=-1000", 0, 255),
            ("bytes=128-999", 128, 255),
            ("bytes=128-" + "9" * 5000, 128, 255),
        ):
            with self.subTest(header=header[:30]):
                response = self.client.get(url, headers={"Range": header})
                self.assertEqual(response.status_code, 206)
                self.assertEqual(response["Content-Range"], f"bytes {start}-{end}/256")
                self.assertEqual(response["Content-Length"], str(end - start + 1))
                self.assertEqual(response["Content-Type"], "video/mp4")
                self.assertEqual(response["Content-Disposition"], 'inline; filename="sample.mp4"')
                self.assertEqual(response["Accept-Ranges"], "bytes")
                self.assertEqual(response["Cache-Control"], "private, no-store")
                self.assertEqual(b"".join(response.streaming_content), video[start : end + 1])

    def test_private_video_invalid_or_unsatisfiable_byte_ranges_have_no_body(self):
        _, url = self.store_video(bytes(range(256)))
        self.client.force_login(self.staff.user)
        for header in ("bytes=256-", "bytes=-0", "bytes=-", "bytes=5-3", "bytes=foo", "bytes=¹-"):
            with self.subTest(header=header):
                response = self.client.get(url, headers={"Range": header})
                self.assertEqual(response.status_code, 416)
                self.assertEqual(response["Content-Range"], "bytes */256")
                self.assertEqual(response["Content-Length"], "0")
                self.assertEqual(response["Accept-Ranges"], "bytes")
                self.assertEqual(response["Cache-Control"], "private, no-store")
                self.assertEqual(response.content, b"")

    def test_private_video_preserves_full_responses_and_head_ignores_range(self):
        video = bytes(range(256))
        _, url = self.store_video(video)
        self.client.force_login(self.staff.user)
        for headers in (
            {},
            {"Range": "frames=0-1"},
            {"Range": "bytes=0-1,4-5"},
            {"Range": "bytes=0-1", "If-Range": '"stale-validator"'},
        ):
            with self.subTest(headers=headers):
                response = self.client.get(url, headers=headers)
                self.assertEqual(response.status_code, 200)
                self.assertEqual(response["Content-Length"], str(len(video)))
                self.assertNotIn("Content-Range", response)
                self.assertEqual(b"".join(response.streaming_content), video)
        head = self.client.head(url, headers={"Range": "bytes=0-63"})
        self.assertEqual(head.status_code, 200)
        self.assertEqual(head["Accept-Ranges"], "bytes")
        self.assertEqual(head["Content-Length"], str(len(video)))
        self.assertNotIn("Content-Range", head)
        self.assertEqual(head.content, b"")

    def test_private_video_permissions_are_checked_before_opening_and_missing_files_are_404(self):
        media, url = self.store_video(b"video")
        other_customer = create_account(username="other-video-customer")
        headers = {"Range": "bytes=0-1"}
        with patch.object(media.file.storage, "open", wraps=media.file.storage.open) as open_file:
            self.assertEqual(self.client.get(url, headers=headers).status_code, 302)
            self.client.force_login(other_customer.user)
            self.assertEqual(self.client.get(url, headers=headers).status_code, 404)
            self.assertEqual(self.client.head(url, headers=headers).status_code, 404)
            open_file.assert_not_called()
        Path(media.file.path).unlink()
        self.client.force_login(self.customer.user)
        self.assertEqual(self.client.get(url, headers=headers).status_code, 404)
        self.assertEqual(self.client.head(url).status_code, 404)

    def test_private_video_stream_closes_file_on_completion(self):
        video = bytes(range(256)) * 600
        media, url = self.store_video(video)
        self.client.force_login(self.customer.user)
        file_storage = media.file.storage
        original_open = file_storage.open
        files = []

        def remember_file(*args, **kwargs):
            file = original_open(*args, **kwargs)
            files.append(file)
            return file

        with patch.object(file_storage, "open", side_effect=remember_file):
            response = self.client.get(url, headers={"Range": "bytes=16-135015"})
            self.assertEqual(response.status_code, 206)
            chunks = list(response.streaming_content)
            self.assertGreater(len(chunks), 1)
            self.assertLessEqual(max(map(len, chunks)), 64 * 1024)
            self.assertEqual(b"".join(chunks), video[16:135016])
            self.assertTrue(files[-1].closed)


class PrivateVideoRangeTests(SimpleTestCase):
    def test_closing_unconsumed_partial_response_closes_file(self):
        media_file = File(io.BytesIO(b"video"))
        self.addCleanup(media_file.close)
        response = _video_range_response(media_file, "bytes=1-2", "video/mp4", "video.mp4")
        self.assertEqual(response.status_code, 206)
        self.assertFalse(media_file.closed)
        response.close()
        self.assertTrue(media_file.closed)
