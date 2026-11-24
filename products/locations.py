"""Location (city) helpers.

Cities are set per product (Product.locations). Indian cities come preloaded
(migration 0027), so admins and vendors find them by search, pincode or GPS:

- `search_locations`: type-ahead ("chen" -> Chennai, "bangalore" -> Bengaluru);
- `nearest_locations`: the cities closest to a GPS point ("Use my location");
- `lookup_pincode` + `match_pincode_locations`: India Post pincode -> cities.

A listing page (category, subcategory or product type) shows the cities its
products are tagged with, and can be filtered to one or more cities.

Sub-cities: a main city's listing also covers its sub-cities (/forklift/chennai shows
the products tagged Tambaram too, and Chennai's count includes them); a sub-city's
listing shows only its own products. Only active cities count either way.

Queries use `id__in` subqueries instead of joins + distinct so they don't
duplicate rows or clash with annotations, and they run on MySQL and Postgres.
"""
import math
import re
from collections import defaultdict
from typing import Iterable, List, Optional

import requests
from django.core.cache import cache
from django.db.models import Case, Exists, IntegerField, OuterRef, Q, QuerySet, When

from .models import Location, Product

ProductLocation = Product.locations.through

INDIA_POST_URL = 'https://api.postalpincode.in/pincode/{}'
INDIA_POST_USER_AGENT = 'MHEBazar/1.0 (+https://www.mhebazar.in)'
PINCODE_CACHE_SECONDS = 60 * 60 * 24 * 7
MAIN_CITY_RADIUS_KM = 60


def city_family_ids(slugs: Iterable[str]) -> QuerySet:
    """Ids of the active cities `slugs` and their active sub-cities (Chennai -> Chennai, Tambaram, ...)."""
    return Location.objects.filter(is_active=True).filter(
        Q(slug__in=slugs) | Q(parent__slug__in=slugs, parent__is_active=True)
    ).values('id')


def with_main_cities(locations: Iterable[Location]) -> List[Location]:
    """A product's cities plus the main city of each sub-city: a product in Tambaram is in Chennai too.

    Sub-cities are an optional refinement of a main city (product form: main city, then
    sub-cities), so a product never has a sub-city without its active main city.
    """
    result = {city.id: city for city in locations}
    for city in list(result.values()):
        main = city.parent
        if main and main.is_active:
            result.setdefault(main.id, main)
    return list(result.values())


def with_sub_city_ids(location_ids: Iterable[int]) -> List[int]:
    """The city ids plus their sub-cities' ids: removing Chennai from a product removes Tambaram too."""
    ids = set(location_ids)
    return list(ids | set(Location.objects.filter(parent_id__in=ids).values_list('id', flat=True)))


def locations_with_counts(product_qs: QuerySet) -> List[tuple]:
    """Active cities that have products in `product_qs`, most products first, with their counts.

    A main city counts its sub-cities' products too (each product once), so the count
    matches its listing; it is listed even when only its sub-cities are tagged.
    """
    tagged = defaultdict(set)
    for product_id, location_id in ProductLocation.objects.filter(
        product_id__in=product_qs.values('id')
    ).values_list('product_id', 'location_id'):
        tagged[location_id].add(product_id)
    if not tagged:
        return []

    cities, products = {}, defaultdict(set)
    for city in Location.objects.filter(is_active=True, id__in=list(tagged)):
        main = city.parent if city.parent and city.parent.is_active else None
        for target in filter(None, (city, main)):
            cities[target.id] = target
            products[target.id] |= tagged[city.id]
    return sorted(
        ((cities[city_id], len(ids)) for city_id, ids in products.items()),
        key=lambda item: (-item[1], item[0].name),
    )


def filter_by_location_slugs(product_qs: QuerySet, slugs: Iterable[str]) -> QuerySet:
    """Products tagged with any of the given active city slugs or their sub-cities (no duplicate rows)."""
    slugs = [s for s in slugs if s]
    if not slugs:
        return product_qs
    sub = ProductLocation.objects.filter(location_id__in=city_family_ids(slugs)).values('product_id')
    return product_qs.filter(id__in=sub)


