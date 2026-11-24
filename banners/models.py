from django.db import models
from util.fields import OptimizedImageField

# Create your models here.
class Banner(models.Model):
    name = models.CharField(max_length=255)
    image = OptimizedImageField(upload_to='banners/')
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)
