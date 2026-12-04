"""Product models for MHE Backend.

Apply Rules: Maintain up-to-date docstrings for all public classes and methods.
Apply Rules: Use type hints throughout the codebase for better AI comprehension.
Apply Rules: Use database indexes for frequently queried fields.
"""
from typing import Optional, Dict, Any
from django.db import models
from util.fields import OptimizedImageField
from django.conf import settings
from django.core.exceptions import ValidationError
from django.core.validators import MinValueValidator, MaxValueValidator
from django.utils import timezone
from django.utils.text import slugify
from decimal import Decimal
import logging

logger = logging.getLogger(__name__)

def category_image_upload_path(instance, filename):
    return f'category/{instance.id}/{filename}'

def subcategory_image_upload_path(instance, filename):
    return f'subcategory/{instance.id}/{filename}'

def product_image_upload_path(instance, filename):
    return f'products/{instance.product.id}/{filename}'

def product_brochure_upload_path(instance, filename):
    return f'products/{instance.id}/brochure/{filename}'

def product_og_image_upload_path(instance, filename):
    # No product id here: a new product has none yet when its files are saved
    return f'products/og/{filename}'

def location_image_upload_path(instance, filename):
    # Only migration 0023 uses this now (Location.image was removed in 0029); keep it so that migration loads.
    return f'locations/{instance.slug or slugify(instance.name)}/{filename}'

