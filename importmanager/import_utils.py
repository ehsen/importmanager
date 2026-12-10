import frappe
from frappe.utils import nowdate,datetime
from erpnext.accounts.utils import get_fiscal_year as erp_get_fiscal_year
from erpnext import get_default_cost_center
from erpnext.controllers.taxes_and_totals import get_itemised_tax_breakup_data
import time
from frappe.exceptions import TimestampMismatchError
from frappe.model.naming import make_autoname

# Excluded misc import charge types (not shown, not counted in calculations)
EXCLUDED_MISC_CHARGE_TYPES = ("LC Margin", "LC Retirement", "Wire Transfer")

def create_journal_voucher(title, posting_date, accounts,import_document=None):
    """
    Create a Journal Voucher (Journal Entry) in ERPNext.

    :param title: Title for the Journal Voucher.
    :param posting_date: Date for the Journal Entry (e.g., '2024-12-07').
    :param accounts: List of account details (each dict with account, debit, credit, and cost_center if needed).
                     Example:
                     [
                         {"account": "Debtors - CO", "debit": 1000, "credit": 0},
                         {"account": "Sales - CO", "debit": 0, "credit": 1000},
                     ]
    :return: Name of the created Journal Entry.
    """
    # Determine company from accounts or import_document
    company = None
    if import_document:
        # Try to get company from ImportDoc or Landed Cost Voucher
        try:
            import_doc = frappe.get_doc("ImportDoc", import_document)
            company = import_doc.company
        except Exception:
            try:
                lcv_doc = frappe.get_doc("Landed Cost Voucher", import_document)
                company = lcv_doc.company
            except Exception:
                pass
    if not company and accounts:
        # Try to get company from account (first account's company)
        acc_name = accounts[0].get("account")
        if acc_name:
            company = frappe.get_cached_value("Account", acc_name, "company")
    if not company:
        frappe.throw("Unable to determine company for round off calculation.")

    # 1. Round all amounts to nearest integer
    for acc in accounts:
        acc["debit"] = round(acc.get("debit", 0), 0)
        acc["credit"] = round(acc.get("credit", 0), 0)

    # 2. Calculate totals
    total_debit = sum(acc.get("debit", 0) for acc in accounts)
    total_credit = sum(acc.get("credit", 0) for acc in accounts)
    diff = total_debit - total_credit

    # 3. Add round off entry if needed
    if abs(diff) > 0:
        round_off_account = frappe.get_cached_value("Company", company, "round_off_account")
        if not round_off_account:
            frappe.throw("Please set Round Off Account in Company settings.")
        if diff > 0:
            accounts.append({"account": round_off_account, "debit": 0, "credit": abs(diff)})
        else:
            accounts.append({"account": round_off_account, "debit": abs(diff), "credit": 0})

    # Create a new Journal Entry document
    jv = frappe.new_doc("Journal Entry")
    jv.is_system_generated = 1 # All entries via this method shoudl be marked as system generated
    jv.title = title
    jv.posting_date = posting_date or nowdate()
    jv.voucher_type = "Journal Entry" 
    if import_document is not None:
        jv.custom_import_document = import_document

    # Add accounts to the Journal Entry
    for acc in accounts:
        jv.append("accounts", {
            "account": acc["account"],
            "debit_in_account_currency": acc.get("debit", 0),
            "credit_in_account_currency": acc.get("credit", 0),
            "cost_center": acc.get("cost_center", None),
            "party_type":acc.get("party_type",None),
            "party":acc.get("party",None),
        })

    # Validate and save the document
    jv.insert()
    jv.submit()
    return jv.name


def create_gl_entries(posting_date, accounts, company):
    """
    Create GL Entries in ERPNext.

    :param posting_date: Date for the GL Entries (e.g., '2024-12-07').
    :param accounts: List of account details (each dict with account, debit, credit, and cost_center if needed).
                     Example:
                     [
                         {"account": "Debtors - CO", "debit": 1000, "credit": 0},
                         {"account": "Sales - CO", "debit": 0, "credit": 1000},
                     ]
    :param against_voucher_type: (Optional) Type of the voucher for the entry.
    :param against_voucher: (Optional) The voucher for which the GL entry is created.
    :return: List of GL Entry names or an error message.
    """
    
    print(accounts)
    # Prepare GL Entry details
    gl_entries = []
    for acc in accounts:
        gl_entry = frappe.new_doc("GL Entry")
        gl_entry.posting_date = posting_date or nowdate()
        gl_entry.account = acc["account"]
        gl_entry.debit = acc.get("debit", 0)
        gl_entry.credit = acc.get("credit", 0)
        gl_entry.cost_center = acc.get("cost_center", get_default_cost_center(company))
        gl_entry.party_type = acc.get("party_type", None)
        gl_entry.party = acc.get("party", None)
        gl_entry.company = company

        
        gl_entry.voucher_type = acc.get("voucher_type",None)
        gl_entry.voucher_no = acc.get("voucher_no",None)
        gl_entry.voucher_subtype = acc.get("voucher_subtype",None)
        gl_entry.against = acc.get("against",None)

        # Insert GL Entry one by one (instead of bulk insert)
        try:
            gl_entry.insert()  # This will trigger validation and insert each entry individually
            gl_entries.append(gl_entry)
        except Exception as e:
            frappe.log_error(f"Error inserting GL Entry: {str(e)}", "GL Entry Insertion Error")

    # Return the list of names of successfully inserted entries
    return [entry.name for entry in gl_entries]


    

def get_sales_tax_entries(lcv_item,company):
    accounts_list = []
    debit_dict = {'account':company.custom_sales_tax_input_account,'debit':lcv_item.custom_stamnt,'credit':0}
    credit_dict = {'account':company.custom_default_gov_payable_account,'party_type':'Government','party':'Pakistan Customs','debit':0,'credit':lcv_item.custom_stamnt}
    accounts_list.append(debit_dict)
    accounts_list.append(credit_dict)
    return accounts_list

def get_additional_sales_tax_entries(lcv_item,company):
    accounts_list = []
    debit_dict = {'account':company.custom_sales_tax_input_account,'debit':lcv_item.custom_ast,'credit':0}
    credit_dict = {'account':company.custom_default_gov_payable_account,'party_type':'Government','party':'Pakistan Customs','debit':0,'credit':lcv_item.custom_ast}
    accounts_list.append(debit_dict)
    accounts_list.append(credit_dict)
    return accounts_list

def get_advance_income_tax_entries(lcv_item,company):
    accounts_list = []
    debit_dict = {'account':company.custom_advance_income_tax,'debit':lcv_item.custom_it,'credit':0}
    credit_dict = {'account':company.custom_default_gov_payable_account,'party_type':'Government','party':'Pakistan Customs','debit':0,'credit':lcv_item.custom_it}
    accounts_list.append(debit_dict)
    accounts_list.append(credit_dict)
    return accounts_list

def get_custom_duty_entries(lcv_item,company):
    accounts_list = []
    debit_dict = {'account':company.custom_unallocated_import_charges_account,'debit':lcv_item.custom_cd,'credit':0}
    credit_dict = {'account':company.custom_default_gov_payable_account,'party_type':'Government','party':'Pakistan Customs','debit':0,'credit':lcv_item.custom_cd}
    accounts_list.append(debit_dict)
    accounts_list.append(credit_dict)
    return accounts_list

