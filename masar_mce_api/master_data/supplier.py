"""Supplier receive API record processing.

Payload per record:
	supplier_code (-> Supplier.name via masar_mce's autoname), supplier_name,
	country, supplier_group, custom_national_id, tax_id, custom_territory,
	territory_days (optional, else API Settings default),
	supplier_primary_address: {address_line1, address_line2, city, country}
		or the name of an existing Address,
	supplier_primary_contact: {mobile_no, email_id}
		or the name of an existing Contact

plus any other Supplier field sent under its fieldname (see
masar_mce_api.tag_rules).

An existing supplier_code follows API Settings > Exist Supplier:
	Stop   - rejected ("Supplier already exists").
	Update - only the tags sent are changed (partial update). An address /
	         contact object updates the Supplier's primary Address / Contact
	         (created when it has none); an Address / Contact name switches
	         the primary one; a territory updates its row or adds one.
"""

import json

import frappe
from frappe import _
from frappe.contacts.doctype.address.address import get_address_display
from frappe.utils import cint, validate_email_address

from masar_mce_api import tag_rules
from masar_mce_api.master_data import resolvers
from masar_mce_api.master_data.common import (
	CREATE,
	UPDATE,
	Planned,
	Rejected,
	action,
	cached_exists,
	clean,
	get_settings,
)
from masar_mce_api.utils import resolve_supplier_by_code

KNOWN_TAGS = frozenset(
	(
		"supplier_code", "supplier_name", "country", "supplier_group", "custom_national_id", "tax_id",
		"custom_territory", "territory_days", "supplier_primary_address", "supplier_primary_contact",
	)
)
# Supplier fields carried by a tag of another name.
FIELD_TAGS = {
	"custom_supplier_code": "supplier_code",
	"mobile_no": "supplier_primary_contact",
}
# Required on create on top of the Supplier DocType's own mandatory fields.
CREATE_REQUIRED = (
	"supplier_code", "supplier_name", "country", "custom_national_id", "tax_id",
	"supplier_primary_address", "supplier_primary_contact",
)
NOT_EMPTY_ON_UPDATE = ("supplier_name", "country", "custom_national_id", "tax_id")
# Set by the API from other tags / settings, never from a same-named tag.
MANAGED_FIELDS = ("custom_supplier_code", "primary_address", "mobile_no", "email_id", "custom_territories")


def create_minimal_supplier(code, supplier_name):
	"""Used by the Item API when its Missing Supplier setting is Create:
	only code + name are known, so the Supplier's other mandatory fields
	(country, tax ID, national ID, address, mobile) are deliberately
	skipped. The Supplier must be completed manually in ERPNext."""
	settings = get_settings()
	doc = frappe.new_doc("Supplier")
	doc.supplier_name = supplier_name
	doc.custom_supplier_code = code
	doc.supplier_type = settings.default_supplier_type or "Company"
	doc.supplier_group = settings.minimal_supplier_group
	doc.flags.ignore_mandatory = True
	doc.insert(ignore_permissions=True)
	resolvers.remember_supplier(code, doc.name)
	return doc.name


def _object(raw, label, reasons):
	"""A nested object may arrive as a dict or as a JSON string; any other
	non-empty string is treated as the name of an existing record."""
	if isinstance(raw, str):
		stripped = raw.strip()
		if stripped.startswith("{"):
			try:
				raw = json.loads(stripped)
			except ValueError:
				reasons.append(_("{0} must be valid JSON").format(label))
				return None, None
		else:
			return None, stripped or None
	if isinstance(raw, dict):
		return raw, None
	if raw not in (None, ""):
		reasons.append(_("{0} must be an object").format(label))
	return None, None


def _resolve_address(ctx, raw, supplier_country):
	data, existing = _object(raw.get("supplier_primary_address"), "supplier_primary_address", ctx.reasons)
	if existing:
		name = cached_exists("Address", existing)
		if not name:
			ctx.reject(_("Primary Address does not exist: {0}").format(existing))
			return None
		_check_country_match(ctx, frappe.db.get_value("Address", name, "country"), supplier_country)
		return ("existing", name)
	if data is None:
		return None  # missing tag already reported
	if action("supplier_address_action") != CREATE:
		ctx.reject(_("Primary Address does not exist and creating it is disabled (Primary Address = Stop)"))
		return None

	address = {f: clean(data.get(f)) for f in ("address_line1", "address_line2", "city", "country")}
	for f in ("address_line1", "city", "country"):
		if not address[f]:
			ctx.reject(_("supplier_primary_address.{0} is required").format(f))
	if address["country"]:
		# name, Planned (same plan as the Supplier's country when equal) or None
		address["country"] = resolvers.resolve_country(ctx, address["country"])
		_check_country_match(ctx, address["country"], supplier_country)
	return ("new", address)


