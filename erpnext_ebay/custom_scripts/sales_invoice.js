// Extend core Sales Invoice doctype functionality

{  // Start whole-file block

async function monkey_patch_calculate_taxes_and_totals(update_paid_amount) {
    // While calculating taxes_and_totals, fudge the party account currency
    // to match the SINV currency
    if (this.frm.doctype == 'Sales Invoice' && this.frm.doc.pos_profile && this.frm.doc.pos_profile.startsWith('eBay')) {
        const old_party_account_currency = this.frm.doc.party_account_currency;
        this.frm.doc.party_account_currency = this.frm.doc.currency;
        await this._old_calculate_taxes_and_totals(update_paid_amount);
        this.frm.doc.party_account_currency = old_party_account_currency;
        this.frm.refresh_fields();
    } else {
        await this._old_calculate_taxes_and_totals(update_paid_amount);
    }
}


function monkey_patch_set_default_payment(total_amount_to_pay, update_paid_amount) {
    // This version, for eBay SINVs, accepts amount not base_amount
    if (this.frm.doctype == 'Sales Invoice' && this.frm.doc.pos_profile && this.frm.doc.pos_profile.startsWith('eBay')) {
        var me = this;
        var payment_status = true;
        if(this.frm.doc.is_pos && (update_paid_amount===undefined || update_paid_amount)) {
            $.each(this.frm.doc['payments'] || [], function(index, data) {
                if(data.default && payment_status && total_amount_to_pay > 0) {
                    let amount = flt(total_amount_to_pay, precision("amount", data));
                    frappe.model.set_value(data.doctype, data.name, "amount", amount);
                    let base_amount = flt(total_amount_to_pay * me.frm.doc.conversion_rate, precision("base_amount", data));
                    frappe.model.set_value(data.doctype, data.name, "base_amount", base_amount);
                    payment_status = false;
                } else if(me.frm.doc.paid_amount) {
                    frappe.model.set_value(data.doctype, data.name, "amount", 0.0);
                }
            });
        }
    } else {
        this._old_set_default_payment(total_amount_to_pay, update_paid_amount);
    }
}


function monkey_patch_calculate_item_values() {
    // Calculate as normal to begin
    this._old_calculate_item_values();
    if (!(this.frm.doctype == 'Sales Invoice' && this.frm.doc.pos_profile && this.frm.doc.pos_profile.startsWith('eBay'))) {
        // Only override for eBay SINVs
        return;
    }
    let me = this;
    if (this.discount_amount_applied) {
        // No calculation in this case
        return;
    }
    let amount_total = 0;
    let base_item_amount_total = 0;
    this.frm.doc.items.forEach((item, i) => {
        amount_total += item.amount;
        base_item_amount_total += item.base_amount;
    });
    if (!amount_total) {
        // Zero-value SINV
        return;
    }
    // Adjust base_rate and base_amount so totals add up correctly
    const base_amount_total = flt(
        me.frm.doc.conversion_rate * amount_total,
        precision("base_total", me.frm.doc)
    );
    if (base_amount_total == base_item_amount_total) {
        // Rounding works
        return
    }
    // Otherwise, we need to fudge things
    const base_amount_obj = me.frm.doc.items.reduce((acc, item, i) => {
        acc[i] = item.amount * me.frm.doc.conversion_rate;
        return acc;
    }, {});
    const base_amounts = erpnext_ebay.divide_rounded(
        base_amount_obj, base_amount_total,
        precision("base_total", me.frm.doc)
    );
    Object.entries(base_amounts).forEach(([i, v]) => {
        const item = me.frm.doc.items[i];
        item.base_amount = v;
        if ((!item.qty) && me.frm.doc.is_return) {
            item.base_rate = flt(-item.base_amount, precision("base_rate", item));
        } else if ((!item.qty) && me.frm.doc.is_debit_note) {
            item.base_rate = flt(item.base_amount, precision("base_rate", item));
        } else {
            item.base_rate = flt(item.base_amount / item.qty, precision("base_rate", item));
        }
        item.base_net_rate = item.base_rate
        item.base_net_amount = item.base_amount
    });
}


// When ERPNext chooses taxes by address (the tax category and the Tax Rule),
// use a Sales Invoice's final destination address, where there is one, in
// place of its shipping address. These are global ERPNext utilities, also
// used by other forms, so they are wrapped once and check the form.

function uses_final_destination(frm) {
    // Whether this form's taxes go by its final destination address
    return frm.doctype === 'Sales Invoice' && Boolean(frm.doc.final_destination_address_name);
}

if (!erpnext.utils._old_set_taxes_from_address) {
    erpnext.utils._old_set_taxes_from_address = erpnext.utils.set_taxes_from_address;
    erpnext.utils.set_taxes_from_address = function (
        frm, triggered_from_field, billing_address_field, shipping_address_field
    ) {
        if (uses_final_destination(frm) && shipping_address_field === 'shipping_address_name') {
            shipping_address_field = 'final_destination_address_name';
        }
        return erpnext.utils._old_set_taxes_from_address(
            frm, triggered_from_field, billing_address_field, shipping_address_field
        );
    };
}

if (!erpnext.utils._old_set_taxes) {
    erpnext.utils._old_set_taxes = erpnext.utils.set_taxes;
    erpnext.utils.set_taxes = function (frm, triggered_from_field) {
        if (!uses_final_destination(frm)) {
            return erpnext.utils._old_set_taxes(frm, triggered_from_field);
        }
        // set_taxes reads frm.doc.shipping_address_name itself, and builds
        // its request before returning, so the final destination address
        // is put there only while it runs
        const shipping_address = frm.doc.shipping_address_name;
        frm.doc.shipping_address_name = frm.doc.final_destination_address_name;
        try {
            return erpnext.utils._old_set_taxes(frm, triggered_from_field);
        } finally {
            frm.doc.shipping_address_name = shipping_address;
        }
    };
}


frappe.ui.form.on("Sales Invoice", {
    setup(frm) {
        // Only offer Addresses linked to the Customer, other than the
        // shipping address, as the final destination address; without a
        // Customer, point the user to it, as ERPNext's address_query does
        frm.set_query('final_destination_address_name', (doc) => {
            if (!doc.customer) {
                frm.scroll_to_field('customer');
                frappe.show_alert({
                    message: __('Please set {0} first.', [
                        __(frappe.meta.get_label(doc.doctype, 'customer', doc.name))
                    ]),
                    indicator: 'orange'
                });
            }
            return {
                query: 'erpnext_ebay.custom_classes.sales_invoice.final_destination_address_query',
                filters: {
                    link_doctype: 'Customer',
                    link_name: doc.customer || '',
                    exclude_address: doc.shipping_address_name || ''
                }
            };
        });
    },

    shipping_address_name(frm) {
        // A final destination address needs a different shipping address
        const shipping_address = frm.doc.shipping_address_name;
        const final_destination = frm.doc.final_destination_address_name;
        if (final_destination && (!shipping_address || final_destination === shipping_address)) {
            frm.set_value('final_destination_address_name', '');
        }
    },

    customer(frm) {
        // A final destination address belongs to the previous Customer
        if (frm.doc.final_destination_address_name) {
            frm.set_value('final_destination_address_name', '');
        }
    },

    final_destination_address_name(frm) {
        // The final destination address cannot be the shipping address
        const final_destination = frm.doc.final_destination_address_name;
        if (final_destination && final_destination === frm.doc.shipping_address_name) {
            frappe.show_alert({
                message: 'The final destination address cannot be the shipping address.',
                indicator: 'orange'
            });
            frm.set_value('final_destination_address_name', '');
            return;
        }
        // Fill (or clear) the final destination address text
        erpnext.utils.get_address_display(
            frm, 'final_destination_address_name', 'final_destination_address'
        );
        // Choose taxes again, as for a change of shipping address; with no
        // final destination address, they go by the shipping address
        erpnext.utils.set_taxes_from_address(
            frm, 'final_destination_address_name', 'customer_address', 'shipping_address_name'
        );
    },

    onload(frm) {
        // Monkey-patch calculate_taxes_and_totals and calculate_item_values
        // functions
        if (!frm.cscript._old_calculate_taxes_and_totals) {
            frm.cscript._old_calculate_taxes_and_totals = frm.cscript.calculate_taxes_and_totals;
        }
        frm.cscript.calculate_taxes_and_totals = monkey_patch_calculate_taxes_and_totals;
        if (!frm.cscript._old_set_default_payment) {
            frm.cscript._old_set_default_payment = frm.cscript.set_default_payment;
        }
        frm.cscript.set_default_payment = monkey_patch_set_default_payment;
        if (!frm.cscript._old_calculate_item_values) {
            frm.cscript._old_calculate_item_values = frm.cscript.calculate_item_values;
        }
        frm.cscript.calculate_item_values = monkey_patch_calculate_item_values;
    },

    // Can't remember why I did this...
    // Disabled because ERPNext's rounding is awful and manages to round
    // things to totally different numbers
    // before_save(frm) {
    //     if (frm.doc.disable_rounded_total) {
    //         frm.set_value('disable_rounded_total', false);
    //     }
    //     frm.doc.rounded_total = 0.0;
    //     frm.doc.base_rounded_total = 0.0;
    // },
    // 
    // before_submit(frm) {
    //     if (frm.doc.disable_rounded_total) {
    //         frm.set_value('disable_rounded_total', false);
    //     }
    //     frm.doc.rounded_total = 0.0;
    //     frm.doc.base_rounded_total = 0.0;
    // }
});

}  // End whole-file block
