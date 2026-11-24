"""Model fields shared by the apps."""
from django.core.validators import validate_image_file_extension
from django.db import models

from .images import optimize_image, validate_image_upload


class OptimizedImageField(models.ImageField):
    """An ImageField whose new uploads are validated and saved web-ready (see util/images.py).

    Existing files are untouched (use `manage.py optimize_images` for those). Migrations see a
    plain ImageField, so switching a field to this class needs no database migration.
    """

    default_validators = [validate_image_file_extension, validate_image_upload]

    def pre_save(self, model_instance, add):
        file = getattr(model_instance, self.attname)
        if file and not file._committed:
            optimized = optimize_image(file.file)
            if optimized:
                file.file = optimized.content
        return super().pre_save(model_instance, add)

    def deconstruct(self):
        name, _path, args, kwargs = super().deconstruct()
        return name, "django.db.models.ImageField", args, kwargs
