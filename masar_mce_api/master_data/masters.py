"""Lookup of the coded master data received from MCE.

A reference to Item Group / Brand / UOM / Flavor / Country is resolved by the
ERPNext ID first, then by the MCE code. Used by every receive API (and by
tag_rules for extra Link tags such as purchase_uom or country_of_origin).
"""

import frappe

# doctype -> code field (must stay in line with masar_mce.custom.master_naming)
CODE_FIELDS = {
	"Item Group": "custom_item_group_code",
	"Brand": "custom_brand_code",
	"UOM": "custom_uom_code",
	"Flavor": "flavor_code",
	"Country": "code",
}


def find_by_code(doctype, code):
	field = CODE_FIELDS.get(doctype)
	if not field or not code:
		return None
	return frappe.db.get_value(doctype, {field: code}, "name")


def find(doctype, value):
	"""Stored ID of the record whose ID or code is value, else None."""
	if not value:
		return None
	return frappe.db.exists(doctype, value) or find_by_code(doctype, value)
