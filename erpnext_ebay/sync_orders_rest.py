# -*- coding: utf-8 -*-
"""Synchronize completed orders and refunds to Sales Invoices
using the REST API (Sell-Fulfillment and Sell-Finances).
"""

import collections
import datetime
import html
import operator
import re
import sys
import traceback
from collections.abc import Callable

from .country_data import lowercase_country_dict
from iso3166 import countries, countries_by_name
import requests

import frappe
from frappe.utils import flt

from erpnext import get_default_currency
from erpnext.controllers.sales_and_purchase_return import make_return_doc

from .ebay_constants import EBAY_MARKETPLACE_IDS, EU_COUNTRIES
from .ebay_get_requests import ebay_logger
from .ebay_requests_rest import get_orders, get_transactions
from erpnext_ebay.utils.addressing_utils import (
    repair_split_uk_postcode, sanitize_postcode
)
from erpnext_ebay.utils.general_utils import divide_rounded, get_company_acronym

# Output function (or None) for debugging messages (in addition
# to erpnext_ebay logger)
MSGPRINT_DEBUG = lambda *args: None
MSGPRINT_MAIN = frappe.msgprint

# Should we log changes?
use_sync_log = True

# Continue on errors:
continue_on_error = True

# Maximum number of attempts to add duplicate address (by adding -1, -2 etc)
maximum_address_duplicates = 1000

# Maximum number of days that can be polled
MAX_DAYS = 90

# Should we create a warranty claim with each refund?
CREATE_WARRANTY_CLAIMS = False

EBAY_ID_NAMES = {'Customer': 'ebay_user_id',
                 'Address': 'ebay_address_id',
                 'eBay order': 'ebay_order_id',
                 'Sales Invoice': 'ebay_order_id'}

# Extra codes not found in iso3166
ISO_EXTRA_CODES = {
    'AA': 'United States',  # APO/FPO addresses
    'AN': 'Netherlands',  # Netherlands Antilles
    'QM': 'Guernsey',  # Backwards-compatibility only
    'QN': 'Svalbard and Jan Mayen',  # Backwards-compatibility only
    'QO': 'Jersey',  # Backwards-compatibility only
    'TP': None,  # No longer in use
    'YU': None,  # No longer in use (Yugoslavia)
    'CustomCode': None,
    'ZZ': None  # Unknown country
}

# Disagreements between iso3166 and Frappe's country list
# Key = ISO code, value = Frappe docname
ISO_COUNTRIES_TO_DB = {
    'Cabo Verde': 'Cape Verde',
    'Congo, Democratic Republic of the':
        'Congo, The Democratic Republic of the',
    'Czechia': 'Czech Republic',
    "Côte d'Ivoire": 'Ivory Coast',
    #'Eswatini': 'Swaziland',  # old country name
    'Holy See': 'Holy See (Vatican City State)',
    'Iran, Islamic Republic of': 'Iran',
    "Korea, Democratic People's Republic of":
        'Korea, Democratic Peoples Republic of',
    "Kosovo": None,  # No entry
    "Lao People's Democratic Republic":
        'Lao Peoples Democratic Republic',
    #'North Macedonia': 'Macedonia',  # old country name
    'Palestine, State of': 'Palestinian Territory, Occupied',
    'Syrian Arab Republic': 'Syria',
    'Taiwan, Province of China': 'Taiwan',
    'Tanzania, United Republic of': 'Tanzania',
    'Türkiye': 'Turkey',
    'United Kingdom of Great Britain and Northern Ireland':
        'United Kingdom',
    'United States of America': 'United States',
    'Viet Nam': 'Vietnam'}
ISO_COUNTRIES_TO_DB_LOWERCASE = {key.lower(): value for key, value
                                 in ISO_COUNTRIES_TO_DB.items()}
APOLITICAL_COUNTRIES_NAMES = {x.apolitical_name.lower(): x.name
                              for x in countries_by_name.values()}
# Convert ISO names to Frappe country names
for short_name, iso_name in APOLITICAL_COUNTRIES_NAMES.items():
    if iso_name in ISO_COUNTRIES_TO_DB:
        APOLITICAL_COUNTRIES_NAMES[short_name] = ISO_COUNTRIES_TO_DB[iso_name]

EXTRA_COUNTRIES = {
    'america': 'United States',
    'bolivia': 'Bolivia, Plurinational State of',
    'danemark': 'Denmark',
    'falklands': 'Falkland Islands (Malvinas)',
    'falkland islands': 'Falkland Islands (Malvinas)',
    'frankreich': 'France',
    'france métropolitaine': 'France',
    'great britain': 'United Kingdom',
    'great britain and northern ireland': 'United Kingdom',
    'ungheria': 'Hungary',
    'litauen': 'Lithuania',
    'laos': 'Lao Peoples Democratic Republic',
    'micronesia': 'Micronesia, Federated States of',
    'north korea': 'Korea, Democratic Peoples Republic of',
    'rumänien': 'Romania',
    'russia': 'Russian Federation',
    'south korea': 'Korea, Republic of',
    'venezuela': 'Venezuela, Bolivarian Republic of',
    'swaziland': 'Eswatini',
    'macedonia': 'North Macedonia'
    }

SHIPPING_ITEM = 'ITEM-00358'
DEDUCT_UK_VAT = True

TAX_DESCRIPTION = {
    'STATE_SALES_TAX': 'US state sales tax',
    'GST': 'AU/NZ Goods and Services Tax',
    'IMPORT_VAT': 'French import VAT',
    'UK_VAT': 'UK VAT',
    'EU_VAT': 'EU VAT',
    'NOR_VAT': 'Norwegian VAT'
}

# Hub names that eBay International Shipping puts before 'C/O' in the
# shipping address name, ahead of the recipient (upper case)
EBAY_HUB_CARE_OF_NAMES = {'EISEMA', 'EIS', 'EBAY HUB'}

# eBay's Norwegian VAT (VOEC) registration, as it appears in the delivery
# address line 2, and in the reference of eBay Collect and Remit taxes
NORWEGIAN_VOEC_ADDRESS_LINE = 'VOEC NO:2024926 Code:Paid'
NORWEGIAN_VOEC_REFERENCE = 'VOEC NO:2024926'

# The eBay address ID of a buyer's registration (billing) Address is
# 'EBAY_USER_<eBay username>_ADDRESS', with -1, -2... added for later ones
REGISTRATION_ADDRESS_ID_PREFIX = 'EBAY_USER_'
REGISTRATION_ADDRESS_ID_SUFFIX = '_ADDRESS'

# Fee type for (non-refundable) fee type
EBAY_FIXED_FEE = 'FINAL_VALUE_FEE_FIXED_PER_ORDER'


def get_warehouse():
    return f'Main - {get_company_acronym()}'


def get_vat_rates():
    company_acronym = get_company_acronym()
    return {
        f'Sales - {company_acronym}': 0.2,
        f'Sales EU - {company_acronym}': 0.0,
        f'Sales Non-EU - {company_acronym}': 0.0
    }


class ErpnextEbaySyncError(Exception):
    pass


def debug_msgprint(message, msgprint=None):
    """Simple wrapper for a debug printing function

    Doesn't msgprint if msgprint is not true.
    """
    ebay_logger().debug(message)
    if msgprint:
        msgprint(message)


@frappe.whitelist()
def sync_orders(num_days: int | None = None, sandbox: bool = False,
                debug_print: Callable = MSGPRINT_DEBUG,
                main_print: Callable = MSGPRINT_MAIN,
                only_order: str | None = None):
    """
    Pulls the latest orders from eBay. Creates Sales Invoices for sold items.
    If only_order is set to an eBay order ID, all other orders are skipped.

    We loop over each order in turn. First we extract customer
    details from eBay. If the customer does not exist, we then create
    a Customer. We update the Customer if it already exists.
    We create an Address for this customer, if one does not already exist,
    and link it to the Customer.

    Then we extract the order information from eBay, and create an
    eBay Order if it does not already exist.

    Finally we create or update a Sales Invoice based on the eBay
    transaction. This is only created if the order is completed (i.e. paid).

    If we raise an ErpnextEbaySyncError during processing of an
    order, then we rollback the database and continue to the next
    order. If a more serious exception occurs, then we rollback the
    database but we only continue if continue_on_error is true.
    """

    # This is a whitelisted function; check permissions.
    if not frappe.has_permission('eBay Manager'):
        frappe.throw('You do not have permission to access the eBay Manager',
                     frappe.PermissionError)

    if not frappe.db.get_single_value('eBay Manager Settings', 'enable_ebay'):
        frappe.throw('eBay disabled')

    frappe.msgprint('Syncing eBay orders...')

    # Load orders from Ebay
    if num_days is None:
        num_days = int(frappe.get_value(
            'eBay Manager Settings', filters=None, fieldname='ebay_sync_days'))
    orders = get_orders(min(num_days, MAX_DAYS), sandbox=sandbox)

    # Get earliest creation date
    creation_dates = []
    for order in orders:
        creation_dates.append(datetime.datetime.strptime(
            order['creation_date'][:-1], '%Y-%m-%dT%H:%M:%S.%f').date()
        )
    trans_start_date = min(creation_dates)
    trans_end_date = datetime.datetime.now(datetime.timezone.utc).date()

    # Load transactions from eBay
    transactions = get_transactions(start_date=trans_start_date,
                                    end_date=trans_end_date, sandbox=sandbox)
    trans_by_order = collections.defaultdict(list)
    for transaction in transactions:
        order_id = transaction['order_id']
        if not order_id:
            # Some transactions put the order ID in the references, not the
            # order_id fields...
            order_ids = []
            for r in (transaction.get('references') or []):
                if r['reference_type'] == 'ORDER_ID':
                    order_ids.append(r['reference_id'])
            if len(order_ids) == 1:
                order_id = order_ids[0]
        if order_id:
            trans_by_order[order_id].append(transaction)

    # Create a synchronization log
    log_dict = {"doctype": "eBay sync log",
                "name": frappe.generate_hash('eBay sync log', 20),
                "ebay_sync_datetime": datetime.datetime.now(),
                "ebay_sync_days": num_days,
                "ebay_log_table": []}
    changes = []
    msgprint_log = []

    try:
        for order in orders:
            if only_order and (order['order_id'] != only_order):
                continue
            try:
                # Identify the eBay site on which the item was listed.
                listing_site = 'EBAY_UNKNOWN'
                purchase_site = 'EBAY_UNKNOWN'
                try:
                    listing_marketplaces = {
                        x['listing_marketplace_id'] for x in order['line_items']
                    }
                    purchase_marketplaces = {
                        x['purchase_marketplace_id']
                        for x in order['line_items']
                    }
                    if len(listing_marketplaces) != 1:
                        msgprint_log.append(
                            'WARNING: unable to identify listing eBay site '
                            + f"from \n{order['line_items']}\n")
                    else:
                        listing_site_id, = listing_marketplaces
                        listing_site = EBAY_MARKETPLACE_IDS[listing_site_id]
                    if len(purchase_marketplaces) > 1:
                        # Line items bought on different eBay sites
                        purchase_site_names = sorted(
                            EBAY_MARKETPLACE_IDS[x]
                            for x in purchase_marketplaces
                        )
                        purchase_site = (
                            f"MULTIPLE: {', '.join(purchase_site_names)}")
                    elif not purchase_marketplaces:
                        msgprint_log.append(
                            'WARNING: unable to identify purchase eBay site '
                            + f"from \n{order['line_items']}\n")
                    else:
                        purchase_site_id, = purchase_marketplaces
                        purchase_site = EBAY_MARKETPLACE_IDS[purchase_site_id]
                except (KeyError, TypeError) as e:
                    msgprint_log.append(
                        'WARNING: unable to identify listing/purchase eBay '
                        + f'site from\n{order["line_items"]}\n{e}'
                    )

                # Create/update Customer
                cust_details, address_details, final_destination_details = (
                    extract_customer(order, msgprint_log)
                )
                registration_details = extract_registration_address(order)
                (
                    db_cust_name, db_address_name, db_final_destination_name,
                    db_registration_name
                ) = create_customer(
                    cust_details, address_details, final_destination_details,
                    registration_details, changes, debug_print
                )

                # Create/update eBay Order
                order_details, payment_status = extract_order_info(
                    order, db_cust_name, db_address_name,
                    db_final_destination_name, db_registration_name, changes
                )
                create_ebay_order(order_details, payment_status,
                                  changes, debug_print)

                # Create Sales Invoice
                create_sales_invoice(
                    order_details, order, listing_site, purchase_site,
                    trans_by_order, changes, debug_print
                )

                # Create Sales Invoice refund
                create_return_sales_invoice(
                    order_details, order, trans_by_order, changes,
                    debug_print
                )

            except ErpnextEbaySyncError as e:
                # Continue to next order
                frappe.db.rollback()
                msgprint_log.append(str(e))
                debug_print(f'ORDER FAILED {order.get("order_id")}\n{str(e)}')
                ebay_logger().error(
                    f'Sync order {order.get("order_id")} failed', exc_info=e)
            except Exception as e:
                # Continue to next order
                frappe.db.rollback()
                err_msg = traceback.format_exc()
                ebay_logger().error(
                    f'ORDER FAILED {order.get("order_id")}', exc_info=e)
                if not continue_on_error:
                    debug_print(f'ORDER FAILED {order.get("order_id")}')
                    raise
                else:
                    msgprint_log.append(
                        f'ORDER FAILED {order.get("order_id")}:\n{err_msg}')

    finally:
        # Save the log, regardless of how far we got
        frappe.db.commit()
        for change in changes:
            change['name'] = frappe.utils.random_string(20)
            log_dict['ebay_log_table'].append(change)
        log = frappe.get_doc(log_dict)
        if use_sync_log:
            log.flags.name_set = True
            log.insert(ignore_permissions=True)
        else:
            del log
        frappe.db.commit()
    msgprint_log.append('Finished.')
    main_print('\n<br>'.join(msgprint_log))
    return


