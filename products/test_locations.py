"""Tests for product locations (cities): model, filters, listing city counts,
product writes, bulk assign, rating summary and permissions.

Run: python manage.py test products.test_locations
"""
import json
from decimal import Decimal
from unittest import mock

import requests

from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.db import connection
from django.test import TestCase
from django.test.utils import CaptureQueriesContext
from rest_framework.test import APIClient

from django.core.exceptions import ValidationError

from users.models import Reviews, Role
from products.locations import nearest_locations
from products.models import Category, Location, Product, Subcategory

User = get_user_model()


class LocationTestBase(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.admin_role = Role.objects.create(id=Role.ADMIN, name='Admin')
        cls.vendor_role = Role.objects.create(id=Role.VENDOR, name='Vendor')
        cls.user_role = Role.objects.create(id=Role.USER, name='User')

        cls.admin = User.objects.create(username='admin', email='a@x.com', role=cls.admin_role)
        cls.vendor = User.objects.create(username='vendor', email='v@x.com', role=cls.vendor_role)
        cls.other_vendor = User.objects.create(username='vendor2', email='v2@x.com', role=cls.vendor_role)
        cls.buyer = User.objects.create(username='buyer', email='b@x.com', role=cls.user_role)

        # Start from a known set of cities instead of the preloaded Indian cities (migration 0027)
        Location.objects.all().delete()
        cls.chennai = Location.objects.create(name='Chennai', state='Tamil Nadu', sort_order=1)
        cls.pune = Location.objects.create(name='Pune', state='Maharashtra', sort_order=2)
        cls.delhi = Location.objects.create(name='Delhi', state='Delhi', sort_order=3)

        cls.forklift = Category.objects.create(name='Forklift')
        cls.electric = Subcategory.objects.create(category=cls.forklift, name='Electric Forklift')
        cls.diesel = Subcategory.objects.create(category=cls.forklift, name='Diesel Forklift')
        cls.stacker = Category.objects.create(name='Stacker')

        def make(name, sub=None, locations=(), category=None, **extra):
            fields = dict(status='approved', is_active=True, price=Decimal('100.00'), type=['new'])
            fields.update(extra)
            product = Product.objects.create(
                user=cls.vendor, category=category or cls.forklift, subcategory=sub, name=name, **fields
            )
            product.locations.set(locations)
            return product

        cls.p_chennai = make('E1', cls.electric, [cls.chennai])
        cls.p_both = make('E2', cls.electric, [cls.chennai, cls.pune], type=['used', 'rental'])
        cls.p_pune = make('D1', cls.diesel, [cls.pune])
        cls.p_none = make('D2', cls.diesel, [])
        cls.p_pending = make('E3', cls.electric, [cls.chennai], status='pending')
        cls.p_stacker = make('S1', None, [cls.delhi], category=cls.stacker)

    def setUp(self):
        self.client = APIClient()


class LocationModelTests(LocationTestBase):
    def test_slug_generated_and_unique(self):
        self.assertEqual(self.chennai.slug, 'chennai')
        aurangabad_mh = Location.objects.create(name='Aurangabad', state='Maharashtra')
        aurangabad_br = Location.objects.create(name='Aurangabad', state='Bihar')
        self.assertEqual(aurangabad_mh.slug, 'aurangabad')
        self.assertEqual(aurangabad_br.slug, 'aurangabad-bihar')

    def test_slug_kept_on_rename(self):
        self.chennai.name = 'Chennai Metro'
        self.chennai.save()
        self.chennai.refresh_from_db()
        self.assertEqual(self.chennai.slug, 'chennai')


class LocationCountsTests(LocationTestBase):
    url = '/api/products/location-counts/'

    def _counts(self, params):
        r = self.client.get(self.url, params)
        self.assertEqual(r.status_code, 200)
        return {l['slug']: l['product_count'] for l in r.data}

    def test_category_counts_come_from_products(self):
        # Only cities with products, most products first; pending products are not counted.
        self.p_none.locations.set([self.pune])
        r = self.client.get(self.url, {'category': self.forklift.id})
        self.assertEqual([l['slug'] for l in r.data], ['pune', 'chennai'])
        self.assertEqual(self._counts({'category': self.forklift.id}), {'pune': 3, 'chennai': 2})

    def test_subcategory_counts(self):
        self.assertEqual(self._counts({'subcategory': self.diesel.id}), {'pune': 1})

    def test_type_counts(self):
        self.assertEqual(self._counts({'type': 'used'}), {'chennai': 1, 'pune': 1})

    def test_other_category(self):
        self.assertEqual(self._counts({'category': self.stacker.id}), {'delhi': 1})

    def test_inactive_city_hidden(self):
        Location.objects.filter(id=self.delhi.id).update(is_active=False)
        self.assertEqual(self._counts({'category': self.stacker.id}), {})

    def test_query_count_does_not_grow_with_cities(self):
        with CaptureQueriesContext(connection) as before:
            self.client.get(self.url, {'category': self.forklift.id})
        for i in range(5):
            Location.objects.create(name=f'City {i}')
        with CaptureQueriesContext(connection) as after:
            self.client.get(self.url, {'category': self.forklift.id})
        self.assertEqual(len(before), len(after))


class ProductFilterTests(LocationTestBase):
    def _ids(self, response):
        return sorted(p['id'] for p in response.data['results'])

    def test_location_filter(self):
        r = self.client.get('/api/products/', {'category': self.forklift.id, 'location': 'chennai'})
        self.assertEqual(r.status_code, 200)
        self.assertEqual(self._ids(r), sorted([self.p_chennai.id, self.p_both.id]))

    def test_location_filter_on_subcategory(self):
        r = self.client.get('/api/products/', {'subcategory': self.diesel.id, 'location': 'pune'})
        self.assertEqual(self._ids(r), [self.p_pune.id])

    def test_multi_location_no_duplicates(self):
        r = self.client.get('/api/products/', {'category': self.forklift.id, 'location': 'chennai,pune'})
        self.assertEqual(r.data['count'], 3)
        self.assertEqual(len(self._ids(r)), len(set(self._ids(r))))

    def test_location_with_rating_filter(self):
        Reviews.objects.create(user=self.buyer, product=self.p_both, stars=5)
        r = self.client.get('/api/products/', {'location': 'chennai', 'average_rating': 4})
        self.assertEqual(self._ids(r), [self.p_both.id])

    def test_exclude_location(self):
        # "More from other locations" under a Chennai listing: everything not in Chennai
        r = self.client.get('/api/products/', {'category': self.forklift.id, 'exclude_location': 'chennai'})
        self.assertEqual(self._ids(r), sorted([self.p_pune.id, self.p_none.id]))

    def test_has_location_false(self):
        r = self.client.get('/api/products/', {'category': self.forklift.id, 'has_location': 'false'})
        self.assertEqual(self._ids(r), [self.p_none.id])

    def test_product_payload_includes_locations_and_review_count(self):
        Reviews.objects.create(user=self.buyer, product=self.p_both, stars=4)
        r = self.client.get(f'/api/products/{self.p_both.id}/')
        self.assertEqual({l['slug'] for l in r.data['locations']}, {'chennai', 'pune'})
        self.assertEqual(r.data['review_count'], 1)

    def test_anonymous_does_not_see_pending(self):
        r = self.client.get('/api/products/', {'location': 'chennai'})
        self.assertNotIn(self.p_pending.id, self._ids(r))


class PreferLocationTests(LocationTestBase):
    """?prefer_location= (home page sections): the city's products first, nothing left out."""

    def _order(self, products):
        return [p['id'] for p in products]

    def test_list_puts_city_first_and_keeps_the_rest(self):
        # Default order is newest update first: S1, D2, D1, E2, E1
        r = self.client.get('/api/products/', {'prefer_location': 'pune'})
        self.assertEqual(r.status_code, 200)
        self.assertEqual(
            self._order(r.data['results']),
            [self.p_pune.id, self.p_both.id, self.p_stacker.id, self.p_none.id, self.p_chennai.id],
        )

    def test_list_keeps_requested_ordering_within_each_part(self):
        Product.objects.filter(id=self.p_chennai.id).update(price=Decimal('50.00'))
        r = self.client.get('/api/products/', {'prefer_location': 'chennai', 'ordering': 'price', 'category': self.forklift.id})
        ids = self._order(r.data['results'])
        self.assertEqual(ids[:2], [self.p_chennai.id, self.p_both.id])
        self.assertEqual(set(ids[2:]), {self.p_pune.id, self.p_none.id})

    def test_unknown_or_inactive_city_changes_nothing(self):
        plain = self._order(self.client.get('/api/products/').data['results'])
        self.assertEqual(self._order(self.client.get('/api/products/', {'prefer_location': 'nowhere'}).data['results']), plain)
        Location.objects.filter(id=self.delhi.id).update(is_active=False)
        self.assertEqual(self._order(self.client.get('/api/products/', {'prefer_location': 'delhi'}).data['results']), plain)

    def test_home_sections(self):
        Reviews.objects.create(user=self.buyer, product=self.p_chennai, stars=5)
        Reviews.objects.create(user=self.buyer, product=self.p_stacker, stars=3)

        new = self.client.get('/api/products/new-arrival/', {'prefer_location': 'delhi'}).data['products']
        self.assertEqual(new[0]['id'], self.p_stacker.id)
        self.assertEqual(len(new), 5)

        rated = self.client.get('/api/products/top-rated/', {'prefer_location': 'delhi'}).data['products']
        self.assertEqual(self._order(rated), [self.p_stacker.id, self.p_chennai.id])
        rated = self.client.get('/api/products/top-rated/').data['products']
        self.assertEqual(self._order(rated), [self.p_chennai.id, self.p_stacker.id])

        popular = self.client.get('/api/products/most_popular/', {'prefer_location': 'pune'}).data
        self.assertEqual({p['id'] for p in popular[:2]}, {self.p_pune.id, self.p_both.id})
        self.assertEqual(len(popular), 5)


class ProductWriteTests(LocationTestBase):
    def _payload(self, **extra):
        data = {
            'user': self.vendor.id, 'category': self.forklift.id, 'subcategory': self.electric.id,
            'name': 'New', 'price': '10.00', 'type': '["new"]', 'product_details': '{}',
        }
        data.update(extra)
        return data

    def test_vendor_multipart_create_with_locations(self):
        self.client.force_authenticate(self.vendor)
        data = self._payload()
        data['location_ids'] = [self.chennai.id, self.delhi.id]
        r = self.client.post('/api/products/', data, format='multipart')
        self.assertEqual(r.status_code, 201, r.data)
        product = Product.objects.get(id=r.data['id'])
        self.assertEqual(set(product.locations.values_list('id', flat=True)), {self.chennai.id, self.delhi.id})

    def test_admin_sets_locations_on_vendor_product(self):
        self.client.force_authenticate(self.admin)
        r = self.client.patch(f'/api/products/{self.p_none.id}/', {'location_ids': [self.delhi.id]}, format='multipart')
        self.assertEqual(r.status_code, 200, r.data)
        self.assertEqual(list(self.p_none.locations.values_list('slug', flat=True)), ['delhi'])

    def test_multipart_put_without_key_keeps_locations(self):
        self.client.force_authenticate(self.vendor)
        r = self.client.put(f'/api/products/{self.p_both.id}/', self._payload(name='E2b'), format='multipart')
        self.assertEqual(r.status_code, 200, r.data)
        self.assertEqual(self.p_both.locations.count(), 2)

    def test_multipart_blank_value_clears(self):
        self.client.force_authenticate(self.vendor)
        r = self.client.patch(f'/api/products/{self.p_both.id}/', {'location_ids': ''}, format='multipart')
        self.assertEqual(r.status_code, 200, r.data)
        self.assertEqual(self.p_both.locations.count(), 0)

    def test_unknown_location_rejected(self):
        self.client.force_authenticate(self.vendor)
        r = self.client.patch(f'/api/products/{self.p_both.id}/', {'location_ids': [99999]}, format='multipart')
        self.assertEqual(r.status_code, 400)

    def test_vendor_cannot_edit_other_vendors_locations(self):
        self.client.force_authenticate(self.other_vendor)
        r = self.client.patch(f'/api/products/{self.p_both.id}/', {'location_ids': ''}, format='multipart')
        self.assertEqual(r.status_code, 403)


class BulkAssignTests(LocationTestBase):
    url = '/api/products/bulk-assign-locations/'

    def test_requires_admin(self):
        self.client.force_authenticate(self.vendor)
        r = self.client.post(self.url, {'product_ids': [self.p_none.id], 'location_ids': [self.delhi.id]}, format='json')
        self.assertEqual(r.status_code, 403)

    def test_add_replace_remove(self):
        self.client.force_authenticate(self.admin)
        ids = [self.p_none.id, self.p_chennai.id]

        r = self.client.post(self.url, {'product_ids': ids, 'location_ids': [self.delhi.id], 'mode': 'add'}, format='json')
        self.assertEqual(r.status_code, 200, r.data)
        self.assertEqual(set(self.p_chennai.locations.values_list('slug', flat=True)), {'chennai', 'delhi'})
        # adding again is a no-op, not an error
        r = self.client.post(self.url, {'product_ids': ids, 'location_ids': [self.delhi.id], 'mode': 'add'}, format='json')
        self.assertEqual(r.status_code, 200)

        self.client.post(self.url, {'product_ids': ids, 'location_ids': [self.pune.id], 'mode': 'replace'}, format='json')
        self.assertEqual(set(self.p_chennai.locations.values_list('slug', flat=True)), {'pune'})

        self.client.post(self.url, {'product_ids': ids, 'location_ids': [self.pune.id], 'mode': 'remove'}, format='json')
        self.assertEqual(self.p_chennai.locations.count(), 0)

    def test_bulk_update_status_is_admin_only(self):
        self.client.force_authenticate(self.vendor)
        r = self.client.patch('/api/products/bulk-update-status/', {'ids': [self.p_both.id], 'is_active': False}, format='json')
        self.assertEqual(r.status_code, 403)


class RatingSummaryTests(LocationTestBase):
    url = '/api/products/rating-summary/'

    def test_summary_counts_visible_reviews(self):
        Reviews.objects.create(user=self.buyer, product=self.p_chennai, stars=5)
        Reviews.objects.create(user=self.buyer, product=self.p_pune, stars=3)
        Reviews.objects.create(user=self.buyer, product=self.p_pending, stars=1)  # not public

        r = self.client.get(self.url, {'category': self.forklift.id})
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.data['total'], 2)
        self.assertEqual(r.data['average'], 4.0)
        self.assertEqual(r.data['distribution'][5], 1)
        self.assertEqual(r.data['distribution'][1], 0)

        r = self.client.get(self.url, {'category': self.forklift.id, 'location': 'chennai'})
        self.assertEqual(r.data['total'], 1)

    def test_empty(self):
        r = self.client.get(self.url, {'category': self.stacker.id})
        self.assertEqual(r.data, {'average': None, 'total': 0, 'distribution': {5: 0, 4: 0, 3: 0, 2: 0, 1: 0}})


