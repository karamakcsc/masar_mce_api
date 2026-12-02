"""Item receive API record processing.

Payload per record:
	item_code, item_name, description, is_stock_item, item_group, stock_uom,
	brand, barcode, supplier (supplier code), supplier_name (only used to
	create a minimal Supplier), local_zone_tax_rate, free_zone_tax_rate,
	plus any other Item field sent under its fieldname (e.g. purchase_uom),
	see masar_mce_api.tag_rules.

An existing item_code follows API Settings > Exist Item:
	Stop   - rejected ("Item already exists").
	Update - only the tags sent are changed (partial update): a sent barcode
	         replaces the Item's single barcode; a new supplier row is
	         added (existing ones are kept), and a tax rate
	         replaces the Item's tax row of that Tax Category.
"""

import frappe
from frappe import _

from masar_mce_api import tag_rules
from masar_mce_api.master_data import resolvers
from masar_mce_api.master_data.common import (
	UPDATE,
	Rejected,
	action,
	cache,
	cached_exists,
	clean,
	parse_rate,
	remember,
)

LOCAL_ZONE = "Local Zone"
FREE_ZONE = "Free Zone"

TAX_FIELDS = (
	(LOCAL_ZONE, "local_zone_tax_rate", "item_local_zone_tax_action"),
	(FREE_ZONE, "free_zone_tax_rate", "item_free_zone_tax_action"),
)

# Tags handled by the API itself; any other tag is matched against Item fields.
KNOWN_TAGS = frozenset(
	(
		"item_code", "item_name", "description", "is_stock_item", "item_group", "stock_uom",
		"brand", "custom_flavor", "barcode", "supplier", "supplier_name", "local_zone_tax_rate",
		"free_zone_tax_rate",
	)
)
# Required on create on top of the Item DocType's own mandatory fields.
# item_name is optional: masar_mce builds the short name (item_name) from
# brand / flavor / free text / weight / UOM; the sent name is only the fallback.
CREATE_REQUIRED = ("item_code", "is_stock_item", "item_group", "stock_uom")
# May be left out on update, but never sent empty.
NOT_EMPTY_ON_UPDATE = ("is_stock_item", "item_group", "stock_uom")


def _parse_check(raw, label, reasons):
	if isinstance(raw, bool):
		return int(raw)
	value = clean(raw)
	if value is None:
		return None
	if value.lower() in ("1", "true", "yes"):
		return 1
	if value.lower() in ("0", "false", "no"):
		return 0
	reasons.append(_("{0} must be 0 or 1: {1}").format(label, raw))
	return None


def _description(raw):
	return raw.get("description") if isinstance(raw.get("description"), str) else None


def _resolve_taxes(raw, ctx):
	taxes = []
	for tax_category, field, setting in TAX_FIELDS:
		rate = parse_rate(raw.get(field), field, ctx.reasons)
		if rate is None:
			continue
		template = resolvers.resolve_tax_template(ctx, tax_category, rate, setting)
		if template:
			taxes.append((tax_category, template))
	return taxes


def _check_barcode(ctx, barcode, item_name=None):
	owner = resolvers.barcode_owner(barcode)
	if owner and owner != item_name:
		ctx.reject(_("Barcode {0} already belongs to Item {1}").format(barcode, owner))
	return owner


def _save(item):
	if item.is_new():
		item.insert(ignore_permissions=True)
	else:
		item.save(ignore_permissions=True)


def _extras(raw, ctx, is_update):
	return tag_rules.extra_values(raw, KNOWN_TAGS, "Item", ctx.reasons, ctx.warnings, is_update=is_update)


def process(raw, ctx):
	item_code = clean(raw.get("item_code"))
	if not item_code:
		ctx.extra["missing_tags"] = ["item_code"]
		raise Rejected(_("Missing mandatory tags: {0}").format("item_code"))

	existing = cached_exists("Item", item_code)
	if existing:
		if action("item_exist_action") != UPDATE:
			raise Rejected(_("Item already exists: {0}").format(item_code))
		return _update(existing, raw, ctx)
	return _create(item_code, raw, ctx)