def extract_customer(order, msgprint_log=None):
    """Process an order, and extract limited customer information.

    Arguments:
        order: a single order entry from the eBay Sell Fulfillment API.
        msgprint_log: a list of messages to append warnings to.

    Returns a tuple of three dictionaries.
    The first dictionary is ready to create a Customer Doctype entry.
    The second dictionary is ready to create the shipping Address Doctype
    entry.
    The third dictionary is ready to create the final destination Address
    Doctype entry, or is None if the order has no final destination (as
    when the shipping address is that of an eBay International Shipping
    hub).
    """

    if msgprint_log is None:
        msgprint_log = []

    buyer = order['buyer']
    ebay_user_id = buyer['username']
    order_id = order['order_id']

    fulfillments = order['fulfillment_start_instructions']
    if fulfillments:
        ship_to = fulfillments[0]['shipping_step']['ship_to']
        if not ship_to:
            # The order is synced again by a later sync, so it is added
            # once eBay supplies its shipping address
            raise ErpnextEbaySyncError(
                f'Order {order_id} has no shipping address from eBay'
            )
        final_destination = fulfillments[0].get('final_destination_address')
    else:
        ship_to = {}
        final_destination = None

    # An eBay International Shipping order is shipped to an eBay hub, and its
    # country (for taxes and territory) is that of its final destination
    program = order.get('program') or {}
    if program.get('ebay_international_shipping') and not final_destination:
        raise ErpnextEbaySyncError(
            f'Order {order_id} uses eBay International Shipping but has no '
            + 'final destination address'
        )

    tax_address = buyer.get('tax_address')
    if tax_address:
        tax_country = sanitize_country_code(tax_address["country_code"]) or "None"
        customer_details = '\n'.join([
            'eBay Tax address details:',
            f'Postal code: {tax_address.get("postal_code", "None")}',
            f'City: {tax_address.get("city", "None")}',
            f'State or province: {tax_address.get("state_or_province", "None")}',
            f'Country: {tax_country}'
        ])
    else:
        customer_details = None

    # If the shipping address has no country, fall back to the tax
    # address's country, and then to the UK, as the Address needs one
    fallback_country_code = (tax_address or {}).get('country_code') or 'GB'

    tax_identifier = buyer.get('tax_identifier')
    if tax_identifier:
        tax_details = [
            tax_identifier.get("tax_identifier_type", ""),
            tax_identifier.get("taxpayer_id", ""),
            tax_identifier.get("issuing_country", "")
        ]
        tax_id = ' '.join(x for x in tax_details if x)
    else:
        tax_id = None

    # The Customer is the buyer's eBay account, so is named after the
    # account holder; the Address is titled with this order's recipient
    shipping_name = tidy_name(ship_to.get('full_name'))
    registration = buyer.get('buyer_registration_address') or {}
    registration_name = tidy_name(registration.get('full_name'))
    customer_name = registration_name or shipping_name or ebay_user_id

    address_dict = extract_shipping_address(
        order_id, ship_to, shipping_name or ebay_user_id,
        fallback_country_code, msgprint_log
    )

    if final_destination:
        final_destination_dict = extract_final_destination(
            order_id, final_destination, ship_to, customer_name
        )
        territory_country = final_destination_dict['country']
    else:
        final_destination_dict = None
        territory_country = address_dict['country']

    customer_dict = {
        "doctype": "Customer",
        "customer_name": customer_name,
        "ebay_user_id": ebay_user_id,
        "tax_id": tax_id,
        "customer_group": "Individual",
        "territory": determine_territory(territory_country),
        "customer_details": customer_details,
        "customer_type": "Individual"}

    return customer_dict, address_dict, final_destination_dict


def extract_shipping_address(order_id, ship_to, address_title,
                             fallback_country_code, msgprint_log):
    """Return a dictionary ready to create the shipping Address Doctype
    entry of an order.

    Removes eBay's eVTN, and a Norwegian VAT declaration, from the address
    lines. Repairs a UK postcode split between the postcode and city
    fields.

    Arguments:
        order_id: the eBay order ID.
        ship_to: the order's shipping address contact.
        address_title: the title of the Address.
        fallback_country_code: the country code to use if the shipping
            address has none.
        msgprint_log: a list of messages to append warnings to.

    Raises ErpnextEbaySyncError if the shipping address has a UK postcode
    that is not recognised and cannot be repaired.
    """
    shipping_address = ship_to.get('contact_address') or {}

    address_line1 = strip_ebay_evtn(shipping_address.get('address_line1'))
    address_line2 = strip_ebay_evtn(shipping_address.get('address_line2'))
    city = shipping_address.get('city')
    county = shipping_address.get('county')
    state = shipping_address.get('state_or_province')
    postcode = shipping_address.get('postal_code')
    country_code = (
        shipping_address.get('country_code') or fallback_country_code
    )

    email = ship_to.get('email')
    primary_phone = ship_to.get('primary_phone') or {}
    phone_number = primary_phone.get('phone_number')

    # Find the system's Country name for the country code
    db_country = sanitize_country_code(country_code)

    # Strip out Norwegian VAT declaration, if present
    if db_country == 'Norway' and address_line2 == NORWEGIAN_VOEC_ADDRESS_LINE:
        address_line2 = ''

    if not address_line1 and address_line2:
        # If first address line is empty, but the second is not,
        # bump into the first address line (which must not be empty)
        address_line1, address_line2 = address_line2, ''

    # The Fulfillment API does not give an eBay address ID, so use the
    # order ID, prefixed by 'ORDER_'
    ebay_address_id = f'ORDER_{order_id}'
    if postcode is not None and db_country == 'United Kingdom':
        postcode, city, county = check_uk_shipping_postcode(
            order_id, ebay_address_id, ship_to, postcode, city, county,
            msgprint_log
        )

    return {
        "doctype": "Address",
        "ebay_address_id": ebay_address_id,
        "address_title": address_title,
        "address_type": "Shipping",
        "address_line1": address_line1 or '-',
        "address_line2": address_line2,
        "city": city or '-',
        "county": county,
        "state": state,
        "pincode": postcode,
        "country": db_country,
        "phone": phone_number,
        "email_id": email}


def check_uk_shipping_postcode(order_id, ebay_address_id, ship_to, postcode,
                               city, county, msgprint_log):
    """Return the postcode, city and county of a UK shipping address, with
    the postcode tidied, or repaired if it was split between the postcode
    and city fields.

    Arguments:
        order_id: the eBay order ID.
        ebay_address_id: the shipping Address's eBay address ID.
        ship_to: the order's shipping address contact, as eBay supplied it.
        postcode: the postcode.
        city: the city.
        county: the county.
        msgprint_log: a list of messages to append warnings to.

    Raises ErpnextEbaySyncError if the postcode is not recognised and
    cannot be repaired.
    """
    try:
        return sanitize_postcode(postcode), city, county
    except ValueError:
        pass

    # The postcode may have been split between the postcode and city
    # fields; if so, repair the address
    lookup_error = None
    try:
        repaired_address = repair_split_uk_postcode(postcode, city)
    except requests.RequestException as e:
        repaired_address = None
        lookup_error = e

    if not repaired_address:
        # Report the address as supplied by eBay
        shipping_address = ship_to.get('contact_address') or {}
        address_details = '\n<br>'.join(
            html.escape(f'{label}: {value}') for label, value in (
                ('eBay address ID', ebay_address_id),
                ('Name', ship_to.get('full_name')),
                ('Address line 1', shipping_address.get('address_line1')),
                ('Address line 2', shipping_address.get('address_line2')),
                ('City', shipping_address.get('city')),
                ('County', shipping_address.get('county')),
                ('State or province',
                 shipping_address.get('state_or_province')),
                ('Postcode', shipping_address.get('postal_code')),
                ('Country code', shipping_address.get('country_code'))
            )
        )
        message = (
            f'Order {order_id} has an unrecognised UK postcode. '
            + f'eBay address details:\n<br>{address_details}'
        )
        if lookup_error:
            message += '\n<br>' + html.escape(
                f'Postcode lookup failed: {lookup_error}'
            )
        raise ErpnextEbaySyncError(message) from lookup_error

    postcode, city, repaired_county = repaired_address
    county = county or repaired_county
    msgprint_log.append(html.escape(
        f'Order {order_id}: repaired a UK postcode split between the '
        + f'postcode and city fields. Postcode: {postcode}, '
        + f'city: {city or "-"}, county: {county or "-"}'
    ))
    return postcode, city, county


