import json
import re
from urllib.parse import urlsplit

from django.core.exceptions import ValidationError as DjangoValidationError
from django.core.validators import validate_email
from django.db import transaction
from django.utils import timezone

import django_filters
from rest_framework import serializers

from products.filters import CustomDateRangeFilter, CustomPeriodFilter
from products.locations import with_main_cities
from util.gstin import gstin_error, normalize_gstin
from users.models import Role, Vendor
from .models import (
    Category, Subcategory, Product, ProductImage,
    Cart, Wishlist, Quote, Rental, DocumentDownload,
    Location,
)

class ProductSearchSerializer(serializers.ModelSerializer):
    """
    A lean serializer for fast product search suggestions.
    It returns only the product ID and name.
    """
    class Meta:
        model = Product
        fields = ['id', 'name']

# Hosts of local development servers, which only speak plain http
_LOCAL_HOSTS = {'localhost', '127.0.0.1', '0.0.0.0', '::1'}


def force_https(url):
    """Media URLs are served over https in production (behind an HTTPS proxy, Django sees http).
    Local development servers only speak http, so their URLs are left unchanged."""
    if not url or not url.startswith('http://'):
        return url
    if (urlsplit(url).hostname or '') in _LOCAL_HOSTS:
        return url
    return 'https://' + url[len('http://'):]


# Customers may copy as many teammates as they need. This is only a safety ceiling: the forms
# accept anonymous submissions and every address is emailed from our Google Workspace account,
# so one form must not be able to mass-mail (which would get the account, and its OTP mails, blocked).
MAX_ADDITIONAL_EMAILS = 50


def clean_additional_emails(value, exclude=None):
    """Teammate emails on a quote/rental form: valid, unique addresses (up to the MAX_ADDITIONAL_EMAILS
    safety ceiling), not counting `exclude` (the customer's own email, which already gets the emails).
    A list, or text with several addresses separated by commas, semicolons or spaces."""
    if value in (None, ''):
        return []
    if isinstance(value, str):
        value = re.split(r'[,;\s]+', value)
    if not isinstance(value, list):
        raise serializers.ValidationError('Additional emails must be a list of email addresses.')
    exclude = (exclude or '').strip().lower()
    emails = []
    for email in (part.lower() for item in value for part in re.split(r'[,;\s]+', str(item or '')) if part):
        if email == exclude:
            continue
        try:
            validate_email(email)
        except DjangoValidationError:
            raise serializers.ValidationError(f'"{email}" is not a valid email address.')
        if email not in emails:
            emails.append(email)
    if len(emails) > MAX_ADDITIONAL_EMAILS:
        raise serializers.ValidationError(f'You can copy at most {MAX_ADDITIONAL_EMAILS} teammates on one request.')
    return emails


def _same_address(a, b):
    """True when two addresses differ only in case, spacing or commas."""
    def key(text):
        return re.sub(r'[\s,]+', ' ', (text or '')).strip().lower()
    return bool(key(a)) and key(a) == key(b)


class AdditionalEmailsMixin:
    """`additional_emails` (validated, without the customer's own email) and `gst_number`
    on quote/rental serializers. A new request must have a GSTIN; requests made before
    it was required (and status updates on them) don't need one."""

    def validate_additional_emails(self, value):
        primary = getattr(self, 'initial_data', {}).get('email') or getattr(self.instance, 'email', None)
        return clean_additional_emails(value, exclude=primary)

    def validate(self, attrs):
        if self.instance is None and not attrs.get('gst_number'):
            raise serializers.ValidationError({'gst_number': 'Enter your GSTIN.'})
        if 'shipping_address' in attrs:
            # Empty means "same as the billing address", so a copy of it is stored empty too
            shipping = (attrs.get('shipping_address') or '').strip()
            billing = attrs['address'] if 'address' in attrs else getattr(self.instance, 'address', None)
            if shipping and _same_address(shipping, billing):
                shipping = ''
            attrs['shipping_address'] = shipping
        return super().validate(attrs)

    def validate_gst_number(self, value):
        """GSTIN: stored upper case without spaces; format and check character verified."""
        gstin = normalize_gstin(value)
        if not gstin:
            return ''
        problem = gstin_error(gstin)
        if problem:
            raise serializers.ValidationError(problem)
        return gstin

    def validate_viewed_documents(self, value):
        """The product's brochure/offer the customer opened, as reported by the website."""
        if value in (None, ''):
            return []
        if not isinstance(value, list):
            raise serializers.ValidationError('viewed_documents must be a list such as ["brochure", "offer"].')
        return [kind for kind in ('brochure', 'offer') if kind in value]


