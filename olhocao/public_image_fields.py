"""Validate new public photos and encode static uploads without changing stored files."""

import io
import struct
import warnings
from pathlib import Path

from django import forms
from django.conf import settings
from django.core.exceptions import ValidationError
from django.core.files.uploadedfile import SimpleUploadedFile, UploadedFile
from django.utils.translation import gettext_lazy as _
from PIL import Image, ImageOps, UnidentifiedImageError, features

MAX_TOTAL_PIXELS = 80_000_000
MAX_ANIMATION_FRAMES = 400
FORMATS = {".jpg": "JPEG", ".jpeg": "JPEG", ".png": "PNG", ".gif": "GIF", ".webp": "WEBP"}
INVALID_IMAGE = _("This image is invalid, damaged or too large to process safely.")
TOO_LARGE = _("This image is too large. Check the allowed upload size.")
NO_WEBP_CODEC = _("WebP support is unavailable on the server. Please contact the team.")
ORIENTED_WEBP = _("Please correct the orientation of this WebP image before uploading it.")


def _webp_without_metadata(data):
    """Remove EXIF/XMP chunks without recompressing still or animated pixels."""
    if len(data) < 12 or data[:4] != b"RIFF" or data[8:12] != b"WEBP":
        raise ValueError("Invalid WebP container")
    if struct.unpack_from("<I", data, 4)[0] + 8 != len(data):
        raise ValueError("Invalid WebP size")
    position = 12
    chunks = []
    while position < len(data):
        if position + 8 > len(data):
            raise ValueError("Truncated WebP chunk")
        kind = data[position : position + 4]
        length = struct.unpack_from("<I", data, position + 4)[0]
        end = position + 8 + length + (length & 1)
        if end > len(data):
            raise ValueError("Truncated WebP data")
        if kind in {b"VP8X", b"VP8 ", b"VP8L", b"ALPH", b"ANIM", b"ANMF", b"ICCP"}:
            chunk = bytearray(data[position:end])
            if kind == b"VP8X":
                if length != 10:
                    raise ValueError("Invalid WebP header")
                chunk[8] &= ~0x0C  # EXIF and XMP feature flags.
            chunks.append(bytes(chunk))
        position = end
    body = b"WEBP" + b"".join(chunks)
    return b"RIFF" + struct.pack("<I", len(body)) + body


def _gif_without_metadata(data):
    """Keep animation and palettes byte-for-byte; discard comments and XMP."""
    if len(data) < 13 or data[:6] not in (b"GIF87a", b"GIF89a"):
        raise ValueError("Invalid GIF header")
    table_size = 3 * (2 ** ((data[10] & 7) + 1)) if data[10] & 0x80 else 0
    position = 13 + table_size
    if position > len(data):
        raise ValueError("Truncated GIF palette")
    output = bytearray(data[:position])

    def subblocks(index):
        while True:
            if index >= len(data):
                raise ValueError("Truncated GIF block")
            length = data[index]
            index += 1
            if not length:
                return index
            index += length
            if index > len(data):
                raise ValueError("Truncated GIF block data")

    while position < len(data):
        start = position
        kind = data[position]
        position += 1
        if kind == 0x3B:
            if position != len(data):
                raise ValueError("Unexpected trailing GIF data")
            output.extend(b";")
            return bytes(output)
        if kind == 0x21:
            if position >= len(data):
                raise ValueError("Truncated GIF extension")
            label = data[position]
            position += 1
            application = data[position + 1 : position + 12] if label == 0xFF else b""
            if label == 0x01:
                raise ValueError("GIF plain text cannot be safely stripped")
            position = subblocks(position)
            if label != 0xFE and (
                label != 0xFF or application in {b"NETSCAPE2.0", b"ANIMEXTS1.0", b"ICCRGBG1012"}
            ):
                output.extend(data[start:position])
        elif kind == 0x2C:
            if position + 9 > len(data):
                raise ValueError("Truncated GIF image")
            packed = data[position + 8]
            position += 9
            if packed & 0x80:
                position += 3 * (2 ** ((packed & 7) + 1))
            if position >= len(data):
                raise ValueError("Truncated GIF image data")
            position = subblocks(position + 1)  # Skip LZW code size.
            output.extend(data[start:position])
        else:
            raise ValueError("Unknown GIF block")
    raise ValueError("Missing GIF trailer")