def extract_final_destination(order_id, final_destination, ship_to,
                              customer_name):
    """Return a dictionary ready to create the final destination Address
    Doctype entry of an order shipped to an eBay hub, such as an eBay
    International Shipping order.

    eBay's final destination address has no name, phone or email, unlike
    the shipping address contact (ship_to). The Address is titled with the
    recipient named in a 'C/O' shipping address name, and takes the buyer's
    eBay email from the shipping address. It has no phone, as the shipping
    address phone is the hub's.

    Arguments:
        order_id: the eBay order ID.
        final_destination: the order's final destination address.
        ship_to: the order's shipping address contact.
        customer_name: the Customer's name, the title if the shipping
            address name has no 'C/O'.
    """
    country_code = final_destination.get('country_code')
    db_country = sanitize_country_code(country_code)
    if not db_country:
        raise ErpnextEbaySyncError(
            f'Order {order_id} has a final destination address with an '
            + f'unrecognised country code: {country_code}'
        )

    postcode = final_destination.get('postal_code')
    if postcode and db_country == 'United Kingdom':
        try:
            postcode = sanitize_postcode(postcode)
        except ValueError:
            # Keep the postcode as eBay supplied it; parcels are labelled
            # with the shipping address, not the final destination
            pass

    address_line1 = final_destination.get('address_line1')
    address_line2 = final_destination.get('address_line2')
    # Strip out Norwegian VAT declaration, if present
    if db_country == 'Norway' and address_line2 == NORWEGIAN_VOEC_ADDRESS_LINE:
        address_line2 = ''
    if not address_line1 and address_line2:
        # If first address line is empty, but the second is not,
        # bump into the first address line (which must not be empty)
        address_line1, address_line2 = address_line2, ''

    recipient = None
    names = re.split(
        r'(?:^|\s+)C/O\s+', (ship_to.get('full_name') or '').strip(),
        maxsplit=1, flags=re.IGNORECASE
    )
    if len(names) == 2:
        # A 'C/O' name is 'recipient C/O host', except that eBay
        # International Shipping hub names put the hub first (such as
        # 'EISEMA C/O recipient'), and some might have no host (just 'C/O
        # recipient'). Tidy spaces, and trim separating punctuation (as in
        # 'recipient, C/O host').
        first, second = (
            ' '.join(name.split()).strip(' ,;:-') for name in names
        )
        is_hub_first = not first or first.upper() in EBAY_HUB_CARE_OF_NAMES
        recipient = second if is_hub_first else first
    address_title = tidy_name(recipient) or customer_name

    return {
        "doctype": "Address",
        "ebay_address_id": f'ORDER_{order_id}_FINAL_DESTINATION',
        "address_title": address_title,
        "address_type": "Shipping",
        "address_line1": address_line1 or '-',
        "address_line2": address_line2,
        "city": final_destination.get('city') or '-',
        "county": final_destination.get('county'),
        "state": final_destination.get('state_or_province'),
        "pincode": postcode,
        "country": db_country,
        "email_id": ship_to.get('email')
    }


def extract_registration_address(order):
    """Return a dictionary ready to create the billing Address Doctype
    entry of an order, from the buyer's eBay registration address, or None
    if the order has none.

    The Address's eBay address ID is 'EBAY_USER_<username>_ADDRESS',
    numbered by create_customer_address if the buyer's address changes.

    Arguments:
        order: a single order entry from the eBay Sell Fulfillment API.
    """
    buyer = order['buyer']
    registration = buyer.get('buyer_registration_address') or {}
    registration_address = registration.get('contact_address')
    if not registration_address:
        return None

    country_code = registration_address.get('country_code')
    db_country = sanitize_country_code(country_code)
    if not db_country:
        raise ErpnextEbaySyncError(
            f"Order {order['order_id']} has a buyer registration address "
            + f'with an unrecognised country code: {country_code}'
        )

    postcode = registration_address.get('postal_code')
    if postcode and db_country == 'United Kingdom':
        try:
            postcode = sanitize_postcode(postcode)
        except ValueError:
            # Keep the postcode as eBay supplied it
            pass

    address_line1 = registration_address.get('address_line1')
    address_line2 = registration_address.get('address_line2')
    if not address_line1 and address_line2:
        # If first address line is empty, but the second is not,
        # bump into the first address line (which must not be empty)
        address_line1, address_line2 = address_line2, ''

    primary_phone = registration.get('primary_phone') or {}

    return {
        "doctype": "Address",
        "ebay_address_id": (
            REGISTRATION_ADDRESS_ID_PREFIX + buyer['username']
            + REGISTRATION_ADDRESS_ID_SUFFIX
        ),
        "address_title": (
            tidy_name(registration.get('full_name')) or buyer['username']
        ),
        "address_type": "Billing",
        "address_line1": address_line1 or '-',
        "address_line2": address_line2,
        "city": registration_address.get('city') or '-',
        "county": registration_address.get('county'),
        "state": registration_address.get('state_or_province'),
        "pincode": postcode,
        "country": db_country,
        "phone": primary_phone.get('phone_number'),
        "email_id": registration.get('email')
    }


def create_customer(customer_dict, address_dict, final_destination_dict=None,
                    registration_dict=None, changes=None, print_func=None):
    """Process an order and add the customer; add customer addresses.
    Does not duplicate entries where possible.

    The registration (billing), final destination and shipping Addresses
    are added in that order.

    customer_dict - A dictionary ready to create a Customer doctype.
    address_dict - A dictionary ready to create the shipping Address doctype.
    final_destination_dict - A dictionary ready to create the final
        destination Address doctype, or None.
    registration_dict - A dictionary ready to create the registration
        (billing) Address doctype, or None.
    changes - A sync log list to append to.

    Returns the db name of the customer, the shipping address, the final
    destination address and the registration address (each None if there
    is none).
    """

    if changes is None:
        changes = []

    updated_db = False

    # Test if the customer already exists
    db_cust_name = None
    ebay_user_id = customer_dict['ebay_user_id']

    cust_fields = db_get_ebay_doc(
        "Customer", ebay_user_id, fields=["name", "customer_name"],
        log=changes, none_ok=True)

    if cust_fields is None:
        # We don't have a customer with a matching ebay_user_id
        # Add the customer
        cust_doc = frappe.get_doc(customer_dict)
        cust_doc.insert()
        db_cust_name = cust_doc.name
        frappe.db.set_value('Customer', db_cust_name,
                            'represents_company', None)  # Workaround
        updated_db = True
        debug_msgprint(
            f'Adding a user: {ebay_user_id} : {customer_dict["customer_name"]}',
            print_func)
        changes.append({"ebay_change": "Adding a user",
                        "ebay_user_id": ebay_user_id,
                        "customer_name": customer_dict['customer_name'],
                        "customer": None,
                        "address": None,
                        "ebay_order": None})
    else:
        # We have a customer with a matching ebay_user_id
        db_cust_name = cust_fields['name']
        db_cust_customer_name = cust_fields['customer_name']
        debug_msgprint(
            f'User already exists: {ebay_user_id} : {db_cust_customer_name}',
            print_func)
        changes.append({"ebay_change": "User already exists",
                        "ebay_user_id": ebay_user_id,
                        "customer_name": db_cust_customer_name,
                        "customer": db_cust_name,
                        "address": None,
                        "ebay_order": None})

    if registration_dict:
        db_registration_name, registration_changed = (
            create_customer_address(
                registration_dict, db_cust_name, changes,
                registration_address=True
            )
        )
        primary_changed = set_registration_address_primary(
            db_registration_name, db_cust_name
        )
        if registration_changed or primary_changed:
            updated_db = True
    else:
        db_registration_name = None

    if final_destination_dict:
        db_final_destination_name, final_destination_changed = (
            create_customer_address(
                final_destination_dict, db_cust_name, changes
            )
        )
    else:
        db_final_destination_name = None
        final_destination_changed = False

    db_address_name, address_changed = create_customer_address(
        address_dict, db_cust_name, changes
    )

    if address_changed or final_destination_changed:
        # Update the customer territory, if required, from the country the
        # order is finally delivered to
        territory_address = db_final_destination_name or db_address_name
        territory = determine_territory(
            frappe.db.get_value('Address', territory_address, 'country')
        )
        db_territory = frappe.db.get_value(
            'Customer', db_cust_name, 'territory'
        )
        if territory != db_territory:
            frappe.set_value('Customer', db_cust_name, 'territory', territory)
        updated_db = True

    # Commit changes to database
    if updated_db:
        frappe.db.commit()

    return (
        db_cust_name, db_address_name, db_final_destination_name,
        db_registration_name
    )


def create_customer_address(address_dict, db_cust_name, changes,
                            registration_address=False):
    """Find or add an Address for a Customer, linked to the Customer.
    Does not duplicate entries where possible.

    An Address is found by its eBay address ID, or else is one of the
    Customer's own Addresses with the same title, address lines, city,
    postcode, country, phone and email.

    A buyer's registration address can change over time, so its eBay
    address ID ('EBAY_USER_<username>_ADDRESS') is shared by all their
    registration Addresses: such an Address is not found by its eBay
    address ID, an identical registration Address is preferred, and a new
    one takes the first free eBay address ID of
    'EBAY_USER_<username>_ADDRESS', then with -1, -2... added.

    Arguments:
        address_dict: a dictionary ready to create an Address doctype.
        db_cust_name: the Customer's name.
        changes: a sync log list to append to.
        registration_address: whether this is a registration Address.

    Returns the Address's name, and False if it was found by its eBay
    address ID, or True if it was found by its details or added.
    """
    ebay_address_id = address_dict['ebay_address_id']

    if not registration_address:
        # Get name of existing address, if one exists
        address_fields = db_get_ebay_doc(
            "Address", ebay_address_id, fields=["name"],
            log=changes, none_ok=True)
        if address_fields:
            return address_fields.get('name'), False

    # Test if the Customer already has an identical address (which may
    # have another eBay address ID, or none)
    keys = ('address_title', 'address_line1', 'address_line2', 'city',
            'pincode', 'country', 'phone', 'email_id')
    filters = [
        ['Address', key, '=', address_dict.get(key) or '']
        for key in keys
    ] + [
        ['Dynamic Link', 'link_doctype', '=', 'Customer'],
        ['Dynamic Link', 'link_name', '=', db_cust_name]
    ]
    matches = frappe.get_all(
        'Address', filters=filters, fields=['name', 'ebay_address_id'],
        order_by='`tabAddress`.creation'
    )

    if registration_address:
        # Prefer an identical registration Address if one exists
        for match in matches:
            match_id = match.ebay_address_id or ''
            if match_id.startswith(REGISTRATION_ADDRESS_ID_PREFIX):
                return match.name, True

    if matches:
        return matches[0].name, True

    if registration_address:
        # Use the first free eBay address ID of base, base-1, base-2...
        new_address_id = ebay_address_id
        suffix = 0
        while frappe.db.exists('Address', {'ebay_address_id': new_address_id}):
            suffix += 1
            if suffix > maximum_address_duplicates:
                raise ErpnextEbaySyncError(
                    f'Too many eBay address IDs in use for {ebay_address_id}!'
                )
            new_address_id = f'{ebay_address_id}-{suffix}'
        address_dict['ebay_address_id'] = new_address_id

    # Add address, with link
    address_dict['links'] = [{
        'link_doctype': 'Customer',
        'link_name': db_cust_name}]
    address_doc = frappe.get_doc(address_dict)
    # Name the address '<address title>-<address type>', with a numbered
    # suffix if that name exists. Frappe's own naming builds the suffix with
    # a naming series, which drops full stops from the address title (and
    # can replace some words with dates or field values), so name it here.
    # Frappe does not allow '<' or '>' in names, and would sanitise them as
    # HTML after the duplicate checks below, so replace them with
    # underscores.
    address_prefix = (
        frappe.utils.cstr(address_doc.address_title).strip()
        + "-"
        + frappe.utils.cstr(address_doc.address_type).strip()
    ).replace('<', '_').replace('>', '_')
    address_name = address_prefix
    if frappe.db.exists('Address', address_name):
        for suffix in range(1, maximum_address_duplicates+1):
            address_name = f'{address_prefix}-{suffix}'
            if not frappe.db.exists('Address', address_name):
                break
        else:
            raise ValueError('Too many duplicate entries of this address!')
    address_doc.name = address_name
    address_doc.flags.name_set = True
    address_doc.insert()

    return address_doc.name, True


