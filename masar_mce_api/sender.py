"""Outgoing APIs to the old MCE system.

All four APIs share API Settings > Sender (Base URL, Request Method, Timeout,
Headers JSON) and each has its own switch:

	Update Price (Insert POS)  POST <base>/api/agreement/insert
	                           manually created Pricing Sheet, on submit
	Item                       POST <base>/api/erp-inbound/items
	                           every Item save and rename
	Supplier (Company)         POST <base>/api/erp-inbound/companies
	                           every Supplier save and rename (a rename is a
	                           new company in MCE)
	Supplier Agreement         POST <base>/api/erp-inbound/agreements
	                           on submit and on every update after submit

Every call is saved in MCE API Log (URL, masked headers, payload, status,
response). Item / Supplier / Agreement calls never block the save: a failed
call sets custom_mce_sync_pending on the document (the form then shows that
MCE is not up to date) and the next successful send clears it. Records written
by the MCE receiving APIs are never sent back.
"""

import json

import frappe
from frappe import _
from frappe.utils import cint, flt, getdate, strip_html

from masar_mce_api.api import SUCCESS_STATUS_CODES, _send_outgoing_request

PATHS = {
	"update_price": "/api/agreement/insert",
	"item": "/api/erp-inbound/items",
	"supplier": "/api/erp-inbound/companies",
	"agreement": "/api/erp-inbound/agreements",
}
SWITCHES = {
	"update_price": "send_update_price_enabled",
	"item": "send_item_enabled",
	"supplier": "send_supplier_enabled",
	"agreement": "send_agreement_enabled",
}
API_NAMES = {
	"update_price": "insert_pos_item",
	"item": "send_item",
	"supplier": "send_supplier",
	"agreement": "send_supplier_agreement",
}
LOCAL_PRICE_TYPE = 10
FREE_PRICE_TYPE = 8
SUPPLIER_TYPES = {"Company": 1, "Individual": 5, "Partnership": 2}


# ---------------------------------------------------------------------------
# transport
# ---------------------------------------------------------------------------

def is_enabled(kind):
	settings = frappe.get_cached_doc("API Settings")
	return bool(settings.enabled and settings.get(SWITCHES[kind]) and settings.url)


def _config():
	settings = frappe.get_cached_doc("API Settings")
	try:
		headers = json.loads(settings.headers) if settings.headers else {}
	except ValueError:
		frappe.throw(_("API Settings > Headers is not valid JSON."))
	return (settings.url or "").rstrip("/"), headers, settings.request_method or "POST", cint(settings.timeout) or 30


def send(kind, payload, transactional=False):
	"""POST payload to <Base URL><path>. Returns (ok, response); the call is
	always logged in MCE API Log."""
	base, headers, method, timeout = _config()
	response = _send_outgoing_request(
		API_NAMES[kind], base + PATHS[kind], method, headers, payload, timeout, transactional
	)
	ok = response is not None and response.status_code in SUCCESS_STATUS_CODES
	return ok, response


def _send_for_document(kind, doc, payload):
	"""Item / Supplier / Agreement: never blocks the save. The log is kept even
	if the transaction is later rolled back; the document is flagged while MCE
	is not up to date."""
	ok, response = send(kind, payload, transactional=True)
	frappe.db.set_value(doc.doctype, doc.name, "custom_mce_sync_pending", 0 if ok else 1, update_modified=False)
	if not ok:
		detail = response.text[:300] if response is not None else _("no response")
		frappe.msgprint(
			_("{0} {1} was saved, but sending it to the old MCE system failed ({2}). The values there are not updated yet; see MCE API Log.").format(
				_(doc.doctype), doc.name, detail
			),
			indicator="orange",
			alert=True,
		)
	return ok


def _received_from_mce():
	"""True while an MCE receiving API is writing (never echo its data back)."""
	return bool(frappe.flags.get("mce_api_master_data"))


# ---------------------------------------------------------------------------
# value helpers
# ---------------------------------------------------------------------------

def _text(value):
	return "" if value is None else str(value)


def _code(value):
	"""MCE codes are numeric: send an int when the code is a number, else the
	code text, and 0 when there is none."""
	value = (_text(value)).strip()
	if not value:
		return 0
	return int(value) if value.lstrip("-").isdigit() else value


