"""API Settings > URL used to hold the full Insert POS address
(e.g. http://192.168.70.70:85/api/agreement/insert). It is now the Base URL
shared by every outgoing API, so the path is removed."""

import frappe

OLD_PATH = "/api/agreement/insert"


def execute():
	url = (frappe.db.get_single_value("API Settings", "url") or "").strip()
	if url.rstrip("/").endswith(OLD_PATH):
		frappe.db.set_single_value("API Settings", "url", url.rstrip("/")[: -len(OLD_PATH)])
	# Insert POS (Update Price) was always on before it had its own switch.
	if not frappe.db.sql(
		"select 1 from tabSingles where doctype='API Settings' and field='send_update_price_enabled'"
	):
		frappe.db.set_single_value("API Settings", "send_update_price_enabled", 1)