def set_registration_address_primary(address_name, db_cust_name):
    """Make a Customer's current eBay registration address their primary
    Address, unless they have a primary Address that did not come from
    eBay (one without an eBay address ID). Frappe then clears the primary
    flag on the Customer's other Addresses.

    Arguments:
        address_name: the registration Address.
        db_cust_name: the Customer's name.

    Returns whether the Address was made primary.
    """
    primary_addresses = frappe.get_all(
        'Address',
        filters=[
            ['Address', 'is_primary_address', '=', 1],
            ['Dynamic Link', 'link_doctype', '=', 'Customer'],
            ['Dynamic Link', 'link_name', '=', db_cust_name]
        ],
        fields=['name', 'ebay_address_id']
    )
    if any(not x.ebay_address_id for x in primary_addresses):
        # A primary Address not from eBay takes precedence
        return False
    if any(x.name == address_name for x in primary_addresses):
        # Already primary
        return False

    address_doc = frappe.get_doc('Address', address_name)
    address_doc.is_primary_address = True
    try:
        address_doc.save()
    except Exception as e:
        raise ErpnextEbaySyncError(
            f'Failed to make address {address_name} primary'
        ) from e
    return True


def extract_order_info(order, db_cust_name, db_address_name,
                       db_final_destination_name=None,
                       db_registration_name=None, changes=None):
    """Process an order, and extract limited transaction information.
    order - a single order entry from the eBay Fulfillment API.
    db_cust_name - Customer document name
    db_address_name - Address document name
    db_final_destination_name - final destination Address document name,
        or None if the order has no final destination
    db_registration_name - registration (billing) Address document name,
        or None if the buyer has no registration address
    changes - A sync log list to append to.
    Returns dictionary for eBay order entries, and the order payment status."""

    if changes is None:
        changes = []

    ebay_user_id = order['buyer']['username']

    # Get customer name
    customer_name = frappe.get_value('Customer', db_cust_name, 'customer_name')

    # Return dict of order information, ready for creating an eBay Order
    order_dict = {"doctype": "eBay order",
                  "name": order['order_id'],
                  "ebay_order_id": order['order_id'],
                  "legacy_order_id": order.get('legacy_order_id'),
                  "ebay_user_id": ebay_user_id,
                  "customer": db_cust_name,
                  "customer_name": customer_name,
                  "address": db_address_name,
                  "final_destination_address": db_final_destination_name,
                  "registration_address": db_registration_name}

    payment_status = order['order_payment_status']

    return order_dict, payment_status


def create_ebay_order(order_dict, payment_status, changes, print_func):
    """Process an eBay order and add eBay order document.
    Does not duplicate entries where possible.

    order_dict - A dictionary ready to create a eBay order doctype.
    changes - A sync log list to append to.

    Returns a list of dictionaries for eBay sync log entries."""

    # OrderID will change once order is paid, so don't create eBay Order
    # for incomplete order.

    if changes is None:
        changes = []

    updated_db = False

    ebay_order_id = order_dict['ebay_order_id']
    ebay_user_id = order_dict['ebay_user_id']

    if payment_status in ('FAILED', 'PENDING'):
        debug_msgprint(f'Order not complete: {ebay_user_id} : {ebay_order_id}',
                       print_func)
        return

    order_fields = db_get_ebay_doc(
        "eBay order", ebay_order_id, fields=["name", "address"],
        log=changes, none_ok=True)

    if order_fields is None:
        # Order does not exist, create eBay order

        cust_fields = db_get_ebay_doc(
            "Customer", ebay_user_id, fields=["name", "customer_name"],
            log=changes, none_ok=False)

        order_doc = frappe.get_doc(order_dict)
        order_doc.insert(ignore_permissions=True)
        debug_msgprint(f'Adding eBay order: {ebay_user_id} : {ebay_order_id}',
                       print_func)
        changes.append({"ebay_change": "Adding eBay order",
                        "ebay_user_id": ebay_user_id,
                        "customer_name": cust_fields['customer_name'],
                        "customer": cust_fields['name'],
                        "address": order_dict['address'],
                        "ebay_order": order_doc.name})
        updated_db = True

    else:
        # Order already exists
        cust_fields = db_get_ebay_doc(
            "Customer", ebay_user_id, fields=["name", "customer_name"],
            log=changes, none_ok=False)
        debug_msgprint(
            f'eBay order already exists: {ebay_user_id} : {ebay_order_id}',
            print_func)
        changes.append({"ebay_change": "eBay order already exists",
                        "ebay_user_id": ebay_user_id,
                        "customer_name": cust_fields["customer_name"],
                        "customer": cust_fields["name"],
                        "address": order_fields['address'],
                        "ebay_order": order_fields["name"]})

    # Commit changes to database
    if updated_db:
        frappe.db.commit()

    return None