def clean_faqs(value):
    """FAQs for category/subcategory pages: a list of {"question", "answer"} with both filled."""
    if value in (None, ''):
        return []
    if not isinstance(value, list):
        raise serializers.ValidationError('FAQs must be a list of {"question", "answer"} items.')
    faqs = []
    for item in value:
        if not isinstance(item, dict):
            raise serializers.ValidationError('Each FAQ must have a "question" and an "answer".')
        question = str(item.get('question') or '').strip()
        answer = str(item.get('answer') or '').strip()
        if question and answer:
            faqs.append({'question': question, 'answer': answer})
    if len(faqs) > 50:
        raise serializers.ValidationError('A page can have at most 50 FAQs.')
    return faqs


_SCRIPT_TAG = re.compile(r'^\s*<script[^>]*>|</script>\s*$', re.IGNORECASE)


def clean_json_ld(value):
    """Custom JSON-LD pasted by an admin (with or without <script> tags).

    Returns it as formatted JSON, or None when empty (the page then generates it).
    """
    text = _SCRIPT_TAG.sub('', (value or '').strip()).strip()
    if not text:
        return None
    try:
        data = json.loads(text)
    except (TypeError, ValueError) as exc:
        raise serializers.ValidationError(f'Not valid JSON: {exc}')
    if not isinstance(data, (dict, list)):
        raise serializers.ValidationError('Schema must be a JSON object or a list of objects.')
    return json.dumps(data, indent=2, ensure_ascii=False)


class PageSchemaFieldsMixin:
    def validate_category_schema(self, value):
        return clean_json_ld(value)

    def validate_breadcrumb_schema(self, value):
        return clean_json_ld(value)

    def validate_faq_schema(self, value):
        return clean_json_ld(value)


class CategorySerializer(PageSchemaFieldsMixin, serializers.ModelSerializer):
    subcategories = serializers.SerializerMethodField()
    product_count = serializers.SerializerMethodField()
    
    cat_image = serializers.SerializerMethodField()
    cat_banner = serializers.SerializerMethodField()

    class Meta:
        model = Category
        fields = '__all__'

    def get_cat_image(self, obj):
        request = self.context.get('request')
        try:
            url = obj.cat_image.url
        except:
            return None

        if request:
            url = request.build_absolute_uri(url)

        return force_https(url)

    def get_cat_banner(self, obj):
        request = self.context.get('request')
        try:
            url = obj.cat_banner.url
        except:
            return None

        if request:
            url = request.build_absolute_uri(url)

        return force_https(url)

    def validate_faqs(self, value):
        return clean_faqs(value)

    def get_subcategories(self, obj):
        return SubcategorySerializer(
            obj.subcategories.all(),
            many=True,
            context=self.context  # 🔥 pass context
        ).data
    
    def get_product_count(self, obj):
        return obj.products.count()
    

class SubcategorySerializer(PageSchemaFieldsMixin, serializers.ModelSerializer):
    category_name = serializers.CharField(source='category.name', read_only=True)
    
    sub_image = serializers.SerializerMethodField()
    sub_banner = serializers.SerializerMethodField()
    
    product_count = serializers.SerializerMethodField()

    class Meta:
        model = Subcategory
        fields = '__all__'

    def validate_faqs(self, value):
        return clean_faqs(value)

    def get_sub_image(self, obj):
        request = self.context.get('request')
        try:
            url = obj.sub_image.url
        except:
            return None

        if request:
            url = request.build_absolute_uri(url)

        return force_https(url)

    def get_sub_banner(self, obj):
        request = self.context.get('request')
        try:
            url = obj.sub_banner.url
        except:
            return None

        if request:
            url = request.build_absolute_uri(url)

        return force_https(url)

    def get_product_count(self, obj):
        return obj.products.count()
