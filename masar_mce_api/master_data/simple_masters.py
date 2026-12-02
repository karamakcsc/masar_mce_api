"""Item Group, Brand, Flavor, UOM and Country receive APIs.

Every record is created or updated by its MCE code (the primary key):
- code not found      -> created. Mandatory tags: the code and name tags, plus
                         any other mandatory field of the DocType.
- code already exists -> updated (partial update: only the tags sent are
                         changed; the code is enough).
The ID is "<code> - <name>" (Country: the name) and follows a change of code
or name automatically (masar_mce.custom.master_naming). Any other field of
the DocType can be sent under its fieldname (see masar_mce_api.tag_rules).
Records created by an old process without a code are never touched.
"""

import frappe
from frappe import _

from masar_mce_api import tag_rules
from masar_mce_api.master_data import masters
from masar_mce_api.master_data.common import Rejected, clean, get_settings, remember

SPECS = {
	"item_group": frappe._dict(
		doctype="Item Group",
		code_tag="item_group_code",
		code_field="custom_item_group_code",
		name_tag="item_group_name",
		name_field="item_group_name",
		# parent_item_group is resolved here (ID or code), not as a plain Link
		special_tags=("parent_item_group",),
		managed=("lft", "rgt", "old_parent"),
	),
	"brand": frappe._dict(
		doctype="Brand",
		code_tag="brand_code",
		code_field="custom_brand_code",
		name_tag="brand_name",
		name_field="brand",
		special_tags=(),
		managed=(),
	),
	"flavor": frappe._dict(
		doctype="Flavor",
		code_tag="flavor_code",
		code_field="flavor_code",
		name_tag="flavor_name",
		name_field="flavor_name",
		special_tags=(),
		managed=(),
	),
	"uom": frappe._dict(
		doctype="UOM",
		code_tag="uom_code",
		code_field="custom_uom_code",
		name_tag="uom_name",
		name_field="uom_name",
		special_tags=(),
		managed=(),
	),
	"country": frappe._dict(
		doctype="Country",
		code_tag="country_code",
		code_field="code",
		name_tag="country_name",
		name_field="country_name",
		special_tags=(),
		managed=(),
	),
}


def _known(spec):
	return frozenset((spec.code_tag, spec.name_tag, *spec.special_tags))


def _field_tags(spec):
	return {spec.code_field: spec.code_tag, spec.name_field: spec.name_tag}


def _resolve_parent_group(ctx, raw, is_new):
	"""Item Group parent by ID or code; on create it defaults to API Settings >
	Default Parent Item Group (else All Item Groups)."""
	value = clean(raw.get("parent_item_group"))
	if not value:
		if is_new:
			return get_settings().default_parent_item_group or "All Item Groups"
		if "parent_item_group" in raw:
			ctx.reject(_("parent_item_group cannot be empty"))
		return None
	parent = masters.find("Item Group", value)
	if not parent:
		ctx.reject(_("Parent Item Group does not exist: {0}").format(value))
		return None
	if not frappe.db.get_value("Item Group", parent, "is_group"):
		ctx.reject(_("Parent Item Group {0} is not a group").format(parent))
		return None
	return parent


def process(kind, raw, ctx):
	spec = SPECS[kind]
	code = clean(raw.get(spec.code_tag))
	if not code:
		ctx.extra["missing_tags"] = [spec.code_tag]
		raise Rejected(_("Missing mandatory tags: {0}").format(spec.code_tag))

	existing = masters.find_by_code(spec.doctype, code)
	if existing:
		doc = frappe.get_doc(spec.doctype, existing)
		tag_rules.check_not_emptied(ctx, raw, (spec.name_tag,))
	else:
		tag_rules.check_required(
			ctx, raw, (spec.code_tag, spec.name_tag), spec.doctype, _field_tags(spec)
		)
		doc = frappe.new_doc(spec.doctype)

	name = clean(raw.get(spec.name_tag))
	parent = _resolve_parent_group(ctx, raw, not existing) if kind == "item_group" else None
	extras = tag_rules.extra_values(
		raw, _known(spec), spec.doctype, ctx.reasons, ctx.warnings,
		managed=spec.managed, is_update=bool(existing),
	)

	# The resulting ID must be free (Country: the name; others: "code - name").
	label = name or doc.get(spec.name_field)
	target = label if kind == "country" else f"{code} - {label}"
	if label and target != doc.name and frappe.db.exists(spec.doctype, target):
		ctx.reject(_("{0} {1} already exists").format(_(spec.doctype), target))

	ctx.raise_if_rejected()

	doc.update(extras)
	if not existing:
		# On update the stored code is kept as it is (it is the key, matched
		# case-insensitively, e.g. "JO" finds "jo").
		doc.set(spec.code_field, code)
	if name:
		doc.set(spec.name_field, name)
	if parent:
		doc.parent_item_group = parent

	if existing:
		doc.save(ignore_permissions=True)
		ctx.status = "Updated"
	else:
		doc.insert(ignore_permissions=True)
	remember(spec.doctype, doc.name)
	return doc


def processor(kind):
	return lambda raw, ctx: process(kind, raw, ctx)