def create_sales_invoice(order_dict, order, listing_site, purchase_site,
                         trans_by_order, changes, print_func):
    """
    Create a Sales Invoice from the eBay order, unless the order is not
    paid or already has a Sales Invoice.

    order_dict - the eBay Order dictionary from extract_order_info, which
        names the Customer, the registration (billing) Address if the buyer
        has one, the shipping Address and, if the order is shipped to an
        eBay hub, the final destination Address; the order's country (for
        taxes, income accounts and territory) is then that of the final
        destination.
    order - a single order entry from the eBay Fulfillment API.
    listing_site - the eBay site the order's items were listed on.
    purchase_site - the eBay site the order's items were bought on.
    trans_by_order - eBay Finances API transactions, by eBay order ID.
    changes - a sync log list to append to.
    print_func - the function to print debug messages with.

    Returns None.
    """
    updated_db = False

    # Don't create SINV from incomplete order
    if order['order_payment_status'] in ('FAILED', 'PENDING'):
        return

    ebay_order_id = order_dict['ebay_order_id']
    ebay_user_id = order_dict['ebay_user_id']
    db_cust_name = order_dict['customer']
    db_address_name = order_dict['address']
    db_final_destination_name = order_dict['final_destination_address']
    db_registration_name = order_dict['registration_address']

    # Get from existing linked sales invoice
    sinv_fields = db_get_ebay_doc(
        "Sales Invoice", ebay_order_id, fields=["name"],
        log=changes, none_ok=True)

    if sinv_fields is None:
        # Check for legacy order ID linked sales invoice
        if legacy_order_id := order_dict.get('legacy_order_id'):
            sinv_fields = db_get_ebay_doc(
                'Sales Invoice', legacy_order_id, fields=['name'],
                log=changes, none_ok=True)

    if sinv_fields is not None:
        # Linked sales invoice exists
        debug_msgprint(
            'Sales Invoice already exists: '
            + f'{ebay_user_id} : {sinv_fields["name"]}', print_func)
        changes.append({"ebay_change": "Sales Invoice already exists",
                        "ebay_user_id": ebay_user_id,
                        "customer_name": order_dict['customer_name'],
                        "customer": db_cust_name,
                        "address": order_dict['address'],
                        "ebay_order": order_dict['name']})
        return

    # No linked sales invoice - check for old unlinked sales invoice
    test_title = db_cust_name + "-" + ebay_order_id
    query = frappe.get_all("Sales Invoice", filters={"title": test_title})
    if len(query) > 1:
        raise ErpnextEbaySyncError(
            f"Multiple Sales Invoices with title {test_title}!")
    if len(query) == 1:
        # Old sales invoice without link - don't interfere
        debug_msgprint(
            f'Old Sales Invoice exists: {ebay_user_id} : {query[0]["name"]}',
            print_func)
        changes.append({"ebay_change": "Old Sales Invoice exists",
                        "ebay_user_id": ebay_user_id,
                        "customer_name": order_dict['customer_name'],
                        "customer": db_cust_name,
                        "address": order_dict['address'],
                        "ebay_order": order_dict['name']})
        return

    # Create a sales invoice

    # eBay date format: YYYY-MM-DDTHH:MM:SS.SSSZ
    posting_date = datetime.datetime.strptime(
        order['creation_date'][:-1] + 'UTC', '%Y-%m-%dT%H:%M:%S.%f%Z')

    # Get Buyer Checkout Message, if any
    buyer_checkout_message = order['buyer_checkout_notes']
    if buyer_checkout_message:
        buyer_checkout_message = html.escape(buyer_checkout_message,
                                             quote=False)

    # Find the VAT rate, for the country the order is finally delivered to
    country_address = db_final_destination_name or db_address_name
    country = frappe.db.get_value('Address', country_address, 'country')
    if country is None:
        raise ErpnextEbaySyncError(
            f'No country for this order for user {ebay_user_id}!')
    (
        income_account, ship_income_account, tax_income_account
    ) = determine_income_accounts(country)
    territory = determine_territory(country)
    vat_rate = get_vat_rates()[income_account]
    vat_percent = vat_rate * 100

    # With eBay Managed Payments, only get paid in 'home' currency
    # Need to deal with conversions if paid in foreign currency so that fees
    # (when added later as PINV) will match
    default_currency = get_default_currency()
    price_total = order['pricing_summary']['total']
    currency = price_total['converted_from_currency'] or price_total['currency']
    payments_summary = order['payment_summary']['payments']
    if len(payments_summary) != 1:
        raise ErpnextEbaySyncError(
            f'Order {ebay_order_id} has number of payments != 1!')
    if payments_summary[0]['amount']['currency'] != default_currency:
        raise ErpnextEbaySyncError(
            f'Order {ebay_order_id} has wrong home currency!')
    # total_price INCLUDES Collect and Remit Taxes
    total_price = (
        float(price_total['converted_from_value'] or price_total['value'])
    )

    # Test for CASH_ON_PICKUP order
    cash_on_pickup = payments_summary[0]['payment_method'] == 'CASH_ON_PICKUP'

    # Get the basic details of payouts and item fees
    if cash_on_pickup:

        # Deal with separate fixed and final value fees,
        # and no sale transaction
        transactions_fee = [
            t for t in trans_by_order.get(ebay_order_id, [])
            if t.get('fee_type') == 'FINAL_VALUE_FEE'
        ]
        transactions_fixed = [
            t for t in trans_by_order.get(ebay_order_id, [])
            if t.get('fee_type') == 'FINAL_VALUE_FEE_FIXED_PER_ORDER'
        ]
        if not (transactions_fee and transactions_fixed):
            raise ErpnextEbaySyncError(
                'Could not find transaction matching eBay '
                + f'order {ebay_order_id}!')
        elif len(transactions_fee) > 1:
            raise ErpnextEbaySyncError(
                'Multiple final value fee transactions matching '
                + f'eBay order {ebay_order_id}!')
        elif len(transactions_fixed) > 1:
            raise ErpnextEbaySyncError(
                'Multiple fixed fee transactions matching '
                + f'eBay order {ebay_order_id}!')
        t_amount_fee = transactions_fee[0]['amount']
        t_amount_fixed = transactions_fixed[0]['amount']
        if t_amount_fee['currency'] != default_currency:
            raise ErpnextEbaySyncError(
                f'eBay order {ebay_order_id} non-default fee currency!')
        if t_amount_fixed['currency'] != default_currency:
            raise ErpnextEbaySyncError(
                f'eBay order {ebay_order_id} non-default fixed fee currency!')
        base_fee = float(t_amount_fee['value'])
        base_fixed_fee = float(t_amount_fixed['value'])
        fee_amount = 0.0  # No fee as part of SINV
        p_amount = payments_summary[0]['amount']
        payout_amount = float(
            p_amount['converted_from_value'] or p_amount['value']
        )
        base_payout_amount = float(p_amount['value'])
        conversion_rate = base_payout_amount / payout_amount

        # Divide fees amongst items
        item_value_dict = {
            li['line_item_id']: float(li['line_item_cost']['value'])
            for li in order['line_items']
        }
        base_item_fee_dict = divide_rounded(item_value_dict, base_fee)
        base_fixed_fee_dict = divide_rounded(item_value_dict, base_fixed_fee)
        item_fee_dict = divide_rounded(
            item_value_dict, base_fee / conversion_rate)
        fixed_fee_dict = divide_rounded(
            item_value_dict, base_fixed_fee / conversion_rate)

    else:

        # Get the sale transaction, and get fees from that
        transactions = [
            t for t in trans_by_order.get(ebay_order_id, [])
            if t['transaction_type'] == 'SALE'
        ]
        if not transactions:
            raise ErpnextEbaySyncError(
                f"Could not find transaction matching eBay order {ebay_order_id}!")
        elif len(transactions) > 1:
            raise ErpnextEbaySyncError(
                f"Multiple transactions matching eBay order {ebay_order_id}!")
        transaction = transactions[0]
        t_amount_dict = transaction['amount']

        # Get payout amounts
        if t_amount_dict['currency'] != default_currency:
            raise ErpnextEbaySyncError(
                f'eBay order {ebay_order_id} has payout not in {default_currency}!')
        # Amount of payout in foreign and home currency
        payout_amount = float(
            t_amount_dict['converted_from_value'] or t_amount_dict['value']
        )
        # Total fees (in seller currency)
        # Occasionally there are no fees on the accompanying transaction
        if transaction['total_fee_amount']:
            fee_amount = float(transaction['total_fee_amount']['value'])
        else:
            fee_amount = 0.0
        # Currency payout was converted from, or None if using home currency
        t_currency = t_amount_dict['converted_from_currency']
        if t_currency:
            # Transaction in non-home currency
            if t_currency != currency:
                raise ErpnextEbaySyncError(
                    f'eBay order {ebay_order_id} has inconsistent currencies!')
            ebay_exchange_rate = float(t_amount_dict['exchange_rate'])
            # Calculate fee amount as it will be calculated later (using eBay
            # exchange rate)
            fee_amount_home_currency = flt(
                ebay_exchange_rate * float(fee_amount), 2
            )
        else:
            # Transaction in home currency; no conversion needed
            fee_amount_home_currency = fee_amount
            conversion_rate = 1.0
        # Calculate relevant payment amount in local currency so everything
        # will add up later. This is the payout amount PLUS the fees in home
        # currency.
        payment_amount_home_currency = (
            float(t_amount_dict['value']) + fee_amount_home_currency
        )
        if t_currency:
            # Calculate the conversion rate that gets from the payment amount
            # in foreign currency to the payment amount in home currency (not
            # necessarily exactly the eBay rate). This is so when we later
            # deduct the fees based on the foreign fees and eBay exchange rate,
            # we don't lose anything due to rounding error.
            # We need to make sure the exchange rate works in both directions
            # for the rounded totals.
            payment_amount = payout_amount + fee_amount
            conversion_rate = get_magic_exchange_rate(
                ebay_exchange_rate, payment_amount_home_currency,
                payment_amount
            )
            if not conversion_rate:
                raise ErpnextEbaySyncError(
                    f'eBay order {ebay_order_id} conversion rate logic failed!')

        # Collect fees for each item
        item_fee_dict = collections.defaultdict(float)
        fixed_fee_dict = collections.defaultdict(float)
        for order_line_item in (transaction['order_line_items'] or []):
            item_id = order_line_item['line_item_id']
            for marketplace_fee in order_line_item['marketplace_fees']:
                if marketplace_fee['amount']['currency'] != currency:
                    raise ErpnextEbaySyncError(
                        f'Order {ebay_order_id} transactions in wrong currency!'
                    )
                fee = float(marketplace_fee['amount']['value'])
                item_fee_dict[item_id] += fee
                if marketplace_fee['fee_type'] == EBAY_FIXED_FEE:
                    fixed_fee_dict[item_id] += fee

        # Convert eBay fees if required, ensuring they add up
        if conversion_rate == 1.0:
            base_item_fee_dict = item_fee_dict
            base_fixed_fee_dict = fixed_fee_dict
        else:
            base_item_fee_dict = divide_rounded(
                item_fee_dict, fee_amount_home_currency)
            base_fixed_fee_dict = {
                k: flt(v * ebay_exchange_rate, 2)
                for k, v in fixed_fee_dict.items()
            }

    # Loop over line items
    sum_vat = 0.0
    sum_line_items = 0.0
    shipping_cost = 0.0
    # Shipping deadlines
    max_delivery_dts = []
    ship_by_dts = []
    # eBay Collect and Remit taxes
    car_references = collections.defaultdict(set)
    car_by_type = collections.defaultdict(float)

    sku_list = []
    sinv_items = []
    for line_item in order['line_items']:
        line_item_id = line_item['line_item_id']
        item_car_total = 0.0
        item_car_reference = None
        # Only allow valid SKU
        sku = line_item['sku']
        if not sku:
            debug_msgprint(
                f'Order {ebay_order_id} failed: Item without SKU', print_func
            )
            sync_error(changes, 'An item did not have an SKU',
                       ebay_user_id, customer_name=db_cust_name)
            raise ErpnextEbaySyncError(
                f'An item did not have an SKU for user {ebay_user_id}')
        if not frappe.db.exists('Item', sku):
            debug_msgprint('Item not found?', print_func)
            raise ErpnextEbaySyncError(
                f'Item {sku} not found for user {ebay_user_id}')
        sku_list.append(sku)

        # Get qty and description
        qty = line_item['quantity']
        description = frappe.get_value('Item', sku, 'description')
        if not frappe.utils.strip_html(description or '').strip():
            description = '(no item description)'

        # Delivery costs in buyer currency
        delivery_cost = line_item['delivery_cost']
        shipping_dict = delivery_cost['shipping_cost']
        # Import charges and shipping intermediation fees are not supported,
        # but may be supplied with a zero amount
        for charge_key in ('import_charges', 'shipping_intermediation_fee'):
            charge_dict = delivery_cost.get(charge_key) or {}
            charge_amount = float(
                charge_dict.get('converted_from_value')
                or charge_dict.get('value')
                or 0
            )
            if charge_amount:
                raise NotImplementedError(charge_key)
        li_shipping_cost = float(
            shipping_dict['converted_from_value'] or shipping_dict['value']
        )
        shipping_cost += li_shipping_cost

        # Check for unhandled taxes
        for tax_item in line_item['taxes'] or []:
            tax_type = tax_item['tax_type']
            if tax_type in ('STATE_SALES_TAX', 'GST', 'VAT', 'IMPORT_VAT'):
                continue  # Appear in eBay Collect and Remit section
            norwegian_vat = (
                tax_type is None
                and is_norwegian_vat(order, line_item, country)
            )
            if norwegian_vat:
                if line_item['ebay_collect_and_remit_taxes']:
                    for car_item in line_item['ebay_collect_and_remit_taxes']:
                        ebay_ref = car_item.get('ebay_reference') or {}
                        if ebay_ref.get('value') == NORWEGIAN_VOEC_REFERENCE:
                            car_item['tax_type'] = 'NOR_VAT'
                else:
                    # Special-case Norwegian VAT without CAR - build
                    # CAR reference
                    line_item['ebay_collect_and_remit_taxes'] = [{
                        'tax_type': 'NOR_VAT',
                        'amount': tax_item['amount'],
                        'ebay_reference': {
                            'name': 'VOEC NO',
                            'value': '2024926 Code:Paid'
                        }
                    }]
            elif (tax_type is None) and not float(tax_item['amount']['value']):
                # Tax amount is zero
                pass
            else:
                raise ErpnextEbaySyncError(
                    f'Order {ebay_order_id} has unhandled tax {tax_type}')

        # Check for Collect and Remit taxes
        for car_item in line_item['ebay_collect_and_remit_taxes'] or []:
            tax_type = car_item['tax_type']
            if tax_type not in (
                    'STATE_SALES_TAX', 'GST', 'VAT', 'NOR_VAT', 'IMPORT_VAT'):
                raise ErpnextEbaySyncError(
                    f'Order {ebay_order_id} has unhandled CAR tax {tax_type}')
            if tax_type == 'VAT':
                # Handle UK and EU VAT separately
                tax_type = (
                    'UK_VAT' if territory == 'United Kingdom' else 'EU_VAT'
                )
            # Check currencies
            car_currency = (
                car_item['amount']['converted_from_currency']
                or car_item['amount']['currency']
            )
            if car_currency != currency:
                raise ErpnextEbaySyncError(
                    f'Order {ebay_order_id} has inconsistent tax currencies')
            # Get tax amount
            tax_amount = float(
                car_item['amount']['converted_from_value']
                or car_item['amount']['value']
            )
            car_by_type[tax_type] += tax_amount
            item_car_total += tax_amount
            # Tax reference
            if car_item['ebay_reference']:
                if item_car_reference:
                    raise ErpnextEbaySyncError(
                        f"Order {ebay_order_id} has multiple CAR references "
                        + "on the same item!"
                    )
                item_car_reference = (
                    f"""{car_item['ebay_reference']['name']}: """
                    + f"""{car_item['ebay_reference']['value']}"""
                )
                car_references[tax_type].add(item_car_reference)

        # Check for maximum delivery date/ship by date
        if li_ff := line_item.get('line_item_fulfillment_instructions'):
            if medd := li_ff.get('max_estimated_delivery_date'):
                max_delivery_date = frappe.utils.convert_utc_to_system_timezone(
                    datetime.datetime.fromisoformat(medd.rstrip('Z'))
                ).replace(tzinfo=None)
                max_delivery_dts.append(max_delivery_date)
            if sbd := li_ff.get('ship_by_date'):
                ship_by_date = frappe.utils.convert_utc_to_system_timezone(
                    datetime.datetime.fromisoformat(sbd.rstrip('Z'))
                ).replace(tzinfo=None)
                ship_by_dts.append(ship_by_date)

        # Get price
        li_total = line_item['total']
        # Check buyer currencies match
        if ((li_total['converted_from_currency'] or li_total['currency'])
                != currency):
            raise ErpnextEbaySyncError(
                f'eBay order {ebay_order_id} has inconsistent currencies!')
        # Line item price in buyer currency (after subtracting taxes
        # and shipping)
        ebay_price = float(
            li_total['converted_from_value'] or li_total['value']
        ) - (item_car_total + li_shipping_cost)
        sum_line_items += ebay_price

        # Calculate VAT, pushing rounding error into VAT amount
        # For multi-qty items, prices are rounded on per-qty level
        inc_vat = ebay_price
        exc_vat = qty * flt(inc_vat / (qty * (1.0 + vat_rate)), 2)
        vat = inc_vat - exc_vat

        sum_vat += vat

        # Create SINV item
        sinv_items.append({
            "item_code": sku,
            "description": description,
            "warehouse": get_warehouse(),
            "qty": qty,
            "rate": exc_vat / qty,
            "ebay_final_value_fee": item_fee_dict.get(line_item_id, 0.0),
            "base_ebay_final_value_fee":
                base_item_fee_dict.get(line_item_id, 0.0),
            "ebay_fixed_fee": fixed_fee_dict.get(line_item_id, 0.0),
            "base_ebay_fixed_fee":
                base_fixed_fee_dict.get(line_item_id, 0.0),
            "ebay_collect_and_remit": item_car_total,
            "ebay_collect_and_remit_reference": item_car_reference or '',
            "ebay_order_line_item_id": line_item_id,
            "ebay_item_id": line_item['legacy_item_id'],
            "valuation_rate": 0.0,
            "income_account": income_account,
            "expense_account": f"Cost of Goods Sold - {get_company_acronym()}"
        })

    # Total of all eBay Collect and Remit taxes
    total_collect_and_remit = sum(car_by_type.values())
    # Total amount for payout before deduction of fees
    payout_subtotal = round(total_price - total_collect_and_remit, 2)

    # Add a single line item for shipping services
    if shipping_cost > 0.0001:

        inc_vat = shipping_cost
        exc_vat = flt(inc_vat / (1.0 + vat_rate), 2)
        vat = inc_vat - exc_vat

        sum_vat += vat
        sum_line_items += inc_vat

        sinv_items.append({
            "item_code": SHIPPING_ITEM,
            "description": "Shipping costs (from eBay)",
            "warehouse": get_warehouse(),
            "qty": 1.0,
            "rate": exc_vat,
            "valuation_rate": 0.0,
            "income_account": ship_income_account,
            "expense_account": f"Cost of Goods Sold - {get_company_acronym()}"
        })

    sum_line_items = round(sum_line_items, 2)

    # Check line item prices add up as expected (excluding Collect and Remit)
    if sum_line_items != payout_subtotal:
        raise ErpnextEbaySyncError(
            f'Order {ebay_order_id} inconsistent amounts!'
        )

    # Check payout_subtotal - fees = payout_amount
    if round(payout_subtotal - fee_amount, 2) != payout_amount:
        raise ErpnextEbaySyncError(
            f"Order {ebay_order_id} payments don't add up!")

    collect_and_remit_details = []
    for tax_type, tax_amount in car_by_type.items():
        # Add details for each eBay Collect and Remit type
        tax_desc = TAX_DESCRIPTION[tax_type]
        amt = frappe.utils.fmt_money(tax_amount, currency=currency)
        if car_references[tax_type]:
            # This tax has a reference
            if len(car_references[tax_type]) != 1:
                raise ErpnextEbaySyncError(
                    f'Order {ebay_order_id} non-single {tax_type} reference!')
            car_ref, = car_references[tax_type]
            collect_and_remit_details.append(
                f"""<li>{tax_desc} <strong>{amt}</strong><br>{car_ref}</li>"""
            )
        else:
            # This tax has no references
            collect_and_remit_details.append(
                f"""<li>{tax_desc} <strong>{amt}</strong></li>"""
            )
    if collect_and_remit_details:
        collect_and_remit_details = (
            '<ul>' + '\n'.join(collect_and_remit_details) + '</ul>'
        )

    # Taxes are a single line item not each transaction
    if DEDUCT_UK_VAT:
        # If eBay have already deducted UK VAT then no more is payable
        sum_vat -= car_by_type['UK_VAT']
    taxes = []
    if vat_rate > 0.00001:
        taxes.append({
            "charge_type": "Actual",
            "description": f"VAT {vat_percent}%",
            "account_head": f"VAT - {get_company_acronym()}",
            "rate": vat_percent,
            "tax_amount": sum_vat
        })

    # All payments made by eBay Managed Payments
    # eBay Managed Payments (with/without eBay gift card)
    # Add amount as it has been paid
    # Always use default currency
    ebay_payment_account = f'eBay Managed {default_currency}'
    if not frappe.db.exists('Mode of Payment', ebay_payment_account):
        raise ErpnextEbaySyncError(
            f'Mode of Payment "{ebay_payment_account}" does not exist!')
    sinv_payments = []
    submit_on_pay = False
    if cash_on_pickup:
        # Don't create payments, or submit, for Cash On Pickup
        pass
    elif payout_subtotal > 0.0:
        sinv_payments.append({
            "mode_of_payment": ebay_payment_account,
            "default": True,
            "amount": payout_subtotal}
        )
        submit_on_pay = True

    customer_name = order_dict['customer_name']
    cust_email = frappe.get_value('Address', db_address_name, 'email_id')

    if cash_on_pickup:
        title = f"""eBay COD: {customer_name} [{', '.join(sku_list)}]"""
    else:
        title = f"""eBay: {customer_name} [{', '.join(sku_list)}]"""

    sinv_dict = {
        "doctype": "Sales Invoice",
        "naming_series": "SINV-",
        "pos_profile": f"eBay {currency}",
        "title": title,
        "customer": db_cust_name,
        "territory": territory,
        "customer_address": db_registration_name,
        "shipping_address_name": db_address_name,
        "final_destination_address_name": db_final_destination_name,
        "ebay_order_id": ebay_order_id,
        "ebay_site_id": listing_site,
        "ebay_purchase_site_id": purchase_site,
        "buyer_message": buyer_checkout_message,
        "ebay_collect_and_remit": total_collect_and_remit or None,
        "collect_and_remit_details": collect_and_remit_details or None,
        "ebay_max_estimated_delivery_date": min(max_delivery_dts or [None]),
        "ebay_ship_by_date": min(ship_by_dts or [None]),
        "contact_email": cust_email,
        "posting_date": posting_date.date(),
        "posting_time": posting_date.time(),
        "due_date": posting_date,
        "set_posting_time": True,
        "currency": currency,
        "conversion_rate": conversion_rate,
        "ignore_pricing_rule": True,
        "apply_discount_on": "Net Total",
        "status": "Draft",
        "update_stock": True,
        "is_pos": True,
        "taxes": taxes,
        "payments": sinv_payments,
        "items": sinv_items
    }

    sinv = frappe.get_doc(sinv_dict)
    sinv.run_method('erpnext_ebay_before_insert')
    sinv.insert()
    sinv.run_method('erpnext_ebay_after_insert')

    if sinv.outstanding_amount:
        debug_msgprint(
            f'Sales Invoice: {sinv.name} has an outstanding amount!',
            print_func)
    elif submit_on_pay:
        # This is an order which adds up and has an approved payment method
        # Submit immediately
        sinv.submit()

    debug_msgprint(f'Adding Sales Invoice: {ebay_user_id} : {sinv.name}',
                   print_func)
    changes.append({"ebay_change": "Adding Sales Invoice",
                    "ebay_user_id": ebay_user_id,
                    "customer_name": customer_name,
                    "customer": db_cust_name,
                    "address": db_address_name,
                    "ebay_order": ebay_order_id})

    # Commit changes to database
    frappe.db.commit()

    return