def get_additional_custom_duty_entries(lcv_item,company):
    accounts_list = []
    debit_dict = {'account':company.custom_unallocated_import_charges_account,'debit':lcv_item.custom_acd,'credit':0}
    credit_dict = {'account':company.custom_default_gov_payable_account,'party_type':'Government','party':'Pakistan Customs','debit':0,'credit':lcv_item.custom_acd}
    accounts_list.append(debit_dict)
    accounts_list.append(credit_dict)
    return accounts_list

def get_cess_amount_entries(lcv_item,company):
    accounts_list = []
    debit_dict = {'account':company.custom_unallocated_import_charges_account,'debit':lcv_item.custom_cess_amount,'credit':0}
    credit_dict = {'account':company.custom_default_gov_payable_account,'party_type':'Government','party':'Sindh Excise and Taxation','debit':0,'credit':lcv_item.custom_cess_amount}
    accounts_list.append(debit_dict)
    accounts_list.append(credit_dict)
    return accounts_list

def get_assessment_variance_transfer_entry(lcv_item,company):
    accounts_list = []
    debit_dict = {'account':company.custom_unallocated_import_charges_account,'debit':lcv_item.custom_base_assessment_difference,'credit':0}
    credit_dict = {'account':company.custom_default_import_assessment_charge_account,'debit':0,'credit':lcv_item.custom_base_assessment_difference}
    accounts_list.append(debit_dict)
    accounts_list.append(credit_dict)
    return accounts_list

def create_consolidated_import_taxes_jv(landed_cost_voucher):
    """
    Creates consolidated journal entries for import taxes from landed cost voucher.
    Creates one JV for assessment variance and one JV for all other tax entries.
    Includes GD number in JV titles.
    
    Args:
        landed_cost_voucher: Name of the Landed Cost Voucher
    """
    lcv_doc = frappe.get_doc("Landed Cost Voucher", landed_cost_voucher)
    company = frappe.get_cached_doc("Company", lcv_doc.company)
    
    # Get GD number from ImportDoc
    import_doc = frappe.get_doc("ImportDoc", lcv_doc.custom_import_document)
    gd_no = import_doc.gd_no if import_doc.gd_no else "NO-GD"

    return post_import_tax_journals(lcv_doc.get("items"), company, lcv_doc.posting_date, gd_no, lcv_doc.custom_import_document)


def post_import_tax_journals(rows, company, posting_date, gd_no, import_document):
    """Tax journals for the rows of a GD (Landed Cost Items or Goods Declaration shares).
    Returns (tax_journal, variance_journal)."""
    if isinstance(company, str):
        company = frappe.get_cached_doc("Company", company)
    tax_journal = variance_journal = None
    # Initialize lists for different types of entries
    regular_tax_entries = []
    assessment_entries = []
    
    for item in rows:
        try:
            # Collect assessment variance entries
            if item.custom_base_assessment_difference > 0:
                assessment_entries.extend(get_assessment_variance_transfer_entry(item, company))
            
            # Collect all other tax entries
            if item.custom_stamnt > 0:
                regular_tax_entries.extend(get_sales_tax_entries(item, company))
            if item.custom_ast > 0:
                regular_tax_entries.extend(get_additional_sales_tax_entries(item, company))
            if item.custom_it > 0:
                regular_tax_entries.extend(get_advance_income_tax_entries(item, company))
            if item.custom_cd > 0:
                regular_tax_entries.extend(get_custom_duty_entries(item, company))
            if item.custom_acd > 0:
                regular_tax_entries.extend(get_additional_custom_duty_entries(item, company))
            if item.custom_cess_amount > 0:
                regular_tax_entries.extend(get_cess_amount_entries(item, company))
                
        except Exception as e:
            frappe.log_error(message=f"{str(e)}", title="Error Creating Import Tax JVs")
            frappe.throw("Error Creating Import Tax JVs. Please Contact Support")

    # Create separate JV for assessment variance
    

    if assessment_entries:
        variance_journal = create_journal_voucher(
            f"Assessment Variance Transfer - GD-{gd_no}",
            posting_date,
            assessment_entries,
            import_document=import_document
        )
    

    # Create consolidated JV for all other tax entries
    if regular_tax_entries:
        # Group entries by account, party_type, and party
        consolidated_entries = {}
        
        for entry in regular_tax_entries:
            # Create unique key for grouping
            key = (
                entry["account"],
                entry.get("party_type", ""),
                entry.get("party", "")
            )
            
            if key in consolidated_entries:
                # Add to existing entry
                consolidated_entries[key]["debit"] += entry.get("debit", 0)
                consolidated_entries[key]["credit"] += entry.get("credit", 0)
            else:
                # Create new entry
                consolidated_entries[key] = {
                    "account": entry["account"],
                    "debit": entry.get("debit", 0),
                    "credit": entry.get("credit", 0),
                    "party_type": entry.get("party_type"),
                    "party": entry.get("party")
                }
        
        # Convert consolidated entries to list
        final_entries = list(consolidated_entries.values())
        
        # Create single JV for all tax entries
        tax_journal = create_journal_voucher(
            f"Consolidated Import Taxes - GD-{gd_no}",
            posting_date,
            final_entries,
            import_document=import_document
        )
    return tax_journal, variance_journal


def create_import_taxes_jv(landed_cost_voucher):
    lcv_doc = frappe.get_doc("Landed Cost Voucher",landed_cost_voucher)
    company = frappe.get_cached_doc("Company",lcv_doc.company)
    # Loop over LCV items
    
    

    for item in lcv_doc.get("items"):
        try:
            if item.custom_stamnt > 0:
                
                create_journal_voucher("ST PakistanCustoms",lcv_doc.posting_date,get_sales_tax_entries(item,company),
                                    import_document=lcv_doc.custom_import_document)
            
            if item.custom_ast > 0:
                
                create_journal_voucher("AST PakistanCustoms",lcv_doc.posting_date,get_additional_sales_tax_entries(item,company),
                                    import_document=lcv_doc.custom_import_document)
            
            if item.custom_it > 0:
                create_journal_voucher("IT PakistanCustoms",lcv_doc.posting_date,get_advance_income_tax_entries(item,company),
                                    import_document=lcv_doc.custom_import_document)
            
            if item.custom_cd > 0:
                create_journal_voucher("CD PakistanCustoms",lcv_doc.posting_date,get_custom_duty_entries(item,company),
                                    import_document=lcv_doc.custom_import_document)
            
            if item.custom_acd > 0:
                create_journal_voucher("ACD PakistanCustoms",lcv_doc.posting_date,get_additional_custom_duty_entries(item,company),
                                    import_document=lcv_doc.custom_import_document)
            
            if item.custom_cess_amount > 0:
                create_journal_voucher("Cess Sindh Excise and Taxation",lcv_doc.posting_date,get_cess_amount_entries(item,company),
                                    import_document=lcv_doc.custom_import_document)
            
            if item.custom_base_assessment_difference > 0:
                create_journal_voucher("Assessment Variance Transfer",lcv_doc.posting_date,get_assessment_variance_transfer_entry(item,company),
                                    import_document=lcv_doc.custom_import_document)
            
        
        except Exception as e:
            frappe.log_error(message=f"{str(e)}",title="Error Creating Import Jvs")
            frappe.throw("Error Creating Import JVs. Please Contact Support")