def prefer_location(product_qs: QuerySet, slug: Optional[str], *ordering: str) -> QuerySet:
    """Products available in the city `slug` first, then the rest, each part in `ordering`.

    Home page sections use it (?prefer_location=chennai), so a visitor's city comes first
    without ever leaving a section empty. Without a city the order is just `ordering`.
    A main city includes its sub-cities; for a sub-city (Tambaram) its own products come
    first, then the rest of its main city's (Chennai), then everything else.
    """
    slug = (slug or '').strip().lower()
    city = Location.objects.filter(slug=slug, is_active=True).first() if slug else None
    if not city:
        return product_qs.order_by(*ordering)

    def tagged_in(city_slug):
        return Exists(ProductLocation.objects.filter(
            product_id=OuterRef('pk'), location_id__in=city_family_ids([city_slug])
        ))

    main = city.parent if city.parent and city.parent.is_active else None
    if not main:
        return product_qs.annotate(in_city=tagged_in(slug)).order_by('-in_city', *ordering)
    nearby = Case(
        When(tagged_in(slug), then=2), When(tagged_in(main.slug), then=1),
        default=0, output_field=IntegerField(),
    )
    return product_qs.annotate(in_city=nearby).order_by('-in_city', *ordering)


def in_use_locations(queryset: QuerySet) -> QuerySet:
    """Cities at least one product is tagged with."""
    return queryset.filter(id__in=ProductLocation.objects.values('location_id'))


# --- SEARCH ---

def search_locations(queryset: QuerySet, term: str) -> QuerySet:
    """Cities matching `term`, best first: exact name, name prefix, old/other name, anywhere,
    sub-cities of a matching main city ("chennai" -> Tambaram), state.

    Bigger cities come first within each group (preloaded biggest first, so by id),
    so "aur" lists Aurangabad (Maharashtra) before smaller towns.
    """
    term = (term or '').strip()
    if not term:
        return queryset.order_by('id')
    return (
        queryset.filter(
            Q(name__icontains=term) | Q(aliases__icontains=term) | Q(state__istartswith=term)
            | Q(parent__name__istartswith=term)
        )
        .annotate(rank=Case(
            When(name__iexact=term, then=0),
            When(name__istartswith=term, then=1),
            When(aliases__icontains=term, then=2),
            When(name__icontains=term, then=3),
            When(parent__name__istartswith=term, then=4),
            default=5,
            output_field=IntegerField(),
        ))
        .order_by('rank', 'id')
    )


# --- NEAREST (GPS) ---