def _int(value):
	return cint(_text(value).strip()) if _text(value).strip().lstrip("-").isdigit() else 0


def _iso(value):
	return getdate(value).strftime("%Y-%m-%d") if value else None


def _dmy(value):
	return getdate(value).strftime("%d/%m/%Y") if value else None


def _master_code(doctype, name, field):
	return frappe.get_cached_value(doctype, name, field) if name else None


def _barcode_row(item):
	rows = [row for row in item.get("barcodes") or [] if row.barcode]
	return rows[0] if rows else None


def _barcode_of(item_code):
	return frappe.db.get_value("Item Barcode", {"parent": item_code, "parenttype": "Item"}, "barcode") or ""


# ---------------------------------------------------------------------------
# 1. Update Price (Insert POS) - manually created Pricing Sheet
# ---------------------------------------------------------------------------

def build_update_price_payload(pricing_sheet, agreement):
	supplier_code = frappe.db.get_value("Supplier", pricing_sheet.supplier, "custom_supplier_code")
	items = []
	for row in pricing_sheet.items:
		barcode = _barcode_of(row.item_code)
		for price_type, zone in ((LOCAL_PRICE_TYPE, "local"), (FREE_PRICE_TYPE, "free")):
			items.append(
				{
					"ITEMNO": _text(row.item_code),
					"BARCODE": _text(barcode),
					"TRN_TYPE_PRICE": price_type,
					"ITEMPRICE": flt(row.get(f"{zone}_sp")),
					"ITEMTAX": flt(row.get(f"{zone}_tax_rate")),
					"ITEMPURCHASEPRICE": flt(row.get(f"{zone}_pp_after_tax")),
					"ITEMPROFIT": flt(row.get(f"{zone}_mp")),
				}
			)
	return {
		"AGREEMENT_NO": agreement.name,
		"COMP_CODE": _text(supplier_code),
		"AGR_STDATE": _dmy(agreement.from_date),
		"AGR_ENDATE": _dmy(agreement.to_date),
		"ITEMS": items,
	}


def send_update_price(pricing_sheet, agreement):
	"""Kept transactional as before: a failed call stops the Pricing Sheet
	submit (the failed call stays in MCE API Log)."""
	if not is_enabled("update_price"):
		return
	ok, response = send("update_price", build_update_price_payload(pricing_sheet, agreement), transactional=True)
	if ok:
		frappe.msgprint(_("Prices sent to MCE successfully."), indicator="green", alert=True)
	else:
		detail = response.text if response is not None else _("request failed")
		frappe.throw(_("Sending the prices to MCE failed: {0}").format(detail))


# ---------------------------------------------------------------------------
# 2. Supplier (Company)
# ---------------------------------------------------------------------------

def build_supplier_payload(supplier):
	address = (
		frappe.db.get_value(
			"Address", supplier.supplier_primary_address, ["city", "fax", "email_id"], as_dict=True
		)
		if supplier.get("supplier_primary_address")
		else None
	) or frappe._dict()
	email = address.email_id
	if not email and supplier.get("supplier_primary_contact"):
		emails = frappe.get_all(
			"Contact Email",
			filters={"parent": supplier.supplier_primary_contact, "parenttype": "Contact"},
			fields=["email_id", "is_primary"],
			order_by="is_primary desc, idx asc",
			limit=1,
		)
		email = emails[0].email_id if emails else None
	return [
		{
			"COMP_CODE": _text(supplier.get("custom_supplier_code") or supplier.name),
			"COMP_NAME": _text(supplier.supplier_name),
			"COMP_TYPE": SUPPLIER_TYPES.get(supplier.supplier_type, 1),
			"COMP_NAT_ID": _int(supplier.get("custom_national_id")),
			"COMP_TAX_NO": _int(supplier.get("tax_id")),
			"COMP_START_DATE": _iso(supplier.creation),
			"COMP_ADDRESS": _text(address.city),
			"COMP_PHONE": _text(supplier.get("custom_phone_no")),
			"COMP_FAX": _text(address.fax),
			"COMP_EMAIL": _text(email),
			"COMP_STATUS": 0 if supplier.disabled else 1,
		}
	]


def send_supplier(doc, method=None):
	if _received_from_mce() or not is_enabled("supplier"):
		return
	_send_for_document("supplier", doc, build_supplier_payload(doc))