def get_item_qty_for_assessment(lcv_doc_item):
    import_settings = frappe.get_single("Import Manager Settings")
    if import_settings.item_qty_source_for_assessment == "Purchase Invoice":
        return lcv_doc_item.qty
    else:
        return lcv_doc_item.custom_no_of_units

def calculate_assessed_value(lcv_doc_item):
    
    try:
        incoterm = frappe.get_doc(lcv_doc_item.receipt_document_type,lcv_doc_item.receipt_document).incoterm 
        
        if incoterm is None:
            incoterm = "Cost and Freight"
        
        ex_assess_value = lcv_doc_item.custom_assessed_value_per_unit * get_item_qty_for_assessment(lcv_doc_item)
        custom_cfr_value = ex_assess_value
        frappe.db.set_value("Landed Cost Item", lcv_doc_item.name, 'custom_cfr_value', custom_cfr_value)
        lcv_doc_item.custom_cfr_value = custom_cfr_value



        custom_landing_charges__1 = round((ex_assess_value + lcv_doc_item.custom_insurance) * 0.01,2)
        frappe.db.set_value("Landed Cost Item", lcv_doc_item.name, 'custom_landing_charges__1', custom_landing_charges__1)
        lcv_doc_item.custom_landing_charges__1 = custom_landing_charges__1

        
        custom_assessed_value = lcv_doc_item.custom_cfr_value + lcv_doc_item.custom_landing_charges__1 + lcv_doc_item.custom_insurance
        frappe.db.set_value("Landed Cost Item", lcv_doc_item.name, 'custom_assessed_value',custom_assessed_value)
        lcv_doc_item.custom_assessed_value = custom_assessed_value
        
        custom_base_assessed_value = round(lcv_doc_item.custom_assessed_value * lcv_doc_item.custom_exchange_rate)
        frappe.db.set_value("Landed Cost Item", lcv_doc_item.name, 'custom_base_assessed_value', custom_base_assessed_value)
        lcv_doc_item.custom_base_assessed_value = custom_base_assessed_value



    except Exception as e:
        frappe.log_error(message=f"{e}",title="Error in calcualte assessed alue")





def calculate_import_assessment(lcv_doc):
    print(f"lcv doc items are {lcv_doc.items}")
    for item in lcv_doc.items:
        calculate_assessed_value(item)
        calculate_import_taxes(item, lcv_doc)

def get_taxes_by_category(tax_template_name):
    query = """
            select custom_tax_category,tax_rate,custom_fixed_tax_amount,custom_fixed_tax_basis,custom_fixed_tax_uom from `tabItem Tax Template Detail` where parent = '{tax_template_name}';
            """.format(tax_template_name=tax_template_name)
    result = frappe.db.sql(query,as_dict=1)
    taxes_dict = {}
    fixed_taxes = {}
    for item in result:
        fixed_tax_dict = {}
        taxes_dict[item['custom_tax_category']] = item['tax_rate']
        
        fixed_tax_dict['custom_fixed_tax_amount'] = item['custom_fixed_tax_amount']
        fixed_tax_dict['custom_fixed_tax_basis'] = item['custom_fixed_tax_basis']
        fixed_tax_dict['custom_fixed_tax_uom'] = item['custom_fixed_tax_uom']

        fixed_taxes[item['custom_tax_category']] = fixed_tax_dict
        
    
    
            
    taxes_dict['fixed_taxes'] = fixed_taxes
    return taxes_dict

def get_fixed_tax_amount_by_category(tax_dict,tax_category,lcv_item):
    fixed_taxes = tax_dict.get('fixed_taxes',{})
    fixed_tax_dict = fixed_taxes.get(tax_category,{})
    
    # Ensure fixed_tax_dict is a dictionary, not an integer
    if not isinstance(fixed_tax_dict, dict):
        return 0
    
    fixed_tax_amount = fixed_tax_dict.get('custom_fixed_tax_amount')
    # Check if fixed_tax_amount is None or <= 0
    if fixed_tax_amount is None or fixed_tax_amount <= 0:
        return 0
    
    fixed_tax_basis = fixed_tax_dict.get('custom_fixed_tax_basis',0)
    fixed_tax_uom = fixed_tax_dict.get('custom_fixed_tax_uom',0)
    if lcv_item.custom_quantity_unit_type != fixed_tax_uom:
        return 0
    
    final_fixed_tax_calculation = lcv_item.custom_no_of_units * fixed_tax_amount

    return final_fixed_tax_calculation

def get_fixed_tax_amount(lcv_item):
    pass

# Original problematic line:
# lcv_item.custom_cd = round((tax_dict.get('CD',0)/100 *lcv_item.custom_base_assessed_value)+get_fixed_tax_amount_by_category(tax_dict,'CD',lcv_item),0)



def calculate_import_taxes(lcv_item, lcv_doc=None):
    import_settings = frappe.get_single("Import Manager Settings")
    imported_stock_valuation_basis = import_settings.imported_stock_valuation_basis
    # Use the in-memory parent doc when the caller has it (calculate_import_assessment
    # runs from validate(), before the parent is written to the DB on a fresh
    # insert - frappe.get_doc(..., lcv_item.parent) would raise DoesNotExistError
    # in that case since the row only exists in memory at that point).
    if lcv_doc is None:
        lcv_doc = frappe.get_doc("Landed Cost Voucher",lcv_item.parent)
    item = frappe.get_doc("Item",lcv_item.item_code)
    tax_list = frappe.get_list("Item Tax Template",filters={'custom_customs_tariff_number':item.customs_tariff_number,
                                                            'custom_country_of_origin':lcv_doc.custom_country_of_origin},
                               fields=['name'],pluck='name')
    if len(tax_list) > 0:
        # get taxes here
        """
        All GD taxes will be rounded off, we are forcing it from backend,
        but I think it should be avoided, will be dealt later on
        """
        if lcv_doc.custom_manual_data_entry != 1:
            tax_dict = get_taxes_by_category(tax_list[0])
            
            #lcv_item.custom_cd = 46512
            #lcv_item.custom_custom_duty = 
            custom_cd = round((tax_dict.get('CD',0)/100 *lcv_item.custom_base_assessed_value)+get_fixed_tax_amount_by_category(tax_dict,'CD',lcv_item),0)
            #frappe.log_error(message=f"DEBUG taxdic.get {tax_dict.get('CD',0)/100}",title="tax dict debugging")
            
            frappe.db.set_value("Landed Cost Item", lcv_item.name, 'custom_cd', custom_cd)
            lcv_item.custom_cd = custom_cd

            custom_acd = round(tax_dict.get('ACD',0)/100 * lcv_item.custom_base_assessed_value,0)
            frappe.db.set_value("Landed Cost Item", lcv_item.name, 'custom_acd', custom_acd)
            lcv_item.custom_acd = custom_acd
            

            amount_for_sales_tax = round(lcv_item.custom_base_assessed_value + custom_cd + custom_acd,0)
            
            custom_ast = round(tax_dict.get('AST',0)/100 * amount_for_sales_tax,0)
            custom_stamnt = round(tax_dict.get('Sales Tax',0)/100 * amount_for_sales_tax,0)
            frappe.db.set_value("Landed Cost Item", lcv_item.name, 'custom_ast', custom_ast)
            lcv_item.custom_ast = custom_ast

            frappe.db.set_value("Landed Cost Item", lcv_item.name, 'custom_stamnt', custom_stamnt)
            lcv_item.custom_stamnt = custom_stamnt


            amount_for_it = round(amount_for_sales_tax + custom_ast + custom_stamnt,0) + lcv_item.custom_fixed_surcharge_ait
            custom_it = round(tax_dict.get('IT',0)/100 * amount_for_it,0)
            frappe.db.set_value("Landed Cost Item", lcv_item.name, 'custom_it', custom_it)
            lcv_item.custom_it = custom_it
        
        custom_total_duties_and_taxes = lcv_item.custom_cd+lcv_item.custom_acd+lcv_item.custom_stamnt + lcv_item.custom_ast+lcv_item.custom_it
        frappe.db.set_value("Landed Cost Item", lcv_item.name, 'custom_total_duties_and_taxes', custom_total_duties_and_taxes)
        lcv_item.custom_total_duties_and_taxes = custom_total_duties_and_taxes

        # If imported stock valuation basis is Custom Assessed Value, then calculate base assessment difference
        # Assessment difference is not applicable for IAS2 Inventory
        if import_settings.imported_stock_valuation_basis == "Custom Assessed Value":
            custom_base_assessment_difference = lcv_item.custom_base_assessed_value - lcv_item.amount
            frappe.db.set_value("Landed Cost Item", lcv_item.name, 'custom_base_assessment_difference', custom_base_assessment_difference)
            lcv_item.custom_base_assessment_difference = custom_base_assessment_difference
        else:
            custom_base_assessment_difference = 0
            frappe.db.set_value("Landed Cost Item", lcv_item.name, 'custom_base_assessment_difference', custom_base_assessment_difference)
            lcv_item.custom_base_assessment_difference = custom_base_assessment_difference

        lcv_item.applicable_charges = lcv_item.custom_base_assessment_difference + lcv_item.custom_cd + lcv_item.custom_acd
        frappe.db.set_value("Landed Cost Item", lcv_item.name, 'applicable_charges', lcv_item.applicable_charges)
        # Following assertion not required for IAS2 Inventory
        if imported_stock_valuation_basis == "Custom Assessed Value":
            assert(lcv_item.amount + lcv_item.custom_base_assessment_difference == lcv_item.custom_base_assessed_value)
        
        