class ProductImageSerializer(serializers.ModelSerializer):
    image = serializers.SerializerMethodField()  # 👈 override image
    is_video = serializers.SerializerMethodField()

    class Meta:
        model = ProductImage
        fields = ['id', 'image', 'product', 'is_video']

    def get_image(self, obj):
        request = self.context.get('request')

        try:
            url = obj.image.url
        except Exception:
            return None

        # Build full URL
        if request:
            full_url = request.build_absolute_uri(url)
        else:
            full_url = url

        # 🚨 FORCE HTTPS
        return force_https(full_url)

    def get_is_video(self, obj):
        try:
            image_value = obj.image.name if hasattr(obj.image, 'name') and obj.image.name else str(obj.image)
        except Exception:
            image_value = str(obj.image)

        if image_value and (
            image_value.lower().startswith('http') or 
            image_value.lower().startswith('www.')
        ):
            return True
        return False

class LocationSerializer(serializers.ModelSerializer):
    """Full location, used by the admin Locations page and city search.

    Sub-cities are edited on their main city: `sub_city_ids` replaces them with existing
    cities, `new_sub_cities` adds cities by name (created in the main city's state when
    they aren't in the list yet). One level only, and a city has one main city.
    """
    product_count = serializers.IntegerField(read_only=True, required=False)
    slug = serializers.SlugField(max_length=140, required=False, allow_blank=True)
    parent = serializers.SerializerMethodField()
    sub_cities = serializers.SerializerMethodField()
    sub_city_ids = serializers.ListField(
        child=serializers.IntegerField(min_value=1), write_only=True, required=False,
    )
    new_sub_cities = serializers.ListField(
        child=serializers.CharField(max_length=120, allow_blank=True), write_only=True, required=False,
    )

    class Meta:
        model = Location
        fields = [
            'id', 'name', 'slug', 'state',
            'is_active', 'sort_order', 'product_count', 'latitude', 'longitude',
            'aliases', 'parent', 'sub_cities', 'sub_city_ids', 'new_sub_cities', 'created_at', 'updated_at',
        ]
        # Map position, used by "Use my location" (nearest cities)
        extra_kwargs = {
            'latitude': {'min_value': -90, 'max_value': 90},
            'longitude': {'min_value': -180, 'max_value': 180},
        }

    def get_parent(self, obj):
        main = obj.parent
        return {'id': main.id, 'name': main.name, 'slug': main.slug, 'is_active': main.is_active} if main else None

    def get_sub_cities(self, obj):
        return [
            {'id': c.id, 'name': c.name, 'slug': c.slug, 'state': c.state, 'is_active': c.is_active,
             'has_map_location': c.latitude is not None and c.longitude is not None}
            for c in obj.sub_cities.all()
        ]

    def validate_slug(self, value):
        value = (value or '').strip().lower()
        if value and Location.objects.filter(slug=value).exclude(pk=getattr(self.instance, 'pk', None)).exists():
            raise serializers.ValidationError("A location with this slug already exists.")
        return value

    def validate(self, attrs):
        replace_ids, names = attrs.pop('sub_city_ids', None), attrs.pop('new_sub_cities', None)
        if replace_ids is None and names is None:
            return attrs
        city = self.instance
        if city is not None and city.parent_id and (replace_ids or names):
            raise serializers.ValidationError({'sub_city_ids': (
                f"{city.name} is a sub-city of {city.parent.name}, so it can't have sub-cities."
            )})

        # Typed names that are already cities in this state are attached, the rest created
        state = attrs.get('state', city.state if city else '')
        add_ids, create_names, seen = [], [], set()
        for name in (n.strip() for n in names or []):
            if not name or name.lower() in seen:
                continue
            seen.add(name.lower())
            existing = Location.objects.filter(name__iexact=name, state__iexact=state).first()
            if existing:
                add_ids.append(existing.id)
            else:
                create_names.append(name)

        ids = set(replace_ids or []) | set(add_ids)
        cities = {c.id: c for c in Location.objects.filter(id__in=ids)}
        if len(cities) != len(ids):
            raise serializers.ValidationError({'sub_city_ids': "One or more cities do not exist."})
        with_own_sub_cities = set(Location.objects.filter(parent_id__in=ids).values_list('parent_id', flat=True))
        for sub in cities.values():
            if city is not None and sub.id == city.id:
                message = "A city can't be its own sub-city."
            elif sub.parent_id and (city is None or sub.parent_id != city.id):
                message = f"{sub.name} is already a sub-city of {sub.parent.name}. Remove it there first."
            elif sub.id in with_own_sub_cities:
                message = f"{sub.name} has its own sub-cities, so it can't be a sub-city."
            else:
                continue
            raise serializers.ValidationError({'sub_city_ids': message})

        attrs['_sub_cities'] = (None if replace_ids is None else list(ids), add_ids, create_names)
        return attrs

    def create(self, validated_data):
        plan = validated_data.pop('_sub_cities', None)
        with transaction.atomic():
            city = super().create(validated_data)
            self._save_sub_cities(city, plan)
        return city

    def update(self, instance, validated_data):
        plan = validated_data.pop('_sub_cities', None)
        with transaction.atomic():
            city = super().update(instance, validated_data)
            self._save_sub_cities(city, plan)
        return city

    @staticmethod
    def _save_sub_cities(city, plan):
        if plan is None:
            return
        replace_ids, add_ids, create_names = plan
        now = timezone.now()
        if replace_ids is not None:
            Location.objects.filter(parent=city).exclude(id__in=replace_ids).update(parent=None, updated_at=now)
        Location.objects.filter(id__in=(replace_ids or []) + add_ids).exclude(parent=city).update(parent=city, updated_at=now)
        for name in create_names:
            Location.objects.create(name=name, state=city.state, parent=city)