def create_return_sales_invoice(order_dict, order, trans_by_order, changes,
                                print_func=None):
    """
    If the order has been refunded, Create a Sales Invoice return from
    the eBay order.
    """

    # Check there is a refund.
    if order['order_payment_status'] not in ('FULLY_REFUNDED',
                                             'PARTIALLY_REFUNDED'):
        # If no refund, return now.
        return

    ebay_user_id = order_dict['ebay_user_id']
    ebay_order_id = order_dict['ebay_order_id']
    customer = order_dict['customer']
    customer_name = order_dict['customer_name']
    cancelled_names = []
    ebay_paid_refund = False

    # If eBay refunds eBay-collected tax (e.g. VAT) you can end up
    # PARTIALLY_REFUNDED but with no refund information
    if not order['payment_summary']['refunds']:
        if order['order_payment_status'] != 'FULLY_REFUNDED':
            frappe.throw(
                f'Order {ebay_order_id} is partially refunded, but has '
                + 'no refund information - is this an eBay-paid tax refund?',
                exc=ErpnextEbaySyncError
            )
        # A FULLY_REFUNDED order with no refund information and no
        # refund or dispute transactions was refunded by eBay itself
        refund_transactions = [
            t for t in trans_by_order.get(ebay_order_id, [])
            if t['transaction_type'] in ('REFUND', 'DISPUTE')
        ]
        if refund_transactions:
            frappe.throw(f'Order {ebay_order_id} missing refund info?',
                         exc=ErpnextEbaySyncError)
        debug_msgprint(
            f'Order {ebay_order_id} is fully refunded, but has no refund '
            + 'information or transactions - refund paid by eBay',
            print_func
        )
        ebay_paid_refund = True
        # Single placeholder refund for the zero-value return
        order['payment_summary']['refunds'] = [{
            'refund_id': 'EBAY-PAID-REFUND',
            'refund_reference_id': None,
            'refund_status': 'REFUNDED',
            'refund_date': order['last_modified_date'],
            'amount': None
        }]

    # Find the existing Sales Invoice, and its latest amendment.
    sinv_fields = db_get_ebay_doc(
        'Sales Invoice', ebay_order_id, fields=['name', 'docstatus'],
        log=changes, none_ok=True)
    if sinv_fields is None:
        # No SINV, so don't create refund
        return
    while sinv_fields.docstatus != 1:
        if sinv_fields.docstatus == 0:
            # Don't create refund from non-submitted SINV
            return
        cancelled_names.append(sinv_fields.name)
        search = frappe.get_all(
            'Sales Invoice',
            fields=['name', 'docstatus'],
            filters={'amended_from': sinv_fields.name}
        )
        if not search:
            # No amended document
            return
        elif len(search) > 1:
            raise ValueError(f'Multiple amended documents! {sinv_fields.name}')
        sinv_fields = search[0]
    # sinv_fields is now the final SINV
    sinv_name = sinv_fields.name

    # Check for a return to any of the cancelled documents
    for cancelled_name in cancelled_names:
        return_sinvs = frappe.get_all(
            'Sales Invoice',
            fields=['name'],
            filters={'return_against': cancelled_name, 'docstatus': ['!=', 2]}
        )
        if return_sinvs:
            return_names = ', '.join([x.name for x in return_sinvs])
            raise ValueError(
                f'Cancelled {cancelled_name} has return(s) {return_names}!')

    # Need to create return SINV - gather info and run checks
    # Filter out refunds with refund_state not 'REFUNDED'
    refunds = [
        x for x in order['payment_summary']['refunds']
        if x.get('refund_status') == 'REFUNDED'
    ]
    n_refunds = len(refunds)
    if n_refunds > 1:
        debug_msgprint(f'Order {ebay_order_id} has multiple refunds!',
                       print_func)

    # Construct refund IDs for linking payment_summary refunds with line
    # item refunds, if required.
    # Line item refunds are matched on refund_reference_id if present, or
    # else on refund_date (the amounts cannot be compared, as payment refunds
    # are in the seller currency and net of fee credits). Matching is
    # one-to-one: a refund_date shared by more than one payment refund or
    # line item refund is not used.
    all_li_refunds = [
        li_r for li in order['line_items'] for li_r in (li['refunds'] or [])
    ]
    payment_date_counts = collections.Counter(
        x['refund_date'] for x in refunds
    )
    unmatched_payment_refunds = []
    for refund in refunds:
        if refund['refund_id']:
            continue
        # No refund ID for this entry; construct one
        refund['refund_id'] = f'RANDOM-{frappe.utils.random_string(16)}'
        # Find matching line item refund
        candidates = [x for x in all_li_refunds if not x['refund_id']]
        matches = [
            x for x in candidates
            if refund['refund_reference_id']
            and x['refund_reference_id'] == refund['refund_reference_id']
        ]
        if not matches and payment_date_counts[refund['refund_date']] == 1:
            matches = [
                x for x in candidates
                if x['refund_date'] == refund['refund_date']
            ]
        if len(matches) == 1:
            matches[0]['refund_id'] = refund['refund_id']
        else:
            unmatched_payment_refunds.append(refund)
    unmatched_li_refunds = [x for x in all_li_refunds if not x['refund_id']]

    # Check for unmatched refund IDs; match if one each
    if len(unmatched_payment_refunds) == 1 and len(unmatched_li_refunds) == 1:
        # If we have one unmatched payment and line item refund, assume they
        # should match
        li_r = unmatched_li_refunds[0]
        p_r = unmatched_payment_refunds[0]
        li_r['refund_id'] = p_r['refund_id']
    elif n_refunds == 1 and order['order_payment_status'] == 'FULLY_REFUNDED':
        # Not an issue for a full refund
        pass
    elif unmatched_payment_refunds or unmatched_li_refunds:
        frappe.throw(f'Order {ebay_order_id} has unmatchable refunds',
                     exc=ErpnextEbaySyncError)

    # Check for unique refund_ids
    refund_ids = {x['refund_id'] for x in refunds}
    if len(refund_ids) != n_refunds:
        frappe.throw(f'Order {ebay_order_id} has refunds with same refund_id',
                     exc=ErpnextEbaySyncError)

    # Check for return from the final SINV
    sinv_ret = frappe.get_all(
        'Sales Invoice',
        fields=['name', 'ebay_refund_reference_id'],
        filters={'return_against': sinv_name, 'docstatus': ['!=', 2]}
    )
    if len(sinv_ret) >= n_refunds:
        # Have already got sufficient refunds
        return
    existing_refund_ids = {
        x.ebay_refund_reference_id for x in sinv_ret
        if x.ebay_refund_reference_id
    }

    # Filter out refunds which already have SINVs
    refunds = [
        x for x in refunds
        if x.get('refund_reference_id', None) not in existing_refund_ids
    ]

    # Prepare to create refunds
    default_currency = get_default_currency()
    ebay_payment_account = f'eBay Managed {default_currency}'
    sinv_doc = frappe.get_doc('Sales Invoice', sinv_name)

    for refund in refunds:
        order_payment_status = order['order_payment_status']
        refund_id = refund['refund_id']
        # Loop over each refund
        posting_date = datetime.datetime.strptime(
            refund['refund_date'][:-1] + 'UTC', '%Y-%m-%dT%H:%M:%S.%f%Z')
        if (not ebay_paid_refund
                and refund['amount']['currency'] != default_currency):
            raise ValueError('Unexpected base refund currency!')

        # Create a return Sales Invoice for the relevant quantities and amount.
        return_doc = make_return_doc("Sales Invoice", sinv_name)
        return_doc.ebay_refund_reference_id = refund.get('refund_reference_id')
        return_doc.update_stock = False
        return_doc.posting_date = posting_date.date()
        return_doc.posting_time = posting_date.time()
        return_doc.due_date = posting_date
        return_doc.set_posting_time = True

        if len(return_doc.payments) != 1:
            raise ValueError('Wrong number of payments!')
        if return_doc.payments[0].mode_of_payment != ebay_payment_account:
            raise ValueError('Wrong mode of payment!')

        if ebay_paid_refund:
            # Refund paid by eBay; keep the returned items but at zero value
            refund_type_str = 'Full'
            base_refund_total = 0.0
            for item in return_doc.items:
                item.rate = 0.0
                item.price_list_rate = 0.0
                item.discount_percentage = 0.0
                item.discount_amount = 0.0
            for tax in return_doc.taxes:
                if tax.charge_type == 'Actual':
                    tax.tax_amount = 0.0
            return_doc.payments[0].amount = 0.0
        elif (order_payment_status == 'FULLY_REFUNDED') and (n_refunds == 1):
            # Fully refunded; just use total from refund SINV
            refund_type_str = 'Full'
            base_refund_total = return_doc.base_grand_total
        else:
            # Partially refunded only, or fully refunded via multiple refunds
            # Adjust quantities and rates on return
            refund_type_str = 'Partial'
            exc_rate = return_doc.conversion_rate

            # Identify shipping item on return_doc
            items_by_item_code = {x.item_code: x for x in return_doc.items}
            ship_item = items_by_item_code.get(SHIPPING_ITEM, None)

            # Refund amount from line items
            refund_skus = {}
            if ship_item:
                refund_skus[SHIPPING_ITEM] = 0.0
            non_refund_skus = []
            refund_total = 0.0
            for li in order['line_items']:
                # Get the refund for each SKU, and the total
                li_refunds = [
                    x for x in (li['refunds'] or [])
                    if x['refund_id'] == refund_id
                ]
                if len(li_refunds) > 1:
                    frappe.throw(
                        f'Order {ebay_order_id} has line items refunds '
                        + 'with same refund_id',
                        exc=ErpnextEbaySyncError)
                if li_refunds:
                    refund_value = float(li_refunds[0]['amount']['value'])
                    if ship_item:
                        li_ship = float(
                            li['delivery_cost']['shipping_cost']['value']
                        )
                        # Line item refunds exclude Collect and Remit taxes
                        li_car = sum(
                            float(x['amount']['value'])
                            for x in li['ebay_collect_and_remit_taxes'] or []
                        )
                        li_total = float(li['total']['value']) - li_car
                        li_ship_refund = refund_value * li_ship / li_total
                        refund_skus[SHIPPING_ITEM] += li_ship_refund
                    else:
                        li_ship_refund = 0.0
                    refund_skus[li['sku']] = refund_value - li_ship_refund
                else:
                    refund_value = 0.0
                    non_refund_skus.append(li['sku'])
                refund_total += refund_value

            # Refund amount (after fee credits) from payments section
            refund_payment_amount = refund['amount']
            refund_payment = float(
                refund_payment_amount['converted_from_value']
                or refund_payment_amount['value'])
            base_refund_payment = float(refund_payment_amount['value'])

            # Fee credits are the difference between the refund amounts and
            # the refund payment (which we do not consider further here)
            fee_credit = refund_total - refund_payment
            base_fee_credit = flt(fee_credit * exc_rate, 2)

            base_refund_total = round(base_refund_payment + base_fee_credit, 2)

            # Calculate an exchange rate that works
            return_doc.conversion_rate = get_magic_exchange_rate(
                exc_rate, base_refund_total, refund_total)

            # Adjust payment
            return_doc.payments[0].amount = -refund_total

            # Calculate taxes
            tax = (sinv_doc.taxes or [None])[0]

            if not sinv_doc.taxes:
                tax_rate = 0
            elif len(sinv_doc.taxes) != 1:
                frappe.throw(f'Sales invoice {sinv_name} has multiple '
                             + 'tax entries!',
                             exc=ErpnextEbaySyncError)
            elif tax.included_in_print_rate:
                frappe.throw(f'Sales invoice {sinv_name} has inclusive tax',
                             exc=ErpnextEbaySyncError)
            elif tax.charge_type != 'Actual':
                frappe.throw(f'Sales invoice {sinv_name} has calculated tax',
                             exc=ErpnextEbaySyncError)
            else:
                # Need to adjust actual taxes
                tax_rate = round(tax.total / (tax.total - tax.tax_amount), 3)

            # Calculate tax amount and adjust taxes
            if tax_rate:
                tax_amount = flt(refund_total - (refund_total / tax_rate), 2)
                ex_tax_refund = round(refund_total - tax_amount, 2)
                ret_tax = return_doc.taxes[0]
                ret_tax.charge_type = 'Actual'
                ret_tax.total = -refund_total
                ret_tax.tax_amount = -tax_amount
                # Adjust refund_skus
                tax_frac = ex_tax_refund / refund_total
                for sku in refund_skus:
                    refund_skus[sku] *= tax_frac
            else:
                ex_tax_refund = refund_total

            # Get return items in quantity order
            return_items = []
            for it in return_doc.items:
                if it.item_code in non_refund_skus:
                    # No refund for this item
                    it.qty = 0
                    it.rate = 0.0
                else:
                    # Add item
                    it.qty = it.qty or -1  # Must have a qty for the refund
                    return_items.append(it)
            return_items.sort(key=operator.attrgetter('qty'), reverse=True)

            # Allocate refunds to items
            original_rates = [x.rate for x in return_items]
            for i, item in enumerate(return_items):
                # Ensures the refund is not more than the original price
                item.rate = min(
                    flt(item.amount / item.qty, 2),
                    flt(-refund_skus[item.item_code] / item.qty, 2)
                )
                item.amount = item.rate * item.qty
            refund_remainder = (
                ex_tax_refund
                - sum(-x.amount for x in return_items)
            )

            for i, item in enumerate(return_items):
                if abs(refund_remainder) < 0.005:
                    # Done
                    refund_remainder = 0
                    break
                if refund_remainder > 0:
                    # Must add more refund to item
                    possible_refund = (
                        flt(original_rates[i] - item.rate, 2) * -item.qty
                    )
                    amount_change = min(refund_remainder, possible_refund)
                else:
                    # Must remove refund (all quantities negative)
                    # max() returns value closer to zero here
                    amount_change = max(refund_remainder, item.amount)
                # Ensures the refund is not more than the original price
                item.rate = min(
                    original_rates[i],
                    flt((item.amount - amount_change) / item.qty, 2)
                )
                item.amount = item.rate * item.qty

                refund_remainder = (
                    ex_tax_refund
                    - sum(-x.amount for x in return_items)
                )

            if refund_remainder:
                raise ErpnextEbaySyncError(
                    'Refund allocation algorithm insufficiently '
                    + f'clever: {ebay_order_id}')

            # Delete items that have zero value or qty
            return_doc.items[:] = [
                x for x in return_doc.items if (x.rate and x.qty)
            ]
            refund_sum = sum(round(x.amount, 2) for x in return_doc.items)
            if abs(refund_sum - -ex_tax_refund) > 0.0001:
                raise ErpnextEbaySyncError('Problem calculating refund rates!')

        for item in return_doc.items:
            item.margin_type = None

        refund_label = (
            'Refund (eBay paid refund)' if ebay_paid_refund else 'Refund')
        return_doc.title = (
            f"""eBay {refund_type_str} {refund_label}: {customer_name}""")
        return_doc.run_method('erpnext_ebay_before_insert')
        old_conversion_rate = sinv_doc.conversion_rate
        exc_changed = old_conversion_rate != return_doc.conversion_rate
        if exc_changed:
            # Do a bad thing
            frappe.db.set_value(
                'Sales Invoice', sinv_doc.name, 'conversion_rate',
                return_doc.conversion_rate, update_modified=False)
            # Avoid rounding meaning the exchange rate check is still triggered
            return_doc.conversion_rate = sinv_doc.db_get('conversion_rate')
        return_doc.insert()
        if exc_changed:
            # Fix the bad thing
            frappe.db.set_value(
                'Sales Invoice', sinv_doc.name, 'conversion_rate',
                old_conversion_rate, update_modified=False)

        return_doc.run_method('erpnext_ebay_after_insert')
        # return_doc.submit()

        if CREATE_WARRANTY_CLAIMS:
            # Create a Warranty Claim for the refund, if one does not exist.
            wc_doc = frappe.get_doc({
                'doctype': 'Warranty Claim',
                'status': 'Open',
                'complaint_date': return_doc.posting_date,
                'customer': customer,
                'customer_name': customer_name
            })
            sinv_url = frappe.utils.get_url_to_form(
                'Sales Invoice', sinv_doc.name)
            ret_url = frappe.utils.get_url_to_form(
                'Sales Invoice', return_doc.name)
            sinv_name_html = frappe.utils.escape_html(sinv_doc.name)
            ret_name_html = frappe.utils.escape_html(return_doc.name)
            refund_html = frappe.utils.escape_html(
                frappe.utils.fmt_money(base_refund_total,
                                       currency=default_currency)
            )
            if return_doc.currency == default_currency:
                refund_currency_html = ''
            else:
                cur_str = frappe.utils.fmt_money(return_doc.paid_amount,
                                                 currency=return_doc.currency)
                refund_currency_html = frappe.utils.escape_html(
                    f' ({cur_str})')

            if ebay_paid_refund:
                refund_paid_html = """<p>This refund was paid by eBay;
                    no refund has been taken from the seller.</p>"""
            else:
                refund_paid_html = ''
            wc_doc.complaint = f"""
                <p>eBay {refund_type_str} {refund_label}</p>
                <p>SINV <a href="{sinv_url}">{sinv_name_html}</a>;
                    Return SINV <a href="{ret_url}">{ret_name_html}</a></p>
                <p>Refund amount: {refund_html}{refund_currency_html}</p>
                {refund_paid_html}
                <p>This Warranty Claim has been auto-generated in response
                to a refund on eBay.</p>"""
            wc_doc.insert()

        debug_msgprint(
            f'Adding return Sales Invoice:'
            + f'{ebay_user_id} : {return_doc.name}',
            print_func)
        changes.append({"ebay_change": "Adding return Sales Invoice",
                        "ebay_user_id": ebay_user_id,
                        "customer_name": customer_name,
                        "customer": customer,
                        "address": order_dict['address'],
                        "ebay_order": ebay_order_id})

    # Commit changes to database
    frappe.db.commit()


