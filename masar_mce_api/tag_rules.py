"""Tag rules shared by every receive API.

1. Mandatory tags = the API's own required tags + every mandatory field of
   the target DocType (read from the live meta, so a field made mandatory
   later by a Property Setter or Custom Field is required automatically).
   All missing tags of a record are reported together.
2. Extra tags: a tag that is not part of the API contract but is a field of
   the target DocType is accepted, type-checked and saved on the document.
   A tag that is not a field (or cannot be set from outside) is ignored and
   reported back as a warning - it never rejects the record.
"""

from datetime import datetime

import frappe
from frappe import _
from frappe.model import default_fields, no_value_fields, table_fields

from masar_mce_api.master_data import masters

# Never settable from a payload, whatever the DocType.
PROTECTED_FIELDS = frozenset(
	(*default_fields, "naming_series", "amended_from", "workflow_state", "status", "parent", "parentfield", "parenttype")
)

DATE_FORMATS = ("%Y-%m-%d", "%d/%m/%Y")
DATETIME_FORMATS = ("%Y-%m-%d %H:%M:%S", "%d/%m/%Y %H:%M:%S", "%Y-%m-%d %H:%M", "%d/%m/%Y %H:%M")
TIME_FORMATS = ("%H:%M:%S", "%H:%M")
NUMBER_TYPES = ("Float", "Currency", "Percent")
TEXT_TYPES = (
	"Data", "Small Text", "Text", "Long Text", "Text Editor", "Code", "Markdown Editor",
	"HTML Editor", "Phone", "Autocomplete", "Barcode", "Color", "Password", "Signature",
)


def is_empty(value):
	if value is None:
		return True
	if isinstance(value, str):
		return not value.strip()
	return isinstance(value, (list, dict)) and not value


def doctype_required_tags(doctype, field_tags=None, api_fills=()):
	"""Tag names of the DocType's mandatory fields that the API does not fill
	itself. field_tags maps a fieldname to the tag that carries it (e.g.
	Supplier.custom_supplier_code -> supplier_code). Fields with a default and
	table fields (each API validates its own rows) are skipped."""
	field_tags = field_tags or {}
	tags = []
	for df in frappe.get_meta(doctype).fields:
		if not df.reqd or df.fieldtype in table_fields or df.fieldtype in no_value_fields:
			continue
		if df.fieldname in api_fills or df.default not in (None, ""):
			continue
		tags.append(field_tags.get(df.fieldname, df.fieldname))
	return tags


def missing_tags(raw, api_required, doctype=None, field_tags=None, api_fills=()):
	required = list(api_required)
	if doctype:
		required += doctype_required_tags(doctype, field_tags, api_fills)
	return [tag for tag in dict.fromkeys(required) if is_empty(raw.get(tag))]


def check_required(ctx, raw, api_required, doctype=None, field_tags=None, api_fills=()):
	"""Records one rejection listing every missing mandatory tag (and puts the
	list in the response as missing_tags). Returns the set of missing tags so
	the field-level checks can skip them."""
	missing = missing_tags(raw, api_required, doctype, field_tags, api_fills)
	if missing:
		ctx.reject(_("Missing mandatory tags: {0}").format(", ".join(missing)))
		ctx.extra["missing_tags"] = missing
	return set(missing)


def check_not_emptied(ctx, raw, tags):
	"""Update mode: a mandatory tag may be left out, but not sent empty."""
	for tag in tags:
		if tag in raw and is_empty(raw.get(tag)):
			ctx.reject(_("{0} cannot be empty").format(tag))


def _parse_date(value, formats):
	for fmt in formats:
		try:
			return datetime.strptime(value, fmt)
		except ValueError:
			pass
	return None


