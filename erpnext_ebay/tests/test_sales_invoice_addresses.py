"""Tests for the final destination address of a Sales Invoice: the choice
of tax template, the address text and validation in
custom_classes/sales_invoice.py, and the Address search query.

The Customers, Addresses, tax templates and Tax Rules are real, created
for the tests and rolled back afterwards. Names and addresses are
invented.
"""

import frappe
from frappe.tests.utils import FrappeTestCase
from frappe.utils import nowdate

from erpnext import get_default_company

from erpnext_ebay.custom_classes.sales_invoice import (
    final_destination_address_query
)

CUSTOMER_GROUP = 'Individual'
TERRITORY = 'United Kingdom'


def make_customer(customer_name):
    """Insert a test Customer and return its name.

    Arguments:
        customer_name: the Customer's name.
    """
    return frappe.get_doc({
        'doctype': 'Customer',
        'customer_name': customer_name,
        'customer_group': CUSTOMER_GROUP,
        'territory': TERRITORY
    }).insert().name


def make_address(customer, address_line1, city, country):
    """Insert a test Address linked to a Customer and return its name.

    Arguments:
        customer: the Customer to link the Address to.
        address_line1: the first line of the Address.
        city: the Address's city.
        country: the Address's country.
    """
    return frappe.get_doc({
        'doctype': 'Address',
        'address_title': f'{customer} {city}',
        'address_type': 'Shipping',
        'address_line1': address_line1,
        'city': city,
        'country': country,
        'links': [{'link_doctype': 'Customer', 'link_name': customer}]
    }).insert().name


def make_tax_template(company, title):
    """Insert a Sales Taxes and Charges Template without taxes and return
    its name.

    Arguments:
        company: the template's Company.
        title: the template's title.
    """
    return frappe.get_doc({
        'doctype': 'Sales Taxes and Charges Template',
        'title': title,
        'company': company
    }).insert().name


def make_tax_rule(company, customer, tax_template, priority, **conditions):
    """Insert a sales Tax Rule for a Customer.

    Arguments:
        company: the Tax Rule's Company.
        customer: the Customer the Tax Rule is for.
        tax_template: the Sales Taxes and Charges Template it chooses.
        priority: the Tax Rule's priority.
        conditions: any further conditions, such as shipping_country.
    """
    frappe.get_doc({
        'doctype': 'Tax Rule',
        'tax_type': 'Sales',
        'company': company,
        'customer': customer,
        'sales_tax_template': tax_template,
        'priority': priority,
        **conditions
    }).insert()