class LocationViewSetTests(LocationTestBase):
    def _slugs(self, params=None):
        r = self.client.get('/api/locations/', params or {})
        self.assertEqual(r.status_code, 200, r.data)
        return [l['slug'] for l in r.data['results']]

    def test_public_list_hides_inactive(self):
        Location.objects.filter(id=self.delhi.id).update(is_active=False)
        self.assertEqual(sorted(self._slugs()), ['chennai', 'pune'])

    def test_preloaded_order_first_and_paginated(self):
        # Preloaded cities were inserted biggest first, so the id order lists the big ones first
        r = self.client.get('/api/locations/', {'page_size': 2})
        self.assertEqual(r.data['count'], 3)
        self.assertEqual([l['slug'] for l in r.data['results']], ['chennai', 'pune'])

    def test_search_ranks_name_prefix_then_old_names(self):
        Location.objects.create(name='Bengaluru', state='Karnataka', aliases='Bangalore,Bengalooru')
        Location.objects.create(name='Punalur', state='Kerala')
        self.assertEqual(self._slugs({'search': 'pun'}), ['pune', 'punalur'])  # same rank: the earlier (bigger) city first
        self.assertEqual(self._slugs({'search': 'pune'}), ['pune'])
        self.assertEqual(self._slugs({'search': 'bangalore'}), ['bengaluru'])
        self.assertEqual(self._slugs({'search': 'tamil'}), ['chennai'])  # state prefix

    def test_slug_and_in_use_filters(self):
        self.assertEqual(self._slugs({'slug': 'pune'}), ['pune'])
        Location.objects.create(name='Goa', state='Goa')
        self.assertEqual(sorted(self._slugs({'in_use': 'true'})), ['chennai', 'delhi', 'pune'])

    def test_admin_create_and_counts(self):
        self.client.force_authenticate(self.admin)
        r = self.client.post('/api/locations/', {'name': 'Mumbai', 'state': 'Maharashtra'}, format='json')
        self.assertEqual(r.status_code, 201, r.data)
        self.assertEqual(r.data['slug'], 'mumbai')
        r = self.client.get('/api/locations/')
        counts = {l['slug']: l['product_count'] for l in r.data['results']}
        self.assertEqual(r.data['results'][0]['slug'], 'chennai')  # admin: most products first
        self.assertEqual(counts['chennai'], 3)  # admin sees the pending one too
        self.assertEqual(counts['mumbai'], 0)

    def test_vendor_cannot_create(self):
        self.client.force_authenticate(self.vendor)
        r = self.client.post('/api/locations/', {'name': 'Goa'}, format='json')
        self.assertEqual(r.status_code, 403)


