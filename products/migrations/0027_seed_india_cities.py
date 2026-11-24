"""Preload Indian cities and towns (products/data/india_cities.json, from GeoNames)
so the admin and vendors pick cities instead of creating them by hand.

Existing cities with the same name and state keep their slug and settings; they
only get coordinates, population and aliases. The most populous place gets the
plain slug (aurangabad); others with the same name get the state (aurangabad-bihar).
"""
import json
from pathlib import Path

from django.db import migrations
from django.utils.text import slugify

DATA_FILE = Path(__file__).resolve().parent.parent / 'data' / 'india_cities.json'


def seed_cities(apps, schema_editor):
    Location = apps.get_model('products', 'Location')
    rows = json.loads(DATA_FILE.read_text(encoding='utf-8'))

    existing = {(loc.name.lower(), loc.state.lower()): loc for loc in Location.objects.all()}
    used_slugs = set(Location.objects.values_list('slug', flat=True))
    new, updated = [], []

    for name, state, latitude, longitude, population, aliases in rows:  # most populous first
        location = existing.get((name.lower(), state.lower()))
        if location:
            location.latitude, location.longitude, location.population = latitude, longitude, population
            location.aliases = location.aliases or aliases
            updated.append(location)
            continue

        slug = slugify(name)
        if slug in used_slugs:
            slug = slugify(f'{name} {state}')
        base, n = slug, 2
        while slug in used_slugs:
            slug = f'{base}-{n}'
            n += 1
        used_slugs.add(slug)
        new.append(Location(
            name=name, state=state, slug=slug, latitude=latitude, longitude=longitude,
            population=population, aliases=aliases, is_active=True,
        ))

    Location.objects.bulk_create(new, batch_size=500)
    if updated:
        Location.objects.bulk_update(updated, ['latitude', 'longitude', 'population', 'aliases'], batch_size=500)


class Migration(migrations.Migration):

    dependencies = [
        ('products', '0026_location_search_fields'),
    ]

    operations = [
        # Reversing leaves the cities in place; they are ordinary rows the admin can manage.
        migrations.RunPython(seed_cities, migrations.RunPython.noop),
    ]
