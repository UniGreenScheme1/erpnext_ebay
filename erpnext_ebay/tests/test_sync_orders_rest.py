"""Tests for the eBay order sync in sync_orders_rest.py.

Orders are minimal, invented eBay Sell Fulfillment API orders; no test
makes an eBay request. Names and addresses are invented.

create_customer commits, so its tests delete the Customer and Addresses
they make, before and after each test.
"""

import unittest

import frappe

from erpnext_ebay.sync_orders_rest import (
    NORWEGIAN_VOEC_ADDRESS_LINE, NORWEGIAN_VOEC_REFERENCE,
    ErpnextEbaySyncError, create_customer, create_customer_address,
    extract_customer, extract_registration_address, is_norwegian_vat,
    strip_ebay_evtn
)

ORDER_ID = '00-00000-00000'
EBAY_USER_ID = 'test_sync_buyer'
OTHER_EBAY_USER_ID = 'test_sync_other_buyer'
REGISTRATION_ID = f'EBAY_USER_{EBAY_USER_ID}_ADDRESS'
CUSTOMER_GROUP = 'Individual'
TERRITORIES = ('United Kingdom', 'Rest Of The World')

HUB_NAME = 'EISEMA C/O Sam Recipient'
HUB_PHONE = '+1 555 0100'
FINAL_DESTINATION = {
    'address_line1': '2 Faraway Street',
    'address_line2': None,
    'city': 'Distantville',
    'country_code': 'AU',
    'county': None,
    'postal_code': '6000',
    'state_or_province': 'WA'
}


