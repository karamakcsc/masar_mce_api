// Item / Supplier / Supplier Agreement: warn when the last send to the old
// MCE system failed (custom_mce_sync_pending is set by masar_mce_api.sender).
["Item", "Supplier", "Blanket Order"].forEach((doctype) => {
    frappe.ui.form.on(doctype, {
        refresh(frm) {
            if (frm.doc.custom_mce_sync_pending) {
                frm.dashboard.set_headline_alert(
                    __("The last update was not sent to the old MCE system, so its values there are not updated yet. Save again to resend, or check MCE API Log."),
                    "orange"
                );
            }
        },
    });
});