def send_supplier_after_rename(doc, method=None, old=None, new=None, merge=False):
	"""A renamed Supplier (new code) is a new company in MCE."""
	if _received_from_mce() or not is_enabled("supplier"):
		return
	supplier = frappe.get_doc("Supplier", new or doc.name)
	_send_for_document("supplier", supplier, build_supplier_payload(supplier))


# ---------------------------------------------------------------------------
# 3. Item
# ---------------------------------------------------------------------------

def _is_cosmetics(item):
	"""1 when a Free Zone tax row uses a template with a 7% rate."""
	for row in item.get("taxes") or []:
		if row.tax_category == "Free Zone" and row.item_tax_template:
			rates = frappe.get_all(
				"Item Tax Template Detail", filters={"parent": row.item_tax_template}, pluck="tax_rate"
			)
			if any(flt(rate) == 7 for rate in rates):
				return 1
	return 0


def build_item_payload(item):
	barcode_row = _barcode_row(item)
	barcode = _text(barcode_row.barcode if barcode_row else "")
	barcode_type = 2 if barcode_row and barcode_row.barcode_type else 1
	status = 0 if item.disabled else 1
	return {
		"ITEMS": [
			{
				"ITEM_CODE": _text(item.item_code),
				"BARCODE": barcode,
				"BARCODE_TYPE": barcode_type,
				"BARCODE_STATUS": 1,
				"BRAND_CODE": _code(_master_code("Brand", item.brand, "custom_brand_code")),
				"FALVOR_CODE": _code(_master_code("Flavor", item.get("custom_flavor"), "flavor_code")),
				"VOLUME_CODE": _code(_master_code("UOM", item.get("custom_volume_uom"), "custom_volume_code")),
				"VOLUME_CAPICITY": cint(item.get("custom_volume_capacity")),
				"PACK_CODE": _code(_master_code("UOM", item.get("custom_packing_uom"), "custom_packing_code")),
				"FULL_NAME": _text(item.get("custom_full_name")),
				"SHORT_NAME": _text(item.item_name),
				"PURCHASE_UNIT": _code(_master_code("UOM", item.purchase_uom, "custom_purchase_issue_code")),
				"ISSUE_UNIT": _code(_master_code("UOM", item.stock_uom, "custom_purchase_issue_code")),
				"ITEM_DESCE": _text(strip_html(item.description or "")).strip(),
				"STATUS": status,
				"COUNTRY_CODE": _code(_master_code("Country", item.country_of_origin, "code")),
				"OFFER_CHECK": 0,
				"ITEM_MAX_SALE": 0,
				"CHECK_INVEST": 0,
				"ITEMSSTATUS": 0,
				"CASH_TYPE": 1,
				"GROUP_4": _code(_master_code("Item Group", item.item_group, "custom_item_group_code")) or None,
				"COSMETICS": _is_cosmetics(item),
				"ZERO_PRICE": cint(item.get("custom_zero_printing")),
			}
		],
		"ITEM_BARCODE": [
			{
				"ITEM_CODE": _text(item.item_code),
				"BARCODE": barcode,
				"BARCODE_TYPE": barcode_type,
				"STATUS": status,
			}
		],
	}


def send_item(doc, method=None):
	if _received_from_mce() or not is_enabled("item"):
		return
	_send_for_document("item", doc, build_item_payload(doc))


def send_item_after_rename(doc, method=None, old=None, new=None, merge=False):
	"""A renamed Item (new code) is a new item in MCE."""
	if _received_from_mce() or not is_enabled("item"):
		return
	item = frappe.get_doc("Item", new or doc.name)
	_send_for_document("item", item, build_item_payload(item))


# ---------------------------------------------------------------------------
# 4. Supplier Agreement
# ---------------------------------------------------------------------------

def _pricing_rows(agreement):
	"""Pricing Sheet rows (local / free zone prices) of the agreement's own
	auto-created Pricing Sheet, by item_code."""
	sheet = frappe.db.get_value(
		"Pricing Sheet",
		{"blanket_order": agreement.name, "from_agreement": 1, "docstatus": ["<", 2]},
		"name",
		order_by="modified desc",
	)
	if not sheet:
		return {}
	return {row.item_code: row for row in frappe.get_doc("Pricing Sheet", sheet).items}