class LocationMiniSerializer(serializers.ModelSerializer):
    """Compact location, nested in products and listing-page city lists.

    `parent` is the main city of a sub-city ({id, name, slug}: Tambaram -> Chennai),
    null for other cities and when the main city is switched off.
    """
    parent = serializers.SerializerMethodField()

    class Meta:
        model = Location
        fields = ['id', 'name', 'slug', 'state', 'parent']

    def get_parent(self, obj):
        main = obj.parent
        return {'id': main.id, 'name': main.name, 'slug': main.slug} if main and main.is_active else None


class ProductSerializer(serializers.ModelSerializer):
    category_name = serializers.CharField(source='category.name', read_only=True)
    subcategory_name = serializers.CharField(source='subcategory.name', read_only=True)
    user_name = serializers.SerializerMethodField()
    user_image = serializers.ImageField(source='user.profile_photo', read_only=True)
    user_description = serializers.CharField(source='user.description', read_only=True)
    images = ProductImageSerializer(many=True, read_only=True)
    brochure = serializers.FileField(required=False, allow_null=True)
    average_rating = serializers.SerializerMethodField()
    review_count = serializers.SerializerMethodField()
    locations = LocationMiniSerializer(many=True, read_only=True)
    # Write-only city ids. Multipart sends repeated keys (location_ids=1&location_ids=2).
    # Key absent -> locations unchanged; a single blank value -> clear all.
    location_ids = serializers.ListField(
        child=serializers.CharField(allow_blank=True), write_only=True, required=False,
    )

    class Meta:
        model = Product
        fields = '__all__'  # or add 'average_rating' if you use explicit fields

    # Send remove_og_image=true (and no og_image file) to clear the share image.
    remove_og_image = serializers.BooleanField(write_only=True, required=False, default=False)

    # Only an admin may set these. A vendor's values are dropped, so vendors can't approve their own
    # products or write the page's SEO / share-preview text (empty = the product page builds it).
    ADMIN_ONLY_FIELDS = (
        'status', 'rejection_reason', 'meta_title', 'meta_description',
        'og_title', 'og_description', 'og_image', 'remove_og_image',
    )

    def validate(self, attrs):
        attrs = super().validate(attrs)
        request = self.context.get('request')
        user = getattr(request, 'user', None)
        is_admin = bool(user and user.is_authenticated and getattr(user, 'role_id', None) == Role.ADMIN)
        if request is not None and not is_admin:
            for field in self.ADMIN_ONLY_FIELDS:
                attrs.pop(field, None)
        return attrs

    def validate_location_ids(self, value):
        try:
            ids = {int(v) for v in value if str(v).strip()}
        except (TypeError, ValueError):
            raise serializers.ValidationError("Location ids must be integers.")
        locations = list(Location.objects.filter(id__in=ids))
        if len(locations) != len(ids):
            raise serializers.ValidationError("One or more locations do not exist.")
        return with_main_cities(locations)

    def create(self, validated_data):
        locations = validated_data.pop('location_ids', None)
        validated_data.pop('remove_og_image', None)
        instance = super().create(validated_data)
        if locations is not None:
            instance.locations.set(locations)
        return instance

    def update(self, instance, validated_data):
        locations = validated_data.pop('location_ids', None)
        if validated_data.pop('remove_og_image', False) and not validated_data.get('og_image'):
            if instance.og_image:
                instance.og_image.delete(save=False)
            validated_data['og_image'] = None
        instance = super().update(instance, validated_data)
        if locations is not None:
            instance.locations.set(locations)
        return instance

    def validate_price(self, value):
        if value < 0:
            raise serializers.ValidationError("Price cannot be negative")
        return value

    def get_average_rating(self, obj):
        return obj.get_average_rating()

    def get_review_count(self, obj):
        # Uses prefetch_related('reviews') when present.
        return len(obj.reviews.all())

    def get_user_name(self, obj):
        # Same as user.vendor.first().brand, but uses prefetch_related('user__vendor') when present.
        vendor = min(obj.user.vendor.all(), key=lambda v: v.pk, default=None)
        return vendor.brand if vendor else None

    def to_representation(self, instance):
        """
        Override to_representation to ensure file URLs are only returned
        if the physical files actually exist in the storage.
        This prevents 404 errors on the frontend for missing media.
        """
        data = super().to_representation(instance)
        
        # Check if brochure exists on disk
        if instance.brochure and hasattr(instance.brochure, 'storage'):
            if not instance.brochure.storage.exists(instance.brochure.name):
                data['brochure'] = None
                
        # Check if offer exists on disk
        if instance.offer and hasattr(instance.offer, 'storage'):
            if not instance.offer.storage.exists(instance.offer.name):
                data['offer'] = None

        # Share-preview image: absolute https URL (crawlers need one)
        if data.get('og_image'):
            data['og_image'] = force_https(data['og_image'])

        return data

