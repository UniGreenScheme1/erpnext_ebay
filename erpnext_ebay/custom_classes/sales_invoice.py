# -*- coding: utf-8 -*-
"""A drop-in replacement for Sales Invoice."""

import frappe
from frappe.contacts.doctype.address.address import address_query
from frappe.utils import flt

from erpnext.accounts.doctype.sales_invoice.sales_invoice import SalesInvoice
from erpnext.accounts.party import render_address
from erpnext.controllers.taxes_and_totals import calculate_taxes_and_totals

from erpnext_ebay.utils.general_utils import divide_rounded


class eBaySalesInvoice(SalesInvoice):
    """An extended version of Sales Invoice."""

    def validate_party_account_currency(self):
        """We just don't do this validation for eBay invoices."""
        if self.is_pos and self.pos_profile and self.pos_profile.startswith('eBay'):
            pass
        else:
            super().validate_party_account_currency()

    def calculate_taxes_and_totals(self):
        """For eBay SINVs, use custom logic."""
        if self.is_pos and self.pos_profile and self.pos_profile.startswith('eBay'):
            CustomCalculateTaxesAndTotals(self)
        else:
            calculate_taxes_and_totals(self)

        self.calculate_commission()
        self.calculate_contribution()

    # Whitelisted, as ERPNext's SalesInvoice.set_missing_values is, for the
    # desk form; run_doc_method checks read permission on the document first
    @frappe.whitelist()
    def set_missing_values(self, for_validate: bool = False):
        """Set missing values as ERPNext does, but with the final
        destination address, where there is one, in place of the shipping
        address for the Customer's details, such as the tax template.

        The Customer's details are set by set_missing_lead_customer_details,
        which reads the shipping address from shipping_address_name. That
        method may be replaced by other apps without calling super(), so
        the final destination address is put in shipping_address_name
        around this method instead.

        Arguments:
            for_validate: True if called while validating the document.
        """
        final_destination = self.get('final_destination_address_name')
        if not final_destination:
            return super().set_missing_values(for_validate)

        shipping_address = self.shipping_address_name
        shipping_address_text = self.shipping_address
        self.shipping_address_name = final_destination
        try:
            return super().set_missing_values(for_validate)
        finally:
            self.shipping_address_name = shipping_address
            if self.shipping_address != shipping_address_text:
                # The missing shipping address text was filled in from the
                # final destination address, so fill it in again
                self.shipping_address = render_address(
                    shipping_address, check_permissions=False
                )

    def set_customer_address(self):
        """Set the address text fields from their Addresses, as ERPNext
        does, and also the final destination address text.
        """
        super().set_customer_address()
        final_destination = self.get('final_destination_address_name')
        if final_destination:
            self.final_destination_address = render_address(
                final_destination, check_permissions=False
            )

    def validate_party_address_and_contact(self):
        """Validate the party's Addresses and Contact, as ERPNext does, and
        also the final destination address: it needs a shipping address,
        must not be the shipping address and must belong to the Customer.
        """
        super().validate_party_address_and_contact()

        final_destination = self.get('final_destination_address_name')
        if not final_destination:
            return
        if not self.shipping_address_name:
            frappe.throw(
                'A final destination address needs a shipping address.'
            )
        if final_destination == self.shipping_address_name:
            frappe.throw(
                'The final destination address cannot be the shipping address.'
            )
        is_customer_address = frappe.db.exists(
            'Dynamic Link',
            {
                'parenttype': 'Address',
                'parent': final_destination,
                'link_doctype': 'Customer',
                'link_name': self.customer
            }
        )
        if not is_customer_address:
            frappe.throw(
                f'Final destination address does not belong to {self.customer}'
            )


##########################################################
# Override various taxes and totals stuff for eBay SINVs #
##########################################################


class CustomCalculateTaxesAndTotals(calculate_taxes_and_totals):
    """Extended version of calculate_taxes_and_totals that can be patched
    into SINVs for eBay.
    For SINVs only!
    """

    def calculate(self):
        party_account_currency = self.doc.party_account_currency
        self.doc.party_account_currency = self.doc.currency
        super().calculate()
        self.doc.party_account_currency = party_account_currency

    def _calculate(self):
        self.calculate_paid_amount()
        super()._calculate()

    def calculate_item_values(self):
        super().calculate_item_values()
        # Share out converted base_amount
        if self.doc.conversion_rate == 1.0:
            return
        if self.doc.get('is_consolidated') or self.discount_amount_applied:
            return
        items = self.doc.get('items')
        amount_total = sum(x.amount for x in items)
        if not amount_total:
            return
        base_amount_total = flt(
            self.doc.conversion_rate * amount_total,
            self.doc.precision('base_total')
        )
        if base_amount_total == sum(x.base_amount for x in items):
            # Sum of item base_amounts equals converted sum of amounts
            return
        # Fudge base_amounts so they add up properly
        base_amount_dict = divide_rounded(
            {x: x.amount for x in items}, base_amount_total
        )
        for item, base_amount in base_amount_dict.items():
            item.base_amount = flt(base_amount, item.precision('base_amount'))
            if not item.qty and self.doc.get('is_return'):
                item.base_rate = flt(-item.base_amount, item.precision('base_rate'))
            elif not item.qty and self.doc.get('is_debit_note'):
                item.base_rate = flt(item.base_amount, item.precision('base_rate'))
            else:
                item.base_rate = flt(item.base_amount / item.qty, item.precision('base_rate'))
            item.base_net_rate = item.base_rate
            item.base_net_amount = item.base_amount


# Whitelisted as a link field search query. Like Frappe's address_query,
# which it calls, it only returns Addresses the user may read.
@frappe.whitelist()
@frappe.validate_and_sanitize_search_inputs
def final_destination_address_query(
    doctype: str,
    txt: str,
    searchfield: str,
    start: int,
    page_len: int,
    filters: dict
):
    """Search Addresses for a Sales Invoice's final destination address.

    As Frappe's address_query, but excluding the shipping address, which
    cannot also be the final destination address.

    Arguments:
        doctype: the DocType searched (Address).
        txt: the search text.
        searchfield: the field searched.
        start: the index of the first result.
        page_len: the maximum number of results.
        filters: the address_query filters (such as link_doctype and
            link_name), plus exclude_address, the Address to exclude.
    """
    exclude_address = filters.pop('exclude_address', None)
    addresses = address_query(
        doctype, txt, searchfield, start, page_len, filters
    )
    return [address for address in addresses if address[0] != exclude_address]