def _country_label(value):
	return value.key[1] if isinstance(value, Planned) else value


def _check_country_match(ctx, address_country, supplier_country):
	"""Never silently replace one country with the other."""
	if not address_country or not supplier_country:
		return
	if _country_label(address_country).lower() != _country_label(supplier_country).lower():
		ctx.reject(
			_("Address country {0} does not match Supplier country {1}").format(
				_country_label(address_country), _country_label(supplier_country)
			)
		)


def _resolve_contact(ctx, raw):
	data, existing = _object(raw.get("supplier_primary_contact"), "supplier_primary_contact", ctx.reasons)
	if existing:
		name = cached_exists("Contact", existing)
		if not name:
			ctx.reject(_("Primary Contact does not exist: {0}").format(existing))
			return None
		if not frappe.db.get_value("Contact", name, "mobile_no"):
			ctx.reject(_("Primary Contact {0} has no Mobile No (mandatory on Supplier)").format(name))
		return ("existing", name)
	if data is None:
		return None  # missing tag already reported
	if action("supplier_contact_action") != CREATE:
		ctx.reject(_("Primary Contact does not exist and creating it is disabled (Primary Contact = Stop)"))
		return None

	contact = {"mobile_no": clean(data.get("mobile_no")), "email_id": clean(data.get("email_id"))}
	if not contact["mobile_no"]:
		ctx.reject(_("supplier_primary_contact.mobile_no is required"))
	if contact["email_id"] and not validate_email_address(contact["email_id"]):
		ctx.reject(_("supplier_primary_contact.email_id is not a valid email: {0}").format(contact["email_id"]))
	return ("new", contact)


def _link(doc, supplier_name):
	if not any(l.link_doctype == "Supplier" and l.link_name == supplier_name for l in doc.links):
		doc.append("links", {"link_doctype": "Supplier", "link_name": supplier_name})


def _extras(raw, ctx, is_update):
	return tag_rules.extra_values(
		raw, KNOWN_TAGS, "Supplier", ctx.reasons, ctx.warnings, managed=MANAGED_FIELDS, is_update=is_update
	)


def _territory_days(ctx, raw):
	days_raw = raw.get("territory_days")
	days = cint(days_raw) if clean(days_raw) else cint(get_settings().default_territory_days)
	if days <= 0:
		ctx.reject(
			_("territory_days must be a positive number (or set Default Territory Number of Days in API Settings)")
		)
	return days


def process(raw, ctx):
	code = clean(raw.get("supplier_code"))
	if not code:
		ctx.extra["missing_tags"] = ["supplier_code"]
		raise Rejected(_("Missing mandatory tags: {0}").format("supplier_code"))

	existing = resolve_supplier_by_code(code)
	if existing:
		if action("supplier_exist_action") != UPDATE:
			raise Rejected(_("Supplier already exists: {0}").format(code))
		return _update(existing, raw, ctx)
	return _create(code, raw, ctx)


def _create(code, raw, ctx):
	tag_rules.check_required(ctx, raw, CREATE_REQUIRED, "Supplier", FIELD_TAGS)

	supplier_name = clean(raw.get("supplier_name"))

	country = clean(raw.get("country"))
	if country:
		country = resolvers.resolve_country(ctx, country)

	supplier_group = clean(raw.get("supplier_group"))
	if supplier_group:
		supplier_group = resolvers.resolve_supplier_group(ctx, supplier_group)

	national_id = clean(raw.get("custom_national_id"))
	tax_id = clean(raw.get("tax_id"))

	address = _resolve_address(ctx, raw, country)
	contact = _resolve_contact(ctx, raw)

	territory = clean(raw.get("custom_territory"))
	territory_days = None
	if territory:
		territory = resolvers.resolve_territory(ctx, territory)
		territory_days = _territory_days(ctx, raw)

	extras = _extras(raw, ctx, is_update=False)

	ctx.apply_plans()  # raises Rejected with every reason collected above

	country = ctx.value(country)

	# supplier_primary_address / mobile_no are mandatory at Supplier insert,
	# so ERPNext's own on_update creation would run too late: the Address and
	# Contact are inserted first, unlinked (Frappe loads the linked party when
	# saving a link), and linked to the Supplier right after it exists. All of
	# it runs inside the record's savepoint.
	address_doc = _get_address(address, supplier_name, ctx)
	contact_doc = _get_contact(contact, supplier_name)

	supplier = frappe.new_doc("Supplier")
	supplier.supplier_type = get_settings().default_supplier_type or "Company"
	supplier.update(extras)
	supplier.supplier_name = supplier_name
	supplier.custom_supplier_code = code
	supplier.country = country
	supplier.supplier_group = ctx.value(supplier_group) if supplier_group else None
	supplier.custom_national_id = national_id
	supplier.tax_id = tax_id
	supplier.supplier_primary_address = address_doc.name
	supplier.primary_address = get_address_display(address_doc.as_dict())
	supplier.supplier_primary_contact = contact_doc.name
	if territory:
		supplier.append("custom_territories", {"territory": ctx.value(territory), "number_of_days": territory_days})
	supplier.insert(ignore_permissions=True)

	if supplier.name != code:
		# autoname is owned by masar_mce; the links above assume name == code.
		frappe.throw(_("Supplier was named {0} instead of supplier_code {1}").format(supplier.name, code))

	for doc in (address_doc, contact_doc):
		_link(doc, supplier.name)
		doc.save(ignore_permissions=True)

	resolvers.remember_supplier(code, supplier.name)
	ctx.supplier = supplier.name
	return supplier


