# Copyright (c) 2026, SpotLedger and contributors
# For license information, please see license.txt
"""Goods Declaration: what the user types from the GD, by HS line.

On Submit it posts the import tax journal (the same builder the Import Landed
Cost Voucher uses) and, when there is duty or cess, a standard "Regular" Landed
Cost Voucher so ERPNext itself adds them to item valuation. Cancel reverses only
this declaration's own documents.
"""

import frappe
from frappe import _
from frappe.model.document import Document
from frappe.utils import cint, flt

from importmanager.import_utils import enqueue_import_doc_refresh, post_import_tax_journals

# typed on the HS line, shared among the items under it by invoice value
AMOUNT_FIELDS = ("assessed_value", "cd", "acd", "rd", "sales_tax", "ast", "income_tax", "cess")
DUTY_CHARGE_TYPE = "CD+Assessment Difference"
CESS_CHARGE_TYPE = "Sindh Infrastructure Cess & Stamp Duty"


def share_by_value(total, values):
	"""Whole-rupee shares in proportion to value; they always add back to total."""
	base = sum(values)
	if not base:
		return [0.0 for _v in values]
	shares, running, done = [], 0.0, 0.0
	for i, value in enumerate(values):
		running += value
		upto = flt(total) if i == len(values) - 1 else flt(flt(total) * running / base, 0)
		shares.append(flt(upto - done, 2))
		done = upto
	return shares


