import frappe

from masar_mce_api.sender import send_update_price


def on_submit(self, method):
    create_pos_item(self)


def create_pos_item(self):
    """Update Price (Insert POS): only a Pricing Sheet created manually by a
    user is sent. The sheet auto-created / synced from a Supplier Agreement
    (from_agreement = 1) never is. Payload: see masar_mce_api.sender."""
    if self.get("from_agreement") or not self.blanket_order:
        return
    agreement = frappe.get_doc("Blanket Order", self.blanket_order)
    if agreement.docstatus == 1 and agreement.custom_status == "Active":
        send_update_price(self, agreement)