class TestSalesInvoiceAddresses(FrappeTestCase):
    """Tests for the final destination address of a Sales Invoice."""

    @classmethod
    def setUpClass(cls):
        """Create a Customer with a shipping and a final destination
        Address, and another Customer with an Address. Create Tax Rules for
        the Customer choosing one template for a United Kingdom shipping
        address and another otherwise.
        """
        super().setUpClass()

        if not frappe.db.exists('Customer Group', CUSTOMER_GROUP):
            frappe.get_doc({
                'doctype': 'Customer Group',
                'customer_group_name': CUSTOMER_GROUP,
                'parent_customer_group': 'All Customer Groups'
            }).insert()
        if not frappe.db.exists('Territory', TERRITORY):
            frappe.get_doc({
                'doctype': 'Territory',
                'territory_name': TERRITORY,
                'parent_territory': 'All Territories'
            }).insert()

        cls.customer = make_customer('Test Final Destination Buyer')
        cls.shipping_address = make_address(
            cls.customer, '1 Hub Road', 'Testborough', 'United Kingdom'
        )
        cls.final_destination = make_address(
            cls.customer, '2 Faraway Street', 'Distantville', 'Australia'
        )
        cls.other_customer = make_customer('Test Other Buyer')
        cls.other_address = make_address(
            cls.other_customer, '3 Elsewhere Lane', 'Otherton',
            'United Kingdom'
        )

        # Tax Rules for the Customer are more specific than any others on
        # the site, so these choose the template
        cls.company = get_default_company()
        cls.uk_tax_template = make_tax_template(
            cls.company, 'Test Final Destination UK'
        )
        cls.other_tax_template = make_tax_template(
            cls.company, 'Test Final Destination Other'
        )
        make_tax_rule(
            cls.company, cls.customer, cls.uk_tax_template, 1,
            shipping_country='United Kingdom'
        )
        make_tax_rule(cls.company, cls.customer, cls.other_tax_template, 2)

    def make_sales_invoice(self, shipping_address=None,
                           final_destination=None):
        """Return an unsaved Sales Invoice for the test Customer. An
        Address that is not given is left unset, rather than set to None.

        Arguments:
            shipping_address: the shipping Address.
            final_destination: the final destination Address.
        """
        sales_invoice = frappe.get_doc({
            'doctype': 'Sales Invoice',
            'company': self.company,
            'posting_date': nowdate(),
            'customer': self.customer
        })
        if shipping_address:
            sales_invoice.shipping_address_name = shipping_address
        if final_destination:
            sales_invoice.final_destination_address_name = final_destination
        return sales_invoice

    ############################
    # set_missing_values tests #
    ############################

    def test_001_final_destination_chooses_tax_template(self):
        sales_invoice = self.make_sales_invoice(
            self.shipping_address, self.final_destination
        )
        sales_invoice.set_missing_values()

        self.assertEqual(
            sales_invoice.taxes_and_charges, self.other_tax_template
        )

    def test_002_tax_template_without_final_destination(self):
        sales_invoice = self.make_sales_invoice(self.shipping_address)
        sales_invoice.set_missing_values()

        self.assertEqual(sales_invoice.taxes_and_charges, self.uk_tax_template)

    def test_003_shipping_address_is_kept(self):
        sales_invoice = self.make_sales_invoice(
            self.shipping_address, self.final_destination
        )
        sales_invoice.set_missing_values()

        self.assertEqual(
            sales_invoice.shipping_address_name, self.shipping_address
        )
        self.assertEqual(
            sales_invoice.final_destination_address_name,
            self.final_destination
        )
        # The missing shipping address text is the shipping Address's
        self.assertIn('1 Hub Road', sales_invoice.shipping_address)
        self.assertNotIn('2 Faraway Street', sales_invoice.shipping_address)

    ##############################
    # set_customer_address tests #
    ##############################

    def test_101_final_destination_text_is_rendered(self):
        sales_invoice = self.make_sales_invoice(
            self.shipping_address, self.final_destination
        )
        sales_invoice.set_customer_address()

        self.assertIn(
            '2 Faraway Street', sales_invoice.final_destination_address
        )
        self.assertIn('Distantville', sales_invoice.final_destination_address)
        self.assertIn('1 Hub Road', sales_invoice.shipping_address)

    def test_102_no_final_destination_text_without_address(self):
        sales_invoice = self.make_sales_invoice(self.shipping_address)
        sales_invoice.set_customer_address()

        self.assertFalse(sales_invoice.get('final_destination_address'))

    ############################################
    # validate_party_address_and_contact tests #
    ############################################

    def test_201_valid_final_destination(self):
        sales_invoice = self.make_sales_invoice(
            self.shipping_address, self.final_destination
        )
        sales_invoice.validate_party_address_and_contact()

    def test_202_no_final_destination(self):
        for shipping_address in (None, self.shipping_address):
            sales_invoice = self.make_sales_invoice(shipping_address)
            sales_invoice.validate_party_address_and_contact()

    def test_203_final_destination_needs_shipping_address(self):
        sales_invoice = self.make_sales_invoice(
            final_destination=self.final_destination
        )
        with self.assertRaisesRegex(frappe.ValidationError,
                                    'needs a shipping address'):
            sales_invoice.validate_party_address_and_contact()

    def test_204_final_destination_not_shipping_address(self):
        sales_invoice = self.make_sales_invoice(
            self.shipping_address, self.shipping_address
        )
        with self.assertRaisesRegex(frappe.ValidationError,
                                    'cannot be the shipping address'):
            sales_invoice.validate_party_address_and_contact()

    def test_205_final_destination_of_another_customer(self):
        sales_invoice = self.make_sales_invoice(
            self.shipping_address, self.other_address
        )
        with self.assertRaisesRegex(frappe.ValidationError,
                                    'does not belong to'):
            sales_invoice.validate_party_address_and_contact()

    #########################################
    # final_destination_address_query tests #
    #########################################

    def search_addresses(self, exclude_address=None):
        """Return the names of the test Customer's Addresses found by
        final_destination_address_query.

        Arguments:
            exclude_address: the Address to exclude.
        """
        filters = {'link_doctype': 'Customer', 'link_name': self.customer}
        if exclude_address:
            filters['exclude_address'] = exclude_address
        results = final_destination_address_query(
            'Address', '', 'name', 0, 20, filters
        )
        return {row[0] for row in results}

    def test_301_query_excludes_shipping_address(self):
        self.assertEqual(
            self.search_addresses(self.shipping_address),
            {self.final_destination}
        )

    def test_302_query_offers_only_the_customers_addresses(self):
        self.assertEqual(
            self.search_addresses(),
            {self.shipping_address, self.final_destination}
        )
