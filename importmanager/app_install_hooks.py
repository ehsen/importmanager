import frappe

# Functions in this will run when app will first install

def create_party_types():
    """
    This will create new party types in ERPNext for Import Manager purposes
    using direct SQL query.
    """
    try:
        # Define the party types to create
        party_types_to_create = [
            {
                "party_type": "Letter Of Credit",
                "account_type": "Payable"
            }
        ]
        
        for party_type_data in party_types_to_create:
            party_type = party_type_data["party_type"]
            account_type = party_type_data["account_type"]
            
            # Check if party type exists
            existing_party = frappe.get_list("Party Type", filters={"party_type": party_type})
            
            if len(existing_party) > 0:
                frappe.msgprint(f"Party Type '{party_type}' already exists.", alert=True)
                continue
                
            # If party type doesn't exist, create it using SQL
            creation_time = frappe.utils.now()
            query = """
                INSERT INTO `tabParty Type` 
                    (name, creation, modified, modified_by, owner, docstatus, 
                    idx, party_type, account_type, _user_tags, _comments, 
                    _assign, _liked_by)
                VALUES 
                    (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
            """
            
            values = (
                party_type,          # name
                creation_time,       # creation
                creation_time,       # modified
                'Administrator',     # modified_by
                'Administrator',     # owner
                0,                  # docstatus
                0,                  # idx
                party_type,         # party_type
                account_type,       # account_type
                None,              # _user_tags
                None,              # _comments
                None,              # _assign
                None               # _liked_by
            )
            
            frappe.db.sql(query, values)
            frappe.msgprint(f"Party Type '{party_type}' created successfully.")
        
        frappe.db.commit()
        frappe.msgprint("All party types created successfully for Import Manager app.")
        
    except Exception as e:
        frappe.log_error(f"Error creating Party Types for Import Manager: {str(e)}", "Import Manager Party Type Creation Error")
        frappe.msgprint(f"Error creating party types: {str(e)}", alert=True)

def ensure_import_naming():
    """Imports carry their own number now. A site customization that names them after the LC
    number would overwrite that number with ours on every save, so it is removed."""
    for name in frappe.get_all("Property Setter", filters={"doc_type": "ImportDoc",
            "property": ["in", ["autoname", "naming_rule"]]}, pluck="name"):
        frappe.delete_doc("Property Setter", name, ignore_permissions=True, force=True)
    frappe.clear_cache(doctype="ImportDoc")


def ensure_import_fields():
    """A cash refund must be able to name its import, like the other vouchers."""
    ensure_import_naming()
    if not frappe.db.exists("DocType", "Cash Receipt Voucher"):
        return
    from frappe.custom.doctype.custom_field.custom_field import create_custom_fields

    create_custom_fields({"Cash Receipt Voucher": [
        {"fieldname": "import_document", "label": "Import Document", "fieldtype": "Link",
         "options": "ImportDoc", "insert_after": "company", "module": "Importmanager"},
        {"fieldname": "import_charge_type", "label": "Import Charge Type", "fieldtype": "Link",
         "options": "Import Charge Type", "insert_after": "import_document", "module": "Importmanager"},
    ]})