def update_import_charges_in_import(doc):
    # This function will accumualte import charges in ImportDoc from Individual Doc
    import_charges = []
    data_dict = {}
    import_doc = frappe.get_doc("ImportDoc",doc.custom_import_document)
    for item in doc.items:
        data_dict['document_type'] = "Purchase Invoice"
        data_dict['doc_name'] = doc.name
        #data_dict['charge_item'] = item.item_name
        data_dict['import_charge_type'] = item.item_name
        data_dict['paid_to'] = doc.supplier
        data_dict['amount'] = item.amount
        data_dict['total_st'] = item.custom_st
        data_dict['total_incl_tax'] = item.custom_total_incl_tax
        #data_dict['purchase_invoice_item'] = item.name
        import_doc.append("linked_import_charges",data_dict)
    
    import_doc.save()

def update_line_items(import_doc_name):
    linked_items = []
    linked_pi = frappe.get_list("Purchase Invoice",filters={'docstatus':1,"custom_purchase_invoice_type":"Import",
                                                               "custom_import_document":import_doc_name},fields=['name'],pluck='name',ignore_permissions=True)
    
    linked_items = frappe.get_list('Purchase Invoice Item',filters={'parent':['in',linked_pi]},fields=['name'],pluck='name',ignore_permissions=True)
    print(linked_items)
    import_doc = frappe.get_doc("ImportDoc",import_doc_name)
    data_dict = {}
    import_doc.items = []
    for item in linked_items:
        pi_item = frappe.get_doc("Purchase Invoice Item",item,ignore_permissions=True)
        data_dict['purchase_invoice'] = pi_item.parent
        data_dict['item_code'] = pi_item.item_code
        data_dict['item_name'] = pi_item.item_name
        data_dict['uom'] = pi_item.uom
        data_dict['qty'] = pi_item.qty
        data_dict['amount'] = pi_item.base_amount
        data_dict['purchase_receipt_item']  = pi_item.name
        import_doc.append("items",data_dict)
    
    import_doc.save()

TAX_KEYS = ("custom_cd", "custom_acd", "custom_cess_amount", "custom_stamnt", "custom_ast", "custom_it",
            "custom_base_assessed_value", "custom_base_assessment_difference")


def get_import_tax_rows(import_doc_name):
    """Duty and tax per declared invoice line, from submitted Goods Declarations and from the
    older "Import" Landed Cost Vouchers. RD is part of custom duty, as it posts."""
    legacy = frappe.db.sql(
        """select v.name as voucher, 'Landed Cost Voucher' as voucher_type, i.item_code, i.purchase_receipt_item,
            i.custom_cd, i.custom_acd, i.custom_cess_amount, i.custom_stamnt, i.custom_ast, i.custom_it,
            i.custom_base_assessed_value, i.custom_base_assessment_difference
        from `tabLanded Cost Item` i join `tabLanded Cost Voucher` v on v.name = i.parent
        where v.docstatus = 1 and v.custom_landed_cost_voucher_type = 'Import' and v.custom_import_document = %s
        and not exists (select 1 from `tabGoods Declaration` g where g.migrated_from = v.name and g.docstatus = 1)""",
        import_doc_name, as_dict=True)
    declared = frappe.db.sql(
        """select d.name as voucher, 'Goods Declaration' as voucher_type, i.item_code,
            i.purchase_invoice_item as purchase_receipt_item, i.cd + i.rd as custom_cd, i.acd as custom_acd,
            i.cess as custom_cess_amount, i.sales_tax as custom_stamnt, i.ast as custom_ast, i.income_tax as custom_it,
            i.assessed_value as custom_base_assessed_value, i.assessment_difference as custom_base_assessment_difference
        from `tabGD Item` i join `tabGoods Declaration` d on d.name = i.parent
        where d.docstatus = 1 and d.import_document = %s""",
        import_doc_name, as_dict=True)
    return legacy + declared


def get_customs_duty(import_doc_name):
    names = {"custom_cd": "custom_duty", "custom_acd": "acd", "custom_cess_amount": "cess",
             "custom_stamnt": "stamnt", "custom_ast": "ast", "custom_it": "it"}
    total = {v: 0 for v in names.values()}
    item_wise_duty = {}
    rows = get_import_tax_rows(import_doc_name)
    for row in rows:
        by_item = item_wise_duty.setdefault(row.item_code, {v: 0 for v in names.values()})
        for field, key in names.items():
            total[key] += row.get(field) or 0
            by_item[key] += row.get(field) or 0
    return {'landed_cost_voucher_name': rows[0].voucher if rows else None,
            'voucher_type': rows[0].voucher_type if rows else None,
            'item_wise_duty': item_wise_duty, 'total': total}


