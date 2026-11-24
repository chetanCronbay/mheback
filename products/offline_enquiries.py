"""Offline enquiries: an admin logs a phone/WhatsApp enquiry for one customer with several items at
once: quotes and rentals, each for a product or (a "generic vendor lead") for a vendor.

Each item is saved as its own Quote/Rental, so vendor dashboards, admin pages and reports work as
for website enquiries; the items share an `enquiry_group` and record the admin in `logged_by`.
They're saved under no user account (the customer isn't the admin), so the one-quote-per-product-
per-account rule and the hourly limit don't apply. All items are saved or none.

Emails go out after saving, in the background: one item gets exactly the website's emails; several
get one email to the customer listing them all, one per vendor with only their items, and one
ALERT to the admin (EmailService.send_offline_enquiry_emails).

POST /api/enquiries/offline/ (admins only)
"""
import logging
import threading
import uuid

from django.db import connections, transaction
from rest_framework import serializers, status
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from users.models import Role, User
from util.email_utils import EmailService
from .models import Product, Quote, Rental

logger = logging.getLogger(__name__)

MAX_OFFLINE_ITEMS = 20
DEFAULT_MESSAGE = "Offline enquiry logged by staff"
GENERIC_LEAD_MARKER = "[GENERIC VENDOR LEAD]"  # what vendor dashboards, emails and the PDF look for
OFFLINE_SOURCES = [choice for choice in Quote.SOURCE_CHOICES if choice[0] != 'website']


class OfflineEnquiryItemSerializer(serializers.Serializer):
    """One row: a quote or rental for a product, or for a vendor (generic lead: the vendor's first product)."""
    type = serializers.ChoiceField(choices=['quote', 'rental'])
    product = serializers.PrimaryKeyRelatedField(queryset=Product.objects.select_related('user'), required=False, allow_null=True)
    vendor = serializers.PrimaryKeyRelatedField(queryset=User.objects.filter(role__id=Role.VENDOR), required=False, allow_null=True)
    quantity = serializers.IntegerField(min_value=1, max_value=9999, default=1)
    start_date = serializers.DateField(required=False, allow_null=True)
    end_date = serializers.DateField(required=False, allow_null=True)

    def validate(self, attrs):
        product, vendor = attrs.get('product'), attrs.get('vendor')
        if bool(product) == bool(vendor):
            raise serializers.ValidationError("Pick a product, or a vendor for a generic lead.")
        if vendor:
            # A quote/rental needs a product: a generic lead uses one of the vendor's (as before)
            product = Product.objects.select_related('user').filter(user=vendor).order_by('id').first()
            if not product:
                raise serializers.ValidationError({'vendor': "This vendor has no products yet, so a lead can't be logged for them."})
            attrs['product'] = product
        attrs['generic'] = bool(vendor)

        if attrs['type'] == 'rental':
            start, end = attrs.get('start_date'), attrs.get('end_date')
            errors = {}
            if not start:
                errors['start_date'] = "Start date is required for a rental."
            if not end:
                errors['end_date'] = "End date is required for a rental."
            elif start and end <= start:
                errors['end_date'] = "End date must be after the start date."
            if errors:
                raise serializers.ValidationError(errors)
        return attrs


class OfflineEnquirySerializer(serializers.Serializer):
    """The customer (entered once) and the items they asked for."""
    source = serializers.ChoiceField(choices=OFFLINE_SOURCES, default='phone')
    full_name = serializers.CharField(max_length=100)
    phone = serializers.CharField(max_length=100)
    email = serializers.EmailField(max_length=200, required=False, allow_blank=True)
    company_name = serializers.CharField(max_length=200)
    address = serializers.CharField(max_length=500)
    message = serializers.CharField(max_length=2000, required=False, allow_blank=True)
    items = OfflineEnquiryItemSerializer(many=True, allow_empty=False, max_length=MAX_OFFLINE_ITEMS)

    def validate_message(self, value):
        if '<script>' in value.lower():
            raise serializers.ValidationError("Invalid content in message")
        return value

    def validate_items(self, items):
        seen = {}
        for index, item in enumerate(items, start=1):
            key = (item['type'], item['product'].id)
            if key in seen:
                what = f"the generic lead for {vendor_name(item['product'])}" if item['generic'] else item['product'].name
                raise serializers.ValidationError(
                    f"Row {index} repeats row {seen[key]}: {what} is already in this enquiry as a {item['type']}."
                )
            seen[key] = index
        return items


def vendor_name(product) -> str:
    """The product's vendor company ("Logisnext India Pvt Ltd"), else its username."""
    user = product.user
    vendor = user.vendor.first() if user else None
    return vendor.company_name if vendor else (user.username if user else "")


def create_offline_enquiry(data, admin):
    """Save every item (all or none) and send the emails once saved. Returns the saved quotes/rentals in order."""
    group = uuid.uuid4()
    message = (data.get('message') or '').strip()
    text = message or DEFAULT_MESSAGE
    company = data['company_name'].strip()
    saved = []
    with transaction.atomic():
        for item in data['items']:
            item_text = f"{GENERIC_LEAD_MARKER} {text}" if item['generic'] else text
            common = dict(
                user=None, logged_by=admin, enquiry_group=group, source=data['source'], product=item['product'],
                full_name=data['full_name'].strip(), email=(data.get('email') or '').strip(),
                phone=data['phone'].strip(), address=data['address'].strip(), quantity=item['quantity'],
            )
            if item['type'] == 'quote':
                enquiry = Quote(company_name=company, message=item_text, **common)
            else:
                # Rentals have no company field: their emails and PDF read it from the notes
                enquiry = Rental(start_date=item['start_date'], end_date=item['end_date'],
                                 notes=f"Company Name: {company}\n{item_text}", **common)
            enquiry._skip_notifications = True  # products/signals.py: emailed together below
            enquiry.save()
            saved.append(enquiry)

        refs = [('rental' if isinstance(e, Rental) else 'quote', e.id) for e in saved]
        transaction.on_commit(lambda: run_in_background(EmailService.send_offline_enquiry_emails, refs, message))
    return saved


def run_in_background(target, *args):
    """Run target(*args) in its own thread, so a request with many emails returns at once (gunicorn
    stops requests after 30 seconds). Not a daemon thread: a reloading worker lets it finish."""
    def run():
        try:
            target(*args)
        except Exception:
            logger.exception("Background task %s failed", getattr(target, '__name__', target))
        finally:
            connections.close_all()  # this thread's database connection

    threading.Thread(target=run, name=f"bg-{getattr(target, '__name__', 'task')}").start()


def _is_admin(user) -> bool:
    return bool(user and user.is_authenticated and (user.is_superuser or getattr(user, 'role_id', None) == Role.ADMIN))


class OfflineEnquiryView(APIView):
    """Admin: log one customer's offline enquiry with several quotes/rentals."""
    permission_classes = [IsAuthenticated]

    def post(self, request):
        if not _is_admin(request.user):
            return Response({'detail': "Only admins can log offline enquiries."}, status=status.HTTP_403_FORBIDDEN)
        serializer = OfflineEnquirySerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        saved = create_offline_enquiry(serializer.validated_data, request.user)
        items = []
        for enquiry, item in zip(saved, serializer.validated_data['items']):
            items.append({
                'type': item['type'],
                'id': enquiry.id,
                'product': enquiry.product_id,
                'product_name': enquiry.product.name,
                'vendor': vendor_name(enquiry.product),
                'generic': item['generic'],
            })
        return Response({'enquiry_group': str(saved[0].enquiry_group), 'items': items}, status=status.HTTP_201_CREATED)