def is_norwegian_vat(order, line_item, country):
    """Return whether an order line item's tax is Norwegian VAT collected
    by eBay under its VOEC registration.

    eBay marks it with a VOEC reference on the line item's eBay Collect and
    Remit taxes, or with a VOEC declaration as line 2 of the delivery
    address: the final destination address of an order shipped to an eBay
    hub, otherwise the shipping address.

    Arguments:
        order: a single order entry from the eBay Fulfillment API.
        line_item: one of the order's line items.
        country: the country the order is finally delivered to.
    """
    if country != 'Norway':
        return False

    for car_item in line_item.get('ebay_collect_and_remit_taxes') or []:
        ebay_ref = car_item.get('ebay_reference') or {}
        if ebay_ref.get('value') == NORWEGIAN_VOEC_REFERENCE:
            return True

    fulfillment = order['fulfillment_start_instructions'][0]
    delivery_address = (
        fulfillment.get('final_destination_address')
        or fulfillment['shipping_step']['ship_to']['contact_address']
    )
    return delivery_address.get('address_line2') == NORWEGIAN_VOEC_ADDRESS_LINE


def get_magic_exchange_rate(rate, home_amount, foreign_amount):
    """If we have an exchange rate, and two amounts converted by
    that exchange rate, find the 'best' exchange rate equal to or
    close to that exchange rate where conversion of those amounts,
    in both directions, gives the other value even when rounding
    to 2dp.

    NOTE - Returns None if no exchange rate can be found.
    """
    max_conversion_rate = min(
        (home_amount+0.00495) / foreign_amount,
        home_amount / (foreign_amount-0.00495)
    )
    min_conversion_rate = max(
        (home_amount-0.00495) / foreign_amount,
        home_amount / (foreign_amount+0.00495)
    )
    if max_conversion_rate < min_conversion_rate:
        return None
    if min_conversion_rate <= rate <= max_conversion_rate:
        # Supplied exchange rate is fine
        return rate
    elif min_conversion_rate > rate:
        # Supplied rate is too low; use minimum conversion rate
        return min_conversion_rate
    else:
        # Supplied rate is too high; use maximum conversion rate
        return max_conversion_rate