class CategoryPageContentTests(LocationTestBase):
    def test_admin_saves_body_and_faqs_multipart(self):
        self.client.force_authenticate(self.admin)
        faqs = '[{"question": "What is a forklift?", "answer": "A truck that lifts loads."}, {"question": " ", "answer": "dropped"}]'
        r = self.client.patch(
            f'/api/categories/{self.forklift.id}/',
            {'body_content': '<h2>Forklifts</h2><p>Body</p>', 'faqs': faqs},
            format='multipart',
        )
        self.assertEqual(r.status_code, 200, r.data)
        self.forklift.refresh_from_db()
        self.assertEqual(self.forklift.body_content, '<h2>Forklifts</h2><p>Body</p>')
        self.assertEqual(self.forklift.faqs, [{'question': 'What is a forklift?', 'answer': 'A truck that lifts loads.'}])

    def test_subcategory_faqs_and_public_read(self):
        self.client.force_authenticate(self.admin)
        r = self.client.patch(
            f'/api/subcategories/{self.diesel.id}/',
            {'faqs': '[{"question": "Q?", "answer": "A."}]', 'body_content': 'Plain text body'},
            format='multipart',
        )
        self.assertEqual(r.status_code, 200, r.data)
        r = APIClient().get('/api/categories/', {'name': 'Forklift'})
        sub = next(s for s in r.data[0]['subcategories'] if s['id'] == self.diesel.id)
        self.assertEqual(sub['faqs'], [{'question': 'Q?', 'answer': 'A.'}])
        self.assertEqual(sub['body_content'], 'Plain text body')

    def test_invalid_faqs_rejected(self):
        self.client.force_authenticate(self.admin)
        r = self.client.patch(f'/api/categories/{self.forklift.id}/', {'faqs': '"not a list"'}, format='multipart')
        self.assertEqual(r.status_code, 400)


