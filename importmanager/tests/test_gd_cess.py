"""Sindh cess is part of import cost: into stock like duty, payable to Sindh Excise on its own.

Needs a site with one company set up for imports (Unallocated Import Charges and Govt Dues accounts);
skipped otherwise. Commits are held back, so each test rolls back everything it creates.
"""

import unittest
from unittest.mock import patch

import frappe
from frappe.utils import flt, today

from importmanager import api

CUSTOMS, SINDH = "Pakistan Customs", "Sindh Excise and Taxation"
# two HS lines; whole rupees so nothing is lost to the journal's rounding
LINES = [
	{"hs_code": "7306.3000", "cd": 11000, "acd": 2000, "rd": 3000, "sales_tax": 18000, "income_tax": 6000, "cess": 1500},
	{"hs_code": "8415.9090", "cd": 7000, "acd": 1000, "rd": 500, "sales_tax": 9000, "income_tax": 3000, "cess": 700},
]
DUTY, CESS, TAXES = 24500, 2200, 36000
GOODS = 10 * 10000 + 5 * 8000


def import_company():
	if not frappe.db:
		return None
	found = frappe.get_all("Company", filters={"custom_unallocated_import_charges_account": ["is", "set"],
		"custom_default_gov_payable_account": ["is", "set"]}, pluck="name", limit=1)
	return found[0] if found else None