class Category(models.Model):
    name = models.CharField(max_length=255)
    description = models.TextField(blank=True, null=True)
    meta_title = models.CharField(max_length=255, blank=True, null=True)
    meta_description = models.TextField(blank=True, null=True)
    cat_image = OptimizedImageField(upload_to=category_image_upload_path, blank=True, null=True)
    cat_banner = OptimizedImageField(upload_to=category_image_upload_path, blank=True, null=True)
    product_details = models.JSONField(blank=True, null=True)
    # Page content shown below the products on the category page: plain text or HTML
    body_content = models.TextField(blank=True, null=True)
    # [{"question": "...", "answer": "..."}], shown after the body content and as FAQPage schema
    faqs = models.JSONField(default=list, blank=True)
    # Custom JSON-LD for the category page; empty = generated automatically
    category_schema = models.TextField(blank=True, null=True)
    breadcrumb_schema = models.TextField(blank=True, null=True)
    faq_schema = models.TextField(blank=True, null=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

class Subcategory(models.Model):
    category = models.ForeignKey(Category, on_delete=models.CASCADE, related_name='subcategories')
    name = models.CharField(max_length=255)
    description = models.TextField(blank=True, null=True)
    meta_title = models.CharField(max_length=255, blank=True, null=True)
    meta_description = models.TextField(blank=True, null=True)
    sub_image = OptimizedImageField(upload_to=subcategory_image_upload_path, blank=True, null=True)
    sub_banner = OptimizedImageField(upload_to=subcategory_image_upload_path, blank=True, null=True)
    product_details = models.JSONField(blank=True, null=True)
    # Page content shown below the products on the subcategory page: plain text or HTML
    body_content = models.TextField(blank=True, null=True)
    # [{"question": "...", "answer": "..."}], shown after the body content and as FAQPage schema
    faqs = models.JSONField(default=list, blank=True)
    # Custom JSON-LD for the subcategory page; empty = generated automatically
    category_schema = models.TextField(blank=True, null=True)
    breadcrumb_schema = models.TextField(blank=True, null=True)
    faq_schema = models.TextField(blank=True, null=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)


class LocationManager(models.Manager):
    def get_queryset(self):
        # Cities are shown with their main city ("Tambaram, Chennai"); joining it here also
        # covers product.locations and prefetch_related('locations') without extra queries.
        return super().get_queryset().select_related('parent')


class Location(models.Model):
    """A city that products can be listed in (e.g. Chennai, Pune).

    Indian cities and towns come preloaded (migration 0027, from GeoNames), so the
    admin and vendors only search and pick; admins can still add more.
    Cities are set per product (Product.locations); category and subcategory
    pages list the cities of the products they contain (/forklift/chennai).
    The slug is the public identity used in those URLs and the frontend cookie,
    so it is generated once and never changed on rename.

    The preloaded cities were inserted biggest first, so id order lists the big
    cities first (search, "popular cities"); cities added later come after them.

    A city can have sub-cities (areas or nearby towns, e.g. Chennai -> Tambaram),
    attached by the admin on the Locations page. One level only: a sub-city has no
    sub-cities of its own. A main city's listing also shows its sub-cities' products.
    """
    name = models.CharField(max_length=120)
    slug = models.SlugField(max_length=140, unique=True, blank=True)
    state = models.CharField(max_length=120, blank=True, default='')
    is_active = models.BooleanField(default=True, db_index=True)
    sort_order = models.PositiveIntegerField(default=0)
    latitude = models.FloatField(null=True, blank=True)
    longitude = models.FloatField(null=True, blank=True)
    # Other names, comma-separated, used only for search (e.g. "Bangalore,Bengalooru")
    aliases = models.CharField(max_length=500, blank=True, default='')
    # The main city this one is a sub-city of (Tambaram -> Chennai). Deleting the main city keeps its sub-cities.
    parent = models.ForeignKey(
        'self', null=True, blank=True, on_delete=models.SET_NULL, related_name='sub_cities',
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    objects = LocationManager()

    class Meta:
        ordering = ['sort_order', 'name']
        constraints = [
            models.UniqueConstraint(fields=['name', 'state'], name='uniq_location_name_state'),
        ]

    def __str__(self) -> str:
        return f"{self.name}, {self.state}" if self.state else self.name

    def clean(self):
        """One level of sub-cities (Django admin; the API checks the same rules)."""
        super().clean()
        if not self.parent_id:
            return
        if self.parent_id == self.pk:
            raise ValidationError({'parent': "A city can't be its own sub-city."})
        if self.parent.parent_id:
            raise ValidationError({'parent': f"{self.parent.name} is a sub-city itself; pick its main city."})
        if self.pk and Location.objects.filter(parent_id=self.pk).exists():
            raise ValidationError({'parent': f"{self.name} has its own sub-cities, so it can't be a sub-city."})

    def save(self, *args, **kwargs):
        if not self.slug:
            taken = Location.objects.exclude(pk=self.pk)
            base = slugify(self.name) or 'location'
            # Same name in another state: aurangabad -> aurangabad-bihar
            if self.state and taken.filter(slug=base).exists():
                base = slugify(f"{self.name} {self.state}") or base
            slug, n = base, 2
            while taken.filter(slug=slug).exists():
                slug = f"{base}-{n}"
                n += 1
            self.slug = slug
        super().save(*args, **kwargs)


class Product(models.Model):
    """Product model with comprehensive features and optimizations.
    
    Apply Rules: Document all public classes and methods with comprehensive docstrings.
    Apply Rules: Use database indexes for frequently queried fields.
    Apply Rules: Validate all uploaded files for type and size.
    """
    TYPE_CHOICES = (
        ('new', 'New'),
        ('used', 'Used'),
        ('rental', 'Rental'),
        ('attachments', 'Attachments'),
        
    )

    user = models.ForeignKey(
        settings.AUTH_USER_MODEL, 
        on_delete=models.DO_NOTHING, 
        related_name='products',
        help_text="User who created this product listing"
    )
    category = models.ForeignKey(
        Category, 
        on_delete=models.CASCADE, 
        related_name='products',
        help_text="Product category"
    )
    subcategory = models.ForeignKey(
        Subcategory, 
        on_delete=models.CASCADE, 
        related_name='products',
        help_text="Product subcategory",
        null=True,
        blank=True,
    )
    name = models.CharField(
        max_length=255,
        help_text="Product name/title"
    )
    description = models.TextField(
        blank=True, 
        null=True,
        help_text="Detailed product description"
    )
    meta_title = models.CharField(
        max_length=255, 
        blank=True, 
        null=True,
        help_text="SEO meta title"
    )
    meta_description = models.TextField(
        blank=True,
        null=True,
        help_text="SEO meta description"
    )
    # Link previews (WhatsApp, LinkedIn, Facebook, X), separate from the Google meta above.
    # Admin-only. Empty = falls back to the meta title/description, then to the auto-built text.
    og_title = models.CharField(max_length=255, blank=True, null=True, help_text="Share-preview (og:title) title")
    og_description = models.TextField(blank=True, null=True, help_text="Share-preview (og:description) text")
    og_image = OptimizedImageField(
        upload_to=product_og_image_upload_path, max_length=500, blank=True, null=True,
        help_text="Share-preview (og:image) image, ideally 1200x630; empty = first product photo",
    )
    manufacturer = models.CharField(
        max_length=255, 
        blank=True, 
        null=True,
        help_text="Product manufacturer/brand"
    )
    model = models.CharField(
        max_length=255, 
        blank=True, 
        null=True,
        help_text="Product model number"
    )
    # Apply Rules: Use JSONField for flexible product specifications
    product_details = models.JSONField(
        blank=True, 
        null=True,
        help_text="Additional product specifications in JSON format"
    )
    price = models.DecimalField(
        max_digits=10, 
        decimal_places=2,
        validators=[MinValueValidator(Decimal('0.0'))],
        help_text="Product price"
    )
    brochure = models.FileField(
        upload_to=product_brochure_upload_path, 
        blank=True, 
        null=True,
        help_text="Product brochure/specification sheet"
    )
    type = models.JSONField(
            default=list,  # Defaults to an empty list []
            blank=True,
            help_text="A list of product types (e.g., ['new', 'rental'])"
        )
    
    # Apply Rules: Additional fields for better product management
    is_active = models.BooleanField(
        default=True,
        help_text="Whether product is active and available"
    )
    
    #IF PRODUCT IS FOR DIRECT SALE
    direct_sale = models.BooleanField(
        default=False,
        help_text="Whether product is available for direct sale"
    )
    
    #if the product is for online payment
    online_payment = models.BooleanField(
        default=False,
        help_text="Whether product is available for online payment"
    )
    
    #if price needed to be hidden
    hide_price = models.BooleanField(
        default=False,
        help_text="Whether product price should be hidden"
    )
    
    stock_quantity = models.PositiveIntegerField(
        default=0,
        help_text="Available stock quantity"
    )

    offer = models.FileField(upload_to='product_offers/', null=True, blank=True)

    locations = models.ManyToManyField(
        Location,
        blank=True,
        related_name='products',
        help_text="Cities this product is available in"
    )

    
    
    STATUS_CHOICES = [
        ('pending', 'Pending'),
        ('approved', 'Approved'),
        ('rejected', 'Rejected'),
    ]
    
    status = models.CharField(
        max_length=20,
        choices=STATUS_CHOICES,
        default='pending'
    )
    rejection_reason = models.TextField(blank=True)
    
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        # Apply Rules: Use database indexes for frequently queried fields
        indexes = [
            models.Index(fields=['name']),
            models.Index(fields=['model']),
            models.Index(fields=['manufacturer']),
            models.Index(fields=['category']),
            models.Index(fields=['subcategory']),
            models.Index(fields=['is_active']),
            models.Index(fields=['price']),
            models.Index(fields=['created_at']),
        ]
        ordering = ['-created_at']

    def __str__(self) -> str:
        """Return string representation of product."""
        return f"{self.name} ({self.manufacturer or 'Unknown'} - {self.model or 'N/A'})"
        
    def get_main_image_url(self) -> Optional[str]:
        """Get the URL of the main product image."""
        main_image = self.images.first()
        return main_image.image.url if main_image else None
        
    def get_average_rating(self) -> Optional[float]:
        """Calculate average rating from reviews."""
        reviews = self.reviews.all()
        if reviews:
            total_stars = sum(review.stars for review in reviews)
            return round(total_stars / len(reviews), 1)
        return None
        
    def get_review_count(self) -> int:
        """Get total number of reviews."""
        return self.reviews.count()
        
    def is_available_for_rental(self, start_date, end_date) -> bool:
        """Check if product is available for rental in given date range."""
        if self.type != 'rental':
            return False
            
        conflicting_rentals = self.rentals.filter(
            status__in=['approved', 'pending'],
            start_date__lte=end_date,
            end_date__gte=start_date
        )
        return not conflicting_rentals.exists()
        
    def calculate_rental_price(self, start_date, end_date) -> Decimal:
        """Calculate total rental price for given date range."""
        days = (end_date - start_date).days + 1
        return self.price * days
        
    def save(self, *args, **kwargs):
        """Override save to add custom logic."""
        # Apply Rules: Log product creation/updates
        is_new = self.pk is None
        super().save(*args, **kwargs)
        
        if is_new:
            logger.info(f"New product created: {self.name} by user {self.user.username}")
        else:
            logger.info(f"Product updated: {self.name}")

class ProductImage(models.Model):
    product = models.ForeignKey(Product, on_delete=models.CASCADE, related_name='images')
    image = OptimizedImageField(upload_to=product_image_upload_path, max_length=500)

    def __str__(self):
        return f"Image for {self.product.name}"
    
class DocumentDownload(models.Model):
    """Tracks each time a logged-in user downloads a product's brochure or offer."""

    DOCUMENT_TYPE_CHOICES = (
        ('offer', 'Offer'),
        ('brochure', 'Brochure'),
    )

    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name='document_downloads',
        help_text="Logged-in user who downloaded the document"
    )
    # The vendor is simply the product's owner (Product.user), kept here
    # denormalized so downloads survive a product being reassigned/deleted differently.
    vendor = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name='product_document_downloads',
        help_text="Vendor who owns the product (product.user at download time)"
    )
    product = models.ForeignKey(
        Product,
        on_delete=models.CASCADE,
        related_name='document_downloads'
    )
    document_type = models.CharField(max_length=10, choices=DOCUMENT_TYPE_CHOICES)
    file_name = models.CharField(max_length=255)
    downloaded_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-downloaded_at']
        indexes = [
            models.Index(fields=['vendor']),
            models.Index(fields=['user']),
            models.Index(fields=['product']),
            models.Index(fields=['downloaded_at']),
        ]

    def __str__(self) -> str:
        return f"{self.user} downloaded {self.document_type} for {self.product_id}"