def update_misc_import_charges(import_doc_name):
    # This function will fetch all charges not covered in service invoices
    # For now it ll deal with LC Charges/ Any Exchange Gains/Losses
    import_doc = frappe.get_doc("ImportDoc",import_doc_name)
    lc_settlements = frappe.get_list("LC Settlement",filters={'import_document':import_doc_name,'docstatus':1},fields=['name','lc_charges','letter_of_credit_to_settle'],ignore_permissions=True
    )
    print(lc_settlements)
    if len(lc_settlements) > 0:
        lc_doc = frappe.get_doc("Letter Of Credit",lc_settlements[0]['letter_of_credit_to_settle'],ignore_permissions=True)
        
        data_dict = {}
        for item in lc_settlements:
            data_dict['document_type'] = 'LC Settlement'
            data_dict['document_name'] = item['name']
            data_dict['import_charge_type'] = "LC Charges"
            data_dict['paid_to'] = lc_doc.issuing_bank
            data_dict['amount'] = item['lc_charges']
            import_doc.append("linked_misc_import_charges",data_dict)

    lcv_data = get_customs_duty(import_doc_name)
 
    custom_data = lcv_data['total']
    
    total_customs_duty = custom_data['custom_duty'] + custom_data['acd']
    total_cess = custom_data['cess']
    lcv_doc = lcv_data['landed_cost_voucher_name']
    
    print(f"lcv data is {lcv_data}")
    print(f"Total Custom Duty is {total_customs_duty}")
    # Only add customs duty entries if there are actual LCV documents
    if total_customs_duty >= 0 and lcv_doc:
        import_doc.append("linked_misc_import_charges", {'import_charge_type':'Customs Duty',
        'amount':total_customs_duty,'document_type':lcv_data.get('voucher_type') or 'Landed Cost Voucher','document_name':lcv_doc,
        'paid_to':'Pakistan Customs'})
        print('appended row')
    
    if total_cess > 0 and lcv_doc:
        import_doc.append("linked_misc_import_charges", {'import_charge_type':'Cess',
        'amount':total_cess,'document_type':lcv_data.get('voucher_type') or 'Landed Cost Voucher','document_name':lcv_doc,
        'paid_to':'Sindh Excise and Taxation'})
    
    

    import_doc.save()

def update_unallocated_misc_charges_jv(import_doc_name):
    """
    Update the ImportDoc's misc import charges based on related Journal Entries.
    
    Only accounts marked with custom_consider_for_import_costing are processed.
    - Debit amounts are added as positive charges
    - Credit amounts are added as negative charges
    Throws error if no valid accounts found in JE, without saving ImportDoc.

    :param import_doc_name: Name of the ImportDoc to update.
    """
    import_doc = frappe.get_doc("ImportDoc", import_doc_name)
    
    # Get the default unallocated import charges account from the Company document
    company = frappe.get_doc("Company", import_doc.company)
    unallocated_import_charges_account = company.custom_unallocated_import_charges_account

    if not unallocated_import_charges_account:
        frappe.throw(f"Please set 'Default Unallocated Import Charges Account' in the Company {import_doc.company}.")

    # Fetch submitted Journal Entries related to the ImportDoc
    journal_entries = frappe.get_list(
        "Journal Entry",
        filters={"custom_import_document": import_doc_name, "docstatus": 1, "is_system_generated": 0},
        ignore_permissions=True,
        fields=["name"]
    )
    
    if not journal_entries:
        return

    # Process each Journal Entry and update misc import charges
    for je in journal_entries:
        je_doc = frappe.get_doc("Journal Entry", je["name"], ignore_permissions=True)
        
        # Collect valid accounts marked for import costing and invalid accounts
        valid_accounts = []
        invalid_accounts = []
        
        for account in je_doc.accounts:
            account_obj = frappe.get_doc("Account", account.account)
            
            # Check if account is marked for import costing
            if account_obj.custom_consider_for_import_costing:
                valid_accounts.append(account)
            else:
                invalid_accounts.append({
                    "account": account.account,
                    "debit": account.debit_in_account_currency,
                    "credit": account.credit_in_account_currency
                })
        
        # Validation: Throw error if no valid accounts found
        if not valid_accounts:
            # Build detailed log message
            detail_msg = f"Journal Entry {je_doc.name} has no accounts marked for import costing.\n\n"
            detail_msg += "Accounts in this Journal Entry:\n"
            
            for acc in invalid_accounts:
                debit_str = f"Debit: {acc['debit']}" if acc['debit'] > 0 else ""
                credit_str = f"Credit: {acc['credit']}" if acc['credit'] > 0 else ""
                amount_str = f"({', '.join(filter(None, [debit_str, credit_str]))})"
                detail_msg += f"• {acc['account']} {amount_str}\n"
            
            detail_msg += "\nPlease mark the relevant accounts with 'Consider For Import Costing' checkbox in Account master."
            
            # Log detailed error for debugging
            frappe.log_error(message= detail_msg, title=f"Import Costing Setup Issue - {je_doc.name}")
            
            # Throw short, concise error message
            frappe.msgprint(f"Journal Entry {je_doc.name}: No accounts marked for import costing. Check Account master setup.")
        
        # Process valid accounts
        for account in valid_accounts:
            amount = 0
            
            # Determine amount: positive for debit, negative for credit
            if account.debit_in_account_currency > 0:
                amount = account.debit_in_account_currency  # positive
            elif account.credit_in_account_currency > 0:
                amount = -account.credit_in_account_currency  # negative
            
            # Only append if amount is non-zero
            if amount != 0:
                # Prepare misc charges entry
                misc_charge = {
                    "import_charge_type": je_doc.custom_import_charge_type,
                    "amount": amount,
                    "document_type": "Journal Entry",
                    "document_name": je_doc.name
                }
                
                # Include party information if available
                if account.party:
                    misc_charge["paid_to"] = account.party

                # Append the charge to ImportDoc
                import_doc.append("linked_misc_import_charges", misc_charge)

    # Save the updated ImportDoc
    import_doc.save()
    #frappe.msgprint(f"Misc import charges updated for ImportDoc {import_doc_name}.")


def update_cash_payment_vouchers(import_doc_name):
    """
    Update the ImportDoc's misc import charges based on related Cash Payment Vouchers.

    :param import_doc_name: Name of the ImportDoc to update.
    """
    import_doc = frappe.get_doc("ImportDoc", import_doc_name)
    
    # Fetch submitted Cash Payment Vouchers related to the ImportDoc
    cash_payment_vouchers = frappe.get_list(
        "Cash Payment Voucher",
        filters={"import_document": import_doc_name, "docstatus": 1},
        fields=["name"],
        ignore_permissions=True
    )
    
    if not cash_payment_vouchers:
        return

    # Process each Cash Payment Voucher and update misc import charges
    for cpv in cash_payment_vouchers:
        cpv_doc = frappe.get_doc("Cash Payment Voucher", cpv["name"], ignore_permissions=True)

        # Skip excluded charge types (LC Margin, LC Retirement, Wire Transfer)
        if cpv_doc.import_charge_type in EXCLUDED_MISC_CHARGE_TYPES:
            continue

        # Prepare misc charges entry
        misc_charge = {
            "import_charge_type": cpv_doc.import_charge_type,
            "amount": cpv_doc.total_payment,
            "document_type": "Cash Payment Voucher",
            "document_name": cpv_doc.name
        }
        
        # Include paid_to information if available
        if cpv_doc.paid_to:
            misc_charge["paid_to"] = cpv_doc.paid_to

        # Append the charge to ImportDoc
        import_doc.append("linked_misc_import_charges", misc_charge)

    # Save the updated ImportDoc
    import_doc.save()