def _prepare_static(image):
    profile = image.info.get("icc_profile")
    image = ImageOps.exif_transpose(image)
    if image.mode == "CMYK" and profile:
        try:
            from PIL import ImageCms
        except ImportError:
            ImageCms = None
        if ImageCms is not None:
            try:
                source_profile = ImageCms.ImageCmsProfile(io.BytesIO(profile))
                target_profile = ImageCms.ImageCmsProfile(ImageCms.createProfile("sRGB"))
                image = ImageCms.profileToProfile(
                    image, source_profile, target_profile, outputMode="RGB"
                )
                return image, target_profile.tobytes()
            except (ImageCms.PyCMSError, OSError, ValueError):
                pass
    if image.mode not in ("RGB", "RGBA"):
        has_alpha = "A" in image.getbands() or "transparency" in image.info
        image = image.convert("RGBA" if has_alpha else "RGB")
        profile = None  # The source profile may describe a different colour space.
    return image, profile


class PublicImageField(forms.ImageField):
    """A new upload only; Django keeps existing FieldFile values untouched."""

    limit_setting = "CATALOG_IMAGE_MAX_UPLOAD_BYTES"

    def to_python(self, data):
        if not isinstance(data, UploadedFile):
            return super().to_python(data)
        limit = getattr(settings, self.limit_setting)
        if data.size > limit:
            raise ValidationError(TOO_LARGE, code="file_too_large")
        suffix = Path(data.name).suffix.lower()
        if suffix not in FORMATS:
            raise ValidationError(INVALID_IMAGE, code="invalid_image")
        if suffix == ".webp" and not features.check("webp"):
            raise ValidationError(NO_WEBP_CODEC, code="webp_unavailable")
        source = super().to_python(data)
        try:
            data.seek(0)
            with warnings.catch_warnings():
                warnings.simplefilter("error", Image.DecompressionBombWarning)
                with Image.open(data) as image:
                    if image.format != FORMATS[suffix]:
                        raise ValueError("File extension does not match image type")
                    frame_count = getattr(image, "n_frames", 1)
                    if (
                        frame_count > MAX_ANIMATION_FRAMES
                        or image.width * image.height * frame_count > MAX_TOTAL_PIXELS
                    ):
                        raise ValueError("Image is too large to process")
                    for index in range(frame_count):
                        image.seek(index)
                        image.load()
                    oriented = image.getexif().get(274, 1) not in (None, 1)
                    if image.format == "WEBP" and frame_count > 1 and oriented:
                        raise ValidationError(ORIENTED_WEBP, code="webp_orientation")
                    data.seek(0)
                    raw = data.read()
                    if image.format == "WEBP" and not oriented:
                        encoded = _webp_without_metadata(raw)
                        name = data.name
                        content_type = "image/webp"
                    elif image.format == "GIF" and frame_count > 1:
                        encoded = _gif_without_metadata(raw)
                        name = data.name
                        content_type = "image/gif"
                    else:
                        if not features.check("webp"):
                            raise ValidationError(NO_WEBP_CODEC, code="webp_unavailable")
                        image.seek(0)
                        image, icc = _prepare_static(image)
                        output = io.BytesIO()
                        image.save(
                            output, "WEBP", quality=92, method=6, exact=True, icc_profile=icc
                        )
                        encoded = output.getvalue()
                        name = f"{Path(data.name).stem}.webp"
                        content_type = "image/webp"
                    if len(encoded) > limit:
                        raise ValidationError(TOO_LARGE, code="file_too_large")
                    # Confirm the written container still decodes, with all frames intact.
                    with Image.open(io.BytesIO(encoded)) as verified:
                        if (
                            verified.size != image.size
                            or getattr(verified, "n_frames", 1) != frame_count
                        ):
                            raise ValueError("Processed image dimensions or frames changed")
                        for index in range(frame_count):
                            verified.seek(index)
                            verified.load()
        except ValidationError:
            raise
        except (
            OSError,
            ValueError,
            SyntaxError,
            EOFError,
            UnidentifiedImageError,
            Image.DecompressionBombError,
            Image.DecompressionBombWarning,
        ) as exc:
            raise ValidationError(INVALID_IMAGE, code="invalid_image") from exc
        result = SimpleUploadedFile(name, encoded, content_type=content_type)
        result.image = source.image
        return result


class FrontofficePublicImageField(PublicImageField):
    limit_setting = "FRONTOFFICE_IMAGE_MAX_UPLOAD_BYTES"