class DocumentDownloadSerializer(serializers.ModelSerializer):
    product_name = serializers.CharField(source='product.name', read_only=True)
    vendor_name = serializers.SerializerMethodField()
    user_name = serializers.SerializerMethodField()
    user_email = serializers.EmailField(source='user.email', read_only=True)

    class Meta:
        model = DocumentDownload
        fields = [
            'id', 'user', 'user_name', 'user_email',
            'vendor', 'vendor_name',
            'product', 'product_name',
            'document_type', 'file_name', 'downloaded_at',
        ]

    def get_vendor_name(self, obj) -> str:
        # Vendor.user is a ForeignKey (not OneToOne) with related_name='vendor',
        # so obj.vendor.vendor is a manager, not a single instance — same pattern
        # as QuoteSerializer.get_vendor_details' vendor_user.vendor.first().
        vendor_profile = obj.vendor.vendor.first()
        if vendor_profile:
            return vendor_profile.company_name or vendor_profile.brand or obj.vendor.username
        return obj.vendor.get_full_name() or obj.vendor.username

    def get_user_name(self, obj) -> str:
        return obj.user.get_full_name() or obj.user.username


class ProductUserMapSerializer(serializers.ModelSerializer):
    """
    A lean serializer that only outputs the product ID and its associated user ID.
    """
    class Meta:
        model = Product
        fields = ['id', 'user']        

class CartSerializer(serializers.ModelSerializer):
    product_details = ProductSerializer(source='product', read_only=True)
    total_price = serializers.SerializerMethodField()

    class Meta:
        model = Cart
        fields = ['id', 'user', 'product', 'product_details', 'quantity', 'total_price', 'created_at', 'updated_at']
        read_only_fields = ['user']

    def get_total_price(self, obj):
        return obj.quantity * obj.product.price

class WishlistSerializer(serializers.ModelSerializer):
    product_details = ProductSerializer(source='product', read_only=True)

    class Meta:
        model = Wishlist
        fields = ['id', 'user', 'product', 'product_details', 'created_at', 'updated_at']
        read_only_fields = ['user']
        
        

