"""?q= ranked product search (compare page product picker).

Run: python manage.py test products.test_product_search
"""
from decimal import Decimal

from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.test import TestCase
from rest_framework.test import APIClient

from products.models import Category, Product, Subcategory
from users.models import Role

User = get_user_model()


class RankedProductSearchTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        Role.objects.create(id=Role.ADMIN, name='Admin')
        vendor_role = Role.objects.create(id=Role.VENDOR, name='Vendor')
        Role.objects.create(id=Role.USER, name='User')
        cls.vendor = User.objects.create(username='vendor', email='v@x.com', role=vendor_role)

        cls.forklift = Category.objects.create(name='Forklift')
        cls.electric = Subcategory.objects.create(category=cls.forklift, name='Electric Forklift')
        cls.diesel = Subcategory.objects.create(category=cls.forklift, name='Diesel Forklift')
        stacker = Category.objects.create(name='Stacker')
        spares = Category.objects.create(name='Spare Parts')

        def make(name, category, **extra):
            fields = dict(status='approved', is_active=True, price=Decimal('100.00'), type=['new'])
            fields.update(extra)
            return Product.objects.create(user=cls.vendor, category=category, name=name, **fields)

        make('E1', cls.forklift, subcategory=cls.electric)
        make('E2', cls.forklift, subcategory=cls.electric, type=['used', 'rental'])
        make('D1', cls.forklift, subcategory=cls.diesel)
        make('D2', cls.forklift, subcategory=cls.diesel)
        make('E3', cls.forklift, subcategory=cls.electric, status='pending')  # not public
        make('S1', stacker)
        cls.tyre = make('Forklift Tyres', spares)
        cls.valve = make('Spool Valve', spares, description='Fits most forklift models')
        cls.reach = make('Reach Mast X1', cls.forklift)  # a forklift whose name doesn't say so
        cls.diesel_named = make('Diesel Forklift 3T', cls.forklift, subcategory=cls.diesel)

    def setUp(self):
        self.client = APIClient()
        cache.clear()

    def _names(self, **params):
        r = self.client.get('/api/products/', {'page_size': 50, **params})
        self.assertEqual(r.status_code, 200, r.data)
        return [p['name'] for p in r.data['results']]

    def test_products_of_that_kind_first_description_mentions_last(self):
        names = self._names(q='forklift')
        self.assertEqual(names[0], 'Diesel Forklift 3T')  # a forklift named "forklift"
        self.assertLess(names.index('Reach Mast X1'), names.index('Forklift Tyres'))  # a forklift before a part
        self.assertEqual(names[-1], 'Spool Valve')  # only the description mentions it
        self.assertEqual(len(names), 8)  # 6 forklifts (pending E3 hidden) + tyres + valve

    def test_every_word_must_match_somewhere(self):
        self.assertEqual(self._names(q='diesel forklift 3t'), ['Diesel Forklift 3T'])
        self.assertEqual(self._names(q='forklift nothing-like-this'), [])

    def test_combines_with_category_filters(self):
        self.assertEqual(self._names(q='forklift', category=self.tyre.category_id), ['Forklift Tyres', 'Spool Valve'])
        self.assertEqual(self._names(q='forklift', subcategory=self.diesel.id)[0], 'Diesel Forklift 3T')

    def test_category_counts_are_public_products_only(self):
        r = self.client.get('/api/products/category-counts/')
        self.assertEqual(r.status_code, 200)
        # Forklift: E1, E2, D1, D2, Reach Mast X1, Diesel Forklift 3T (pending E3 not counted)
        self.assertEqual(r.data['categories'][str(self.forklift.id)], 6)
        self.assertEqual(r.data['categories'][str(self.tyre.category_id)], 2)
        self.assertEqual(r.data['subcategories'][str(self.electric.id)], 2)
        self.assertEqual(r.data['subcategories'][str(self.diesel.id)], 3)

    def test_plain_search_param_is_unchanged(self):
        # ?search= keeps its plain match, newest first (category pages use it for the brand filter)
        self.assertEqual(set(self._names(search='forklift')), {'Forklift Tyres', 'Spool Valve', 'Diesel Forklift 3T'})