class Cart(models.Model):
    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name='cart_items')
    product = models.ForeignKey(Product, on_delete=models.CASCADE)
    quantity = models.PositiveIntegerField(default=1)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        unique_together = ('user', 'product')


class Wishlist(models.Model):
    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name='wishlist_items')
    product = models.ForeignKey(Product, on_delete=models.CASCADE)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        unique_together = ('user', 'product')


class Quote(models.Model):
    STATUS_CHOICES = (
        ('pending', 'Pending'),
        ('approved', 'Approved'),
        ('rejected', 'Rejected'),
    )

    SOURCE_CHOICES = (
        ('website', 'Website'),
        ('phone', 'Phone'),
        ('whatsapp', 'WhatsApp'),
        ('external_leads', 'External Leads'),
    )

    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name='quotes', null=True, blank=True)
    product = models.ForeignKey(Product, on_delete=models.CASCADE)
    message = models.TextField()
    full_name = models.CharField(max_length=100, blank=False, null=True)
    company_name = models.CharField(max_length=200, blank=True, null=True)
    email = models.EmailField(max_length=200, blank=False, null=True)
    phone = models.CharField(max_length=100, blank=False, null=True)
    # Billing address on the quotation PDF (older quotes have it only inside `message`)
    address = models.CharField(max_length=500, blank=True, null=True)
    # Delivery address; empty = the same as the billing address (also on requests made before it was asked)
    shipping_address = models.CharField(max_length=500, blank=True, default='')
    quantity = models.PositiveIntegerField(default=1, validators=[MinValueValidator(1), MaxValueValidator(9999)])
    # Customer's GSTIN for the GST invoice: required on new requests (serializer), blank on older ones;
    # upper case, checked by util.gstin. On the quotation PDF and emails
    gst_number = models.CharField(max_length=15, blank=True, default='')
    # Teammates copied on the customer's emails (confirmation and status updates); no fixed limit
    additional_emails = models.JSONField(default=list, blank=True)
    # The product's brochure/offer the customer opened ("brochure", "offer"): attached to their confirmation email
    viewed_documents = models.JSONField(default=list, blank=True)
    status = models.CharField(max_length=10, choices=STATUS_CHOICES, default='pending')
    source = models.CharField(max_length=20, choices=SOURCE_CHOICES, default='website')
    # Offline enquiries (products/offline_enquiries.py): the quotes/rentals logged together for one
    # customer share a group, and `logged_by` is the admin who entered them
    enquiry_group = models.UUIDField(null=True, blank=True, db_index=True, editable=False)
    logged_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True,
                                  related_name='logged_quotes', editable=False)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)
    last_request_time = models.DateTimeField(auto_now=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=['user', 'product'],
                name='unique_user_product_quote'
            )
        ]