class GoodsDeclaration(Document):
	def validate(self):
		self.company = frappe.db.get_value("ImportDoc", self.import_document, "company")
		# only the migration writes this, straight to the database; a declaration being typed is never "migrated"
		self.migrated_from = None
		self.set_item_details()
		self.distribute()
		self.set_totals()

	def set_item_details(self):
		"""Quantity and value always come from the invoice line, never from the client."""
		for row in self.items:
			src = frappe.db.get_value(
				"Purchase Invoice Item", row.purchase_invoice_item,
				["parent", "item_code", "item_name", "qty", "base_net_amount"], as_dict=True,
			)
			if not src or src.parent != row.purchase_invoice:
				frappe.throw(_("Row {0}: this line is not on Purchase Invoice {1}.").format(row.idx, row.purchase_invoice))
			row.item_code, row.item_name = src.item_code, src.item_name
			if flt(row.qty) <= 0 or flt(row.qty) > flt(src.qty):
				row.qty = src.qty
			row.amount = flt(src.base_net_amount * flt(row.qty) / src.qty, 2) if src.qty else 0

	def distribute(self):
		for row in self.items:
			for field in AMOUNT_FIELDS:
				row.set(field, 0)
			row.assessment_difference = 0
		for line in self.lines:
			rows = [r for r in self.items if cint(r.line_no) == line.idx]
			for field in AMOUNT_FIELDS:
				if flt(line.get(field)) < 0:
					frappe.throw(_("HS line {0}: amounts cannot be negative.").format(line.idx))
				for row, share in zip(rows, share_by_value(line.get(field), [flt(r.amount) for r in rows])):
					row.set(field, share)
		if frappe.db.get_single_value("Import Manager Settings", "imported_stock_valuation_basis") == "Custom Assessed Value":
			for row in self.items:
				if row.assessed_value:
					row.assessment_difference = flt(row.assessed_value - row.amount, 2)

	def set_totals(self):
		total = lambda *fields: flt(sum(flt(line.get(f)) for line in self.lines for f in fields), 2)
		self.total_assessed_value = total("assessed_value")
		self.total_duty = total("cd", "acd", "rd")
		self.total_taxes = total("sales_tax", "ast", "income_tax")
		self.total_cess = total("cess")
		# cess comes on its own challan, so it is not part of the GD's printed total
		self.total_payable = flt(self.total_duty + self.total_taxes, 2)

	# ------------------------------------------------------------------ submit
	def before_submit(self):
		if not self.lines or not self.items:
			frappe.throw(_("Enter at least one HS line with items."))
		for line in self.lines:
			rows = [r for r in self.items if cint(r.line_no) == line.idx]
			if rows and not (line.hs_code or "").strip():
				frappe.throw(_("HS line {0}: enter the HS code.").format(line.idx))
			if not rows and any(flt(line.get(f)) for f in AMOUNT_FIELDS):
				frappe.throw(_("HS line {0} has amounts but no items under it.").format(line.idx))
			if rows and any(flt(line.get(f)) for f in AMOUNT_FIELDS) and not sum(flt(r.amount) for r in rows):
				frappe.throw(_("HS line {0}: its items have no invoice value to share by.").format(line.idx))
		loose = [str(r.idx) for r in self.items if not 1 <= cint(r.line_no) <= len(self.lines)]
		if loose:
			frappe.throw(_("Items not on any HS line (rows {0}).").format(", ".join(loose)))
		if abs(flt(self.printed_total) - flt(self.total_payable)) >= 1:
			frappe.throw(_("Your lines total {0} but the printed GD total is {1}.").format(self.total_payable, self.printed_total))
		if (flt(self.total_duty) or flt(self.total_cess)) and not self.country_of_origin:
			frappe.throw(_("Select the Country Of Origin."))
		self.check_invoices()

	def check_invoices(self):
		seen = {}
		for row in self.items:
			pi = frappe.db.get_value(
				"Purchase Invoice", row.purchase_invoice,
				["docstatus", "custom_purchase_invoice_type", "custom_import_document", "update_stock"], as_dict=True,
			)
			if pi.docstatus != 1 or pi.custom_purchase_invoice_type != "Import" or pi.custom_import_document != self.import_document:
				frappe.throw(_("{0} must be a submitted Import invoice of {1}.").format(row.purchase_invoice, self.import_document))
			if (flt(self.total_duty) or flt(self.total_cess) or flt(row.assessment_difference)) and not pi.update_stock:
				frappe.throw(_("{0} has not brought stock in (Update Stock is off). Receive the goods first.").format(row.purchase_invoice))
			seen[row.purchase_invoice_item] = seen.get(row.purchase_invoice_item, 0) + flt(row.qty)
		for pi_item, qty in seen.items():
			if frappe.db.sql(
				"""select 1 from `tabLanded Cost Item` i join `tabLanded Cost Voucher` v on v.name = i.parent
				where v.docstatus = 1 and v.custom_landed_cost_voucher_type = 'Import' and i.purchase_receipt_item = %s limit 1""",
				pi_item,
			):
				frappe.throw(_("An Import Landed Cost Voucher already declares one of these invoice lines. Declaring it again would post duty and taxes twice."))
			# lock the invoice line so two declarations cannot pass this check together
			total = flt(frappe.db.get_value("Purchase Invoice Item", pi_item, "qty", for_update=True))
			used = flt(frappe.db.sql(
				"""select sum(i.qty) from `tabGD Item` i join `tabGoods Declaration` g on g.name = i.parent
				where g.docstatus = 1 and g.name != %s and i.purchase_invoice_item = %s""",
				(self.name, pi_item),
			)[0][0])
			if qty + used > total + 0.0001:
				frappe.throw(_("Declared quantity {0} is more than the {1} left on the invoice line.").format(qty, total - used))

	def on_submit(self):
		tax_journal, variance_journal = post_import_tax_journals(
			self.tax_rows(), self.company, self.posting_date, self.gd_no, self.import_document
		)
		lcv = self.make_landed_cost_voucher()
		self.db_set({"tax_journal": tax_journal, "variance_journal": variance_journal, "landed_cost_voucher": lcv})
		if not frappe.db.get_value("ImportDoc", self.import_document, "gd_no"):
			frappe.db.set_value("ImportDoc", self.import_document, "gd_no", self.gd_no)
		enqueue_import_doc_refresh(self.import_document)

	def tax_rows(self):
		"""The shape the tax journal builder reads from Landed Cost Items. RD posts with CD."""
		return [frappe._dict(
			custom_cd=flt(r.cd) + flt(r.rd), custom_acd=flt(r.acd), custom_stamnt=flt(r.sales_tax),
			custom_ast=flt(r.ast), custom_it=flt(r.income_tax), custom_cess_amount=flt(r.cess),
			custom_base_assessment_difference=flt(r.assessment_difference),
		) for r in self.items]

	def make_landed_cost_voucher(self):
		charges = {}
		for r in self.items:
			value = flt(r.cd) + flt(r.acd) + flt(r.rd) + flt(r.cess) + flt(r.assessment_difference)
			charges[r.purchase_invoice_item] = flt(charges.get(r.purchase_invoice_item, 0) + value, 2)
		total = flt(sum(charges.values()), 2)
		if not total:
			return None
		account = frappe.get_cached_value("Company", self.company, "custom_unallocated_import_charges_account")
		lcv = frappe.new_doc("Landed Cost Voucher")
		lcv.update({
			"company": self.company, "posting_date": self.posting_date,
			"custom_landed_cost_voucher_type": "Regular", "custom_import_document": self.import_document,
			"custom_country_of_origin": self.country_of_origin, "distribute_charges_based_on": "Distribute Manually",
		})
		for name in dict.fromkeys(r.purchase_invoice for r in self.items):
			supplier, grand_total = frappe.db.get_value("Purchase Invoice", name, ["supplier", "base_grand_total"])
			lcv.append("purchase_receipts", {"receipt_document_type": "Purchase Invoice", "receipt_document": name,
				"supplier": supplier, "grand_total": grand_total})
		lcv.get_items_from_purchase_receipts()
		for item in lcv.items:
			item.applicable_charges = charges.get(item.purchase_receipt_item, 0)
		# cess is paid on its own challan, so it shows as its own row; the rows add back to the total
		cess = flt(sum(flt(r.cess) for r in self.items), 2)
		for amount, label, charge_type in (
			(flt(total - cess, 2), _("Customs duty on GD {0}"), DUTY_CHARGE_TYPE),
			(cess, _("Sindh Infrastructure Cess on GD {0}"), CESS_CHARGE_TYPE),
		):
			if amount:
				lcv.append("taxes", {"expense_account": account, "amount": amount, "description": label.format(self.gd_no),
					"custom_import_charge_type": charge_type if frappe.db.exists("Import Charge Type", charge_type) else None})
		# submitting the declaration is the permission gate; core only lets Stock Managers write LCVs
		lcv.flags.ignore_permissions = True
		lcv.insert()
		lcv.submit()
		return lcv.name

	# ------------------------------------------------------------------ cancel
	def on_cancel(self):
		self.ignore_linked_doctypes = ("Journal Entry", "Landed Cost Voucher", "GL Entry", "Tax Ledger Entry")
		for doctype, field in (("Landed Cost Voucher", "landed_cost_voucher"), ("Journal Entry", "tax_journal"), ("Journal Entry", "variance_journal")):
			name = self.get(field)
			if name and frappe.db.get_value(doctype, name, "docstatus") == 1:
				doc = frappe.get_doc(doctype, name)
				doc.flags.ignore_permissions = True
				doc.cancel()
		enqueue_import_doc_refresh(self.import_document)