def parse_value(df, value):
	"""(parsed, error) for one received value against a field definition."""
	ftype = df.fieldtype
	if isinstance(value, (dict, list)):
		return None, _("must be a single value, not an object or list")

	if ftype == "Check":
		if isinstance(value, bool):
			return int(value), None
		text = str(value).strip().lower()
		if text in ("1", "true", "yes"):
			return 1, None
		if text in ("0", "false", "no"):
			return 0, None
		return None, _("must be 0 or 1: {0}").format(value)

	if ftype == "Int":
		try:
			number = float(value)
		except (TypeError, ValueError):
			return None, _("must be a whole number: {0}").format(value)
		if not number.is_integer():
			return None, _("must be a whole number: {0}").format(value)
		return int(number), None

	if ftype in NUMBER_TYPES:
		if isinstance(value, bool):
			return None, _("must be a number: {0}").format(value)
		try:
			return float(value), None
		except (TypeError, ValueError):
			return None, _("must be a number: {0}").format(value)

	text = str(value).strip()

	if ftype == "Date":
		parsed = _parse_date(text, DATE_FORMATS)
		if not parsed:
			return None, _("must be YYYY-MM-DD or dd/mm/YYYY: {0}").format(value)
		return parsed.date(), None

	if ftype == "Datetime":
		parsed = _parse_date(text, DATETIME_FORMATS) or _parse_date(text, DATE_FORMATS)
		if not parsed:
			return None, _("must be YYYY-MM-DD HH:MM:SS or dd/mm/YYYY HH:MM:SS: {0}").format(value)
		return parsed, None

	if ftype == "Time":
		parsed = _parse_date(text, TIME_FORMATS)
		if not parsed:
			return None, _("must be HH:MM:SS: {0}").format(value)
		return parsed.time(), None

	if ftype == "Link":
		# ID first, then the MCE code for the coded masters (UOM, Country, ...)
		name = masters.find(df.options, text) if df.options else text
		if not name:
			return None, _("{0} does not exist: {1}").format(_(df.options), text)
		return name, None

	if ftype == "Select":
		options = [o for o in (df.options or "").split("\n") if o.strip()]
		if options and text not in options:
			return None, _("invalid value {0}. Allowed values: {1}").format(text, ", ".join(options))
		return text, None

	if ftype in TEXT_TYPES or ftype == "Dynamic Link":
		return (value if isinstance(value, str) else text), None

	return value, None


def extra_values(raw, known, doctype, reasons, warnings, managed=(), is_update=False, prefix=""):
	"""Validated {fieldname: value} for the tags of raw that are not in known.

	- a tag that is a settable field of doctype is parsed against its type
	  (an invalid value is a rejection reason, like any other bad data);
	- a tag that is not a field, is a table / layout / system field, or is set
	  by the API itself (managed) is ignored and listed in warnings;
	- read-only and fetched fields are ignored with a warning;
	- an empty value is skipped on create; on update it clears the field,
	  unless the field is mandatory (then it is a rejection reason)."""
	meta = frappe.get_meta(doctype)
	values, unknown, not_settable = {}, [], []
	for tag, value in raw.items():
		if tag in known:
			continue
		df = meta.get_field(tag)
		if (
			not df
			or df.fieldtype in no_value_fields
			or df.fieldtype in table_fields
			or tag in PROTECTED_FIELDS
		):
			unknown.append(tag)
			continue
		if tag in managed or df.read_only or df.fetch_from or df.fieldtype in ("Read Only", "Button"):
			not_settable.append(tag)
			continue
		if is_empty(value):
			if is_update:
				if df.reqd:
					reasons.append(_("{0}{1} cannot be empty").format(prefix, tag))
				else:
					values[tag] = None
			continue
		parsed, error = parse_value(df, value)
		if error:
			reasons.append(_("{0}{1} {2}").format(prefix, tag, error))
			continue
		values[tag] = parsed

	if unknown:
		warnings.append(
			_("{0}Unknown tags ignored (not an accepted field of {1}): {2}").format(
				prefix, _(doctype), ", ".join(unknown)
			)
		)
	if not_settable:
		warnings.append(
			_("{0}Tags ignored (read-only or set by the API): {1}").format(prefix, ", ".join(not_settable))
		)
	return values