# ---------------------------------------------------------------------------
# update (Exist Supplier = Update)
# ---------------------------------------------------------------------------

ADDRESS_FIELDS = ("address_line1", "address_line2", "city", "country")


def _update_address(ctx, raw, supplier, country):
	"""Returns None (not sent), ("existing", name), ("update", name, values)
	or ("new", values). country is the Supplier's country after the update."""
	if "supplier_primary_address" not in raw:
		if country != supplier.country and supplier.supplier_primary_address:
			# country changed without a new address: never leave them mismatched
			_check_country_match(
				ctx, frappe.db.get_value("Address", supplier.supplier_primary_address, "country"), country
			)
		return None
	data, existing = _object(raw.get("supplier_primary_address"), "supplier_primary_address", ctx.reasons)
	if existing:
		name = cached_exists("Address", existing)
		if not name:
			ctx.reject(_("Primary Address does not exist: {0}").format(existing))
			return None
		_check_country_match(ctx, frappe.db.get_value("Address", name, "country"), country)
		return ("existing", name)
	if data is None:
		ctx.reject(_("supplier_primary_address cannot be empty"))
		return None

	values = {f: clean(data.get(f)) for f in ADDRESS_FIELDS if f in data}
	for f in ("address_line1", "city", "country"):
		if f in values and not values[f]:
			ctx.reject(_("supplier_primary_address.{0} cannot be empty").format(f))
	if values.get("country"):
		values["country"] = resolvers.resolve_country(ctx, values["country"])

	current = supplier.supplier_primary_address
	if current and frappe.db.exists("Address", current):
		address_country = values.get("country") or frappe.db.get_value("Address", current, "country")
		_check_country_match(ctx, address_country, country)
		return ("update", current, values)

	# no primary address yet: same rules as on create
	if action("supplier_address_action") != CREATE:
		ctx.reject(_("Primary Address does not exist and creating it is disabled (Primary Address = Stop)"))
		return None
	for f in ("address_line1", "city", "country"):
		if not values.get(f):
			ctx.reject(_("supplier_primary_address.{0} is required").format(f))
	if values.get("country"):
		_check_country_match(ctx, values["country"], country)
	values.setdefault("address_line2", None)
	return ("new", values)


def _update_contact(ctx, raw, supplier):
	"""None (not sent), ("existing", name), ("update", name, values) or ("new", values)."""
	if "supplier_primary_contact" not in raw:
		return None
	data, existing = _object(raw.get("supplier_primary_contact"), "supplier_primary_contact", ctx.reasons)
	if existing:
		return _resolve_contact(ctx, raw)
	if data is None:
		ctx.reject(_("supplier_primary_contact cannot be empty"))
		return None

	values = {f: clean(data.get(f)) for f in ("mobile_no", "email_id") if f in data}
	if "mobile_no" in values and not values["mobile_no"]:
		ctx.reject(_("supplier_primary_contact.mobile_no cannot be empty"))
	if values.get("email_id") and not validate_email_address(values["email_id"]):
		ctx.reject(_("supplier_primary_contact.email_id is not a valid email: {0}").format(values["email_id"]))

	current = supplier.supplier_primary_contact
	if current and frappe.db.exists("Contact", current):
		return ("update", current, values)
	if action("supplier_contact_action") != CREATE:
		ctx.reject(_("Primary Contact does not exist and creating it is disabled (Primary Contact = Stop)"))
		return None
	if not values.get("mobile_no"):
		ctx.reject(_("supplier_primary_contact.mobile_no is required"))
	values.setdefault("email_id", None)
	return ("new", values)


def _apply_address(plan, supplier_name, ctx):
	if plan[0] == "update":
		doc = frappe.get_doc("Address", plan[1])
		values = {k: ctx.value(v) if k == "country" else v for k, v in plan[2].items()}
		doc.update(values)
		doc.save(ignore_permissions=True)
		return doc
	return _get_address(plan, supplier_name, ctx)