def _profit_ratio(agreement):
	"""Markup averaged over the agreement, weighted by quantity."""
	total_qty = sum(flt(row.qty) for row in agreement.items)
	if not total_qty:
		return 0
	return flt(sum(flt(row.custom_markup_percentage) * flt(row.qty) for row in agreement.items) / total_qty, 2)


def build_agreement_payload(agreement):
	supplier_code = frappe.db.get_value("Supplier", agreement.supplier, "custom_supplier_code")
	type_code = _master_code("Supplier Agreement Type", agreement.get("custom_supplier_agreement_type"), "type_code")
	pricing = _pricing_rows(agreement)
	note = ""  # Supplier Agreement has no remarks / notes field

	agreements = [
		{
			"AGRMNT_NO": agreement.name,
			"AGRMNT_COMP_CODE": _text(supplier_code),
			"AGRMNT_TYPE_CODE": _int(type_code),
			"AGRMNT_START_DATE": _iso(agreement.from_date),
			"AGRMNT_END_DATE": _iso(agreement.to_date),
			"AGRMNT_RECIVE_TYPE": "1",
			"AGRMNT_NOTE": note,
			"STATUS": 1,
			"AGRMNT_TARGET": 0,
			"AGRMNT_PROFIT_RATIO": _profit_ratio(agreement),
			"AMANAT_FLAG": cint(agreement.get("custom_ammant")),
			"AGR_SERVICES": 0,
			"AGR_SERVICES_REMARKS": note,
			"AGR_ONLINE_PERCENT": 0,
			"BONUS": 0,
			"INCLUDE_TAX": 1,
			"AGRMNT_TRANS_TYPE": 1 if agreement.get("custom_pricing_type") == "Selling Price Basis" else 0,
		}
	]

	agreement_items, item_prices = [], []
	for row in agreement.items:
		ps = pricing.get(row.item_code) or frappe._dict()
		agreement_items.append(
			{
				"AGRMNT_NO": agreement.name,
				"ITEM_CODE": _text(row.item_code),
				"ITEM_PURCAHSE_PRICE": flt(row.get("custom_purchase_price_after_tax")),
				"ITEM_AGRMNT_TAX": flt(row.get("custom_tax_rate")),
				"STATUS": 1,
				"ITEM_SEQ": row.idx,
				"ITEM_SALES_PRICE": flt(row.get("custom_selling_price")),
				"AGR_AMANAT_FLAG": cint(row.get("custom_ammant")),
				"AGR_MCE_PERCENT": 1,
				"AGR_DISCOUNT_PERCENT": 1,
				"AGR_ONLINE_PERCENT": 0,
				"AGR_MCE_PERCENT_AQ": flt(ps.get("free_mp")),
				"ITEM_START_DATE": None,
				"ITEM_END_DATE": _iso(row.get("custom_deactivate_date")) if row.get("custom_deactivate") else None,
			}
		)
		barcode = _barcode_of(row.item_code)
		for price_type, zone in ((LOCAL_PRICE_TYPE, "local"), (FREE_PRICE_TYPE, "free")):
			item_prices.append(
				{
					"ITEM_CODE": _text(row.item_code),
					"ITEM_BARCODE": _text(barcode),
					"ITEM_PRICE_TYPE": price_type,
					"ITEM_PURCAHSE_TAX": flt(ps.get(f"{zone}_tax_rate")),
					"ITEM_SALE_TAX": flt(ps.get(f"{zone}_mp")),
					"ITEM_PROFIT_PRCNT": 1,
					"ITEM_SALE_PRICE": flt(ps.get(f"{zone}_sp")),
					"STATUS": 1,
					"MCE_PROFIT_METHOD": "0",
					"ITEM_NEW_PRICE": 0,
					"ITEM_PRICE_STATUS": 0,
				}
			)
	return {"ITEM_PRICE": item_prices, "AGREEMENTS": agreements, "AGREEMENT_ITEMS": agreement_items}


def send_agreement(doc, method=None):
	"""Supplier Agreement on submit and on update after submit. Agreements that
	came from the MCE Supplier Agreement API are never sent back."""
	if _received_from_mce() or doc.get("custom_created_by_api") or not is_enabled("agreement"):
		return
	_send_for_document("agreement", doc, build_agreement_payload(doc))
