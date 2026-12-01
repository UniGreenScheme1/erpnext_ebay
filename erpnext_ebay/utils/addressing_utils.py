"""Utilities for UK postal addresses, including the postcodes.io and
Nominatim (OpenStreetMap) lookups used to fill in missing address details.
"""

import re
import urllib.parse

import requests

import frappe

POSTCODES_IO_URL = 'https://api.postcodes.io/postcodes/'
NOMINATIM_REVERSE_URL = 'https://nominatim.openstreetmap.org/reverse'

# Sent with every lookup; Nominatim's usage policy requires an identifying
# User-Agent
USER_AGENT = 'erpnext_ebay'

# Timeout for each lookup, in seconds
LOOKUP_TIMEOUT = 5

# Nominatim's usage policy allows at most one request per second
NOMINATIM_MIN_INTERVAL = 1.0

# Redis key that spaces out Nominatim requests. It is shared by every site
# on the bench, since the usage policy limits the server, not each site.
NOMINATIM_RATE_LIMIT_KEY = 'erpnext_ebay|nominatim_rate_limit'

# Longest wait, in seconds, for other Nominatim requests on the bench
NOMINATIM_MAX_WAIT = 10

# Nominatim zoom level for reverse lookups; 16 (major streets) returns
# the hamlet, village or town where a coarser zoom returns the council
NOMINATIM_ZOOM = 16

# Nominatim address keys giving the locality, most specific first
LOCALITY_KEYS = ('hamlet', 'village', 'town', 'city')

# The outward (first) and inward (last) parts of a UK postcode
OUTWARD_CODE_RE = re.compile(r'[A-Z]{1,2}\d[A-Z\d]?')
INWARD_CODE_RE = re.compile(r'\d[A-Z]{2}')

# Postcode areas whose post town is London
LONDON_POSTCODE_AREAS = frozenset(
    ('E', 'EC', 'N', 'NW', 'SE', 'SW', 'W', 'WC')
)


def sanitize_postcode(in_postcode):
    """Take a UK postcode and tidy it up (spacing and capitals)."""

    postcode = in_postcode.strip().replace(' ', '').upper()
    if not (5 <= len(postcode) <= 7):
        raise ValueError('Unknown postcode type!')

    # A single space always precedes the last three characters of a UK postcode
    postcode = postcode[:-3] + ' ' + postcode[-3:]

    return postcode


def join_split_uk_postcode(outward_code, inward_code):
    """Join the two parts of a UK postcode that has been split across two
    address fields, such as an outward code 'SW1A' in the postcode field
    and an inward code '1AA' in the city field.

    Arguments:
        outward_code: text that should be the outward code.
        inward_code: text that should be the inward code.

    Returns the joined postcode (e.g. 'SW1A 1AA') if both parts have the
    correct form, otherwise None.
    """
    if not outward_code or not inward_code:
        return None

    outward_code = outward_code.replace(' ', '').upper()
    inward_code = inward_code.replace(' ', '').upper()
    if not OUTWARD_CODE_RE.fullmatch(outward_code):
        return None
    if not INWARD_CODE_RE.fullmatch(inward_code):
        return None

    return f'{outward_code} {inward_code}'


def is_london_postcode(postcode):
    """Return True if a UK postcode has the post town London.

    Arguments:
        postcode: a UK postcode, in capitals.
    """
    postcode_area = re.match(r'[A-Z]*', postcode).group()
    return postcode_area in LONDON_POSTCODE_AREAS


def lookup_postcode(postcode):
    """Look up a UK postcode with postcodes.io.

    Arguments:
        postcode: the UK postcode to look up.

    Returns the postcodes.io result dictionary (which includes 'latitude'
    and 'longitude', either of which may be None), or None if the postcode
    does not exist.
    Raises requests.RequestException if postcodes.io cannot be reached or
    returns an error.
    """
    response = requests.get(
        POSTCODES_IO_URL + urllib.parse.quote(postcode),
        headers={'User-Agent': USER_AGENT},
        timeout=LOOKUP_TIMEOUT
    )
    if response.status_code == 404:
        return None
    response.raise_for_status()

    return response.json()['result']


def reverse_geocode_locality(latitude, longitude):
    """Find the locality and county at a location with Nominatim.

    Waits if necessary so that Nominatim requests from every process and
    site on the bench are at least NOMINATIM_MIN_INTERVAL seconds apart.

    Arguments:
        latitude: latitude of the location.
        longitude: longitude of the location.

    Returns a tuple (locality, county). The locality is the most specific
    of the hamlet, village, town or city. The county is None if Nominatim
    gives none, or if it only names the locality's own council (such as
    'City of Bristol' for Bristol). The locality is None if none is found.
    Raises requests.RequestException if Nominatim cannot be reached or
    returns an error, or if the wait for other requests is too long.
    """
    # Claim a slot by acquiring a Redis lock that is never released, so
    # that it expires after NOMINATIM_MIN_INTERVAL; until then, any other
    # request waits to acquire it
    rate_limit = frappe.cache.lock(
        NOMINATIM_RATE_LIMIT_KEY,
        timeout=NOMINATIM_MIN_INTERVAL,
        blocking_timeout=NOMINATIM_MAX_WAIT
    )
    if not rate_limit.acquire():
        raise requests.Timeout('Timed out waiting to send a Nominatim request')

    response = requests.get(
        NOMINATIM_REVERSE_URL,
        params={
            'lat': latitude,
            'lon': longitude,
            'format': 'jsonv2',
            'addressdetails': 1,
            'zoom': NOMINATIM_ZOOM
        },
        headers={'User-Agent': USER_AGENT},
        timeout=LOOKUP_TIMEOUT
    )
    response.raise_for_status()

    address = response.json().get('address') or {}
    locality = next(
        (address[key] for key in LOCALITY_KEYS if address.get(key)),
        None
    )
    county = address.get('county')
    if county and locality:
        # Drop a county that only names the locality's own council, such as
        # 'City of Bristol' or 'Glasgow City'
        council_place = county.lower().removeprefix('city of ')
        council_place = council_place.removesuffix(' city')
        if council_place == locality.lower():
            county = None

    return locality, county


def repair_split_uk_postcode(postcode, city):
    """Repair a UK address whose postcode has been split between the
    postcode and city fields, such as postcode 'SW1A' and city '1AA'.

    The joined postcode is checked with postcodes.io. The city is London
    for London postcodes; otherwise the city (the most specific locality)
    and county are looked up from the postcode's location with Nominatim.

    Arguments:
        postcode: the postcode as supplied, expected to be the outward code.
        city: the city as supplied, expected to be the inward code.

    Returns a tuple (postcode, city, county), where city and county are
    None if they could not be found, or None if the address is not of
    this form or the joined postcode does not exist.
    Raises requests.RequestException if postcodes.io cannot be reached.
    """
    joined_postcode = join_split_uk_postcode(postcode, city)
    if not joined_postcode:
        return None

    postcode_details = lookup_postcode(joined_postcode)
    if not postcode_details:
        return None

    if is_london_postcode(joined_postcode):
        return joined_postcode, 'London', None

    latitude = postcode_details.get('latitude')
    longitude = postcode_details.get('longitude')
    if latitude is None or longitude is None:
        return joined_postcode, None, None

    # A failed Nominatim lookup only loses the city and county, so the
    # repair goes ahead without them
    try:
        locality, county = reverse_geocode_locality(latitude, longitude)
    except (requests.RequestException, ValueError):
        return joined_postcode, None, None

    return joined_postcode, locality, county
