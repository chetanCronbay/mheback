"""Tests for uploaded image handling: util/images.py, util/fields.py, util/media.py and optimize_images.

Run: python manage.py test util.test_images
"""
import io
import os
import shutil
import tempfile
from unittest import mock

from django.core.exceptions import ValidationError
from django.core.files.uploadedfile import SimpleUploadedFile
from django.core.management import call_command
from django.test import TestCase, override_settings
from PIL import Image

from products.models import Category
from util import images
from util.images import optimize_image, validate_image_upload

GPS_TAG, ORIENTATION_TAG = 0x8825, 0x0112


def make_image(size=(3000, 2000), fmt="JPEG", mode="RGB", orientation=None, gps=False, color=(200, 80, 40)):
    """An image file in memory; noisy pixels so JPEG sizes are realistic."""
    image = Image.effect_noise(size, 60).convert(mode) if mode != "RGBA" else Image.new(mode, size, color + (0,))
    if mode == "RGBA":
        image.paste((10, 120, 200, 255), (0, 0, size[0] // 2, size[1] // 2))  # half transparent
    exif = Image.Exif()
    if orientation:
        exif[ORIENTATION_TAG] = orientation
    if gps:
        exif[GPS_TAG] = {1: "N", 2: (13.0, 4.0, 50.0)}
    buffer = io.BytesIO()
    options = {"exif": exif.tobytes()} if (orientation or gps) else {}
    image.save(buffer, format=fmt, **options)
    buffer.seek(0)
    buffer.name = f"photo.{fmt.lower()}"
    return buffer


def open_result(result):
    return Image.open(io.BytesIO(result.content.read()))


class OptimizeImageTests(TestCase):
    def test_large_phone_photo_is_resized_upright_and_loses_gps(self):
        result = optimize_image(make_image((4000, 3000), orientation=6, gps=True))
        image = open_result(result)
        self.assertEqual(image.format, "JPEG")
        self.assertEqual(image.size, (1920, 2560))  # rotated upright, longest side capped
        self.assertNotIn(GPS_TAG, image.getexif())
        self.assertNotIn(ORIENTATION_TAG, image.getexif())
        self.assertLess(result.optimized_bytes, result.original_bytes)

    def test_small_clean_image_is_kept(self):
        self.assertIsNone(optimize_image(make_image((400, 300))))

    def test_metadata_alone_triggers_cleanup(self):
        result = optimize_image(make_image((400, 300), gps=True))
        self.assertIsNotNone(result)
        self.assertNotIn(GPS_TAG, open_result(result).getexif())

    def test_transparent_png_stays_png_with_alpha(self):
        result = optimize_image(make_image((3000, 1500), fmt="PNG", mode="RGBA"))
        image = open_result(result)
        self.assertEqual((image.format, image.mode, image.size), ("PNG", "RGBA", (2560, 1280)))
        self.assertEqual(image.getpixel((2000, 1000))[3], 0)  # still transparent

    def test_animated_gif_and_non_images_are_kept(self):
        frames = [Image.new("RGB", (50, 50), c) for c in ((255, 0, 0), (0, 255, 0))]
        gif = io.BytesIO()
        frames[0].save(gif, format="GIF", save_all=True, append_images=frames[1:])
        gif.seek(0)
        self.assertIsNone(optimize_image(gif))
        self.assertIsNone(optimize_image(io.BytesIO(b"%PDF-1.4 not an image")))


class ValidateImageUploadTests(TestCase):
    def test_too_many_bytes(self):
        with mock.patch.object(images, "IMAGE_UPLOAD_MAX_BYTES", 1000):
            with self.assertRaises(ValidationError):
                validate_image_upload(make_image((400, 300)))

    def test_decompression_bomb_rejected_without_decoding(self):
        bomb = io.BytesIO()
        Image.new("1", (8000, 8000)).save(bomb, format="PNG")  # tiny file, 64 million pixels
        bomb.seek(0)
        with self.assertRaises(ValidationError):
            validate_image_upload(bomb)

    def test_normal_image_passes(self):
        validate_image_upload(make_image((1200, 800)))


class TempMediaMixin:
    def setUp(self):
        super().setUp()
        self.media_root = tempfile.mkdtemp()
        self.override = override_settings(MEDIA_ROOT=self.media_root)
        self.override.enable()

    def tearDown(self):
        self.override.disable()
        shutil.rmtree(self.media_root, ignore_errors=True)
        super().tearDown()


class OptimizedImageFieldTests(TempMediaMixin, TestCase):
    def test_upload_is_saved_web_ready(self):
        upload = SimpleUploadedFile("category.jpg", make_image((5000, 2500), gps=True).read(), content_type="image/jpeg")
        category = Category.objects.create(name="Testpur", cat_image=upload)
        with Image.open(category.cat_image.path) as saved:
            self.assertEqual(saved.size, (2560, 1280))
            self.assertNotIn(GPS_TAG, saved.getexif())
        self.assertTrue(category.cat_image.name.endswith(".jpg"))

    def test_existing_file_untouched_on_resave(self):
        upload = SimpleUploadedFile("category.jpg", make_image((800, 600)).read(), content_type="image/jpeg")
        category = Category.objects.create(name="Testpur", cat_image=upload)
        name, mtime = category.cat_image.name, os.path.getmtime(category.cat_image.path)
        category.name = "Testpur 2"
        category.save()
        self.assertEqual((category.cat_image.name, os.path.getmtime(category.cat_image.path)), (name, mtime))

    def test_validators_on_the_field(self):
        field = Category._meta.get_field("cat_image")
        self.assertIn(validate_image_upload, field.validators)


class OptimizeImagesCommandTests(TempMediaMixin, TestCase):
    def test_dry_run_then_optimize_in_place(self):
        os.makedirs(os.path.join(self.media_root, "category"))
        path = os.path.join(self.media_root, "category", "big.jpg")
        with open(path, "wb") as f:
            f.write(make_image((4000, 3000), gps=True).read())
        Category.objects.create(name="Bigtown", cat_image="category/big.jpg")
        size = os.path.getsize(path)

        out = io.StringIO()
        call_command("optimize_images", "--dry-run", stdout=out)
        self.assertIn("Would optimize 1 of 1", out.getvalue())
        self.assertEqual(os.path.getsize(path), size)

        call_command("optimize_images", stdout=io.StringIO())
        self.assertLess(os.path.getsize(path), size)
        with Image.open(path) as image:
            self.assertEqual(max(image.size), 2560)
        self.assertFalse(os.path.exists(path + ".optimizing"))

        out = io.StringIO()
        call_command("optimize_images", stdout=out)  # second run: nothing left to do
        self.assertIn("Optimized 0 of 1", out.getvalue())


class ServeMediaTests(TempMediaMixin, TestCase):
    def test_media_served_with_cache_headers(self):
        with open(os.path.join(self.media_root, "pic.jpg"), "wb") as f:
            f.write(make_image((10, 10)).read())
        response = self.client.get("/media/pic.jpg")
        self.assertEqual(response.status_code, 200)
        self.assertIn("max-age=", response["Cache-Control"])
        self.assertEqual(response["X-Content-Type-Options"], "nosniff")

    def test_path_traversal_refused(self):
        # Django refuses paths outside MEDIA_ROOT (400 Bad Request)
        self.assertIn(self.client.get("/media/../manage.py").status_code, (400, 404))
        self.assertIn(self.client.get("/media/..%2f..%2fmanage.py").status_code, (400, 404))
