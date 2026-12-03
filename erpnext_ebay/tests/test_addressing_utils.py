"""Tests for UK address repair: the postcode and geocoding utilities in
utils/addressing_utils.py, and their use by sync_orders_rest.py.

All postcodes.io and Nominatim requests are mocked; no test makes a
network request. Place names are invented.
"""

import unittest
from unittest.mock import MagicMock, patch

import requests

from erpnext_ebay.sync_orders_rest import (
    ErpnextEbaySyncError, extract_shipping_address
)
from erpnext_ebay.utils import addressing_utils
from erpnext_ebay.utils.addressing_utils import (
    is_london_postcode, join_split_uk_postcode, lookup_postcode,
    repair_split_uk_postcode, reverse_geocode_locality
)

REQUESTS_GET = 'erpnext_ebay.utils.addressing_utils.requests.get'
CACHE = 'erpnext_ebay.utils.addressing_utils.frappe.cache'


def mock_response(status_code=200, json_data=None):
    """Return a mock requests response.

    Arguments:
        status_code: the HTTP status code.
        json_data: the value returned by the response's json() method.
    """
    response = MagicMock()
    response.status_code = status_code
    response.json.return_value = json_data
    if status_code >= 400:
        response.raise_for_status.side_effect = requests.HTTPError(
            f'{status_code} Error'
        )
    return response


def postcodes_io_response(postcode, latitude=52.0, longitude=-1.0):
    """Return a mock postcodes.io response for a postcode that exists.

    Arguments:
        postcode: the postcode.
        latitude: the postcode's latitude.
        longitude: the postcode's longitude.
    """
    return mock_response(json_data={
        'status': 200,
        'result': {
            'postcode': postcode,
            'latitude': latitude,
            'longitude': longitude
        }
    })


def nominatim_response(address):
    """Return a mock Nominatim reverse lookup response.

    Arguments:
        address: the 'address' dictionary of the response.
    """
    return mock_response(json_data={'address': address})


def make_ship_to(postal_code, city, county=None):
    """Return a minimal eBay Sell Fulfillment API shipping address contact
    (an order's ship_to) with a UK address.

    Arguments:
        postal_code: the address postal_code.
        city: the address city.
        county: the address county.
    """
    return {
        'full_name': 'Test Buyer',
        'contact_address': {
            'address_line1': '1 Test Street',
            'address_line2': None,
            'city': city,
            'county': county,
            'state_or_province': None,
            'postal_code': postal_code,
            'country_code': 'GB'
        }
    }


def extract_address(ship_to, msgprint_log=None):
    """Return the shipping Address dictionary extract_shipping_address
    returns for a shipping address contact.

    Arguments:
        ship_to: the shipping address contact.
        msgprint_log: a list of messages to append warnings to.
    """
    if msgprint_log is None:
        msgprint_log = []
    return extract_shipping_address(
        '00-00000-00000', ship_to, 'Test Buyer', 'GB', msgprint_log
    )


