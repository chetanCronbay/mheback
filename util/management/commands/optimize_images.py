"""Shrink the images already uploaded, in place (same file name and format, so no URL changes).

    python manage.py optimize_images --dry-run     # report what would change
    python manage.py optimize_images               # optimize them

Each file is resized to IMAGE_MAX_DIMENSION, has EXIF/GPS metadata removed and is recompressed
(see util/images.py). Back up the media folder first. Safe to run again: done files are skipped.
"""
import os

from django.apps import apps
from django.core.management.base import BaseCommand
from django.db import models

from util.images import RECOMPRESS_MIN_BYTES, optimize_image


def _kb(size: int) -> str:
    return f"{size / 1024:,.0f} KB" if size < 1024 * 1024 else f"{size / (1024 * 1024):,.1f} MB"


class Command(BaseCommand):
    help = "Resize, strip metadata from and recompress the uploaded images, keeping their names."

    def add_arguments(self, parser):
        parser.add_argument("--dry-run", action="store_true", help="Only report; don't change files.")
        parser.add_argument(
            "--min-kb", type=int, default=RECOMPRESS_MIN_BYTES // 1024,
            help="Recompress files from this size up (resizing and metadata removal always apply).",
        )

    def handle(self, *args, dry_run=False, min_kb=300, **options):
        seen = set()
        checked = changed = missing = 0
        before = after = 0

        for model in apps.get_models():
            for field in model._meta.get_fields():
                if not isinstance(field, models.ImageField):
                    continue
                names = (
                    model._default_manager.exclude(**{field.name: ""})
                    .exclude(**{f"{field.name}__isnull": True})
                    .values_list(field.name, flat=True).distinct()
                )
                for name in names.iterator():
                    if not name or "://" in name or name in seen:  # video links are stored as "images" too
                        continue
                    seen.add(name)
                    storage = field.storage
                    if not storage.exists(name):
                        missing += 1
                        continue
                    checked += 1
                    with storage.open(name, "rb") as file:
                        result = optimize_image(file, min_bytes=min_kb * 1024)
                    if not result:
                        continue

                    changed += 1
                    before += result.original_bytes
                    after += result.optimized_bytes
                    self.stdout.write(
                        f"{name}: {_kb(result.original_bytes)} -> {_kb(result.optimized_bytes)}"
                        f" ({result.original_size[0]}x{result.original_size[1]} -> "
                        f"{result.optimized_size[0]}x{result.optimized_size[1]})"
                    )
                    if not dry_run:
                        self._replace(storage.path(name), result.content.read())

        verb = "Would optimize" if dry_run else "Optimized"
        self.stdout.write(self.style.SUCCESS(
            f"{verb} {changed} of {checked} images: {_kb(before)} -> {_kb(after)}"
            f" (saved {_kb(max(before - after, 0))}). Missing files: {missing}."
        ))

    @staticmethod
    def _replace(path: str, data: bytes) -> None:
        """Write next to the file, then swap it in, so a failure never leaves a half-written image."""
        mode = os.stat(path).st_mode
        tmp_path = f"{path}.optimizing"
        with open(tmp_path, "wb") as tmp:
            tmp.write(data)
        os.chmod(tmp_path, mode)
        os.replace(tmp_path, path)