def make_order(recipient_name='Sam Recipient', registration_name=None,
               final_destination=None, international_shipping=False):
    """Return a minimal eBay Sell Fulfillment API order with a UK
    shipping address.

    Arguments:
        recipient_name: the full name of the shipping address.
        registration_name: the full name of the buyer's registration
            address; without one, the order has no registration address.
        final_destination: the order's final destination address, if any.
        international_shipping: whether the order uses eBay International
            Shipping.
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
    program = {
        'ebay_international_shipping': (
            {'returns_managed_by': 'EBAY'} if international_shipping else None
        )
    }
    return {
        'order_id': ORDER_ID,
        'buyer': buyer,
        'program': program,
        'fulfillment_start_instructions': [{
            'final_destination_address': final_destination,
            'shipping_step': {
                'ship_to': {
                    'full_name': recipient_name,
                    'email': 'test_sync_buyer@example.com',
                    'primary_phone': {'phone_number': HUB_PHONE},
                    'contact_address': {
                        'address_line1': '1 Test Street',
                        'address_line2': 'EVTN: AB12CD3',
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


def make_international_order(recipient_name=HUB_NAME):
    """Return a minimal eBay International Shipping order, shipped to an
    eBay hub in the UK, with a final destination in Australia.

    Arguments:
        recipient_name: the full name of the (hub) shipping address.
    """
    return make_order(
        recipient_name, 'Jane Example', dict(FINAL_DESTINATION),
        international_shipping=True
    )


def moved_order(**kwargs):
    """Return a make_order order whose buyer's registration address has a
    different first line.

    Arguments:
        kwargs: the make_order arguments.
    """
    order = make_order(**kwargs)
    order['buyer']['buyer_registration_address']['contact_address'][
        'address_line1'
    ] = '3 New Road'
    return order


def registration_addresses(customer):
    """Return the names of a Customer's registration Addresses.

    Arguments:
        customer: the Customer.
    """
    id_pattern = f'EBAY_USER_{EBAY_USER_ID}%'
    return frappe.get_all(
        'Address',
        filters=[
            ['Address', 'ebay_address_id', 'like', id_pattern],
            ['Dynamic Link', 'link_doctype', '=', 'Customer'],
            ['Dynamic Link', 'link_name', '=', customer]
        ],
        pluck='name'
    )


def is_primary(address_name):
    """Return whether an Address is a primary address.

    Arguments:
        address_name: the Address.
    """
    return bool(
        frappe.db.get_value('Address', address_name, 'is_primary_address')
    )

class TestExtractCustomer(unittest.TestCase):
    """Tests for extracting the Customer and Addresses of an order."""

    ##########################
    # extract_customer tests #
    ##########################

    def test_001_customer_named_after_registration_name(self):
        customer_dict, address_dict, _ = extract_customer(
            make_order('Sam Recipient', 'Jane Example')
        )

        self.assertEqual(customer_dict['customer_name'], 'Jane Example')
        self.assertEqual(address_dict['address_title'], 'Sam Recipient')

    def test_002_names_in_one_case_are_tidied(self):
        customer_dict, address_dict, _ = extract_customer(
            make_order('sam recipient', 'JANE EXAMPLE')
        )

        self.assertEqual(customer_dict['customer_name'], 'Jane Example')
        self.assertEqual(address_dict['address_title'], 'Sam Recipient')

    def test_003_customer_named_after_recipient_without_registration(self):
        for registration_name in (None, ''):
            customer_dict, address_dict, _ = extract_customer(
                make_order('Sam Recipient', registration_name)
            )
            self.assertEqual(customer_dict['customer_name'], 'Sam Recipient')

    def test_004_customer_named_after_username_without_names(self):
        customer_dict, address_dict, _ = extract_customer(
            make_order(None, None)
        )

        self.assertEqual(customer_dict['customer_name'], EBAY_USER_ID)
        self.assertEqual(address_dict['address_title'], EBAY_USER_ID)

    def test_005_no_final_destination(self):
        customer_dict, address_dict, final_destination_dict = (
            extract_customer(make_order())
        )

        self.assertIsNone(final_destination_dict)
        self.assertEqual(customer_dict['territory'], 'United Kingdom')

    def test_006_final_destination_address(self):
        customer_dict, address_dict, final_destination_dict = (
            extract_customer(make_international_order())
        )

        self.assertEqual(
            final_destination_dict['ebay_address_id'],
            f'ORDER_{ORDER_ID}_FINAL_DESTINATION'
        )
        self.assertEqual(
            final_destination_dict['address_title'], 'Sam Recipient'
        )
        self.assertEqual(
            final_destination_dict['address_line1'], '2 Faraway Street'
        )
        self.assertEqual(final_destination_dict['city'], 'Distantville')
        self.assertEqual(final_destination_dict['state'], 'WA')
        self.assertEqual(final_destination_dict['pincode'], '6000')
        self.assertEqual(final_destination_dict['country'], 'Australia')
        self.assertEqual(
            final_destination_dict['email_id'], 'test_sync_buyer@example.com'
        )
        # The shipping address phone is the hub's
        self.assertNotIn('phone', final_destination_dict)

    def test_007_shipping_address_is_the_hub(self):
        customer_dict, address_dict, final_destination_dict = (
            extract_customer(make_international_order())
        )

        self.assertEqual(address_dict['address_title'], HUB_NAME)
        self.assertEqual(address_dict['address_line2'], 'EVTN: AB12CD3')
        self.assertEqual(address_dict['phone'], HUB_PHONE)
        self.assertEqual(address_dict['country'], 'United Kingdom')

    def test_008_territory_of_final_destination(self):
        customer_dict, address_dict, final_destination_dict = (
            extract_customer(make_international_order())
        )

        self.assertEqual(customer_dict['territory'], 'Rest Of The World')

    def test_009_final_destination_titled_with_care_of_addressee(self):
        for recipient_name in ('Sam Recipient C/O Test Forwarding Ltd',
                               'SAM RECIPIENT c/o Test Forwarding Ltd',
                               'eisema C/O Sam Recipient',
                               'EIS C/O Sam Recipient',
                               'eBay  Hub C/O Sam Recipient',
                               'C/O Sam Recipient',
                               ' c/o  Sam Recipient',
                               'Sam Recipient, C/O Test Forwarding Ltd',
                               'Sam Recipient - C/O Test Forwarding Ltd',
                               'EIS - C/O Sam Recipient'):
            customer_dict, address_dict, final_destination_dict = (
                extract_customer(make_international_order(recipient_name))
            )
            self.assertEqual(
                final_destination_dict['address_title'], 'Sam Recipient'
            )

    def test_010_final_destination_titled_with_customer_without_care_of(self):
        # C/O counts only as a separate word followed by a name
        for recipient_name in ('TESTHUB',
                               'Sam C/Oakhill Freight',
                               'Sam Mac/O Forwarding',
                               'Sam Recipient C/O'):
            customer_dict, address_dict, final_destination_dict = (
                extract_customer(make_international_order(recipient_name))
            )
            self.assertEqual(
                final_destination_dict['address_title'], 'Jane Example'
            )

    def test_011_international_shipping_needs_final_destination(self):
        order = make_order(international_shipping=True)
        with self.assertRaisesRegex(ErpnextEbaySyncError,
                                    'no final destination address'):
            extract_customer(order)

    def test_012_unrecognised_final_destination_country(self):
        order = make_international_order()
        order['fulfillment_start_instructions'][0][
            'final_destination_address'
        ]['country_code'] = 'XX'
        with self.assertRaisesRegex(ErpnextEbaySyncError,
                                    'unrecognised country code'):
            extract_customer(order)

    def test_013_order_without_shipping_address(self):
        order = make_order()
        order['fulfillment_start_instructions'][0]['shipping_step'][
            'ship_to'
        ] = None
        with self.assertRaisesRegex(ErpnextEbaySyncError,
                                    'no shipping address'):
            extract_customer(order)

    def test_014_voec_declaration_removed_from_final_destination(self):
        final_destination = dict(
            FINAL_DESTINATION, country_code='NO', postal_code='0150',
            state_or_province=None,
            address_line2=NORWEGIAN_VOEC_ADDRESS_LINE
        )
        order = make_order(
            HUB_NAME, 'Jane Example', final_destination,
            international_shipping=True
        )
        customer_dict, address_dict, final_destination_dict = (
            extract_customer(order)
        )

        self.assertEqual(final_destination_dict['country'], 'Norway')
        self.assertFalse(final_destination_dict['address_line2'])


    def test_015_registration_address(self):
        order = make_order('Sam Recipient', 'JO TEST')
        registration = order['buyer']['buyer_registration_address']
        registration['primary_phone'] = {'phone_number': '01234 567890'}
        registration['email'] = 'test_sync_buyer@example.com'

        registration_dict = extract_registration_address(order)

        self.assertEqual(
            registration_dict['ebay_address_id'], REGISTRATION_ID
        )
        self.assertEqual(registration_dict['address_type'], 'Billing')
        self.assertEqual(registration_dict['address_title'], 'Jo Test')
        self.assertEqual(
            registration_dict['address_line1'], '2 Account Road'
        )
        self.assertEqual(registration_dict['pincode'], 'SW1A 1AA')
        self.assertEqual(registration_dict['country'], 'United Kingdom')
        self.assertEqual(registration_dict['phone'], '01234 567890')
        self.assertEqual(
            registration_dict['email_id'], 'test_sync_buyer@example.com'
        )

    def test_016_no_registration_address(self):
        self.assertIsNone(extract_registration_address(make_order()))

    def test_017_unrecognised_registration_country(self):
        order = make_order(registration_name='Jo Test')
        order['buyer']['buyer_registration_address']['contact_address'][
            'country_code'
        ] = 'XX'
        with self.assertRaisesRegex(ErpnextEbaySyncError,
                                    'unrecognised country code'):
            extract_registration_address(order)

class TestCreateCustomer(unittest.TestCase):
    """Tests for adding the Customer and Addresses of an order."""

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
        """Delete the test Customers and their Addresses, and commit."""
        ebay_user_ids = [EBAY_USER_ID, OTHER_EBAY_USER_ID]
        customer_names = frappe.get_all(
            'Customer', filters={'ebay_user_id': ['in', ebay_user_ids]},
            pluck='name'
        )
        # Addresses of this test's orders, and any of the test Customers
        address_names = set(frappe.get_all(
            'Address',
            filters={'ebay_address_id': ['like', f'ORDER_{ORDER_ID}%']},
            pluck='name'
        ))
        if customer_names:
            address_names.update(frappe.get_all(
                'Address',
                filters=[
                    ['Dynamic Link', 'link_doctype', '=', 'Customer'],
                    ['Dynamic Link', 'link_name', 'in', customer_names]
                ],
                pluck='name'
            ))
        for address_name in address_names:
            frappe.delete_doc('Address', address_name, force=True)
        for customer_name in customer_names:
            frappe.delete_doc('Customer', customer_name, force=True)
        frappe.db.commit()  # Undo create_customer's commits

    def create_customer_for(self, order):
        """Extract and add the Customer and Addresses of an order, and
        return the names create_customer returns.

        Arguments:
            order: the eBay order.
        """
        customer_dict, address_dict, final_destination_dict = (
            extract_customer(order)
        )
        return create_customer(
            customer_dict, address_dict, final_destination_dict,
            extract_registration_address(order)
        )

    def assertLinkedToCustomer(self, address_name, customer_name):
        """Assert that an Address is linked to a Customer.

        Arguments:
            address_name: the Address.
            customer_name: the Customer.
        """
        self.assertTrue(frappe.db.exists('Dynamic Link', {
            'parenttype': 'Address',
            'parent': address_name,
            'link_doctype': 'Customer',
            'link_name': customer_name
        }))

    #########################
    # create_customer tests #
    #########################

    def test_101_angle_brackets_replaced_in_address_name(self):
        customer, shipping_address, final_destination, registration = (
            self.create_customer_for(make_order('Sam <Test>', 'Jo Test'))
        )

        self.assertEqual(shipping_address, 'Sam _Test_-Shipping')
        self.assertTrue(frappe.db.exists('Address', shipping_address))

    def test_102_both_addresses_are_added(self):
        customer, shipping_address, final_destination, registration = (
            self.create_customer_for(make_international_order())
        )

        self.assertLinkedToCustomer(shipping_address, customer)
        self.assertLinkedToCustomer(final_destination, customer)
        self.assertEqual(
            frappe.db.get_value('Address', final_destination, 'country'),
            'Australia'
        )
        self.assertEqual(
            frappe.db.get_value('Customer', customer, 'territory'),
            'Rest Of The World'
        )

    def test_103_addresses_are_not_duplicated(self):
        first_names = self.create_customer_for(make_international_order())
        second_names = self.create_customer_for(make_international_order())

        self.assertEqual(first_names, second_names)
        address_count = frappe.db.count(
            'Address', {'ebay_address_id': ['like', f'ORDER_{ORDER_ID}%']}
        )
        self.assertEqual(address_count, 2)

    def test_104_no_final_destination(self):
        customer, shipping_address, final_destination, registration = (
            self.create_customer_for(make_order(registration_name='Jo Test'))
        )

        self.assertIsNone(final_destination)
        self.assertLinkedToCustomer(shipping_address, customer)
        self.assertEqual(
            frappe.db.get_value('Customer', customer, 'territory'),
            'United Kingdom'
        )

    def test_105_customer_address_found_by_details(self):
        order = make_order(registration_name='Jo Test')
        customer, shipping_address, final_destination, registration = (
            self.create_customer_for(order)
        )
        customer_dict, address_dict, final_destination_dict = (
            extract_customer(order)
        )
        address_dict['ebay_address_id'] = f'ORDER_{ORDER_ID}_SECOND'

        address_name, changed = create_customer_address(
            address_dict, customer, []
        )

        self.assertEqual(address_name, shipping_address)
        self.assertTrue(changed)
        self.assertFalse(
            frappe.db.exists('Address', {
                'ebay_address_id': f'ORDER_{ORDER_ID}_SECOND'
            })
        )

    def test_106_other_customers_address_not_used(self):
        customer, shipping_address, final_destination, registration = (
            self.create_customer_for(make_order(registration_name='Jo Test'))
        )
        # Another buyer, whose shipping address has the same details
        other_order = make_order(registration_name='Kim Test')
        other_order['buyer']['username'] = OTHER_EBAY_USER_ID
        customer_dict, address_dict, final_destination_dict = (
            extract_customer(other_order)
        )
        address_dict['ebay_address_id'] = f'ORDER_{ORDER_ID}_OTHER'

        other_customer, other_address, _, _ = (
            create_customer(customer_dict, address_dict)
        )

        self.assertNotEqual(other_address, shipping_address)
        self.assertLinkedToCustomer(other_address, other_customer)
        self.assertFalse(frappe.db.exists('Dynamic Link', {
            'parenttype': 'Address',
            'parent': shipping_address,
            'link_doctype': 'Customer',
            'link_name': other_customer
        }))

    def test_107_different_contact_or_country_is_new_address(self):
        order = make_order(registration_name='Jo Test')
        customer, shipping_address, final_destination, registration = (
            self.create_customer_for(order)
        )
        for fieldname, value in (('phone', '+1 555 0199'),
                                 ('email_id', 'other@example.com'),
                                 ('country', 'Ireland')):
            customer_dict, address_dict, final_destination_dict = (
                extract_customer(order)
            )
            address_dict[fieldname] = value
            address_dict['ebay_address_id'] = f'ORDER_{ORDER_ID}_{fieldname}'

            address_name, changed = create_customer_address(
                address_dict, customer, []
            )

            self.assertNotEqual(address_name, shipping_address, fieldname)
            self.assertTrue(changed)


    def test_108_registration_address_is_primary_billing_address(self):
        customer, shipping_address, final_destination, registration = (
            self.create_customer_for(make_order(registration_name='Jo Test'))
        )

        self.assertLinkedToCustomer(registration, customer)
        address = frappe.db.get_value(
            'Address', registration,
            ['address_type', 'ebay_address_id', 'is_primary_address'],
            as_dict=True
        )
        self.assertEqual(address.address_type, 'Billing')
        self.assertEqual(address.ebay_address_id, REGISTRATION_ID)
        self.assertTrue(address.is_primary_address)

    def test_109_unchanged_registration_address_reused(self):
        first_names = self.create_customer_for(
            make_order(registration_name='Jo Test')
        )
        second_names = self.create_customer_for(
            make_order(registration_name='Jo Test')
        )

        self.assertEqual(first_names[3], second_names[3])
        self.assertEqual(
            len(registration_addresses(first_names[0])), 1
        )

    def test_110_changed_registration_address_is_new_and_primary(self):
        first_names = self.create_customer_for(
            make_order(registration_name='Jo Test')
        )
        second_names = self.create_customer_for(
            moved_order(registration_name='Jo Test')
        )

        self.assertNotEqual(first_names[3], second_names[3])
        self.assertEqual(
            frappe.db.get_value(
                'Address', second_names[3], 'ebay_address_id'
            ),
            f'{REGISTRATION_ID}-1'
        )
        self.assertTrue(is_primary(second_names[3]))
        self.assertFalse(is_primary(first_names[3]))

    def test_111_primary_address_not_from_ebay_kept(self):
        customer, shipping_address, final_destination, registration = (
            self.create_customer_for(make_order(registration_name='Jo Test'))
        )
        manual_address = frappe.get_doc({
            'doctype': 'Address',
            'address_title': 'Jo Test',
            'address_type': 'Billing',
            'address_line1': '9 Office Lane',
            'city': 'Testborough',
            'country': 'United Kingdom',
            'is_primary_address': True,
            'links': [{'link_doctype': 'Customer', 'link_name': customer}]
        }).insert()

        names = self.create_customer_for(
            moved_order(registration_name='Jo Test')
        )

        self.assertNotEqual(names[3], registration)
        self.assertFalse(is_primary(names[3]))
        self.assertTrue(is_primary(manual_address.name))

    def test_112_earlier_registration_address_regains_primacy(self):
        first_names = self.create_customer_for(
            make_order(registration_name='Jo Test')
        )
        self.create_customer_for(moved_order(registration_name='Jo Test'))
        third_names = self.create_customer_for(
            make_order(registration_name='Jo Test')
        )

        self.assertEqual(third_names[3], first_names[3])
        self.assertTrue(is_primary(first_names[3]))
        self.assertEqual(len(registration_addresses(first_names[0])), 2)

    def test_113_identical_shipping_address_uses_registration_address(self):
        order = make_order('Sam Recipient', 'Sam Recipient')
        ship_to = order['fulfillment_start_instructions'][0][
            'shipping_step'
        ]['ship_to']
        order['buyer']['buyer_registration_address'] = {
            'full_name': 'Sam Recipient',
            'contact_address': dict(ship_to['contact_address']),
            'primary_phone': dict(ship_to['primary_phone']),
            'email': ship_to['email']
        }

        customer, shipping_address, final_destination, registration = (
            self.create_customer_for(order)
        )

        self.assertEqual(shipping_address, registration)

class TestStripEbayEvtn(unittest.TestCase):
    """Tests for removing eBay VTNs from address lines."""

    #########################
    # strip_ebay_evtn tests #
    #########################

    def test_201_evtn_line_is_emptied(self):
        self.assertEqual(strip_ebay_evtn('ebay0AB12CD'), '')

    def test_202_evtn_last_word_is_removed(self):
        self.assertEqual(
            strip_ebay_evtn('1 Test Street ebay0AB12CD'), '1 Test Street'
        )

    def test_203_other_lines_are_kept(self):
        for address_line in (None, '', '1 Test Street',
                             'ebay0AB12CD Test Street', 'ebay Test Road'):
            self.assertEqual(strip_ebay_evtn(address_line), address_line)


class TestIsNorwegianVat(unittest.TestCase):
    """Tests for recognising Norwegian VAT collected by eBay."""

    @staticmethod
    def make_line_item(reference=None):
        """Return a minimal order line item, with an eBay Collect and Remit
        tax if given a reference.

        Arguments:
            reference: the value of the tax's eBay reference.
        """
        if reference is None:
            return {'ebay_collect_and_remit_taxes': None}
        return {'ebay_collect_and_remit_taxes': [{
            'tax_type': None,
            'amount': {'value': '10.00', 'currency': 'GBP'},
            'ebay_reference': {'name': 'VOEC NO', 'value': reference}
        }]}

    ##########################
    # is_norwegian_vat tests #
    ##########################

    def test_301_voec_reference(self):
        line_item = self.make_line_item(NORWEGIAN_VOEC_REFERENCE)

        self.assertTrue(
            is_norwegian_vat(make_international_order(), line_item, 'Norway')
        )

    def test_302_voec_line_of_final_destination(self):
        order = make_international_order()
        order['fulfillment_start_instructions'][0][
            'final_destination_address'
        ]['address_line2'] = NORWEGIAN_VOEC_ADDRESS_LINE

        self.assertTrue(
            is_norwegian_vat(order, self.make_line_item(), 'Norway')
        )

    def test_303_voec_line_of_shipping_address(self):
        order = make_order()
        order['fulfillment_start_instructions'][0]['shipping_step'][
            'ship_to'
        ]['contact_address']['address_line2'] = NORWEGIAN_VOEC_ADDRESS_LINE

        self.assertTrue(
            is_norwegian_vat(order, self.make_line_item(), 'Norway')
        )

    def test_304_hub_address_line_is_not_checked(self):
        # An order shipped to a hub is checked at its final destination
        order = make_international_order()
        order['fulfillment_start_instructions'][0]['shipping_step'][
            'ship_to'
        ]['contact_address']['address_line2'] = NORWEGIAN_VOEC_ADDRESS_LINE

        self.assertFalse(
            is_norwegian_vat(order, self.make_line_item(), 'Norway')
        )

    def test_305_not_without_voec_marker(self):
        line_item = self.make_line_item('Another reference')

        self.assertFalse(
            is_norwegian_vat(make_international_order(), line_item, 'Norway')
        )

    def test_306_not_outside_norway(self):
        line_item = self.make_line_item(NORWEGIAN_VOEC_REFERENCE)

        self.assertFalse(
            is_norwegian_vat(make_international_order(), line_item, 'Sweden')
        )