def _create(item_code, raw, ctx):
	required = list(CREATE_REQUIRED)
	required.append("barcode")  # one barcode is mandatory on every Item (masar_mce)
	tag_rules.check_required(ctx, raw, required, "Item")

	item_name = clean(raw.get("item_name"))
	description = _description(raw)
	is_stock_item = _parse_check(raw.get("is_stock_item"), "is_stock_item", ctx.reasons)

	item_group = clean(raw.get("item_group"))
	if item_group:
		item_group = resolvers.resolve_item_group(ctx, item_group)

	stock_uom = clean(raw.get("stock_uom"))
	if stock_uom:
		stock_uom = resolvers.resolve_uom(ctx, stock_uom)

	brand = clean(raw.get("brand"))
	if brand:
		brand = resolvers.resolve_brand(ctx, brand)

	flavor = clean(raw.get("custom_flavor"))
	if flavor:
		flavor = resolvers.resolve_flavor(ctx, flavor)

	barcode = clean(raw.get("barcode"))
	if barcode:
		_check_barcode(ctx, barcode)

	supplier = clean(raw.get("supplier"))
	if supplier:
		supplier = resolvers.resolve_item_supplier(ctx, supplier, clean(raw.get("supplier_name")))

	taxes = _resolve_taxes(raw, ctx)
	extras = _extras(raw, ctx, is_update=False)

	ctx.apply_plans()  # raises Rejected with every reason collected above

	item = frappe.new_doc("Item")
	item.update(extras)
	item.item_code = item_code
	item.item_name = item_name
	item.is_stock_item = is_stock_item
	item.item_group = ctx.value(item_group)
	item.stock_uom = ctx.value(stock_uom)
	if brand:
		item.brand = ctx.value(brand)
	if flavor:
		item.custom_flavor = ctx.value(flavor)
	if description:
		item.description = description
	if barcode:
		item.append("barcodes", {"barcode": barcode})
	if supplier:
		item.append("supplier_items", {"supplier": ctx.value(supplier)})
	for tax_category, template in taxes:
		item.append("taxes", {"item_tax_template": ctx.value(template), "tax_category": tax_category})
	_save(item)

	remember("Item", item.name)
	if barcode:
		cache()[("barcode", barcode)] = item.name
	return item


def _update(name, raw, ctx):
	"""Partial update: only the tags present in the record are applied."""
	tag_rules.check_not_emptied(ctx, raw, NOT_EMPTY_ON_UPDATE)
	item = frappe.get_doc("Item", name)
	changes = {}

	if clean(raw.get("item_name")):
		changes["item_name"] = clean(raw.get("item_name"))
	if "description" in raw:
		changes["description"] = _description(raw) or ""
	if clean(raw.get("is_stock_item")) is not None or isinstance(raw.get("is_stock_item"), bool):
		is_stock_item = _parse_check(raw.get("is_stock_item"), "is_stock_item", ctx.reasons)
		if is_stock_item is not None:
			changes["is_stock_item"] = is_stock_item

	item_group = clean(raw.get("item_group"))
	if item_group:
		item_group = resolvers.resolve_item_group(ctx, item_group)
	stock_uom = clean(raw.get("stock_uom"))
	if stock_uom:
		stock_uom = resolvers.resolve_uom(ctx, stock_uom)

	brand = clean(raw.get("brand"))
	if brand:
		brand = resolvers.resolve_brand(ctx, brand)
	elif "brand" in raw:
		changes["brand"] = None  # sent empty: clear it

	flavor = clean(raw.get("custom_flavor"))
	if flavor:
		flavor = resolvers.resolve_flavor(ctx, flavor)
	elif "custom_flavor" in raw:
		changes["custom_flavor"] = None

	barcode = clean(raw.get("barcode"))
	# An Item has exactly one barcode (masar_mce): a sent barcode replaces it.
	replace_barcode = bool(barcode) and not any(row.barcode == barcode for row in item.barcodes)
	if replace_barcode:
		_check_barcode(ctx, barcode, item.name)
	elif "barcode" in raw and not barcode:
		ctx.reject(_("barcode cannot be empty"))

	supplier = clean(raw.get("supplier"))
	if supplier:
		supplier = resolvers.resolve_item_supplier(ctx, supplier, clean(raw.get("supplier_name")))

	taxes = _resolve_taxes(raw, ctx)
	extras = _extras(raw, ctx, is_update=True)

	ctx.apply_plans()  # raises Rejected with every reason collected above

	item.update(extras)
	item.update(changes)
	if item_group:
		item.item_group = ctx.value(item_group)
	if stock_uom:
		item.stock_uom = ctx.value(stock_uom)
	if brand:
		item.brand = ctx.value(brand)
	if flavor:
		item.custom_flavor = ctx.value(flavor)
	if replace_barcode:
		item.set("barcodes", [])
		item.append("barcodes", {"barcode": barcode})
	if supplier:
		supplier = ctx.value(supplier)
		if not any(row.supplier == supplier for row in item.supplier_items):
			item.append("supplier_items", {"supplier": supplier})
	for tax_category, template in taxes:
		template = ctx.value(template)
		rows = [row for row in item.taxes if row.tax_category == tax_category]
		if rows:
			rows[0].item_tax_template = template
			for extra_row in rows[1:]:
				item.remove(extra_row)
		else:
			item.append("taxes", {"item_tax_template": template, "tax_category": tax_category})

	_save(item)
	ctx.status = "Updated"
	if replace_barcode:
		cache()[("barcode", barcode)] = item.name
	return item