class TestGoodsDeclarationCess(unittest.TestCase):
	def setUp(self):
		self.company = import_company()
		if not self.company:
			self.skipTest("no company is set up for imports on this site")
		frappe.set_user("Administrator")
		# under test the import refresh jobs run inline, and they commit
		held = patch.object(frappe.db, "commit")
		held.start()
		self.addCleanup(held.stop)
		self.company_doc = frappe.get_cached_doc("Company", self.company)
		self.unallocated = self.company_doc.custom_unallocated_import_charges_account
		self.payable = self.company_doc.custom_default_gov_payable_account
		self.make_import()

	def tearDown(self):
		frappe.db.rollback()
		frappe.clear_cache()

	def make_import(self):
		suffix = frappe.generate_hash(length=6)
		supplier = frappe.get_doc({"doctype": "Supplier", "supplier_name": f"_Test Cess Supplier {suffix}",
			"supplier_group": frappe.db.get_value("Supplier Group", {"is_group": 0})}).insert().name
		group = frappe.db.get_value("Item Group", {"is_group": 0})
		warehouse = frappe.db.get_value("Warehouse", {"company": self.company, "is_group": 0})
		items = [frappe.get_doc({"doctype": "Item", "item_code": f"_Test Cess Item {n} {suffix}", "item_group": group,
			"stock_uom": "Nos", "is_stock_item": 1}).insert().name for n in (1, 2)]
		request = {"doctype": "Material Request", "company": self.company, "material_request_type": "Purchase",
			"transaction_date": today(), "schedule_date": today(),
			"items": [{"item_code": item, "qty": qty, "uom": "Nos", "warehouse": warehouse, "schedule_date": today()}
				for item, qty in zip(items, (10, 5))]}
		if frappe.db.has_column("Material Request", "custom_material_request_type"):
			request["custom_material_request_type"] = "Import"
		request = frappe.get_doc(request).insert()
		request.submit()
		self.import_document = api.create_import(supplier, self.company, material_request=request.name)
		self.invoice = frappe.get_doc({"doctype": "Purchase Invoice", "company": self.company, "supplier": supplier,
			"posting_date": today(), "update_stock": 1, "set_warehouse": warehouse, "bill_no": suffix,
			"currency": self.company_doc.default_currency, "custom_purchase_invoice_type": "Import",
			"custom_import_document": self.import_document,
			"items": [{"item_code": items[0], "qty": 10, "rate": 10000, "warehouse": warehouse},
				{"item_code": items[1], "qty": 5, "rate": 8000, "warehouse": warehouse}]})
		self.invoice.insert()
		self.invoice.submit()

	def declare(self, lines=LINES):
		rows = frappe.get_all("Purchase Invoice Item", filters={"parent": self.invoice.name},
			fields=["name", "item_code", "qty"], order_by="idx")
		gd = frappe.get_doc({"doctype": "Goods Declaration", "import_document": self.import_document,
			"gd_no": "T-" + frappe.generate_hash(length=8), "posting_date": today(), "gd_kind": "Home Consumption",
			"country_of_origin": "China", "lines": [dict(line) for line in lines],
			"printed_total": sum(flt(line.get(f)) for line in lines for f in ("cd", "acd", "rd", "sales_tax", "ast", "income_tax")),
			"items": [{"line_no": n + 1, "purchase_invoice": self.invoice.name, "purchase_invoice_item": row.name,
				"item_code": row.item_code, "qty": row.qty} for n, row in enumerate(rows)]})
		gd.insert()
		gd.submit()
		gd.reload()
		return gd

	# ------------------------------------------------------------------ what the books say
	def stock_value(self):
		return flt(api._stock_value([self.invoice.name]), 2)

	def waiting(self, gd):
		"""Net of this import's own vouchers on the Unallocated account."""
		vouchers = [("Purchase Invoice", self.invoice.name), ("Journal Entry", gd.tax_journal), ("Journal Entry", gd.variance_journal)]
		return flt(sum(g.debit - g.credit for g in api._gl([v for v in vouchers if v[1]], [self.unallocated])), 2)

	def journal(self, gd):
		return frappe.get_all("Journal Entry Account", filters={"parent": gd.tax_journal},
			fields=["account", "party", "debit", "credit"])

	def test_journal_stock_and_unallocated(self):
		before = self.stock_value()
		gd = self.declare()
		rows = self.journal(gd)
		self.assertEqual(sum(r.debit for r in rows if r.account == self.unallocated), DUTY + CESS)
		owed = lambda party: sum(r.credit for r in rows if r.account == self.payable and r.party == party)
		self.assertEqual((owed(CUSTOMS), owed(SINDH)), (DUTY + TAXES, CESS))
		self.assertAlmostEqual(self.stock_value() - before, DUTY + CESS, places=2)
		self.assertAlmostEqual(self.waiting(gd), 0, places=2)

		taxes = frappe.get_doc("Landed Cost Voucher", gd.landed_cost_voucher).taxes
		self.assertEqual([flt(t.amount) for t in taxes], [DUTY, CESS])
		self.assertEqual(taxes[1].custom_import_charge_type, "Sindh Infrastructure Cess & Stamp Duty"
			if frappe.db.exists("Import Charge Type", "Sindh Infrastructure Cess & Stamp Duty") else None)

		self.assertEqual(api.close_preview(self.import_document)["sweep"], 0)

	def test_assessment_difference_adds_with_cess(self):
		frappe.db.set_single_value("Import Manager Settings", "imported_stock_valuation_basis", "Custom Assessed Value")
		lines = [dict(LINES[0], assessed_value=104000), dict(LINES[1], assessed_value=41000)]
		before = self.stock_value()
		gd = self.declare(lines)
		self.assertAlmostEqual(self.stock_value() - before, DUTY + CESS + 5000, places=2)
		self.assertAlmostEqual(self.waiting(gd), 0, places=2)

	def test_import_sheet_counts_cess_once_as_cost(self):
		gd = self.declare()
		sheet = api.import_sheet(self.import_document)
		self.assertAlmostEqual(sheet["figures"]["total"], GOODS + DUTY + CESS, places=2)
		self.assertAlmostEqual(sheet["figures"]["waiting"], 0, places=2)
		self.assertAlmostEqual(sheet["figures"]["taxes"], TAXES, places=2)
		self.assertAlmostEqual(sheet["figures"]["with_taxes"], GOODS + DUTY + CESS + TAXES, places=2)
		self.assertAlmostEqual(sheet["tax"]["duty"], DUTY + CESS, places=2)
		charges = [r for r in sheet["charges"] if r["name"] == gd.tax_journal]
		self.assertEqual([(r["amount"], r["what"]) for r in charges], [(DUTY + CESS, f"Customs duty and cess (GD {gd.gd_no})")])

	def test_cess_alone_reaches_stock(self):
		before = self.stock_value()
		gd = self.declare([{"hs_code": "7306.3000", "cess": 1500}, {"hs_code": "8415.9090", "cess": 700}])
		self.assertAlmostEqual(self.stock_value() - before, CESS, places=2)
		self.assertAlmostEqual(self.waiting(gd), 0, places=2)

	def test_cess_needs_country_of_origin(self):
		with self.assertRaisesRegex(frappe.ValidationError, "Country Of Origin"):
			rows = frappe.get_all("Purchase Invoice Item", filters={"parent": self.invoice.name}, pluck="name", order_by="idx")
			frappe.get_doc({"doctype": "Goods Declaration", "import_document": self.import_document, "gd_no": "T-NOCOO",
				"posting_date": today(), "lines": [{"hs_code": "7306.3000", "cess": 100}], "printed_total": 0,
				"items": [{"line_no": 1, "purchase_invoice": self.invoice.name, "purchase_invoice_item": rows[0]}]}).insert().submit()

	def test_cancel_reverses_journal_and_voucher(self):
		before = self.stock_value()
		gd = self.declare()
		gd.cancel()
		self.assertAlmostEqual(self.stock_value(), before, places=2)
		self.assertEqual(frappe.db.get_value("Journal Entry", gd.tax_journal, "docstatus"), 2)
		self.assertEqual(frappe.db.get_value("Landed Cost Voucher", gd.landed_cost_voucher, "docstatus"), 2)
		self.assertAlmostEqual(self.waiting(gd), 0, places=2)

	def test_each_authority_is_paid_once(self):
		gd = self.declare()
		bank = frappe.db.get_value("Account", {"company": self.company, "account_type": "Bank", "is_group": 0, "disabled": 0})
		for party, amount in ((CUSTOMS, DUTY + TAXES), (SINDH, CESS)):
			entry = api.pay_customs(gd.name, party)
			self.assertEqual((entry["party"], entry["paid_amount"], entry["paid_to"]), (party, amount, self.payable))
			doc = frappe.get_doc(entry)
			doc.paid_from, doc.paid_from_account_currency = bank, self.company_doc.default_currency
			doc.insert()
			with self.assertRaisesRegex(frappe.ValidationError, "already entered"):
				api.pay_customs(gd.name, party)
		with self.assertRaises(frappe.ValidationError):
			api.pay_customs(gd.name, "Employees Oldage Benefit Institution")