class PageSchemaFieldTests(LocationTestBase):
    def test_admin_saves_custom_schema_with_script_tags(self):
        self.client.force_authenticate(self.admin)
        faq_schema = '<script type="application/ld+json">{"@context": "https://schema.org", "@type": "FAQPage", "mainEntity": []}</script>'
        r = self.client.patch(
            f'/api/categories/{self.forklift.id}/',
            {'faq_schema': faq_schema, 'breadcrumb_schema': '{"@type": "BreadcrumbList"}', 'category_schema': ''},
            format='multipart',
        )
        self.assertEqual(r.status_code, 200, r.data)
        self.forklift.refresh_from_db()
        self.assertEqual(json.loads(self.forklift.faq_schema)['@type'], 'FAQPage')
        self.assertNotIn('<script', self.forklift.faq_schema)
        self.assertEqual(json.loads(self.forklift.breadcrumb_schema), {'@type': 'BreadcrumbList'})
        self.assertIsNone(self.forklift.category_schema)

    def test_invalid_schema_rejected(self):
        self.client.force_authenticate(self.admin)
        r = self.client.patch(f'/api/subcategories/{self.diesel.id}/', {'category_schema': '{not json'}, format='multipart')
        self.assertEqual(r.status_code, 400)
        self.assertIn('category_schema', r.data)

    def test_subcategory_schema_saved(self):
        self.client.force_authenticate(self.admin)
        r = self.client.patch(f'/api/subcategories/{self.diesel.id}/', {'category_schema': '{"@type": "CollectionPage"}'}, format='multipart')
        self.assertEqual(r.status_code, 200, r.data)
        self.diesel.refresh_from_db()
        self.assertEqual(json.loads(self.diesel.category_schema), {'@type': 'CollectionPage'})


