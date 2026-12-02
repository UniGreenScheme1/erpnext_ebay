"""Tests for the eBay order sync in sync_orders_rest.py.

Orders are minimal, invented eBay Sell Fulfillment API orders; no test
makes an eBay request. Names and addresses are invented.
"""

import unittest

from erpnext_ebay.sync_orders_rest import extract_customer


def make_order(recipient_name='Sam Recipient', registration_name=None):
    """Return a minimal eBay Sell Fulfillment API order with a UK
    shipping address.

    Arguments:
        recipient_name: the full name of the shipping address.
        registration_name: the full name of the buyer's registration
            address; without one, the order has no registration address.
    """
    buyer = {'username': 'test_buyer'}
    if registration_name is not None:
        buyer['buyer_registration_address'] = {
            'full_name': registration_name,
            'contact_address': {
                'address_line1': '2 Account Road',
                'city': 'Testborough',
                'postal_code': 'SW1A 1AA',
                'country_code': 'GB'
            }
        }
    return {
        'order_id': '00-00000-00000',
        'buyer': buyer,
        'fulfillment_start_instructions': [{
            'shipping_step': {
                'ship_to': {
                    'full_name': recipient_name,
                    'contact_address': {
                        'address_line1': '1 Test Street',
                        'address_line2': None,
                        'city': 'Testborough',
                        'county': None,
                        'state_or_province': None,
                        'postal_code': 'SW1A 1AA',
                        'country_code': 'GB'
                    }
                }
            }
        }]
    }


class TestSyncOrdersRest(unittest.TestCase):
    """Tests for the eBay order sync."""

    ##########################
    # extract_customer tests #
    ##########################

    def test_001_customer_named_after_registration_name(self):
        customer_dict, address_dict = extract_customer(
            make_order('Sam Recipient', 'Jane Example'), False
        )

        self.assertEqual(customer_dict['customer_name'], 'Jane Example')
        self.assertEqual(address_dict['address_title'], 'Sam Recipient')

    def test_002_names_in_one_case_are_tidied(self):
        customer_dict, address_dict = extract_customer(
            make_order('sam recipient', 'JANE EXAMPLE'), False
        )

        self.assertEqual(customer_dict['customer_name'], 'Jane Example')
        self.assertEqual(address_dict['address_title'], 'Sam Recipient')

    def test_003_customer_named_after_recipient_without_registration(self):
        for registration_name in (None, ''):
            customer_dict, address_dict = extract_customer(
                make_order('Sam Recipient', registration_name), False
            )
            self.assertEqual(customer_dict['customer_name'], 'Sam Recipient')

    def test_004_customer_named_after_username_without_names(self):
        customer_dict, address_dict = extract_customer(
            make_order(None, None), False
        )

        self.assertEqual(customer_dict['customer_name'], 'test_buyer')
        self.assertEqual(address_dict['address_title'], 'test_buyer')