def update_bank_payment_vouchers(import_doc_name):
    """
    Update the ImportDoc's misc import charges based on related Bank Payment Vouchers.

    :param import_doc_name: Name of the ImportDoc to update.
    """
    import_doc = frappe.get_doc("ImportDoc", import_doc_name)
    
    # Fetch submitted Bank Payment Vouchers related to the ImportDoc
    bank_payment_vouchers = frappe.get_list(
        "Bank Payment Voucher",
        filters={"import_document": import_doc_name, "docstatus": 1},
        fields=["name"],
        ignore_permissions=True
    )
    if not bank_payment_vouchers:
        return

    # Process each Bank Payment Voucher and update misc import charges
    for bpv in bank_payment_vouchers:
        bpv_doc = frappe.get_doc("Bank Payment Voucher", bpv["name"], ignore_permissions=True)

        # Skip excluded charge types (LC Margin, LC Retirement, Wire Transfer)
        if bpv_doc.import_charge_type in EXCLUDED_MISC_CHARGE_TYPES:
            continue

        # Prepare misc charges entry
        misc_charge = {
            "import_charge_type": bpv_doc.import_charge_type,
            "amount": bpv_doc.total_payment,
            "document_type": "Bank Payment Voucher",
            "document_name": bpv_doc.name
        }
        
        # Include paid_to information if available
        if bpv_doc.paid_to:
            misc_charge["paid_to"] = bpv_doc.paid_to

        # Append the charge to ImportDoc
        import_doc.append("linked_misc_import_charges", misc_charge)

    # Save the updated ImportDoc
    import_doc.save()


def update_bank_receipt_vouchers(import_doc_name):
    """
    Update the ImportDoc's misc import charges based on related Bank Receipt Vouchers.
    For receipts, the amount is multiplied by -1 to show negative amount in ImportDoc.

    :param import_doc_name: Name of the ImportDoc to update.
    """
    import_doc = frappe.get_doc("ImportDoc", import_doc_name)
    
    # Fetch submitted Bank Receipt Vouchers related to the ImportDoc
    bank_receipt_vouchers = frappe.get_list(
        "Bank Receipt Voucher",
        filters={"import_document": import_doc_name, "docstatus": 1},
        fields=["name"],
        ignore_permissions=True
    )
    
    if not bank_receipt_vouchers:
        return

    # Process each Bank Receipt Voucher and update misc import charges
    for brv in bank_receipt_vouchers:
        brv_doc = frappe.get_doc("Bank Receipt Voucher", brv["name"], ignore_permissions=True)

        # Skip excluded charge types (LC Margin, LC Retirement, Wire Transfer)
        if brv_doc.import_charge_type in EXCLUDED_MISC_CHARGE_TYPES:
            continue

        # Prepare misc charges entry (negative amount for receipts)
        misc_charge = {
            "import_charge_type": brv_doc.import_charge_type,
            "amount": brv_doc.total_payment * -1,  # Negative amount for receipts
            "document_type": "Bank Receipt Voucher",
            "document_name": brv_doc.name
        }
        
        # Include paid_to information if available
        if brv_doc.received_from_import_vendor:
            misc_charge["paid_to"] = brv_doc.received_from_import_vendor

        # Append the charge to ImportDoc
        import_doc.append("linked_misc_import_charges", misc_charge)

    # Save the updated ImportDoc
    import_doc.save()


def update_cash_receipt_vouchers(import_doc_name):
    """Cash refunds on an import reduce its charges, as bank receipts do."""
    if not frappe.db.has_column("Cash Receipt Voucher", "import_document"):
        return
    names = frappe.get_all("Cash Receipt Voucher", filters={"import_document": import_doc_name, "docstatus": 1}, pluck="name")
    rows = []
    for name in names:
        doc = frappe.get_doc("Cash Receipt Voucher", name)
        if doc.get("import_charge_type") in EXCLUDED_MISC_CHARGE_TYPES:
            continue
        rows.append({"import_charge_type": doc.get("import_charge_type"), "amount": doc.total_payment * -1,
                     "document_type": "Cash Receipt Voucher", "document_name": doc.name})
    if not rows:
        return
    import_doc = frappe.get_doc("ImportDoc", import_doc_name)
    for row in rows:
        import_doc.append("linked_misc_import_charges", row)
    import_doc.save()


def bulk_update_import_charges(import_doc_name):
    linked_pi = frappe.get_list("Purchase Invoice",filters={'docstatus':1,"custom_purchase_invoice_type":"Import Service Charges",
                                                               "custom_import_document":import_doc_name},fields=['name'],pluck='name',ignore_permissions=True)

    

    for item in linked_pi:
        
        update_import_charges_in_import(frappe.get_doc("Purchase Invoice",item,ignore_permissions=True))


    #frappe.db.commit()


    




def calculate_total_import_charges(import_doc_name):
    # this function will loop over all ex tax import charges and accumualte them for
    # allocating to item
    import_doc = frappe.get_doc("ImportDoc",import_doc_name)
    
    total_import_charges = sum(row.amount for row in import_doc.linked_import_charges) or 0
    total_service_sales_tax = sum(row.total_st for row in import_doc.linked_import_charges) or 0
    total_misc_import_charges = sum(row.amount for row in import_doc.linked_misc_import_charges if row.import_charge_type not in EXCLUDED_MISC_CHARGE_TYPES) or 0
    total_invoices_amount = sum(row.total_base_value for row in import_doc.linked_purchase_invoices) or 0
    total_customs_duty = sum(row.amount for row in import_doc.linked_misc_import_charges if row.import_charge_type not in EXCLUDED_MISC_CHARGE_TYPES and row.import_charge_type=="Customs Duty") or 0


    import_doc.total_import_charges = total_import_charges + total_misc_import_charges
    import_doc.total_cost = import_doc.total_import_charges + total_invoices_amount
    import_doc.total_customs_duty = total_customs_duty
    import_doc.sales_tax_on_services = total_service_sales_tax


    import_doc.save()

def get_landed_cost_item(import_doc_name,purchase_receipt_item,ignore_permissions=False):
    """
    Duty and tax declared for a PR/PI item (Goods Declarations and old Import vouchers added
    up), or None. Other landed cost vouchers on the same line carry no duty and are ignored.
    """
    rows = [r for r in get_import_tax_rows(import_doc_name) if r.purchase_receipt_item == purchase_receipt_item]
    if not rows:
        return None
    return frappe._dict({key: sum(r.get(key) or 0 for r in rows) for key in TAX_KEYS})