class NearestLocationTests(LocationTestBase):
    url = '/api/locations/nearest/'

    @classmethod
    def setUpTestData(cls):
        super().setUpTestData()
        Location.objects.filter(id=cls.chennai.id).update(latitude=13.0878, longitude=80.2785)
        Location.objects.filter(id=cls.pune.id).update(latitude=18.5196, longitude=73.8553)
        cls.ambattur = Location.objects.create(name='Ambattur', state='Tamil Nadu', latitude=13.0982, longitude=80.1620)

    def test_suburb_point_offers_suburb_and_main_city(self):
        r = self.client.get(self.url, {'lat': 13.10, 'lng': 80.16})
        self.assertEqual(r.status_code, 200)
        self.assertEqual([l['slug'] for l in r.data], ['ambattur', 'chennai'])
        self.assertLess(r.data[0]['distance_km'], 2)

    def test_far_point_widens_search(self):
        r = self.client.get(self.url, {'lat': 17.0, 'lng': 74.5})  # about 180 km from Pune
        self.assertEqual([l['slug'] for l in r.data], ['pune'])

    def test_sub_city_brings_its_own_main_city(self):
        # Tambaram is attached to Kanchipuram here, so that main city wins over the biggest one nearby (Chennai)
        kanchipuram = Location.objects.create(name='Kanchipuram', state='Tamil Nadu', latitude=12.8342, longitude=79.7036)
        Location.objects.create(name='Tambaram', state='Tamil Nadu', latitude=12.9249, longitude=80.1000, parent=kanchipuram)
        point = (12.925, 80.10)
        self.assertEqual([c.slug for c, _ in nearest_locations(*point, limit=2)], ['tambaram', 'kanchipuram'])
        Location.objects.filter(slug='tambaram').update(parent=None)
        self.assertEqual([c.slug for c, _ in nearest_locations(*point, limit=2)], ['tambaram', 'chennai'])

    def test_bad_coordinates(self):
        self.assertEqual(self.client.get(self.url, {'lat': 'x', 'lng': 80}).status_code, 400)
        self.assertEqual(self.client.get(self.url, {'lat': 100, 'lng': 80}).status_code, 400)


class PincodeLookupTests(LocationTestBase):
    url = '/api/locations/pincode/600053/'

    @classmethod
    def setUpTestData(cls):
        super().setUpTestData()
        cls.ambattur = Location.objects.create(name='Ambattur', state='Tamil Nadu')

    def setUp(self):
        super().setUp()
        cache.clear()
        self.client.force_authenticate(self.vendor)

    def _india_post(self, payload):
        response = mock.Mock(status_code=200)
        response.json.return_value = payload
        response.raise_for_status.return_value = None
        return mock.patch('products.locations.requests.get', return_value=response)

    def test_requires_login(self):
        self.assertIn(APIClient().get(self.url).status_code, (401, 403))

    def test_area_then_district(self):
        offices = [
            {'Name': 'Ambattur Industrial Estate', 'Block': 'Ambattur', 'District': 'Chennai',
             'Division': 'Chennai North', 'State': 'Tamil Nadu'},
            {'Name': 'Ambattur S.O', 'Block': 'Ambattur', 'District': 'Chennai',
             'Division': 'Chennai North', 'State': 'Tamil Nadu'},
        ]
        with self._india_post([{'Status': 'Success', 'PostOffice': offices}]) as get:
            r = self.client.get(self.url)
            self.client.get(self.url)  # cached: India Post is called once
        self.assertEqual(r.status_code, 200, r.data)
        self.assertEqual(get.call_count, 1)
        self.assertEqual([l['slug'] for l in r.data['locations']], ['ambattur', 'chennai'])
        self.assertEqual((r.data['district'], r.data['state']), ('Chennai', 'Tamil Nadu'))

    def test_sub_city_area_brings_its_main_city(self):
        # Tambaram's post office is in Chengalpattu district, but Tambaram belongs to Chennai here
        Location.objects.create(name='Tambaram', state='Tamil Nadu', parent=self.chennai)
        Location.objects.create(name='Chengalpattu', state='Tamil Nadu')
        offices = [{'Name': 'Tambaram S.O', 'Block': 'Tambaram', 'District': 'Chengalpattu',
                    'Division': 'Tambaram', 'State': 'Tamil Nadu'}]
        with self._india_post([{'Status': 'Success', 'PostOffice': offices}]):
            r = self.client.get(self.url)
        self.assertEqual([l['slug'] for l in r.data['locations']], ['tambaram', 'chennai', 'chengalpattu'])
        self.assertEqual(r.data['locations'][0]['parent']['slug'], 'chennai')

    def test_unknown_pincode(self):
        with self._india_post([{'Status': 'Error', 'PostOffice': None}]):
            self.assertEqual(self.client.get(self.url).status_code, 404)

    def test_service_down(self):
        with mock.patch('products.locations.requests.get', side_effect=requests.ConnectionError('down')):
            self.assertEqual(self.client.get(self.url).status_code, 503)

    def test_invalid_pincode_format(self):
        self.assertEqual(self.client.get('/api/locations/pincode/12ab56/').status_code, 404)