class Rental(models.Model):
    STATUS_CHOICES = (
        ('pending', 'Pending'),
        ('approved', 'Approved'),
        ('rejected', 'Rejected'),
        ('returned', 'Returned'),
    )

    SOURCE_CHOICES = (
        ('website', 'Website'),
        ('phone', 'Phone'),
        ('whatsapp', 'WhatsApp'),
        ('external_leads', 'External Leads'),
    )

    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name='rentals', null=True, blank=True)
    product = models.ForeignKey(Product, on_delete=models.CASCADE)
    start_date = models.DateField()
    end_date = models.DateField()
    status = models.CharField(max_length=10, choices=STATUS_CHOICES, default='pending')
    source = models.CharField(max_length=20, choices=SOURCE_CHOICES, default='website')
    notes = models.TextField(blank=True, null=True)
    full_name = models.CharField(max_length=100, blank=False, null=True)
    # Billing address on the rental quotation PDF
    address = models.CharField(max_length=500, blank=True, null=True)
    # Site / delivery address; empty = the same as the billing address (also on requests made before it was asked)
    shipping_address = models.CharField(max_length=500, blank=True, default='')
    email = models.EmailField(max_length=200, blank=False, null=True)
    phone = models.CharField(max_length=100, blank=False, null=True)
    quantity = models.PositiveIntegerField(default=1, validators=[MinValueValidator(1), MaxValueValidator(9999)])
    # Customer's GSTIN for the GST invoice: required on new requests (serializer), blank on older ones;
    # upper case, checked by util.gstin. On the quotation PDF and emails
    gst_number = models.CharField(max_length=15, blank=True, default='')
    # Teammates copied on the customer's emails (confirmation and status updates); no fixed limit
    additional_emails = models.JSONField(default=list, blank=True)
    # The product's brochure/offer the customer opened ("brochure", "offer"): attached to their confirmation email
    viewed_documents = models.JSONField(default=list, blank=True)
    # Offline enquiries: see Quote.enquiry_group
    enquiry_group = models.UUIDField(null=True, blank=True, db_index=True, editable=False)
    logged_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True,
                                  related_name='logged_rentals', editable=False)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)
    last_request_time = models.DateTimeField(auto_now=True)