def _distance_km(lat1: float, lng1: float, lat2: float, lng2: float) -> float:
    """Great-circle distance (haversine)."""
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp, dl = p2 - p1, math.radians(lng2 - lng1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 6371 * 2 * math.asin(math.sqrt(a))


def nearest_locations(latitude: float, longitude: float, limit: int = 4) -> List[tuple]:
    """[(city, distance_km)] closest first, always including the area's main city.

    A point in a suburb (Ambattur) then offers both the suburb and the main city (Chennai):
    the main city of the nearest sub-city, else the biggest city within 60 km.
    """
    cities = []
    for span in (0.75, 2.0, 5.0):  # degrees around the point; widen until something is found
        cities = list(Location.objects.filter(
            is_active=True,
            latitude__range=(latitude - span, latitude + span),
            longitude__range=(longitude - span, longitude + span),
        ))
        if cities:
            break
    ranked = sorted(
        ((city, round(_distance_km(latitude, longitude, city.latitude, city.longitude), 1)) for city in cities),
        key=lambda item: item[1],
    )
    result = ranked[:limit]
    main = _main_city_near(latitude, longitude, result, ranked)
    if main and main[0] not in [city for city, _ in result]:
        result = result[:limit - 1] + [main]
    return result


def _main_city_near(latitude: float, longitude: float, result: List[tuple], ranked: List[tuple]) -> Optional[tuple]:
    """(city, distance_km) to offer with the nearest cities: the main city of the first
    sub-city among them, else the biggest city within MAIN_CITY_RADIUS_KM (lowest id)."""
    for city, _ in result:
        main = city.parent
        if main and main.is_active and main.latitude is not None and main.longitude is not None:
            return main, round(_distance_km(latitude, longitude, main.latitude, main.longitude), 1)
    nearby = [item for item in ranked if item[1] <= MAIN_CITY_RADIUS_KM]
    return min(nearby, key=lambda item: item[0].id, default=None)


# --- PINCODE (India Post) ---

class PincodeLookupError(Exception):
    """The India Post service could not be reached or answered badly."""


def lookup_pincode(pincode: str) -> List[dict]:
    """Post offices for a 6-digit pincode from the free India Post API (cached for a week).

    Returns [] for an unknown pincode; raises PincodeLookupError when the service fails.
    """
    cache_key = f'india-post-pincode:{pincode}'
    offices = cache.get(cache_key)
    if offices is not None:
        return offices
    try:
        # The service drops requests with the default python-requests User-Agent
        response = requests.get(INDIA_POST_URL.format(pincode), timeout=6, headers={'User-Agent': INDIA_POST_USER_AGENT})
        response.raise_for_status()
        payload = response.json()
    except (requests.RequestException, ValueError) as exc:
        raise PincodeLookupError(str(exc)) from exc

    entry = payload[0] if isinstance(payload, list) and payload and isinstance(payload[0], dict) else {}
    raw = (entry.get('PostOffice') or []) if entry.get('Status') == 'Success' else []
    offices = [
        {key: str(office.get(key) or '').strip() for key in ('Name', 'Block', 'District', 'Division', 'State')}
        for office in raw if isinstance(office, dict)
    ]
    cache.set(cache_key, offices, PINCODE_CACHE_SECONDS)
    return offices


_NOISE = re.compile(r'\b(s\.?o|h\.?o|b\.?o|g\.?p\.?o|city|north|south|east|west|central|rural|urban)\b\.?')


def _normalize_place(text: str) -> str:
    """'Chennai North' / 'Ambattur S.O' / 'Madras (city)' -> 'chennai' / 'ambattur' / 'madras'."""
    text = re.sub(r'\(.*?\)', ' ', (text or '').lower())
    return re.sub(r'[^a-z]+', ' ', _NOISE.sub(' ', text)).strip()


def match_pincode_locations(offices: List[dict], limit: int = 5) -> List[Location]:
    """Our cities for a pincode's post offices: the area (block/office) first, then the district.

    An area that is a sub-city brings its main city right after it (Tambaram, Chennai).
    """
    if not offices:
        return []
    candidates: List[str] = []
    for key in ('Block', 'Name', 'District', 'Division'):
        for office in offices:
            name = _normalize_place(office.get(key, ''))
            if name and name not in candidates:
                candidates.append(name)

    state = offices[0].get('State', '')
    pool = Location.objects.filter(is_active=True)
    cities = list(pool.filter(state__iexact=state)) if state else []
    if not cities:  # state spelled differently: fall back to the district name anywhere
        district = offices[0].get('District', '')
        cities = list(pool.filter(name__iexact=district)) if district else []

    index = {}
    for city in sorted(cities, key=lambda c: c.id):  # same name twice: the bigger place (preloaded first)
        for name in [city.name, *city.aliases.split(',')]:
            index.setdefault(_normalize_place(name), city)

    matches: List[Location] = []
    for name in candidates:
        city: Optional[Location] = index.get(name)
        if not city:
            continue
        main = city.parent if city.parent and city.parent.is_active else None
        for found in filter(None, (city, main)):
            if found not in matches:
                matches.append(found)
    return matches[:limit]
