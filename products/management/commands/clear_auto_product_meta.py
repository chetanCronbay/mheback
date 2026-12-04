"""Clear product meta text that the old upload form filled in by itself.

The form used to save meta_title = the product name and
meta_description = "Explore the specifications and details of the new <name>."
for every product. Empty fields now mean "build it from the product data" on the
product page (brand, model, type, category, cities), so this clears only those
auto-filled values and keeps anything an admin wrote.

    python manage.py clear_auto_product_meta --dry-run
    python manage.py clear_auto_product_meta
"""
import re

from django.core.management.base import BaseCommand
from django.db import transaction

from products.models import Product

AUTO_DESCRIPTION = re.compile(r'^\s*Explore the specifications and details of the new .*\.\s*$', re.S)


class Command(BaseCommand):
    help = "Clear auto-filled product meta_title/meta_description so the product page builds them."

    def add_arguments(self, parser):
        parser.add_argument('--dry-run', action='store_true', help="Only count, change nothing.")

    def handle(self, *args, dry_run=False, **options):
        titles, descriptions = [], []
        for product in Product.objects.only('id', 'name', 'meta_title', 'meta_description').iterator():
            if product.meta_title and product.meta_title.strip() == (product.name or '').strip():
                titles.append(product.pk)
            if product.meta_description and AUTO_DESCRIPTION.match(product.meta_description):
                descriptions.append(product.pk)

        self.stdout.write(f"Auto-filled meta titles: {len(titles)}")
        self.stdout.write(f"Auto-filled meta descriptions: {len(descriptions)}")
        if dry_run:
            self.stdout.write("Dry run: nothing changed.")
            return

        # .update() so updated_at (the listing sort key) doesn't change
        with transaction.atomic():
            Product.objects.filter(pk__in=titles).update(meta_title=None)
            Product.objects.filter(pk__in=descriptions).update(meta_description=None)
        self.stdout.write(self.style.SUCCESS("Cleared. The product pages now build these from the product data."))
