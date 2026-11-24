"""Build products/data/india_cities.json from the GeoNames India dump.

Source: GeoNames (https://www.geonames.org), licensed CC BY 4.0.
  https://download.geonames.org/export/dump/IN.zip            (unzip to IN.txt)
  https://download.geonames.org/export/dump/admin1CodesASCII.txt

Usage:
  python products/data/build_india_cities.py <IN.txt> <admin1CodesASCII.txt>

Output rows: [name, state, latitude, longitude, population, aliases]
  - towns with at least MIN_POPULATION people, state capitals and district seats,
    large city sections (Navi Mumbai) and a few industrial hubs below the cut-off;
  - one row per (name, state), keeping the most populous place;
  - aliases are ASCII alternate names (old names first: Bangalore, Madras, Bombay)
    and are only used for search.
"""
import json
import re
import sys
from pathlib import Path

MIN_POPULATION = 20000
SECTION_MIN_POPULATION = 100000  # PPLX: sections of a city, e.g. Navi Mumbai
FEATURE_CODES = {'PPL', 'PPLA', 'PPLA2', 'PPLA3', 'PPLA4', 'PPLC'}
ADMIN_SEATS = {'PPLA', 'PPLA2', 'PPLC'}

# Industrial hubs that are smaller than MIN_POPULATION but matter for MHE buyers.
EXTRA_PLACES = {
    ('Neemrana', 'Rajasthan'), ('Oragadam', 'Tamil Nadu'), ('Bawal', 'Haryana'),
    ('Ranjangaon', 'Maharashtra'), ('Dahej', 'Gujarat'), ('Mundra', 'Gujarat'),
    ('Bidadi', 'Karnataka'), ('Gummidipoondi', 'Tamil Nadu'), ('Butibori', 'Maharashtra'),
    ('Hinjewadi', 'Maharashtra'), ('Shirwal', 'Maharashtra'), ('Sanaswadi', 'Maharashtra'),
    ('Irungattukottai', 'Tamil Nadu'), ('Halol', 'Gujarat'), ('Sanand', 'Gujarat'),
}

# Well-known old or common names, always kept first in the aliases.
KNOWN_ALIASES = {
    'Mumbai': ['Bombay'], 'Chennai': ['Madras'], 'Kolkata': ['Calcutta'],
    'Bengaluru': ['Bangalore'], 'Gurugram': ['Gurgaon'], 'Pune': ['Poona'],
    'Vadodara': ['Baroda'], 'Kochi': ['Cochin', 'Ernakulam'], 'Thiruvananthapuram': ['Trivandrum'],
    'Mysuru': ['Mysore'], 'Mangaluru': ['Mangalore'], 'Puducherry': ['Pondicherry'],
    'Visakhapatnam': ['Vizag', 'Vishakhapatnam'], 'Varanasi': ['Benares', 'Banaras'],
    'Prayagraj': ['Allahabad'], 'Belagavi': ['Belgaum'], 'Hubballi': ['Hubli'],
    'Kozhikode': ['Calicut'], 'Tiruchirappalli': ['Trichy'], 'Thoothukudi': ['Tuticorin'],
    'Kalaburagi': ['Gulbarga'], 'Vijayawada': ['Bezawada'], 'Delhi': ['Delhi NCR'],
    'Pimpri-Chinchwad': ['Pimpri', 'Chinchwad'], 'Bhubaneswar': ['Bhubaneshwar'],
}

ALIAS_RE = re.compile(r"^[A-Z][A-Za-z .'-]{2,39}$")
MAX_ALIASES_LENGTH = 480  # Location.aliases is a 500-char column


def load_states(admin1_path):
    states = {}
    with open(admin1_path, encoding='utf-8') as f:
        for line in f:
            cols = line.rstrip('\n').split('\t')
            if cols[0].startswith('IN.'):
                states[cols[0][3:]] = cols[1]
    return states


def build_aliases(name, alternate_names):
    seen = {name.lower()}
    aliases = []
    for alias in KNOWN_ALIASES.get(name, []) + alternate_names.split(','):
        alias = alias.strip()
        if not alias or alias.lower() in seen or not ALIAS_RE.match(alias) or alias.isupper():
            continue
        if len(','.join(aliases + [alias])) > MAX_ALIASES_LENGTH:
            break
        seen.add(alias.lower())
        aliases.append(alias)
    return ','.join(aliases)


def build(geonames_path, admin1_path):
    states = load_states(admin1_path)
    best = {}
    with open(geonames_path, encoding='utf-8') as f:
        for line in f:
            cols = line.rstrip('\n').split('\t')
            if cols[6] != 'P':
                continue
            code, population = cols[7], int(cols[14] or 0)
            name, state = cols[2].strip(), states.get(cols[10], '')
            if not name or not state:
                continue
            wanted = (
                (code in FEATURE_CODES and population >= MIN_POPULATION)
                or (code in ADMIN_SEATS and population > 0)
                or (code == 'PPLX' and population >= SECTION_MIN_POPULATION)
                or (name, state) in EXTRA_PLACES
            )
            if not wanted:
                continue
            key = (name.lower(), state)
            if key in best and best[key][4] >= population:
                continue
            best[key] = [
                name, state, round(float(cols[4]), 4), round(float(cols[5]), 4),
                population, build_aliases(name, cols[3]),
            ]
    return sorted(best.values(), key=lambda row: (-row[4], row[0]))


if __name__ == '__main__':
    if len(sys.argv) != 3:
        sys.exit(__doc__)
    rows = build(sys.argv[1], sys.argv[2])
    out = Path(__file__).with_name('india_cities.json')
    out.write_text(json.dumps(rows, ensure_ascii=False, separators=(',', ':')), encoding='utf-8')
    print(f'{len(rows)} places -> {out}')
