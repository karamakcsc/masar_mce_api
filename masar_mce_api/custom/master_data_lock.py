"""Unless API Settings > Disable Master Data Lock is checked, Item Group,
Brand, Flavor, UOM and Country are owned by MCE: they can be
created, changed or renamed only through the MCE receive APIs. Exceptions:
Administrator, users with API Settings > Master Data Editor Role, and system
operations (install, migrate, patches, tests). Deleting is not blocked."""

import frappe
from frappe import _

LOCKED_DOCTYPES = ("Item Group", "Brand", "Flavor", "UOM", "Country")


def is_edit_allowed():
	if frappe.db.get_single_value("API Settings", "disable_master_data_lock"):
		return True  # lock switched off: standard ERPNext behaviour
	if frappe.flags.get("mce_api_master_data"):
		return True  # running inside an MCE receive API
	if any(
		frappe.flags.get(flag)
		for flag in ("in_install", "in_migrate", "in_patch", "in_test", "in_setup_wizard", "in_fixtures")
	):
		return True
	if frappe.session.user == "Administrator":
		return True
	role = frappe.db.get_single_value("API Settings", "master_data_editor_role")
	return bool(role) and role in frappe.get_roles()


def _throw(doctype):
	frappe.throw(
		_(
			"{0} can only be created or changed through the MCE API. Ask a user with the Master Data Editor Role (API Settings) if a manual change is needed."
		).format(_(doctype)),
		frappe.PermissionError,
		title=_("Managed by MCE API"),
	)


def validate(doc, method=None):
	if not is_edit_allowed():
		_throw(doc.doctype)


def before_rename(doc, method=None, *args, **kwargs):
	if not is_edit_allowed():
		_throw(doc.doctype)