class SubCityTests(LocationTestBase):
    """Sub-cities (Chennai -> Tambaram, Guindy): listings, counts, ordering and the admin form."""

    @classmethod
    def setUpTestData(cls):
        super().setUpTestData()
        cls.tambaram = Location.objects.create(name='Tambaram', state='Tamil Nadu', parent=cls.chennai)
        cls.guindy = Location.objects.create(name='Guindy', state='Tamil Nadu', parent=cls.chennai)
        cls.p_tambaram = Product.objects.create(
            user=cls.vendor, category=cls.forklift, subcategory=cls.electric, name='T1',
            status='approved', is_active=True, price=Decimal('100.00'), type=['new'],
        )
        cls.p_tambaram.locations.set([cls.tambaram])

    def setUp(self):
        super().setUp()
        cache.clear()

    def _ids(self, params):
        r = self.client.get('/api/products/', params)
        self.assertEqual(r.status_code, 200, r.data)
        return [p['id'] for p in r.data['results']]

    def _counts(self, params):
        return {l['slug']: l['product_count'] for l in self.client.get('/api/products/location-counts/', params).data}

    def _save(self, city, data, user=None):
        self.client.force_authenticate(user or self.admin)
        return self.client.patch(f'/api/locations/{city.id}/', data, format='json')

    # --- Listings ---

    def test_main_city_listing_includes_sub_cities_but_not_the_reverse(self):
        chennai = self._ids({'category': self.forklift.id, 'location': 'chennai'})
        self.assertEqual(sorted(chennai), sorted([self.p_chennai.id, self.p_both.id, self.p_tambaram.id]))
        self.assertEqual(self._ids({'category': self.forklift.id, 'location': 'tambaram'}), [self.p_tambaram.id])
        self.assertEqual(self._ids({'location': 'guindy'}), [])

    def test_counts_roll_up_to_the_main_city(self):
        self.assertEqual(self._counts({'subcategory': self.electric.id}), {'chennai': 3, 'pune': 1, 'tambaram': 1})
        # Listed even when only a sub-city is tagged, each product counted once
        p_guindy = Product.objects.create(
            user=self.vendor, category=self.forklift, subcategory=self.diesel, name='G1',
            status='approved', is_active=True, price=Decimal('100.00'), type=['new'],
        )
        p_guindy.locations.set([self.guindy, self.chennai])
        self.assertEqual(self._counts({'subcategory': self.diesel.id}), {'chennai': 1, 'guindy': 1, 'pune': 1})

    def test_switched_off_cities(self):
        Location.objects.filter(id=self.tambaram.id).update(is_active=False)
        self.assertNotIn(self.p_tambaram.id, self._ids({'location': 'chennai'}))
        self.assertEqual(self._counts({'subcategory': self.electric.id}), {'chennai': 2, 'pune': 1})

        Location.objects.filter(id=self.tambaram.id).update(is_active=True)
        Location.objects.filter(id=self.chennai.id).update(is_active=False)
        self.assertEqual(self._ids({'location': 'tambaram'}), [self.p_tambaram.id])
        self.assertEqual(self._counts({'subcategory': self.electric.id}), {'pune': 1, 'tambaram': 1})
        r = self.client.get(f'/api/products/{self.p_tambaram.id}/')
        self.assertIsNone(r.data['locations'][0]['parent'])

    def test_exclude_main_city_excludes_its_sub_cities(self):
        ids = self._ids({'category': self.forklift.id, 'exclude_location': 'chennai'})
        self.assertEqual(sorted(ids), sorted([self.p_pune.id, self.p_none.id]))
        ids = self._ids({'category': self.forklift.id, 'exclude_location': 'tambaram'})
        self.assertIn(self.p_chennai.id, ids)
        self.assertNotIn(self.p_tambaram.id, ids)

    def test_prefer_sub_city_then_its_main_city(self):
        ids = self._ids({'category': self.forklift.id, 'prefer_location': 'tambaram'})
        self.assertEqual(ids[0], self.p_tambaram.id)
        self.assertEqual(set(ids[1:3]), {self.p_chennai.id, self.p_both.id})
        self.assertEqual(set(ids[3:]), {self.p_pune.id, self.p_none.id})
        # A main city boosts its sub-cities' products along with its own
        ids = self._ids({'category': self.forklift.id, 'prefer_location': 'chennai'})
        self.assertEqual(set(ids[:3]), {self.p_chennai.id, self.p_both.id, self.p_tambaram.id})

    def test_payloads_name_the_main_city(self):
        r = self.client.get(f'/api/products/{self.p_tambaram.id}/')
        self.assertEqual(r.data['locations'][0]['parent'], {'id': self.chennai.id, 'name': 'Chennai', 'slug': 'chennai'})
        counts = {l['slug']: l for l in self.client.get('/api/products/location-counts/', {'category': self.forklift.id}).data}
        self.assertEqual(counts['tambaram']['parent']['slug'], 'chennai')
        self.assertIsNone(counts['chennai']['parent'])

        r = self.client.get('/api/locations/', {'slug': 'chennai'})
        self.assertEqual([c['slug'] for c in r.data['results'][0]['sub_cities']], ['guindy', 'tambaram'])

    def test_search_lists_sub_cities_after_the_main_city(self):
        r = self.client.get('/api/locations/', {'search': 'chennai'})
        self.assertEqual([l['slug'] for l in r.data['results']], ['chennai', 'tambaram', 'guindy'])
        self.assertEqual(r.data['results'][1]['parent']['name'], 'Chennai')

    def test_product_list_query_count_does_not_grow_with_sub_cities(self):
        with CaptureQueriesContext(connection) as before:
            self.client.get('/api/products/', {'location': 'chennai'})
        self.p_chennai.locations.add(self.guindy)
        self.p_both.locations.add(self.guindy, self.tambaram)
        with CaptureQueriesContext(connection) as after:
            self.client.get('/api/products/', {'location': 'chennai'})
        self.assertEqual(len(before), len(after))

    # --- Products: a sub-city comes with its main city ---

    def test_product_save_adds_the_main_city(self):
        self.client.force_authenticate(self.vendor)
        r = self.client.patch(f'/api/products/{self.p_none.id}/', {'location_ids': [self.tambaram.id, self.pune.id]}, format='multipart')
        self.assertEqual(r.status_code, 200, r.data)
        self.assertEqual(set(self.p_none.locations.values_list('slug', flat=True)), {'tambaram', 'chennai', 'pune'})
        # Without a sub-city the main city is just a city
        r = self.client.patch(f'/api/products/{self.p_none.id}/', {'location_ids': [self.chennai.id]}, format='multipart')
        self.assertEqual(set(self.p_none.locations.values_list('slug', flat=True)), {'chennai'})

    def test_switched_off_main_city_is_not_added(self):
        Location.objects.filter(id=self.chennai.id).update(is_active=False)
        self.client.force_authenticate(self.vendor)
        self.client.patch(f'/api/products/{self.p_none.id}/', {'location_ids': [self.tambaram.id]}, format='multipart')
        self.assertEqual(list(self.p_none.locations.values_list('slug', flat=True)), ['tambaram'])

    def test_bulk_assign_keeps_sub_cities_with_their_main_city(self):
        self.client.force_authenticate(self.admin)
        url = '/api/products/bulk-assign-locations/'
        products = [self.p_none.id, self.p_pune.id]

        r = self.client.post(url, {'product_ids': products, 'location_ids': [self.guindy.id], 'mode': 'add'}, format='json')
        self.assertEqual(r.status_code, 200, r.data)
        self.assertEqual(set(self.p_none.locations.values_list('slug', flat=True)), {'guindy', 'chennai'})
        self.assertEqual(set(self.p_pune.locations.values_list('slug', flat=True)), {'pune', 'guindy', 'chennai'})

        self.client.post(url, {'product_ids': products, 'location_ids': [self.tambaram.id], 'mode': 'replace'}, format='json')
        self.assertEqual(set(self.p_pune.locations.values_list('slug', flat=True)), {'tambaram', 'chennai'})

        self.client.post(url, {'product_ids': products, 'location_ids': [self.chennai.id], 'mode': 'remove'}, format='json')
        self.assertEqual(self.p_pune.locations.count(), 0)
        self.assertEqual(self.p_none.locations.count(), 0)

    # --- Admin: attaching sub-cities ---

    def test_admin_replaces_sub_cities(self):
        ambattur = Location.objects.create(name='Ambattur', state='Tamil Nadu')
        r = self._save(self.chennai, {'sub_city_ids': [self.tambaram.id, ambattur.id]})
        self.assertEqual(r.status_code, 200, r.data)
        self.assertEqual([c['slug'] for c in r.data['sub_cities']], ['ambattur', 'tambaram'])
        self.guindy.refresh_from_db()
        self.assertIsNone(self.guindy.parent_id)

        r = self._save(self.chennai, {'sub_city_ids': []})
        self.assertEqual(r.data['sub_cities'], [])
        self.assertFalse(Location.objects.filter(parent=self.chennai).exists())

    def test_admin_adds_sub_cities_by_name(self):
        ambattur = Location.objects.create(name='Ambattur', state='Tamil Nadu')
        Location.objects.create(name='Velachery', state='Kerala')  # same name in another state is a different place
        r = self._save(self.chennai, {'new_sub_cities': ['Velachery', ' velachery ', 'ambattur', '']})
        self.assertEqual(r.status_code, 200, r.data)
        self.assertEqual([c['name'] for c in r.data['sub_cities']], ['Ambattur', 'Guindy', 'Tambaram', 'Velachery'])
        created = Location.objects.get(name='Velachery', state='Tamil Nadu')
        self.assertEqual((created.parent_id, created.is_active, created.slug), (self.chennai.id, True, 'velachery-tamil-nadu'))
        ambattur.refresh_from_db()
        self.assertEqual(ambattur.parent_id, self.chennai.id)  # existing city attached, not duplicated

    def test_admin_creates_city_with_sub_cities(self):
        self.client.force_authenticate(self.admin)
        r = self.client.post('/api/locations/', {'name': 'Coimbatore', 'state': 'Tamil Nadu', 'new_sub_cities': ['Pollachi']}, format='json')
        self.assertEqual(r.status_code, 201, r.data)
        self.assertEqual([c['name'] for c in r.data['sub_cities']], ['Pollachi'])
        self.assertEqual(Location.objects.get(name='Pollachi').parent.slug, 'coimbatore')

    def test_one_level_and_one_main_city(self):
        cases = [
            (self.tambaram, {'sub_city_ids': [self.pune.id]}, "is a sub-city of Chennai"),
            (self.pune, {'sub_city_ids': [self.chennai.id]}, "has its own sub-cities"),
            (self.pune, {'sub_city_ids': [self.tambaram.id]}, "already a sub-city of Chennai"),
            (self.pune, {'sub_city_ids': [self.pune.id]}, "its own sub-city"),
            (self.pune, {'sub_city_ids': [999999]}, "do not exist"),
        ]
        for city, data, message in cases:
            r = self._save(city, data)
            self.assertEqual(r.status_code, 400, (city.slug, data))
            self.assertIn(message, str(r.data['sub_city_ids']))
        self.assertEqual(Location.objects.get(id=self.tambaram.id).parent_id, self.chennai.id)

    def test_saving_without_sub_city_fields_keeps_them(self):
        r = self._save(self.chennai, {'aliases': 'Madras'})
        self.assertEqual(r.status_code, 200, r.data)
        self.assertEqual(len(r.data['sub_cities']), 2)
        r = self._save(self.tambaram, {'name': 'Tambaram', 'sub_city_ids': []})  # a sub-city's own form
        self.assertEqual(r.status_code, 200, r.data)
        self.assertEqual(r.data['parent']['slug'], 'chennai')

    def test_admin_sets_map_location_for_use_my_location(self):
        r = self._save(self.tambaram, {'latitude': 12.9249, 'longitude': 80.1})
        self.assertEqual(r.status_code, 200, r.data)
        self.assertEqual(nearest_locations(12.925, 80.10, limit=1)[0][0].slug, 'tambaram')
        r = self.client.get('/api/locations/', {'slug': 'chennai'})
        self.assertEqual({c['slug']: c['has_map_location'] for c in r.data['results'][0]['sub_cities']}, {'guindy': False, 'tambaram': True})
        self.assertEqual(self._save(self.tambaram, {'latitude': 120}).status_code, 400)
        r = self._save(self.tambaram, {'latitude': None, 'longitude': None})
        self.assertEqual((r.status_code, r.data['latitude']), (200, None))

    def test_only_admins_edit_sub_cities(self):
        r = self._save(self.chennai, {'sub_city_ids': []}, user=self.vendor)
        self.assertEqual(r.status_code, 403)
        self.assertEqual(Location.objects.filter(parent=self.chennai).count(), 2)

    def test_deleting_main_city_keeps_sub_cities(self):
        self.client.force_authenticate(self.admin)
        self.assertEqual(self.client.delete(f'/api/locations/{self.chennai.id}/').status_code, 204)
        self.tambaram.refresh_from_db()
        self.assertIsNone(self.tambaram.parent_id)

    def test_model_clean_for_django_admin(self):
        with self.assertRaises(ValidationError):
            Location(name='Medavakkam', state='Tamil Nadu', parent=self.tambaram).full_clean()
        chennai = Location.objects.get(id=self.chennai.id)
        chennai.parent = self.pune
        with self.assertRaises(ValidationError):
            chennai.full_clean()
        Location(name='Medavakkam', state='Tamil Nadu', parent=self.chennai).full_clean()