@frappe.whitelist()
def item_hs_codes(item_codes):
	"""HS code recorded on each item master, so the declaration can point out the missing ones."""
	frappe.has_permission("Goods Declaration", "read", throw=True)
	codes = frappe.parse_json(item_codes) or []
	rows = frappe.get_all("Item", filters={"name": ["in", codes or [""]]}, fields=["name", "customs_tariff_number"])
	return {"codes": {r.name: r.customs_tariff_number for r in rows},
		"can_read": bool(frappe.has_permission("Item", "read")), "can_edit": bool(frappe.has_permission("Item", "write"))}


@frappe.whitelist()
def get_import_invoice_items(import_document, exclude=None):
	"""Lines of the submitted Import invoices of an import, with the quantity not yet declared."""
	frappe.has_permission("ImportDoc", "read", import_document, throw=True)
	frappe.has_permission("Goods Declaration", "create", throw=True)
	return _invoice_lines(import_document, exclude)


def undeclared_lines(import_document):
	return [row for row in _invoice_lines(import_document) if row.pending_qty > 0]


def _invoice_lines(import_document, exclude=None):
	return frappe.db.sql(
		"""select p.name as purchase_invoice, i.name as purchase_invoice_item, i.item_code, i.item_name,
			i.uom, i.qty, i.base_net_amount as amount, it.customs_tariff_number as hs_code,
			if(exists(select 1 from `tabLanded Cost Item` l join `tabLanded Cost Voucher` v on v.name = l.parent
					where v.docstatus = 1 and v.custom_landed_cost_voucher_type = 'Import' and l.purchase_receipt_item = i.name),
				0, i.qty - ifnull((select sum(g.qty) from `tabGD Item` g join `tabGoods Declaration` d on d.name = g.parent
					where d.docstatus = 1 and d.name != %(exclude)s and g.purchase_invoice_item = i.name), 0)) as pending_qty
		from `tabPurchase Invoice Item` i join `tabPurchase Invoice` p on p.name = i.parent
		left join `tabItem` it on it.name = i.item_code
		where p.docstatus = 1 and p.custom_purchase_invoice_type = 'Import' and p.custom_import_document = %(imd)s
		order by p.posting_date, p.name, i.idx""",
		{"imd": import_document, "exclude": exclude or ""}, as_dict=True,
	)
