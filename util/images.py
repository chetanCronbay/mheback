"""Uploaded image handling: validation and web-ready normalisation.

Every image field uses `util.fields.OptimizedImageField`, which runs `optimize_image`
when a new file is saved:

- EXIF metadata (GPS location, camera serial) is removed; the photo is rotated upright first;
- the longest side is capped at IMAGE_MAX_DIMENSION (the website resizes further per screen);
- JPEG/WebP are recompressed, PNG is optimised. The format and file name are kept, so URLs
  and transparency never change.

`validate_image_upload` rejects oversized files and "decompression bombs" (small files that
expand to huge images) wherever validation runs (API serializers, Django admin).
"""
import io
import logging
from dataclasses import dataclass
from typing import Optional

from django.conf import settings
from django.core.exceptions import ValidationError
from django.core.files.base import ContentFile
from PIL import Image, ImageOps, UnidentifiedImageError

logger = logging.getLogger(__name__)

IMAGE_UPLOAD_MAX_BYTES = getattr(settings, "IMAGE_UPLOAD_MAX_BYTES", 15 * 1024 * 1024)
IMAGE_MAX_DIMENSION = getattr(settings, "IMAGE_MAX_DIMENSION", 2560)
IMAGE_MAX_PIXELS = getattr(settings, "IMAGE_MAX_PIXELS", 50_000_000)
JPEG_QUALITY = 85
WEBP_QUALITY = 85
# Files below this size are only re-encoded when they need resizing or carry metadata
RECOMPRESS_MIN_BYTES = 300 * 1024
# A recompressed copy must be at least this much smaller to replace the original (re-encoding a
# JPEG loses a little quality each time, so already-optimized files are left alone)
MIN_SAVING_RATIO = 0.10

_SAVE_OPTIONS = {
    "JPEG": {"quality": JPEG_QUALITY, "optimize": True, "progressive": True},
    "WEBP": {"quality": WEBP_QUALITY, "method": 6},
    "PNG": {"optimize": True},
}


@dataclass
class OptimizedImage:
    content: ContentFile
    original_bytes: int
    optimized_bytes: int
    original_size: tuple
    optimized_size: tuple


def _file_size(file) -> int:
    size = getattr(file, "size", None)
    if size is not None:
        return size
    position = file.tell()
    file.seek(0, io.SEEK_END)
    size = file.tell()
    file.seek(position)
    return size


def validate_image_upload(file) -> None:
    """Reject images that are too big to download or too big to decode safely."""
    if _file_size(file) > IMAGE_UPLOAD_MAX_BYTES:
        raise ValidationError(
            f"Image is too large. The maximum size is {IMAGE_UPLOAD_MAX_BYTES // (1024 * 1024)} MB.",
            code="image_too_large",
        )
    try:
        position = file.tell()
        with Image.open(file) as image:  # reads the header only, not the pixels
            width, height = image.size
        file.seek(position)
    except (UnidentifiedImageError, OSError, Image.DecompressionBombError):
        return  # not a readable image: Django's ImageField validation reports it
    if width * height > IMAGE_MAX_PIXELS:
        raise ValidationError(
            f"Image dimensions are too large ({width}×{height}). Please upload a smaller image.",
            code="image_too_many_pixels",
        )


def optimize_image(file, min_bytes: int = RECOMPRESS_MIN_BYTES) -> Optional[OptimizedImage]:
    """A web-ready copy of an image file in the same format, or None when the original should be kept
    (already optimal, animated, an unsupported format, or not a readable image)."""
    original_bytes = _file_size(file)
    try:
        file.seek(0)
        with Image.open(file) as image:
            fmt = image.format
            if fmt not in _SAVE_OPTIONS or getattr(image, "is_animated", False):
                return None
            original_size = image.size
            if original_size[0] * original_size[1] > IMAGE_MAX_PIXELS:
                return None  # never decode decompression bombs; validation rejects them
            exif = image.getexif()
            has_metadata = bool(exif) or "exif" in image.info or "xmp" in image.info
            needs_resize = max(original_size) > IMAGE_MAX_DIMENSION
            if not (needs_resize or has_metadata or original_bytes >= min_bytes):
                return None

            icc_profile = image.info.get("icc_profile")  # keeps colours correct; not personal data
            output = ImageOps.exif_transpose(image)  # upright, and drops the orientation tag
            original_mode = output.mode
            if needs_resize:
                if output.mode in ("P", "1"):  # palette images can only be resized smoothly in full colour
                    output = output.convert("RGBA" if "transparency" in output.info else "RGB")
                output.thumbnail((IMAGE_MAX_DIMENSION, IMAGE_MAX_DIMENSION), Image.Resampling.LANCZOS)
            if fmt == "JPEG" and output.mode not in ("RGB", "L"):
                output = output.convert("RGB")  # e.g. CMYK

            buffer = io.BytesIO()
            options = dict(_SAVE_OPTIONS[fmt])
            if icc_profile and output.mode == original_mode:  # a CMYK profile must not label RGB pixels
                options["icc_profile"] = icc_profile
            output.save(buffer, format=fmt, **options)  # no exif= argument: metadata is not copied
    except (UnidentifiedImageError, OSError, ValueError, Image.DecompressionBombError) as exc:
        logger.warning("Image left unchanged, could not process %s: %s", getattr(file, "name", file), exc)
        return None
    finally:
        try:
            file.seek(0)
        except (OSError, ValueError):
            pass

    optimized_bytes = buffer.tell()
    if not (needs_resize or has_metadata) and optimized_bytes > original_bytes * (1 - MIN_SAVING_RATIO):
        return None  # recompressing alone doesn't save enough
    return OptimizedImage(
        content=ContentFile(buffer.getvalue()),
        original_bytes=original_bytes,
        optimized_bytes=optimized_bytes,
        original_size=original_size,
        optimized_size=output.size,
    )