def determine_territory(country):
    """Determine correct UK, EU or non-EU territory for Customer."""
    if (not country) or country == 'United Kingdom':
        return 'United Kingdom'

    if country in EU_COUNTRIES:
        return 'EU'

    return 'Rest Of The World'


def determine_income_accounts(country):
    """Determine correct UK, EU or non-EU income accounts."""
    company_acronym = get_company_acronym()
    if (not country) or country == 'United Kingdom':
        return (
            f'Sales - {company_acronym}',
            f'Shipping (Sales) - {company_acronym}',
            f'Sales Tax UK - {company_acronym}'
        )

    if country in EU_COUNTRIES:
        return (
            f'Sales EU - {company_acronym}',
            f'Shipping EU (Sales) - {company_acronym}',
            f'Sales Tax EU - {company_acronym}'
        )

    return (
        f'Sales Non-EU - {company_acronym}',
        f'Shipping Non-EU (Sales) - {company_acronym}',
        f'Sales Tax Non-EU - {company_acronym}'
    )


def tidy_name(name):
    """Return a name in title case if it has more than one word, all in
    lower case or all in upper case; otherwise return it unchanged.

    Arguments:
        name: the name, or None.
    """
    if name and (name.islower() or name.isupper()) and ' ' in name:
        return name.title()
    return name


def is_ebay_evtn(address_fragment):
    """Test if the address fragment provided is an eBay VTN."""
    return address_fragment.startswith('ebay') and len(address_fragment) == 11


def strip_ebay_evtn(address_line):
    """Return an address line without an eBay VTN, which eBay may give as
    the whole line or as its last word.

    Arguments:
        address_line: the address line, or None.
    """
    if not address_line:
        return address_line
    if is_ebay_evtn(address_line):
        return ''
    if ' ' in address_line:
        start, _, last_word = address_line.rpartition(' ')
        if is_ebay_evtn(last_word):
            return start
    return address_line


def sanitize_country_code(country_code):
    """Attempt to match the input country code with a country.
    Accounts for eBay country code and Frappe country name weirdness.
    """
    if country_code is None:
        return None

    # Special quick case for UK code
    if country_code == 'GB':
        return 'United Kingdom'

    # eBay-only non-ISO codes
    if country_code in ISO_EXTRA_CODES:
        return ISO_EXTRA_CODES[country_code]

    try:
        country_name = countries.get(country_code).name
    except KeyError:
        # Country code not found
        return None

    # Translate to Frappe countries
    if country_name in ISO_COUNTRIES_TO_DB:
        country_name = ISO_COUNTRIES_TO_DB[country_name]
    return country_name


def sync_error(changes, error_message, ebay_user_id=None, customer_name=None,
               customer=None, address=None, ebay_order=None):
    """An error was encountered during synchronization.
    Log the error message to the change log.
    """
    changes.append({"ebay_change": error_message,
                    "ebay_user_id": ebay_user_id,
                    "customer_name": customer_name,
                    "customer": customer,
                    "address": address,
                    "ebay_order": ebay_order})


def db_get_ebay_doc(doctype, ebay_id, fields=None, log=None, none_ok=True,
                    ebay_id_name=None):
    """Get document with matching ebay_id from database.

    Search in the database for document with matching ebay_id_name = ebay_id.
    If fields is None, get the document and return as_dict().
    If fields is not None, return the dict of fields for that for that document.

    If more than one customer found raise an error.
    If no customers found and none_ok is False raise an error, else
    return None.
    """

    if ebay_id_name is None:
        ebay_id_name = EBAY_ID_NAMES[doctype]

    error_message = None

    if fields is None:
        fields_search = ["name"]
    else:
        fields_search = fields

    doc_queries = frappe.db.get_all(
        doctype,
        filters={ebay_id_name: ebay_id},
        fields=fields_search
    )

    if len(doc_queries) == 1:
        retval = doc_queries[0]
    elif len(doc_queries) == 0:
        if none_ok:
            retval = None
        else:
            error_message = "No {} found with matching {} = {}!".format(
                doctype, ebay_id_name, ebay_id)
    else:
        error_message = "Multiple {} found with matching {} = {}!".format(
            doctype, ebay_id_name, ebay_id)

    # Print/log error message
    if error_message is not None:
        if log is None:
            frappe.throw(error_message)
        else:
            errstring = ebay_id_name + ' : ' + ebay_id
            error_message = '{}\n{}'.format(log, error_message)
            sync_error(log, error_message, customer_name=errstring)
            raise ErpnextEbaySyncError(error_message)

    return retval