class PreloadedCitiesTests(TestCase):
    """Migration 0027 loads Indian cities, so nobody has to create them by hand."""

    def test_cities_are_preloaded_with_unique_slugs(self):
        self.assertGreater(Location.objects.count(), 2000)
        bengaluru = Location.objects.get(slug='bengaluru')
        self.assertEqual(bengaluru.state, 'Karnataka')
        self.assertIn('Bangalore', bengaluru.aliases)
        self.assertEqual(Location.objects.get(slug='aurangabad').state, 'Maharashtra')
        self.assertEqual(Location.objects.get(slug='aurangabad-bihar').state, 'Bihar')

    def test_search_finds_old_and_industrial_names(self):
        client = APIClient()
        for term, slug in (('bangalore', 'bengaluru'), ('madras', 'chennai'), ('gurgaon', 'gurugram'),
                           ('chen', 'chennai'), ('sriperumbudur', 'sriperumbudur')):
            r = client.get('/api/locations/', {'search': term})
            self.assertEqual(r.data['results'][0]['slug'], slug, term)


class CitySlugsTests(LocationTestBase):
    url = '/api/locations/slugs/'

    def test_all_active_slugs_unpaginated(self):
        Location.objects.filter(id=self.delhi.id).update(is_active=False)
        r = self.client.get(self.url)
        self.assertEqual(r.status_code, 200)
        self.assertEqual(sorted(r.data['slugs']), ['chennai', 'pune'])


class ForceHttpsTests(TestCase):
    """Media URLs: https in production, unchanged on local development servers (http only)."""

    def test_production_hosts_upgraded(self):
        from products.serializers import force_https
        self.assertEqual(force_https('http://api.mhebazar.in/media/a.jpg'), 'https://api.mhebazar.in/media/a.jpg')
        self.assertEqual(force_https('https://api.mhebazar.in/media/a.jpg'), 'https://api.mhebazar.in/media/a.jpg')

    def test_local_hosts_untouched(self):
        from products.serializers import force_https
        for url in ('http://localhost:8000/media/a.jpg', 'http://127.0.0.1:8000/media/a.jpg', 'http://[::1]:8000/media/a.jpg'):
            self.assertEqual(force_https(url), url)
        self.assertIsNone(force_https(None))
