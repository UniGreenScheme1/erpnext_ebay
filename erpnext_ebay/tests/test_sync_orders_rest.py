"""Tests for the eBay order sync in sync_orders_rest.py.

Orders are minimal, invented eBay Sell Fulfillment API orders; no test
makes an eBay request. Names and addresses are invented.

create_customer commits, so its tests delete the Customer and Addresses
they make, before and after each test.
"""

import unittest

import frappe

from erpnext_ebay.sync_orders_rest import create_customer, extract_customer

ORDER_ID = '00-00000-00000'
EBAY_USER_ID = 'test_sync_buyer'
CUSTOMER_GROUP = 'Individual'
TERRITORIES = ('United Kingdom',)


def make_order(recipient_name='Sam Recipient', registration_name=None):
    """Return a minimal eBay Sell Fulfillment API order with a UK
    shipping address.

    Arguments:
        recipient_name: the full name of the shipping address.
        registration_name: the full name of the buyer's registration
            address; without one, the order has no registration address.
    """
    buyer = {'username': EBAY_USER_ID}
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
        'order_id': ORDER_ID,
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


class TestExtractCustomer(unittest.TestCase):
    """Tests for extracting the Customer and Address of an order."""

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

        self.assertEqual(customer_dict['customer_name'], EBAY_USER_ID)
        self.assertEqual(address_dict['address_title'], EBAY_USER_ID)


class TestCreateCustomer(unittest.TestCase):
    """Tests for adding the Customer and Address of an order."""

    @classmethod
    def setUpClass(cls):
        """Create the Customer Group and Territories the sync uses, if the
        site does not have them.
        """
        super().setUpClass()
        if not frappe.db.exists('Customer Group', CUSTOMER_GROUP):
            frappe.get_doc({
                'doctype': 'Customer Group',
                'customer_group_name': CUSTOMER_GROUP,
                'parent_customer_group': 'All Customer Groups'
            }).insert()
        for territory in TERRITORIES:
            if not frappe.db.exists('Territory', territory):
                frappe.get_doc({
                    'doctype': 'Territory',
                    'territory_name': territory,
                    'parent_territory': 'All Territories'
                }).insert()
        frappe.db.commit()  # create_customer commits, so no rollback

    def setUp(self):
        self.delete_test_records()
        self.addCleanup(self.delete_test_records)

    @staticmethod
    def delete_test_records():
        """Delete the test Customer and its Addresses, and commit."""
        address_names = frappe.get_all(
            'Address',
            filters={'ebay_address_id': ['like', f'ORDER_{ORDER_ID}%']},
            pluck='name'
        )
        for address_name in address_names:
            frappe.delete_doc('Address', address_name, force=True)
        customer_names = frappe.get_all(
            'Customer', filters={'ebay_user_id': EBAY_USER_ID}, pluck='name'
        )
        for customer_name in customer_names:
            frappe.delete_doc('Customer', customer_name, force=True)
        frappe.db.commit()  # Undo create_customer's commits

    def create_customer_for(self, order):
        """Extract and add the Customer and Address of an order, and
        return the names create_customer returns.

        Arguments:
            order: the eBay order.
        """
        customer_dict, address_dict = extract_customer(order, False)
        return create_customer(customer_dict, address_dict)

    #########################
    # create_customer tests #
    #########################

    def test_101_angle_brackets_replaced_in_address_name(self):
        customer, shipping_address = (
            self.create_customer_for(make_order('Sam <Test>', 'Jo Test'))
        )

        self.assertEqual(shipping_address, 'Sam _Test_-Shipping')
        self.assertTrue(frappe.db.exists('Address', shipping_address))