class TestAddressingUtils(unittest.TestCase):
    """Tests for repairing UK postcodes split across address fields."""

    def setUp(self):
        # Replace the Redis cache, so the Nominatim rate limit never waits
        cache_patcher = patch(CACHE)
        self.mock_cache = cache_patcher.start()
        self.addCleanup(cache_patcher.stop)

    ################################
    # join_split_uk_postcode tests #
    ################################

    def test_001_joins_outward_and_inward_codes(self):
        cases = (
            ('AB1', '2CD', 'AB1 2CD'),
            ('AB12', '3CD', 'AB12 3CD'),
            ('A1B', '2CD', 'A1B 2CD'),
            (' ab1 ', ' 2cd', 'AB1 2CD'),
        )
        for outward_code, inward_code, expected in cases:
            self.assertEqual(
                join_split_uk_postcode(outward_code, inward_code), expected
            )

    def test_002_rejects_parts_of_the_wrong_form(self):
        cases = (
            ('AB1', 'Testborough'),
            ('AB1 2CD', '2CD'),
            ('AB1', '2C'),
            ('1AB', '2CD'),
            ('ABC1', '2CD'),
            (None, '2CD'),
            ('AB1', None),
        )
        for outward_code, inward_code in cases:
            self.assertIsNone(
                join_split_uk_postcode(outward_code, inward_code)
            )

    ############################
    # is_london_postcode tests #
    ############################

    def test_101_london_postcode_areas(self):
        for postcode in ('E1 1AA', 'EC1A 1AA', 'N1 1AA', 'NW1 1AA',
                         'SE1 1AA', 'SW1A 1AA', 'W1A 1AA', 'WC1A 1AA'):
            self.assertTrue(is_london_postcode(postcode), postcode)

    def test_102_other_postcode_areas(self):
        for postcode in ('EN1 1AA', 'NE1 1AA', 'WA1 1AA', 'SA1 1AA'):
            self.assertFalse(is_london_postcode(postcode), postcode)

    #########################
    # lookup_postcode tests #
    #########################

    def test_201_returns_postcode_details(self):
        with patch(REQUESTS_GET) as mock_get:
            mock_get.return_value = postcodes_io_response(
                'AB1 2CD', 51.5, -2.5
            )
            result = lookup_postcode('AB1 2CD')

        self.assertEqual(result['latitude'], 51.5)
        self.assertEqual(result['longitude'], -2.5)
        url = mock_get.call_args.args[0]
        self.assertTrue(url.endswith('/postcodes/AB1%202CD'))
        self.assertEqual(
            mock_get.call_args.kwargs['headers'],
            {'User-Agent': addressing_utils.USER_AGENT}
        )
        self.assertIn('timeout', mock_get.call_args.kwargs)

    def test_202_unknown_postcode_returns_none(self):
        with patch(REQUESTS_GET) as mock_get:
            mock_get.return_value = mock_response(404)
            self.assertIsNone(lookup_postcode('AB1 2CD'))

    def test_203_server_error_raises(self):
        with patch(REQUESTS_GET) as mock_get:
            mock_get.return_value = mock_response(500)
            with self.assertRaises(requests.RequestException):
                lookup_postcode('AB1 2CD')

    ##################################
    # reverse_geocode_locality tests #
    ##################################

    def test_301_most_specific_locality_is_used(self):
        cases = (
            ({'hamlet': 'Lower Testing', 'village': 'Upper Testing',
              'city': 'Testborough'}, 'Lower Testing'),
            ({'village': 'Upper Testing', 'city': 'Testborough'},
             'Upper Testing'),
            ({'town': 'Testford', 'city': 'Testborough'}, 'Testford'),
            ({'suburb': 'Testside', 'city': 'Testborough'}, 'Testborough'),
            ({'suburb': 'Testside'}, None),
        )
        for address, expected in cases:
            with patch(REQUESTS_GET) as mock_get:
                mock_get.return_value = nominatim_response(address)
                locality, county = reverse_geocode_locality(52.0, -1.0)
            self.assertEqual(locality, expected, address)
        self.assertEqual(mock_get.call_args.kwargs['params']['zoom'], 16)

    def test_302_county_naming_locality_council_is_dropped(self):
        cases = (
            ({'village': 'Upper Testing', 'county': 'Exampleshire'},
             'Exampleshire'),
            ({'city': 'Testborough', 'county': 'Testboroughshire'},
             'Testboroughshire'),
            ({'town': 'Testford', 'county': 'North Testfordshire'},
             'North Testfordshire'),
            ({'city': 'Testborough', 'county': 'City of Testborough'},
             None),
            ({'city': 'Testborough', 'county': 'Testborough City'}, None),
            ({'city': 'Testborough'}, None),
        )
        for address, expected in cases:
            with patch(REQUESTS_GET) as mock_get:
                mock_get.return_value = nominatim_response(address)
                locality, county = reverse_geocode_locality(52.0, -1.0)
            self.assertEqual(county, expected, address)

    def test_303_claims_bench_wide_slot_before_request(self):
        mock_lock = self.mock_cache.lock
        with patch(REQUESTS_GET) as mock_get:
            mock_get.return_value = nominatim_response({'town': 'Testford'})
            reverse_geocode_locality(52.0, -1.0)

        mock_lock.assert_called_once_with(
            addressing_utils.NOMINATIM_RATE_LIMIT_KEY,
            timeout=addressing_utils.NOMINATIM_MIN_INTERVAL,
            blocking_timeout=addressing_utils.NOMINATIM_MAX_WAIT
        )
        mock_lock.return_value.acquire.assert_called_once()
        # The slot is left to expire, not released
        mock_lock.return_value.release.assert_not_called()

    def test_304_no_request_without_slot(self):
        mock_acquire = self.mock_cache.lock.return_value.acquire
        mock_acquire.return_value = False
        with patch(REQUESTS_GET) as mock_get:
            with self.assertRaises(requests.RequestException):
                reverse_geocode_locality(52.0, -1.0)
        mock_get.assert_not_called()

    ##################################
    # repair_split_uk_postcode tests #
    ##################################

    def test_401_not_split_makes_no_requests(self):
        with patch(REQUESTS_GET) as mock_get:
            self.assertIsNone(
                repair_split_uk_postcode('AB1', 'Testborough')
            )
        mock_get.assert_not_called()

    def test_402_unknown_joined_postcode_returns_none(self):
        with patch(REQUESTS_GET) as mock_get:
            mock_get.return_value = mock_response(404)
            self.assertIsNone(repair_split_uk_postcode('AB1', '2CD'))
        self.assertEqual(mock_get.call_count, 1)

    def test_403_london_postcode_skips_nominatim(self):
        with patch(REQUESTS_GET) as mock_get:
            mock_get.return_value = postcodes_io_response('SW1A 1AA')
            self.assertEqual(
                repair_split_uk_postcode('SW1A', '1AA'),
                ('SW1A 1AA', 'London', None)
            )
        self.assertEqual(mock_get.call_count, 1)

    def test_404_locality_and_county_are_looked_up(self):
        with patch(REQUESTS_GET) as mock_get:
            mock_get.side_effect = (
                postcodes_io_response('AB1 2CD'),
                nominatim_response({
                    'village': 'Upper Testing', 'county': 'Exampleshire'
                })
            )
            self.assertEqual(
                repair_split_uk_postcode('ab1', '2cd'),
                ('AB1 2CD', 'Upper Testing', 'Exampleshire')
            )

    def test_405_nominatim_failure_keeps_postcode(self):
        with patch(REQUESTS_GET) as mock_get:
            mock_get.side_effect = (
                postcodes_io_response('AB1 2CD'),
                requests.ConnectionError('Nominatim unreachable')
            )
            self.assertEqual(
                repair_split_uk_postcode('AB1', '2CD'),
                ('AB1 2CD', None, None)
            )

    def test_406_postcode_without_location_keeps_postcode(self):
        with patch(REQUESTS_GET) as mock_get:
            mock_get.return_value = postcodes_io_response(
                'AB1 2CD', None, None
            )
            self.assertEqual(
                repair_split_uk_postcode('AB1', '2CD'),
                ('AB1 2CD', None, None)
            )
        self.assertEqual(mock_get.call_count, 1)

    def test_407_postcodes_io_failure_raises(self):
        with patch(REQUESTS_GET) as mock_get:
            mock_get.side_effect = requests.ConnectionError(
                'postcodes.io unreachable'
            )
            with self.assertRaises(requests.RequestException):
                repair_split_uk_postcode('AB1', '2CD')

    ##################################
    # extract_shipping_address tests #
    ##################################

    def test_501_repairs_split_postcode(self):
        msgprint_log = []
        with patch(REQUESTS_GET) as mock_get:
            mock_get.side_effect = (
                postcodes_io_response('AB1 2CD'),
                nominatim_response({
                    'town': 'Testford', 'county': 'Exampleshire'
                })
            )
            address_dict = extract_address(
                make_ship_to('AB1', '2CD'), msgprint_log
            )

        self.assertEqual(address_dict['pincode'], 'AB1 2CD')
        self.assertEqual(address_dict['city'], 'Testford')
        self.assertEqual(address_dict['county'], 'Exampleshire')
        self.assertEqual(len(msgprint_log), 1)
        self.assertIn('AB1 2CD', msgprint_log[0])

    def test_502_ebay_county_is_kept(self):
        with patch(REQUESTS_GET) as mock_get:
            mock_get.side_effect = (
                postcodes_io_response('AB1 2CD'),
                nominatim_response({
                    'town': 'Testford', 'county': 'Exampleshire'
                })
            )
            address_dict = extract_address(
                make_ship_to('AB1', '2CD', county='Sampleshire')
            )

        self.assertEqual(address_dict['city'], 'Testford')
        self.assertEqual(address_dict['county'], 'Sampleshire')

    def test_503_city_falls_back_when_not_found(self):
        with patch(REQUESTS_GET) as mock_get:
            mock_get.side_effect = (
                postcodes_io_response('AB1 2CD'),
                nominatim_response({})
            )
            address_dict = extract_address(make_ship_to('AB1', '2CD'))

        self.assertEqual(address_dict['pincode'], 'AB1 2CD')
        self.assertEqual(address_dict['city'], '-')
        self.assertIsNone(address_dict['county'])

    def test_504_unrepairable_postcode_raises(self):
        with patch(REQUESTS_GET) as mock_get:
            with self.assertRaisesRegex(ErpnextEbaySyncError,
                                        'unrecognised UK postcode'):
                extract_address(make_ship_to('AB1', 'Testborough'))
        mock_get.assert_not_called()

    def test_505_postcodes_io_failure_raises_sync_error(self):
        with patch(REQUESTS_GET) as mock_get:
            mock_get.side_effect = requests.ConnectionError(
                'postcodes.io unreachable'
            )
            with self.assertRaisesRegex(ErpnextEbaySyncError,
                                        'Postcode lookup failed'):
                extract_address(make_ship_to('AB1', '2CD'))