def allocate_import_charges(import_doc_name):
    # Import Charges Will be allocated proporitanlly as per item amount
    #TODO: This function should striclty be tested for ImportDoc where multiple Items are added
    # TODO: This function shoudl be optimzied the way it pulls the import charges from LCV. 
    
    time.sleep(3)
    frappe.log_error(message='allocate import charges executed',title='Import Doc')
    import_doc = frappe.get_doc("ImportDoc",import_doc_name)
    import_taxes_data = get_customs_duty(import_doc_name)
    item_wise_total_duty = import_taxes_data['item_wise_duty']
    frappe.log_error(message=f"Item Wise Total Duty {item_wise_total_duty}",title='Import Doc')
    # Update Totals In Import Doc

    import_doc.sales_tax_on_import = import_taxes_data['total']['stamnt']+import_taxes_data['total']['ast']
    import_doc.total_income_tax = import_taxes_data['total']['it']
    import_doc.total_import_value = import_doc.total_cost + import_doc.sales_tax_on_import+import_doc.sales_tax_on_services + import_doc.total_income_tax
    
    # Allocate Charges. Services Sales Tax, will distributed Proporionately to all items
    frappe.log_error(message=f"ImportDOc Total Import Charges {import_doc.total_import_charges}",title='Import Doc')
    if import_doc.total_import_charges >= 0:
        total_items_amount = sum(row.amount for row in import_doc.items)

        for item in import_doc.items:
            item_customs_duty = 0
            item_sales_tax = 0
            lcv_item = get_landed_cost_item(import_doc_name,item.purchase_receipt_item,ignore_permissions=True)

            # Apply customs duty and taxes directly from LCV item (no aggregation by item_code)
            if lcv_item is not None:
                item_customs_duty = lcv_item.custom_cd + lcv_item.custom_acd
                item_sales_tax = lcv_item.custom_stamnt + lcv_item.custom_ast
            item.allocated_charges_ex_cd = (item.amount/total_items_amount * (import_doc.total_import_charges-import_doc.total_customs_duty)) or 0
            item.allocated_import_charges = item_customs_duty + item.allocated_charges_ex_cd
            
            
            item.net_unit_cost = (item.allocated_import_charges + item.amount)/item.qty
            
            item.st_unit_cost = 0
            allocated_service_sales_tax = (item.amount/total_items_amount) * import_doc.sales_tax_on_services
        
            if lcv_item is not None:
                item.assessment_variance = lcv_item.custom_base_assessment_difference
                item.st_unit_cost += ((lcv_item.custom_base_assessed_value + item_customs_duty)/item.qty)
                item.total_unit_cost = (item.amount + item_customs_duty + allocated_service_sales_tax+item.allocated_charges_ex_cd+lcv_item.custom_it+item_sales_tax)/item.qty

                
        total_allocated_charges = sum(item.allocated_import_charges for item in import_doc.items)
        
        assert(round(total_allocated_charges) == round(import_doc.total_import_charges))
        import_doc.sales_tax_on_import = import_taxes_data['total']['stamnt']+import_taxes_data['total']['ast']
        import_doc.total_income_tax = import_taxes_data['total']['it']
        import_doc.total_import_value = import_doc.total_cost + import_doc.sales_tax_on_import+import_doc.sales_tax_on_services + import_doc.total_income_tax
        import_doc.save()

    



def set_expense_head(doc, method):
    """
    Hook for Purchase Invoice on_save event.
    If custom_purchase_invoice_type == "Import Service Charges" and import_document is not None,
    set the expense head of each Purchase Invoice Item to the custom_unallocated_import_charges_account
    from the Company Doc.
    """
    if doc.custom_purchase_invoice_type == "Import Service Charges" and doc.custom_import_document:
        # Fetch the Company document to get the account
        #company = frappe.get_doc("Company", doc.company)
        import_charge_doc = frappe.get_doc("Import Charge Type",doc.custom_import_charge_type)
        
        if import_charge_doc.account_head == None:
            frappe.throw(f"Please set account head in Import Charge - {doc.custom_import_charge_type}")
        unallocated_charges_account = import_charge_doc.account_head

        

        # Update expense head in items
        for item in doc.items:
            #frappe.log_error(message=f"Unallocated Import Account is {unallocated_charges_account}",title="Unalloacated issue")
            item.expense_account = unallocated_charges_account

        # Indicate that the document has been modified
        doc.flags.ignore_validate_update_after_submit = True

def update_purchase_invoices(import_doc_name):
    """
    Update the ImportDoc's linked_purchase_invoices table with related Purchase Invoices.
    Only includes Purchase Invoices that are submitted and of type 'Import'.

    :param import_doc_name: Name of the ImportDoc to update
    """
    # Get list of submitted Import Purchase Invoices linked to this ImportDoc
    linked_pi = frappe.get_list("Purchase Invoice",
        filters={
            'docstatus': 1,
            'custom_purchase_invoice_type': 'Import',
            'custom_import_document': import_doc_name
        },
        fields=['name']
    )
    
    # Get the ImportDoc
    import_doc = frappe.get_doc("ImportDoc", import_doc_name)
    
    # Clear existing linked purchase invoices

    
    # Add each Purchase Invoice to the table
    for pi in linked_pi:
        import_doc.append("linked_purchase_invoices", {
            "purchase_invoice": pi.name
            # Other fields (total_value, total_base_value, party_account_currency)
            # will be auto-fetched due to fetch_from properties in the DocType
        })
    
    # Save the ImportDoc
    import_doc.save()

@frappe.whitelist()
def update_data_in_import_doc(import_doc_name):
    # Prevent concurrent updates
    updating_status = frappe.db.get_value("ImportDoc", import_doc_name, "custom_updating")
    if updating_status == 1:  # Explicitly check for 1, not truthy
        print("Already updating, skip")
        frappe.log_error(f"ImportDoc {import_doc_name} already being updated", "Duplicate Update Prevented")
        return
    
    # Set updating flag
    frappe.db.set_value("ImportDoc", import_doc_name, "custom_updating", 1)
    frappe.db.commit()
    
    try:
        print("Updating Import Doc")
        doc = frappe.get_doc("ImportDoc", import_doc_name)
        doc.items = []
        doc.linked_import_charges = []
        doc.linked_misc_import_charges = []
        doc.linked_purchase_invoices = []
        doc.save()
        print("Updated Import Doc")
        update_purchase_invoices(import_doc_name)
        update_line_items(import_doc_name)
        bulk_update_import_charges(import_doc_name)
        print("Updated Import Charges")
        doc.reload()
        if doc.linked_purchase_invoices:
            update_misc_import_charges(import_doc_name)
        print("Updated Misc Import Charges")
        update_unallocated_misc_charges_jv(import_doc_name)
        update_cash_payment_vouchers(import_doc_name)
        print("Updated Cash Payment Vouchers")
        update_bank_payment_vouchers(import_doc_name)
        print("Updated Bank Payment Vouchers")
        update_bank_receipt_vouchers(import_doc_name)
        update_cash_receipt_vouchers(import_doc_name)
        print("Updated Bank Receipt Vouchers")
        calculate_total_import_charges(import_doc_name)
        print("Updated Total Import Charges")
        if doc.linked_purchase_invoices:
            allocate_import_charges(import_doc_name)
        print("Updated Allocate Import Charges")
    except Exception as e:
        frappe.log_error(f"ImportDoc update failed: {str(e)}", f"ImportDoc {import_doc_name}")
        raise
    finally:
        # Clear updating flag
        frappe.db.set_value("ImportDoc", import_doc_name, "custom_updating", 0)
        frappe.db.commit()
    print("Import Doc updated")