class VendorDetailsSerializer(serializers.ModelSerializer):
    # Field 1: The ID of the Vendor Model instance
    vendor_id = serializers.IntegerField(source='id', read_only=True) 
    # Field 2: The User ID associated with the Vendor
    vendor_user_id = serializers.IntegerField(source='user.id', read_only=True)
    # Field 3: Vendor Brand
    brand = serializers.CharField(read_only=True)
    # Field 4: Company Name
    vendor_company_name = serializers.CharField(source='company_name', read_only=True)
    # Field 5: Company Email
    vendor_company_email = serializers.EmailField(source='company_email', read_only=True)
    # Field 6: Company Phone
    vendor_company_phone = serializers.CharField(source='company_phone', read_only=True)

    class Meta:
        model = Vendor
        fields = [
            'vendor_id', 'vendor_user_id', 'brand', 
            'vendor_company_name', 'vendor_company_email', 'vendor_company_phone'
        ]

class QuoteSerializer(AdditionalEmailsMixin, serializers.ModelSerializer):
    # Longer than the stored 15 characters so a GSTIN pasted with spaces or dashes reaches
    # validate_gst_number, which cleans it up and checks it
    gst_number = serializers.CharField(max_length=40, required=False, allow_blank=True)
    product_details = ProductSerializer(source='product', read_only=True)
    user_name = serializers.CharField(source='user.username', read_only=True)
    # ADDED: This field will now contain all the detailed vendor information
    vendor_details = serializers.SerializerMethodField() 

    class Meta:
        model = Quote
        fields = '__all__'
        read_only_fields = ['user', 'status']

    def get_vendor_details(self, obj):
        vendor_user = obj.product.user
        
        if vendor_user and hasattr(vendor_user, 'vendor'):
            # This correctly retrieves the single Vendor object
            vendor_instance = vendor_user.vendor.first() 
            
            if vendor_instance:
                return VendorDetailsSerializer(vendor_instance).data
            
        return {}
    
    def validate_message(self, value):
        if len(value) > 2000:
            raise serializers.ValidationError("Message too long (max 2000 characters)")
        if '<script>' in value.lower():
            raise serializers.ValidationError("Invalid content in message")
        return value

class RentalSerializer(AdditionalEmailsMixin, serializers.ModelSerializer):
    # Longer than the stored 15 characters so a GSTIN pasted with spaces or dashes reaches
    # validate_gst_number, which cleans it up and checks it
    gst_number = serializers.CharField(max_length=40, required=False, allow_blank=True)
    product_details = ProductSerializer(source='product', read_only=True)
    user_name = serializers.CharField(source='user.username', read_only=True)
    # ADDED: This field will now contain all the detailed vendor information
    vendor_details = serializers.SerializerMethodField() 

    class Meta:
        model = Rental
        fields = '__all__'
        read_only_fields = ['user', 'status']
        
    def get_vendor_details(self, obj):
        vendor_user = obj.product.user
        
        if vendor_user and hasattr(vendor_user, 'vendor'):
            # This correctly retrieves the single Vendor object
            vendor_instance = vendor_user.vendor.first() 
            
            if vendor_instance:
                return VendorDetailsSerializer(vendor_instance).data
            
        return {}

    def validate(self, attrs):
        attrs = super().validate(attrs)  # GSTIN required on new requests (AdditionalEmailsMixin)
        if attrs['start_date'] >= attrs['end_date']:
            raise serializers.ValidationError("End date must be after start date")
        return attrs
    
    def validate_notes(self, value):
        if value and len(value) > 1000:
            raise serializers.ValidationError("Notes too long (max 1000 characters)")
        if value and '<script>' in value.lower():
            raise serializers.ValidationError("Invalid content in notes")
        return value
    
    

class UniversalSearchSerializer(serializers.Serializer):
    """
    Generic serializer for the combined search endpoint.
    """
    id = serializers.IntegerField()
    name = serializers.CharField()
    type = serializers.CharField() # 'product', 'category', 'vendor', 'subcategory'
    category_slug = serializers.CharField(required=False)
    vendor_slug = serializers.CharField(required=False)
    product_id = serializers.IntegerField(required=False)
    

class VendorPhoneSerializer(serializers.Serializer):
    """
    Serializer to return the vendor's company phone number.
    """
    company_phone = serializers.CharField()