def _set_primary_phone(contact, mobile_no):
	for row in contact.phone_nos:
		row.is_primary_mobile_no = 1 if row.phone == mobile_no else 0
	if not any(row.phone == mobile_no for row in contact.phone_nos):
		contact.add_phone(mobile_no, is_primary_mobile_no=True)


def _set_primary_email(contact, email_id):
	for row in contact.email_ids:
		row.is_primary = 1 if row.email_id == email_id else 0
	if not any(row.email_id == email_id for row in contact.email_ids):
		contact.add_email(email_id, is_primary=True)


def _apply_contact(plan, supplier_name):
	if plan[0] == "update":
		doc = frappe.get_doc("Contact", plan[1])
		values = plan[2]
		if values.get("mobile_no"):
			_set_primary_phone(doc, values["mobile_no"])
		if values.get("email_id"):
			_set_primary_email(doc, values["email_id"])
		doc.save(ignore_permissions=True)
		return doc
	return _get_contact(plan, supplier_name)


def _update(name, raw, ctx):
	"""Partial update: only the tags present in the record are applied."""
	tag_rules.check_not_emptied(ctx, raw, NOT_EMPTY_ON_UPDATE)
	supplier = frappe.get_doc("Supplier", name)
	changes = {}

	for field in ("supplier_name", "custom_national_id", "tax_id"):
		if clean(raw.get(field)):
			changes[field] = clean(raw.get(field))

	country = clean(raw.get("country"))
	if country:
		country = resolvers.resolve_country(ctx, country)
	new_country = country or supplier.country

	supplier_group = clean(raw.get("supplier_group"))
	if supplier_group:
		supplier_group = resolvers.resolve_supplier_group(ctx, supplier_group)
	elif "supplier_group" in raw:
		changes["supplier_group"] = None

	address = _update_address(ctx, raw, supplier, new_country)
	contact = _update_contact(ctx, raw, supplier)

	territory = clean(raw.get("custom_territory"))
	territory_days = None
	if territory:
		territory = resolvers.resolve_territory(ctx, territory)
		territory_days = _territory_days(ctx, raw)

	extras = _extras(raw, ctx, is_update=True)

	ctx.apply_plans()  # raises Rejected with every reason collected above

	supplier_name = changes.get("supplier_name") or supplier.supplier_name
	address_doc = _apply_address(address, supplier_name, ctx) if address else None
	contact_doc = _apply_contact(contact, supplier_name) if contact else None

	supplier.update(extras)
	supplier.update(changes)
	if country:
		supplier.country = ctx.value(country)
	if supplier_group:
		supplier.supplier_group = ctx.value(supplier_group)
	if address_doc:
		supplier.supplier_primary_address = address_doc.name
		supplier.primary_address = get_address_display(address_doc.as_dict())
	if contact_doc:
		supplier.supplier_primary_contact = contact_doc.name
		supplier.mobile_no = contact_doc.mobile_no
		supplier.email_id = contact_doc.email_id
	if territory:
		territory = ctx.value(territory)
		row = next((r for r in supplier.custom_territories if r.territory == territory), None)
		if row:
			row.number_of_days = territory_days
		else:
			supplier.append("custom_territories", {"territory": territory, "number_of_days": territory_days})
	supplier.save(ignore_permissions=True)

	for doc in (address_doc, contact_doc):
		if doc and not any(l.link_doctype == "Supplier" and l.link_name == supplier.name for l in doc.links):
			_link(doc, supplier.name)
			doc.save(ignore_permissions=True)

	ctx.supplier = supplier.name
	ctx.status = "Updated"
	return supplier


def _get_address(address, supplier_name, ctx):
	kind, value = address
	if kind == "existing":
		doc = frappe.get_doc("Address", value)
	else:
		value = {**value, "country": ctx.value(value["country"])}
		doc = frappe.get_doc(
			{
				"doctype": "Address",
				"address_title": supplier_name,
				"address_type": "Billing",
				"is_primary_address": 1,
				**value,
			}
		).insert(ignore_permissions=True)
	return doc


def _get_contact(contact, supplier_name):
	kind, value = contact
	if kind == "existing":
		doc = frappe.get_doc("Contact", value)
	else:
		doc = frappe.get_doc({"doctype": "Contact", "first_name": supplier_name, "is_primary_contact": 1})
		doc.add_phone(value["mobile_no"], is_primary_mobile_no=True)
		if value["email_id"]:
			doc.add_email(value["email_id"], is_primary=True)
		doc.insert(ignore_permissions=True)
	return doc