def enqueue_import_doc_refresh(import_doc_name):
    """
    Schedule update_data_in_import_doc to run in a background worker after the
    current transaction commits.

    Never run it synchronously in the request (e.g. via a bare
    frappe.db.after_commit callback): it is heavy, and right after an LCV/PI
    commit a Repost Item Valuation worker holds row locks on the same PI/GL
    rows, so a synchronous run stalls the request on lock waits for minutes
    and then fails. A worker can simply wait the repost out.
    """
    frappe.enqueue(
        update_data_in_import_doc,
        import_doc_name=import_doc_name,
        queue="long",
        timeout=1800,
        enqueue_after_commit=True,
        job_id=f"importdoc_refresh::{import_doc_name}",
        deduplicate=True,
    )


@frappe.whitelist()
def queue_import_doc_refresh(import_doc_name):
    """
    Whitelisted entry point for the "Update Import Data" button. Queues the
    refresh as a background job rather than running update_data_in_import_doc
    synchronously in the web request (see enqueue_import_doc_refresh docstring
    for why that stalls and can leave custom_updating stuck at 1).
    """
    enqueue_import_doc_refresh(import_doc_name)


def generate_outstanding_payments_report():
    # Fetch all ImportDoc documents where status is not "Locked"
    import_docs = frappe.get_list("ImportDoc", filters={"status": ["!=", "Locked"]}, fields=["name"])

    report_data = []  # Initialize a list to hold all report rows

    for doc in import_docs:
        import_doc = frappe.get_doc("ImportDoc", doc.name)

        # Calculate Open Expenses (excluding LC Margin, LC Retirement, Wire Transfer)
        open_exps = sum(row.amount for row in import_doc.linked_misc_import_charges if row.import_charge_type not in EXCLUDED_MISC_CHARGE_TYPES) or 0

        # Calculate Other Expenses
        other_exp = sum(row.total_st for row in import_doc.linked_import_charges) or 0

        # Calculate LC Total
        lc_total = sum(row.total_value for row in import_doc.linked_purchase_invoices) or 0

        # Concatenate item names into a single string
        item_names = ", ".join(item.item_name for item in import_doc.items)

        # Prepare the report row
        report_row = {
            "ImportDoc": import_doc.name,
            "Items": item_names,
            "LC No.": import_doc.lc_no,
            "Margin": None,  # Ignored for now
            "Open Exps": open_exps,
            "L/CFORM": None,  # Ignored for now
            "AMD": None,  # Ignored for now
            "Other Exp": other_exp,
            "B.BILL": None,  # Ignored for now
            "Shipment": None,  # Ignored for now
            "Expiry": None,  # Ignored for now
            "LC Total": lc_total
        }

        report_data.append(report_row)  # Add the report row to the list

    return report_data  # Return the complete report data



def on_submit_purchase_invoice(doc, method):
    if doc.custom_import_document:
        enqueue_import_doc_refresh(doc.custom_import_document)

def on_cancel_purchase_invoice(doc, method):
    if doc.custom_import_document:
        enqueue_import_doc_refresh(doc.custom_import_document)

def on_submit_journal_entry(doc, method):
    # System-generated JVs come from import flows (LCV submit, the refresh job
    # itself) that already schedule a refresh. Reacting to them here would both
    # duplicate work and let the refresh job re-trigger itself endlessly, since
    # it cancels and recreates JVs.
    if doc.custom_import_document and not doc.is_system_generated:
        enqueue_import_doc_refresh(doc.custom_import_document)

def on_cancel_journal_entry(doc, method):
    if doc.custom_import_document and not doc.is_system_generated:
        enqueue_import_doc_refresh(doc.custom_import_document)

# Landed Cost Voucher on_submit/on_cancel are handled directly by
# CustomLandedCostVoucher (importmanager/overrides/custom_landed_cost_voucher.py)
# rather than via doc_events hooks, so that JV creation and the
# update_data_in_import_doc scheduling live in the same place as the rest of
# the submit/cancel flow and share its rollback-on-failure semantics.

def on_submit_cash_payment_voucher(doc, method):
    if doc.import_document:
        enqueue_import_doc_refresh(doc.import_document)

def on_cancel_cash_payment_voucher(doc, method):
    if doc.import_document:
        enqueue_import_doc_refresh(doc.import_document)

def on_submit_bank_payment_voucher(doc, method):
    if doc.import_document:
        enqueue_import_doc_refresh(doc.import_document)

def on_cancel_bank_payment_voucher(doc, method):
    if doc.import_document:
        enqueue_import_doc_refresh(doc.import_document)

def on_submit_cash_receipt_voucher(doc, method):
    if doc.get("import_document"):
        enqueue_import_doc_refresh(doc.import_document)

def on_cancel_cash_receipt_voucher(doc, method):
    on_submit_cash_receipt_voucher(doc, method)

def on_submit_bank_receipt_voucher(doc, method):
    if doc.import_document:
        enqueue_import_doc_refresh(doc.import_document)

def on_cancel_bank_receipt_voucher(doc, method):
    if doc.import_document:
        enqueue_import_doc_refresh(doc.import_document)





def autoname_purchase_invoice(doc, method):
    """
    Autoname Purchase Invoice using fiscal year based on document date.
    Uses existing naming logic, replacing current year with fiscal year name.
    """
    def ensure_unique_name(doctype, base_name):
        """Append -1/-2/... if name exists."""
        candidate = base_name
        counter = 1
        while frappe.db.exists(doctype, candidate):
            candidate = f"{base_name}-{counter}"
            counter += 1
        return candidate
    # Determine fiscal year based on posting_date and company
    fiscal_year_name = None
    try:
        fy_info = erp_get_fiscal_year(doc.posting_date, company=doc.company, as_dict=True)
        # fy_info can be a dict with key 'name' like '2024-2025'
        if isinstance(fy_info, dict):
            fiscal_year_name = fy_info.get('name')
        elif isinstance(fy_info, (list, tuple)) and fy_info:
            fiscal_year_name = fy_info[0]
    except Exception:
        pass

    # Fallback to two-digit current year if fiscal year resolution fails
    if not fiscal_year_name:
        fiscal_year_name = datetime.datetime.now().strftime('%y')

    # Get company abbreviation
    company_abbr = frappe.db.get_value("Company", doc.company, "abbr") or ''

    # Handle different naming based on purchase invoice type
    if doc.custom_purchase_invoice_type == "Import":
        if doc.custom_import_document:
            import_doc = frappe.get_doc("ImportDoc", doc.custom_import_document)
            if getattr(import_doc, 'gd_no', None):
                base_name = f"{company_abbr}-IPI-{fiscal_year_name}-{import_doc.gd_no}"
                doc.name = ensure_unique_name("Purchase Invoice", base_name)

    elif doc.custom_purchase_invoice_type == "Local Purchase":
        if doc.is_return:
            # Local Purchase Return
            doc.name = make_autoname(f"{company_abbr}-LPI-RTN{fiscal_year_name}-.#####")
        else:
            # Regular Local Purchase
            doc.name = make_autoname(f"{company_abbr}-LPI-{fiscal_year_name}-.#####")

    elif doc.custom_purchase_invoice_type == "Import Service Charges":
        if doc.is_return:
            # Import Service Charges Return
            doc.name = make_autoname(f"{company_abbr}-SC-RTN-{fiscal_year_name}-.#####")
        else:
            # Regular Import Service Charges
            doc.name = make_autoname(f"{company_abbr}-SC-{fiscal_year_name}-.#####")








 
    
    

    

            


        
        




