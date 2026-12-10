# Copyright (c) 2026, SpotLedger
"""Read and write calls behind the Peachtree "Imports" screens.

Figures are read live from the documents that name an import and from their GL
Entries; the ImportDoc child tables are not used here. Everything that creates or
changes a document does so with the caller's own permissions. Stock is never
received here: it comes in with the Import purchase invoice, as before.
"""

import frappe
from frappe import _
from frappe.utils import cint, date_diff, flt, today

from importmanager.import_utils import EXCLUDED_MISC_CHARGE_TYPES, enqueue_import_doc_refresh, get_import_tax_rows
from importmanager.importmanager.doctype.goods_declaration.goods_declaration import undeclared_lines

SERVICE = "Import Service Charges"
GOODS = "Import"
ADVANCE = "Advance to vendor"
MARKUP = "Markup On FATR"
MARGIN = "LC Margin"
# doctype -> field naming the import
LINKS = {
	"Purchase Invoice": "custom_import_document",
	"Payment Entry": "custom_import_document",
	"Journal Entry": "custom_import_document",
	"Cash Payment Voucher": "import_document",
	"Bank Payment Voucher": "import_document",
	"Cash Receipt Voucher": "import_document",
	"Bank Receipt Voucher": "import_document",
	"Goods Declaration": "import_document",
	"Landed Cost Voucher": "custom_import_document",
}
VOUCHERS = ("Cash Payment Voucher", "Bank Payment Voucher", "Cash Receipt Voucher", "Bank Receipt Voucher")


# ---------------------------------------------------------------- reading
def _linked(doctype):
	field = LINKS[doctype]
	return frappe.db.has_column(doctype, field) and field


def _documents(imports):
	"""{import: [(doctype, name, docstatus)]} for the not-cancelled documents naming them."""
	out = {name: [] for name in imports}
	if not imports:
		return out
	for doctype in LINKS:
		field = _linked(doctype)
		if not field:
			continue
		for row in frappe.get_all(doctype, filters={field: ["in", list(imports)], "docstatus": ["<", 2]},
				fields=["name", "docstatus", f"{field} as imd"]):
			out[row.imd].append((doctype, row.name, row.docstatus))
	return out


def _accounts(company):
	"""The balance-sheet accounts that make up an import's ledger."""
	unallocated = frappe.get_cached_value("Company", company, "custom_unallocated_import_charges_account")
	if not unallocated:
		frappe.throw(_("Set the Unallocated Import Charges account on the Company."))
	margin = frappe.db.get_single_value("Import Manager Settings", "lc_margin_account")
	warning = None
	if margin and frappe.db.get_value("Account", margin, "account_type") in ("Bank", "Cash"):
		warning = _("Import Manager Settings: LC Margin Account is the bank account {0}, so margin is left out of this ledger.").format(margin)
		margin = None
	return unallocated, margin, warning


def _gl(vouchers, accounts=None):
	"""Live GL rows of the given (doctype, name) vouchers."""
	if not vouchers:
		return []
	conditions = "is_cancelled = 0 and (voucher_type, voucher_no) in %(vouchers)s"
	values = {"vouchers": [(d, n) for d, n in vouchers]}
	if accounts:
		conditions += " and account in %(accounts)s"
		values["accounts"] = [a for a in accounts if a]
	return frappe.db.sql(
		f"""select posting_date, voucher_type, voucher_no, account, party, debit, credit, remarks, creation
		from `tabGL Entry` where {conditions} order by posting_date, creation""",
		values, as_dict=True)


def _stock_value(invoices):
	if not invoices:
		return 0
	return flt(frappe.db.sql(
		"""select sum(stock_value_difference) from `tabStock Ledger Entry`
		where is_cancelled = 0 and voucher_type = 'Purchase Invoice' and voucher_no in %s""",
		(tuple(invoices),))[0][0])


def _figures(import_name, company, docs, margin_account, unallocated, lc=None):
	submitted = [(d, n) for d, n, s in docs if s == 1]
	invoices = frappe.get_all("Purchase Invoice",
		filters={"name": ["in", [n for d, n, s in docs if d == "Purchase Invoice"] or [""]]},
		fields=["name", "docstatus", "custom_purchase_invoice_type as kind", "supplier", "bill_no", "posting_date",
			"base_net_total", "base_grand_total", "grand_total", "outstanding_amount", "update_stock", "currency", "status", "conversion_rate",
			"custom_import_charge_type as charge_type"],
		order_by="posting_date, name")
	goods = [i for i in invoices if i.kind == GOODS and i.docstatus == 1]
	gl = _gl(submitted, [unallocated, margin_account])
	waiting = flt(sum(g.debit - g.credit for g in gl if g.account == unallocated), 2)
	margin = flt(sum(g.debit - g.credit for g in gl if g.account == margin_account), 2) if margin_account else 0
	in_stock = flt(_stock_value([i.name for i in goods if i.update_stock]), 2)
	declarations = frappe.get_all("Goods Declaration", filters={"import_document": import_name, "docstatus": ["<", 2]},
		fields=["name", "gd_no", "posting_date", "docstatus", "total_duty", "total_taxes", "total_cess"], order_by="posting_date")
	legacy_gd = frappe.db.exists("Landed Cost Voucher",
		{"custom_import_document": import_name, "docstatus": 1, "custom_landed_cost_voucher_type": "Import"})
	return frappe._dict(
		invoices=invoices, goods=goods, declarations=declarations, in_stock=in_stock, waiting=waiting, margin=margin,
		total=flt(in_stock + waiting, 2),
		qty=flt(frappe.db.sql("select sum(qty) from `tabPurchase Invoice Item` where parent in %s",
			(tuple([i.name for i in goods] or [""]),))[0][0]),
		has_gd=bool(legacy_gd or [d for d in declarations if d.docstatus == 1]),
		drafts=[(d, n) for d, n, s in docs if s == 0],
	)


def _stage(doc, figures):
	"""Derived from the documents, never typed."""
	if doc.get("workflow_state") == "Completed" or doc.status in ("Completed", "Locked"):
		return "Closed", ""
	if figures.has_gd:
		return "Clearing", "Close import"
	if figures.goods:
		return "Commercial invoice", "Enter GD"
	return "Started", "Commercial invoice"


@frappe.whitelist()
def import_board(show="Open"):
	frappe.has_permission("ImportDoc", "read", throw=True)
	fields = ["name", "date", "supplier", "company", "lc_no", "gd_no", "bl_no", "status", "paid_by", "reference"]
	if frappe.db.has_column("ImportDoc", "workflow_state"):
		fields.append("workflow_state")
	docs = frappe.get_list("ImportDoc", fields=fields, order_by="date desc", limit_page_length=0)
	linked = _documents([d.name for d in docs])
	rows, warnings = [], set()
	for doc in docs:
		unallocated, margin_account, warning = _accounts(doc.company)
		if warning:
			warnings.add(warning)
		figures = _figures(doc.name, doc.company, linked[doc.name], margin_account, unallocated)
		stage, next_step = _stage(doc, figures)
		if (show == "Open" and stage == "Closed") or (show == "Closed" and stage != "Closed"):
			continue
		lc = frappe.db.get_value("Letter Of Credit", doc.lc_no, ["currency_code", "lc_amount"], as_dict=True) if doc.lc_no else None
		items = frappe.db.sql("select distinct item_name from `tabPurchase Invoice Item` where parent in %s limit 3",
			(tuple([i.name for i in figures.goods] or [""]),))
		rows.append({
			"name": doc.name, "reference": doc.reference or doc.lc_no, "paid_by": doc.paid_by or ("Letter Of Credit" if lc else ""),
			"supplier": doc.supplier,
			"goods": ", ".join(r[0] for r in items), "qty": figures.qty,
			"currency": lc.currency_code if lc else None, "foreign_amount": lc.lc_amount if lc else None,
			"stage": stage, "next_step": next_step, "total": figures.total, "waiting": figures.waiting,
			"margin": figures.margin, "per_unit": flt(figures.total / figures.qty, 2) if figures.qty and figures.in_stock else None,
			"days": date_diff(today(), doc.date) if doc.date else None, "drafts": len(figures.drafts),
		})
	return {"rows": rows, "warnings": sorted(warnings), "unlinked": _unlinked_balance()}


def _unlinked_entries(company):
	unallocated = frappe.get_cached_value("Company", company, "custom_unallocated_import_charges_account")
	if not unallocated:
		return []
	linked = []
	for doctype in LINKS:
		field = _linked(doctype)
		if field:
			linked += [(doctype, n) for n in frappe.get_all(doctype, filters={field: ["is", "set"], "docstatus": 1}, pluck="name")]
	condition = "and (voucher_type, voucher_no) not in %(linked)s" if linked else ""
	return frappe.db.sql(
		f"""select posting_date, voucher_type, voucher_no, party, debit, credit, remarks from `tabGL Entry`
		where is_cancelled = 0 and account = %(account)s {condition} order by posting_date desc""",
		{"account": unallocated, "linked": linked}, as_dict=True)


def _unlinked_balance():
	if not frappe.has_permission("GL Entry", "read"):
		return None
	company = frappe.defaults.get_user_default("Company")
	return flt(sum(r.debit - r.credit for r in _unlinked_entries(company)), 2) if company else None


@frappe.whitelist()
def unlinked_entries(company):
	"""Lines on the import charges account whose voucher names no import."""
	frappe.has_permission("GL Entry", "read", throw=True)
	frappe.has_permission("Company", "read", company, throw=True)
	return _unlinked_entries(company)


def _voucher_info(doctype, name):
	if doctype in VOUCHERS:
		fields = ["posting_date", "total_payment as amount", "remarks"]
		for extra in ("import_charge_type", "paid_to", "received_from_import_vendor", "workflow_state"):
			if frappe.db.has_column(doctype, extra):
				fields.append(extra)
		return frappe.db.get_value(doctype, name, fields, as_dict=True)
	if doctype == "Payment Entry":
		return frappe.db.get_value(doctype, name, ["posting_date", "paid_amount as amount", "party as paid_to", "remarks", "payment_type"], as_dict=True)
	if doctype == "Journal Entry":
		return frappe.db.get_value(doctype, name, ["posting_date", "total_debit as amount", "title as remarks",
			"custom_import_charge_type as import_charge_type", "is_system_generated"], as_dict=True)
	return frappe._dict()


DECLARED = {"cd": "custom_cd", "acd": "custom_acd", "sales_tax": "custom_stamnt", "ast": "custom_ast",
	"income_tax": "custom_it", "cess": "custom_cess_amount"}
# taxes the business pays but that are never part of what the goods cost
NOT_COST = ("sales_tax", "ast", "income_tax")
# who a declaration's tax journal owes, and the remark on the payment to each
GOVERNMENT_PARTIES = {
	"Pakistan Customs": "Duty and taxes of GD {0} paid to Customs",
	"Sindh Excise and Taxation": "Sindh Infrastructure Cess of GD {0} paid to Sindh Excise",
}


def _taxes(doc, submitted):
	"""Duty and taxes as declared on each GD, and the sales / income tax booked by the import's
	other documents (vendor invoices, vouchers). Customs duty and cess are part of cost; the rest is not."""
	declarations = {}
	for row in get_import_tax_rows(doc.name):
		d = declarations.setdefault((row.voucher_type, row.voucher), dict.fromkeys(DECLARED, 0))
		for key, field in DECLARED.items():
			d[key] += flt(row.get(field))
	for (doctype, name), d in declarations.items():
		# rounded once, after adding: item shares carry fractions of a paisa
		d.update({key: flt(d[key], 2) for key in DECLARED})
		fields = ["posting_date"] + (["gd_no", "tax_journal"] if doctype == "Goods Declaration" else [])
		info = frappe.db.get_value(doctype, name, fields, as_dict=True)
		d.update(doctype=doctype, name=name, date=info.posting_date, gd_no=info.get("gd_no") or name,
			journal=info.get("tax_journal"),
			not_posted=bool(doctype == "Goods Declaration" and not info.get("tax_journal") and any(d[k] for k in DECLARED)))

	accounts = {frappe.get_cached_value("Company", doc.company, f): key
		for f, key in (("custom_sales_tax_input_account", "sales_tax"), ("custom_advance_income_tax", "income_tax"))}
	accounts.pop(None, None)
	# journals that owe money to Customs belong to a declaration. The declaration's own journals are
	# already counted from its figures; any further one is shown apart and never added, because it is
	# either a second posting or a figure missing on the GD.
	customs = {r.name: r for r in frappe.db.sql(
		"""select j.name, j.is_system_generated, sum(a.credit) as payable
		from `tabJournal Entry` j join `tabJournal Entry Account` a on a.parent = j.name
		where j.docstatus = 1 and j.custom_import_document = %s and a.account = %s and a.credit > 0 group by j.name""",
		(doc.name, frappe.get_cached_value("Company", doc.company, "custom_default_gov_payable_account")), as_dict=True)}
	own = set()
	for (doctype, name), d in declarations.items():
		if doctype == "Goods Declaration":
			own.update(frappe.db.get_value(doctype, name, ["tax_journal", "variance_journal"]))
		else:
			own.update(n for n, j in customs.items() if j.is_system_generated)
	others, unmatched = {}, {}
	for g in (_gl(submitted, list(accounts)) if accounts else []):
		is_journal = g.voucher_type == "Journal Entry"
		if is_journal and g.voucher_no in own:
			continue
		target = unmatched if is_journal and g.voucher_no in customs else others
		row = target.setdefault((g.voucher_type, g.voucher_no), {"doctype": g.voucher_type, "name": g.voucher_no,
			"date": g.posting_date, "party": None, "sales_tax": 0, "income_tax": 0})
		row[accounts[g.account]] = flt(row[accounts[g.account]] + g.debit - g.credit, 2)
		row["party"] = row["party"] or g.party
	for (doctype, name), row in others.items():
		if doctype == "Purchase Invoice":
			row["party"] = frappe.db.get_value(doctype, name, "supplier")
	others = [r for r in others.values() if r["sales_tax"] or r["income_tax"]]
	unmatched = [r for r in unmatched.values() if r["sales_tax"] or r["income_tax"]]

	totals = {k: flt(sum(d[k] for d in declarations.values()) + sum(r.get(k, 0) for r in others), 2) for k in DECLARED}
	return {"declarations": sorted(declarations.values(), key=lambda d: str(d["date"])), "others": others, "unmatched": unmatched,
		"totals": totals, "duty": flt(sum(d["cd"] + d["acd"] + d["cess"] for d in declarations.values()), 2),
		"total": flt(sum(totals[k] for k in NOT_COST), 2)}


def _charge_type(doctype, name):
	"""The Import Charge Type recorded on a document, wherever that doctype keeps it."""
	if doctype in VOUCHERS:
		return frappe.db.has_column(doctype, "import_charge_type") and frappe.db.get_value(doctype, name, "import_charge_type")
	if doctype in ("Journal Entry", "Purchase Invoice"):
		found = frappe.db.get_value(doctype, name, "custom_import_charge_type")
		if not found and doctype == "Journal Entry" and frappe.db.has_column("Journal Entry Account", "custom_import_charge_type"):
			found = frappe.db.get_value("Journal Entry Account",
				{"parent": name, "custom_import_charge_type": ["is", "set"]}, "custom_import_charge_type")
		return found
	if doctype == "Landed Cost Voucher":
		return frappe.db.get_value("Landed Cost Taxes and Charges",
			{"parent": name, "parenttype": doctype, "custom_import_charge_type": ["is", "set"]}, "custom_import_charge_type")
	return None


def _remark(doctype, name):
	field = {"Journal Entry": "user_remark", "Purchase Invoice": "remarks", "Payment Entry": "remarks"}.get(doctype,
		"remarks" if doctype in VOUCHERS else None)
	text = (field and frappe.db.get_value(doctype, name, field)) or ""
	return "" if text.strip() == "No Remarks" else text.strip()


def _describer(doc, figures):
	"""(doctype, name) -> (particulars, remark): the charge type first; the long remark only as a note."""
	declared, customs = {}, set()
	for d in frappe.get_all("Goods Declaration", filters={"import_document": doc.name, "docstatus": 1},
			fields=["gd_no", "tax_journal", "variance_journal", "total_cess"]):
		label = _("Customs duty and cess (GD {0})") if flt(d.total_cess) else _("Customs duty (GD {0})")
		declared[d.tax_journal] = declared[d.variance_journal] = label.format(d.gd_no)
	payable = frappe.get_cached_value("Company", doc.company, "custom_default_gov_payable_account")
	if payable:
		customs = set(frappe.db.sql_list(
			"""select j.name from `tabJournal Entry` j join `tabJournal Entry Account` a on a.parent = j.name
			where j.custom_import_document = %s and a.account = %s and a.credit > 0""", (doc.name, payable)))
	goods = {i.name for i in figures.goods}
	cache = {}

	def describe(doctype, name):
		if (doctype, name) not in cache:
			remark = _remark(doctype, name)
			lc = doctype == "Journal Entry" and _lc_account() and frappe.db.get_value("Journal Entry Account",
				{"parent": name, "account": _lc_account()}, ["debit", "credit"], as_dict=True)
			if lc:
				what = _("LC settled by bank") if lc.debit else _("Transferred to LC Outstanding")
			elif name in declared:
				what = declared[name]
			elif name in goods:
				what = _("Commercial invoice")
			elif _charge_type(doctype, name):
				what = _charge_type(doctype, name)
			elif name in customs:
				what = _("Customs duties and taxes")
			elif doctype == "Purchase Invoice":
				what = _("Vendor invoice")
			elif doctype == "Payment Entry":
				what = _("Payment to vendor") if frappe.db.get_value(doctype, name, "payment_type") == "Pay" else _("Money received")
			else:
				# nothing recorded: the first words of the remark say more than the doctype
				first = remark.split("\n")[0].removeprefix("Note:").strip()
				what = (first[:57] + "..." if len(first) > 60 else first) or _(doctype)
			cache[(doctype, name)] = (what, remark[:300])
		return cache[(doctype, name)]

	return describe


@frappe.whitelist()
def import_sheet(import_document):
	doc = frappe.get_doc("ImportDoc", import_document)
	doc.check_permission("read")
	unallocated, margin_account, warning = _accounts(doc.company)
	docs = _documents([doc.name])[doc.name]
	figures = _figures(doc.name, doc.company, docs, margin_account, unallocated)
	stage, next_step = _stage(doc, figures)
	submitted = [(d, n) for d, n, s in docs if s == 1]

	lc = None
	if doc.lc_no and frappe.db.exists("Letter Of Credit", doc.lc_no):
		lc = frappe.db.get_value("Letter Of Credit", doc.lc_no,
			["name", "currency_code", "lc_amount", "exchange_rate", "issuing_bank", "expiry_date", "payment_bank_account"], as_dict=True)

	# cost rows: commercial invoices, then what each other voucher put on the charges account
	goods_rows = [{"date": i.posting_date, "what": _("Commercial invoice"), "party": i.supplier, "ref": i.bill_no,
		"amount": i.base_net_total if i.update_stock else 0, "doctype": "Purchase Invoice", "name": i.name,
		"status": "Submitted"} for i in figures.goods]
	gl = _gl(submitted, [unallocated])
	goods_names = [i.name for i in figures.goods]
	per_voucher = {}
	for g in gl:
		# a commercial invoice's credits here are landed cost moving into stock, not a reduction of cost
		if g.voucher_type == "Purchase Invoice" and g.voucher_no in goods_names:
			g = frappe._dict(g, credit=0)
			if not g.debit:
				continue
		per_voucher.setdefault((g.voucher_type, g.voucher_no), []).append(g)
	describe = _describer(doc, figures)
	by_invoice = {i.name: i for i in figures.invoices}
	charge_rows, summary = [], {}

	def add_summary(charge, column, amount, source):
		row = summary.setdefault(charge, {"charge": charge, "invoices": 0, "direct": 0, "refunds": 0, "other": 0, "sources": []})
		row[column] = flt(row[column] + amount, 2)
		if source not in row["sources"]:
			row["sources"].append(source)

	for (doctype, name), lines in per_voucher.items():
		amount = flt(sum(g.debit - g.credit for g in lines), 2)
		if not amount:
			continue
		if doctype == "Purchase Invoice":
			inv = by_invoice.get(name)
			what, party, ref = inv.charge_type or (_("Charges on commercial invoice") if inv.kind == GOODS else _("Vendor invoice")), inv.supplier, inv.bill_no
			items = frappe.get_all("Purchase Invoice Item", filters={"parent": name, "expense_account": unallocated},
				fields=["item_name", "base_net_amount"])
			for item in items:
				add_summary(item.item_name, "invoices", item.base_net_amount, name)
			rest = flt(amount - sum(i.base_net_amount for i in items), 2)
			if abs(rest) >= 0.01:
				add_summary(what, "invoices", rest, name)
		else:
			info = _voucher_info(doctype, name) or frappe._dict()
			what = describe(doctype, name)[0]
			party, ref = info.get("paid_to") or info.get("received_from_import_vendor"), name
			column = "refunds" if amount < 0 and "Receipt" in doctype else "direct" if doctype in VOUCHERS or doctype == "Payment Entry" else "other"
			add_summary(what, column, -amount if column == "refunds" else amount, name)
		charge_rows.append({"date": lines[0].posting_date, "what": what, "note": describe(doctype, name)[1], "party": party, "ref": ref, "amount": amount,
			"doctype": doctype, "name": name, "status": "Submitted"})
	charge_rows.sort(key=lambda r: str(r["date"]))

	tax = _taxes(doc, submitted)

	drafts = []
	for doctype, name in figures.drafts:
		if doctype == "Purchase Invoice":
			inv = by_invoice[name]
			drafts.append({"date": inv.posting_date, "what": inv.charge_type or _("Commercial invoice"), "party": inv.supplier,
				"amount": inv.base_grand_total, "doctype": doctype, "name": name, "status": "Draft"})
		elif doctype == "Goods Declaration":
			d = [x for x in figures.declarations if x.name == name][0]
			drafts.append({"date": d.posting_date, "what": _("Goods Declaration {0}").format(d.gd_no), "party": None,
				"amount": d.total_duty, "doctype": doctype, "name": name, "status": "Draft"})
		else:
			info = _voucher_info(doctype, name) or frappe._dict()
			drafts.append({"date": info.get("posting_date"), "what": describe(doctype, name)[0],
				"party": info.get("paid_to"), "amount": info.get("amount"), "doctype": doctype, "name": name,
				"status": info.get("workflow_state") or "Draft"})

	ledger, balance = [], 0
	for g in _gl(submitted, [unallocated, margin_account]):
		balance = flt(balance + g.debit - g.credit, 2)
		what, note = describe(g.voucher_type, g.voucher_no)
		if g.voucher_no in {i.name for i in figures.goods}:
			what = _("Landed cost moved into stock") if g.credit else _("Charges on commercial invoice")
		party = g.party
		if not party and g.voucher_type == "Purchase Invoice":
			party = by_invoice[g.voucher_no].supplier
		elif not party and g.voucher_type in VOUCHERS:
			info = _voucher_info(g.voucher_type, g.voucher_no)
			party = info.get("paid_to") or info.get("received_from_import_vendor")
		ledger.append({"date": g.posting_date, "account": frappe.get_cached_value("Account", g.account, "account_name"),
			"particulars": what, "note": note, "party": party,
			"doctype": g.voucher_type, "name": g.voucher_no, "debit": g.debit, "credit": g.credit, "balance": balance})

	service = [i for i in figures.invoices if i.kind == SERVICE]
	suppliers = list({i.supplier for i in service})
	advances = frappe.get_list("Payment Entry",
		filters={"docstatus": 1, "party_type": "Supplier", "party": ["in", suppliers], "unallocated_amount": [">", 0]},
		fields=["name", "party", "posting_date", "unallocated_amount", "custom_import_document"]) \
		if suppliers and frappe.has_permission("Payment Entry", "read") else []

	items = []
	if goods_names:
		items = frappe.db.sql(
			"""select i.item_code, i.item_name, i.uom, i.qty, i.base_net_amount as invoice_value, i.valuation_rate,
				i.landed_cost_voucher_amount as added_cost, p.update_stock
			from `tabPurchase Invoice Item` i join `tabPurchase Invoice` p on p.name = i.parent
			where p.name in %s order by p.posting_date, i.idx""", (tuple(goods_names),), as_dict=True)

	return {
		"doc": {"name": doc.name, "material_request": doc.material_request, "reference": doc.reference or doc.lc_no, "paid_by": doc.paid_by, "date": doc.date, "supplier": doc.supplier, "company": doc.company, "lc_no": doc.lc_no,
			"gd_no": doc.gd_no, "bl_no": doc.bl_no},
		"lc": lc, "stage": stage, "next_step": next_step, "warning": warning,
		"figures": {"total": figures.total, "in_stock": figures.in_stock, "waiting": figures.waiting, "margin": figures.margin,
			"qty": figures.qty, "taxes": tax["total"], "with_taxes": flt(figures.total + tax["total"], 2)},
		"tax": tax,
		"bank": _lc_position(figures, submitted, margin_account),
		"supplier": _supplier_position(doc, figures, submitted),
		"goods": goods_rows, "charges": charge_rows, "drafts": drafts, "ledger": ledger,
		"invoices": service, "advances": advances, "summary": list(summary.values()), "items": items,
		"direct": _direct_rows(doc, docs),
		"first_steps": {d: _first_step(d) for d in _direct_doctypes()},
		"declarations": figures.declarations,
		# declarations typed the old way, as "Import" landed cost vouchers
		"old_declarations": frappe.db.sql(
			"""select v.name, v.posting_date from `tabLanded Cost Voucher` v
			where v.docstatus = 1 and v.custom_landed_cost_voucher_type = 'Import' and v.custom_import_document = %s
			and not exists (select 1 from `tabGoods Declaration` g where g.migrated_from = v.name and g.docstatus = 1)
			order by v.posting_date""", doc.name, as_dict=True),
		"to_declare": len(undeclared_lines(doc.name)),
	}


def _lc_account():
	return frappe.db.get_single_value("Import Manager Settings", "lc_outstanding_account")


def _lc_position(figures, submitted, margin_account):
	"""What still has to move to the bank, what is owed to it, and the margin it holds."""
	account = _lc_account()
	owed = flt(sum(g.credit - g.debit for g in _gl(submitted, [account])), 2) if account else 0
	due = flt(sum(flt(i.outstanding_amount) * flt(i.conversion_rate) for i in figures.goods if flt(i.outstanding_amount) >= 1), 2)
	return {"account": account, "owed": owed, "supplier_due": due, "margin": figures.margin if margin_account else 0}


# ---------------------------------------------------------------- writing
PAID_BY = ("Letter Of Credit", "Wire Transfer", "Other")


@frappe.whitelist()
def import_requisitions(doctype, txt, searchfield, start, page_len, filters):
	"""Approved import requisitions, for the requisition box of a new import."""
	frappe.has_permission("ImportDoc", "create", throw=True)
	conditions = {"docstatus": 1, "material_request_type": "Purchase", "company": filters.get("company"),
		"name": ["like", f"%{txt}%"]}
	if frappe.db.has_column("Material Request", "custom_material_request_type"):
		conditions["custom_material_request_type"] = "Import"
	return frappe.get_all("Material Request", filters=conditions, fields=["name", "transaction_date", "title"],
		order_by="creation desc", start=start, page_length=page_len, as_list=True)


@frappe.whitelist(methods=["POST"])
def create_import(supplier, company, material_request=None, paid_by=None, date=None, reference=None, bl_no=None):
	"""A new import under our own number. How it will be paid, the LC and its bank are usually not
	known yet: they are filled in later, on the import."""
	reference = (reference or "").strip() or None
	paid_by = paid_by or None
	if paid_by and paid_by not in PAID_BY:
		frappe.throw(_("Choose how the import is paid."))
	if reference:
		_check_number_free(reference)
	doc = frappe.new_doc("ImportDoc")
	doc.update({"supplier": supplier, "company": company, "date": date or today(), "paid_by": paid_by,
		"material_request": material_request, "reference": reference, "bl_no": bl_no})
	doc.insert()
	return doc.name


def _check_number_free(number, import_document=None):
	"""An LC or contract number belongs to one import only."""
	for field in ("reference", "lc_no", "name"):
		used = next((n for n in frappe.get_all("ImportDoc", filters={field: number}, pluck="name") if n != import_document), None)
		if used:
			frappe.throw(_("Number {0} already belongs to import {1}.").format(number, used))


@frappe.whitelist(methods=["POST"])
def set_paid_by(import_document, paid_by=None):
	"""How the import is paid, when it becomes known or changes before any LC is recorded."""
	doc = _open_import(import_document)
	if paid_by and paid_by not in PAID_BY:
		frappe.throw(_("Choose how the import is paid."))
	if doc.lc_no and frappe.db.exists("Letter Of Credit", doc.lc_no):
		frappe.throw(_("A letter of credit is recorded on this import; it stays paid by letter of credit."))
	if paid_by == "Letter Of Credit":
		frappe.throw(_("Enter the LC under LC Details; that marks the import as paid by letter of credit."))
	doc.db_set("paid_by", paid_by or None)


def _open_import(import_document):
	doc = frappe.get_doc("ImportDoc", import_document)
	doc.check_permission("write")
	if doc.get("workflow_state") == "Completed" or doc.status in ("Completed", "Locked"):
		frappe.throw(_("Import {0} is closed.").format(doc.name))
	return doc


@frappe.whitelist()
def attachable_invoices(import_document):
	doc = _open_import(import_document)
	unallocated = _accounts(doc.company)[0]
	rows = frappe.get_list("Purchase Invoice",
		filters={"company": doc.company, "custom_purchase_invoice_type": SERVICE, "docstatus": ["<", 2],
			"custom_import_document": ["is", "not set"]},
		fields=["name", "supplier", "bill_no", "posting_date", "grand_total", "docstatus"], order_by="posting_date desc", limit_page_length=50)
	for row in rows:
		row.fits = not row.docstatus or not frappe.db.exists("Purchase Invoice Item", {"parent": row.name, "expense_account": ["!=", unallocated]})
	return [r for r in rows if r.fits]


@frappe.whitelist(methods=["POST"])
def attach_invoice(import_document, invoice):
	doc = _open_import(import_document)
	pi = frappe.get_doc("Purchase Invoice", invoice)
	pi.check_permission("write")
	if pi.company != doc.company or pi.custom_purchase_invoice_type != SERVICE or pi.docstatus == 2:
		frappe.throw(_("Only an Import Service Charges invoice of {0} can be attached.").format(doc.company))
	if pi.custom_import_document:
		frappe.throw(_("{0} already belongs to import {1}.").format(pi.name, pi.custom_import_document))
	if pi.docstatus == 1:
		unallocated = _accounts(doc.company)[0]
		if any(i.expense_account != unallocated for i in pi.items):
			frappe.throw(_("{0} is already posted to other accounts. Cancel and amend it to move its cost to this import.").format(pi.name))
		pi.db_set("custom_import_document", doc.name)
		enqueue_import_doc_refresh(doc.name)
	else:
		pi.custom_import_document = doc.name
		pi.save()


# ---------------------------------------------------------------- letter of credit
# The user never opens a Letter Of Credit or a journal: the LC terms are typed on the import,
# the commercial invoice moves to the bank by itself, and paying the bank is one box on the sheet.
TRANSFER_REMARK = "Transferred to LC Outstanding: the bank pays the supplier"
LC_FIELDS = ("lc_amount", "currency_code", "exchange_rate", "bank_account", "expiry_date")


def _check_lc_terms(terms):
	if flt(terms.get("lc_amount")) <= 0 or flt(terms.get("exchange_rate")) <= 0 or not terms.get("currency_code"):
		frappe.throw(_("Enter the LC amount, its currency and the exchange rate."))
	if not terms.get("expiry_date"):
		frappe.throw(_("Enter the LC expiry date."))
	bank = terms.get("bank_account") and frappe.db.get_value("Bank Account",
		{"account": terms.get("bank_account"), "is_company_account": 1}, "bank")
	if not bank:
		frappe.throw(_("Choose the company bank account the LC is opened with."))
	return bank


def _write_lc(doc, terms):
	"""Keep the Letter Of Credit record behind the import up to date. It posts nothing."""
	bank = _check_lc_terms(terms)
	values = {"lc_amount": flt(terms.get("lc_amount")), "currency_code": terms.get("currency_code"),
		"exchange_rate": flt(terms.get("exchange_rate")), "expiry_date": terms.get("expiry_date"),
		"payment_bank_account": terms.get("bank_account"), "issuing_bank": bank}
	if doc.lc_no and frappe.db.exists("Letter Of Credit", doc.lc_no):
		lc = frappe.get_doc("Letter Of Credit", doc.lc_no)
		values["base_lc_amount"] = flt(values["lc_amount"] * values["exchange_rate"], 2)
		lc.db_set(values)
		lc.add_comment("Info", _("LC terms changed from import {0}").format(doc.name))
		return lc.name
	lc = frappe.new_doc("Letter Of Credit")
	lc.update(dict(values, import_document=doc.name, lc_no=doc.lc_no, issuing_date=doc.date, effective_date=doc.date,
		applicant=doc.company, benificiary=doc.supplier, payment_terms="Sight Payment", status="Active"))
	# the right to enter the import is the right to record its LC terms
	lc.flags.ignore_permissions = True
	lc.insert()
	lc.submit()
	return lc.name


@frappe.whitelist(methods=["POST"])
def save_lc(import_document, terms):
	doc = _open_import(import_document)
	terms = frappe._dict(frappe.parse_json(terms))
	recorded = doc.lc_no if doc.lc_no and frappe.db.exists("Letter Of Credit", doc.lc_no) else None
	number = recorded or (terms.get("lc_no") or "").strip()
	if not number:
		frappe.throw(_("Enter the LC number."))
	if not recorded:
		_check_number_free(number, doc.name)
		if frappe.db.exists("Letter Of Credit", number):
			frappe.throw(_("Letter of credit {0} is already recorded.").format(number))
	_check_lc_terms(terms)
	values = {"lc_no": number, "paid_by": "Letter Of Credit"}
	if not doc.reference:
		values["reference"] = number
	doc.db_set(values)
	name = _write_lc(doc, terms)
	# a commercial invoice entered before the LC was known now moves to the bank
	for invoice in frappe.get_all("Purchase Invoice", filters={"custom_import_document": doc.name, "docstatus": 1,
			"custom_purchase_invoice_type": "Import", "outstanding_amount": [">=", 1]}, pluck="name"):
		move_invoice_to_lc(invoice)
	if flt(terms.get("margin")) > 0:
		_pay_margin(doc, flt(terms.margin), terms.bank_account, today())
	return name


def _journal(doc, rows, remark, date, post_as_system=False):
	entry = frappe.new_doc("Journal Entry")
	entry.update({"voucher_type": "Journal Entry", "company": doc.company, "posting_date": date, "multi_currency": 1,
		"custom_import_document": doc.name, "user_remark": remark})
	for row in rows:
		row.setdefault("exchange_rate", 1)
		# a foreign-currency supplier line converts by its own currency
		row["account_currency"] = frappe.get_cached_value("Account", row["account"], "account_currency")
		entry.append("accounts", row)
	entry.flags.ignore_permissions = post_as_system
	entry.insert()
	entry.submit()
	enqueue_import_doc_refresh(doc.name)
	return entry.name


def _margin_account():
	account = frappe.db.get_single_value("Import Manager Settings", "lc_margin_account")
	if not account or frappe.db.get_value("Account", account, "account_type") in ("Bank", "Cash"):
		frappe.throw(_("Set the LC Margin Account in Import Manager Settings to the margin account, not a bank account."))
	return account


def _line(account, amount):
	"""Positive is a debit, negative a credit."""
	side = "debit" if amount > 0 else "credit"
	return {"account": account, side: abs(flt(amount, 2)), f"{side}_in_account_currency": abs(flt(amount, 2))}


def _pay_margin(doc, amount, bank_account, date):
	return _journal(doc, [_line(_margin_account(), amount), _line(bank_account, -amount)],
		_("LC margin held by the bank"), date)


def move_invoice_to_lc(invoice):
	"""On a letter of credit the bank, not the supplier, is who we owe: the commercial invoice is moved
	to LC Outstanding as soon as it is submitted. Returns the journal, if one was needed."""
	pi = frappe.db.get_value("Purchase Invoice", invoice, ["name", "docstatus", "custom_purchase_invoice_type",
		"custom_import_document", "outstanding_amount", "conversion_rate", "credit_to", "supplier", "posting_date",
		"is_return"], as_dict=True)
	if not pi or pi.docstatus != 1 or pi.is_return or pi.custom_purchase_invoice_type != "Import" \
			or not pi.custom_import_document or flt(pi.outstanding_amount) < 1:
		return None
	doc = frappe.get_doc("ImportDoc", pi.custom_import_document)
	if doc.paid_by != "Letter Of Credit":
		return None
	if not _lc_account():
		frappe.msgprint(_("Set the LC Outstanding Account in Import Manager Settings; {0} is still owed to the supplier.").format(pi.name))
		return None
	base = flt(flt(pi.outstanding_amount) * flt(pi.conversion_rate), 2)
	supplier = {"account": pi.credit_to, "party_type": "Supplier", "party": pi.supplier, "exchange_rate": pi.conversion_rate,
		"debit_in_account_currency": pi.outstanding_amount, "debit": base, "reference_type": "Purchase Invoice", "reference_name": pi.name}
	# an automatic consequence of submitting the invoice, which is where permission was checked
	return _journal(doc, [supplier, _line(_lc_account(), -base)], TRANSFER_REMARK, pi.posting_date, post_as_system=True)


def on_submit_import_invoice(pi, method=None):
	move_invoice_to_lc(pi.name)


def before_cancel_import_invoice(pi, method=None):
	"""Undo the automatic move to the bank before the invoice itself is cancelled."""
	if pi.custom_purchase_invoice_type != "Import" or not pi.custom_import_document or not _lc_account():
		return
	journals = frappe.db.sql(
		"""select j.name, sum(a.debit) as amount from `tabJournal Entry` j join `tabJournal Entry Account` a on a.parent = j.name
		where j.docstatus = 1 and j.user_remark = %s and a.reference_type = 'Purchase Invoice' and a.reference_name = %s
		group by j.name""", (_(TRANSFER_REMARK), pi.name), as_dict=True)
	if not journals:
		return
	docs = _documents([pi.custom_import_document])[pi.custom_import_document]
	owed = sum(g.credit - g.debit for g in _gl([(d, n) for d, n, s in docs if s == 1], [_lc_account()]))
	if flt(owed - sum(j.amount for j in journals), 2) < -1:
		frappe.throw(_("The bank has already been paid for this invoice. Cancel that payment journal first."))
	for row in journals:
		journal = frappe.get_doc("Journal Entry", row.name)
		journal.flags.ignore_permissions = True
		journal.cancel()


@frappe.whitelist(methods=["POST"])
def pay_bank(import_document, date, bank_account, amount, margin, paid):
	"""The bank has settled: clear LC Outstanding from the margin it holds and from our account.
	Any difference against the bank advice stays with the import's charges."""
	doc = _open_import(import_document)
	frappe.has_permission("Journal Entry", "submit", throw=True)
	if not _lc_account():
		frappe.throw(_("Set the LC Outstanding Account in Import Manager Settings."))
	account = frappe.db.get_value("Account", bank_account, ["account_type", "company"], as_dict=True)
	if not account or account.account_type != "Bank" or account.company != doc.company:
		frappe.throw(_("Choose a bank account of {0}.").format(doc.company))
	# invoices submitted before this was automatic are moved first
	for name in frappe.get_all("Purchase Invoice", filters={"custom_import_document": doc.name, "docstatus": 1,
			"custom_purchase_invoice_type": "Import", "outstanding_amount": [">=", 1]}, pluck="name"):
		move_invoice_to_lc(name)
	unallocated, margin_account, _warning = _accounts(doc.company)
	docs = _documents([doc.name])[doc.name]
	figures = _figures(doc.name, doc.company, docs, margin_account, unallocated)
	position = _lc_position(figures, [(d, n) for d, n, s in docs if s == 1], margin_account)
	amount, margin, paid = flt(amount, 2), flt(margin, 2), flt(paid, 2)
	if amount <= 0 or amount > position["owed"] + 0.01:
		frappe.throw(_("The amount settled must be above zero and not more than the {0} owed to the bank.").format(position["owed"]))
	if margin < 0 or margin > position["margin"] + 0.01 or paid < 0 or not (margin or paid):
		frappe.throw(_("Margin used cannot exceed the {0} held, and amounts cannot be negative.").format(position["margin"]))
	difference = flt(amount - margin - paid, 2)
	rows = [_line(position["account"], amount)]
	if margin:
		rows.append(_line(margin_account, -margin))
	if paid:
		rows.append(_line(bank_account, -paid))
	if difference:
		rows.append(_line(unallocated, -difference))
	return _journal(doc, rows, _("LC settled by the bank: margin applied, balance from the bank"), date)


# ---------------------------------------------------------------- wire transfer and other payments
# Without a letter of credit the supplier is who we owe. Paying them is one box on the sheet,
# before the invoice (an advance) or after it.
def _supplier_position(doc, figures, submitted):
	from erpnext.accounts.party import get_party_account

	invoices = sorted([i for i in figures.goods if flt(i.outstanding_amount) > 0.005], key=lambda i: str(i.posting_date))
	account = (frappe.db.get_value("Purchase Invoice", invoices[0].name, "credit_to") if invoices
		else get_party_account("Supplier", doc.supplier, doc.company))
	currency = frappe.get_cached_value("Account", account, "account_currency")
	payments = frappe.get_all("Payment Entry", filters={"name": ["in", [n for d, n in submitted if d == "Payment Entry"] or [""]],
		"party_type": "Supplier", "party": doc.supplier, "payment_type": "Pay"},
		fields=["name", "received_amount", "unallocated_amount", "base_paid_amount"])
	rate = invoices and frappe.db.get_value("Purchase Invoice", invoices[0].name, "conversion_rate")
	return {"account": account, "currency": currency, "invoices": [i.name for i in invoices],
		"due": flt(sum(flt(i.outstanding_amount) for i in invoices), 2), "rate": flt(rate),
		"paid": flt(sum(p.received_amount for p in payments), 2), "paid_base": flt(sum(p.base_paid_amount for p in payments), 2),
		"advance": flt(sum(p.unallocated_amount for p in payments), 2)}


@frappe.whitelist(methods=["POST"])
def pay_supplier(import_document, date, bank_account, amount, paid=None, reference=None):
	"""Money sent to the supplier: "amount" in the supplier's currency, "paid" what our bank debited.
	It settles the import's unpaid commercial invoices; anything beyond them stays as an advance. ERPNext
	books the exchange difference against the invoice rate."""
	doc = _open_import(import_document)
	frappe.has_permission("Payment Entry", "submit", throw=True)
	if doc.paid_by == "Letter Of Credit":
		frappe.throw(_("This import is on a letter of credit: use Pay Bank."))
	bank = frappe.db.get_value("Account", bank_account, ["account_type", "company", "account_currency"], as_dict=True)
	if not bank or bank.account_type not in ("Bank", "Cash") or bank.company != doc.company:
		frappe.throw(_("Choose a cash or bank account of {0}.").format(doc.company))
	unallocated, margin_account, _warning = _accounts(doc.company)
	docs = _documents([doc.name])[doc.name]
	figures = _figures(doc.name, doc.company, docs, margin_account, unallocated)
	position = _supplier_position(doc, figures, [(d, n) for d, n, s in docs if s == 1])
	amount = flt(amount, 2)
	local = position["currency"] == bank.account_currency
	paid = amount if local else flt(paid, 2)
	if amount <= 0 or paid <= 0:
		frappe.throw(_("Enter the amount sent to the supplier and what the bank debited."))
	entry = frappe.new_doc("Payment Entry")
	entry.update({"payment_type": "Pay", "company": doc.company, "posting_date": date, "party_type": "Supplier",
		"party": doc.supplier, "paid_from": bank_account, "paid_to": position["account"],
		"paid_from_account_currency": bank.account_currency, "paid_to_account_currency": position["currency"],
		"paid_amount": paid, "received_amount": amount, "source_exchange_rate": 1,
		"target_exchange_rate": flt(paid / amount, 9), "reference_no": reference or doc.reference or doc.name,
		"reference_date": date, "custom_import_document": doc.name})
	left = amount
	for name in position["invoices"]:
		if left <= 0.005:
			break
		pi = frappe.db.get_value("Purchase Invoice", name, ["grand_total", "outstanding_amount", "conversion_rate", "bill_no"], as_dict=True)
		take = flt(min(left, pi.outstanding_amount), 2)
		entry.append("references", {"reference_doctype": "Purchase Invoice", "reference_name": name, "bill_no": pi.bill_no,
			"total_amount": pi.grand_total, "outstanding_amount": pi.outstanding_amount, "allocated_amount": take,
			"exchange_rate": pi.conversion_rate})
		left = flt(left - take, 2)
	entry.setup_party_account_field()
	entry.set_missing_values()
	entry.insert()
	entry.submit()
	if not doc.paid_by:
		doc.db_set("paid_by", "Wire Transfer")
	enqueue_import_doc_refresh(doc.name)
	return entry.name


def apply_import_advances(pi, method=None):
	"""A commercial invoice takes up what was already paid ahead to the supplier on its import."""
	if pi.custom_purchase_invoice_type != "Import" or not pi.custom_import_document or pi.is_return:
		return
	ours = set(frappe.get_all("Payment Entry", filters={"custom_import_document": pi.custom_import_document, "docstatus": 1,
		"party_type": "Supplier", "party": pi.supplier, "unallocated_amount": [">", 0]}, pluck="name"))
	if not ours:
		return
	pi.set("advances", [a for a in pi.get("advances") if a.reference_name not in ours])
	left = flt(pi.grand_total) - sum(flt(a.allocated_amount) for a in pi.advances)
	for row in pi.get_advance_entries(include_unallocated=True):
		if row.reference_name in ours and left > 0.005:
			take = flt(min(left, row.amount), 2)
			pi.append("advances", {"reference_type": row.reference_type, "reference_name": row.reference_name,
				"reference_row": row.get("reference_row"), "remarks": row.remarks, "advance_amount": row.amount,
				"allocated_amount": take, "ref_exchange_rate": row.exchange_rate, "difference_posting_date": pi.posting_date})
			left -= take
	# ERPNext's own validation, which follows, totals the advances


@frappe.whitelist()
def pay_customs(declaration, party="Pakistan Customs"):
	"""An unsaved Payment Entry settling what a declaration owes one government party: duty and taxes
	to Customs, cess to Sindh Excise. A bank voucher naming the import must not be used for this: it
	would be counted again as an import charge."""
	if party not in GOVERNMENT_PARTIES:
		frappe.throw(_("A declaration owes nothing to {0}.").format(party))
	gd = frappe.get_doc("Goods Declaration", declaration)
	gd.check_permission("read")
	frappe.has_permission("Payment Entry", "create", throw=True)
	if gd.docstatus != 1 or not gd.tax_journal:
		frappe.throw(_("Submit the declaration first."))
	payable = frappe.get_cached_value("Company", gd.company, "custom_default_gov_payable_account")
	owed = frappe.db.sql("""select sum(a.credit_in_account_currency) from `tabJournal Entry Account` a
		where a.parent = %s and a.account = %s and a.party = %s""", (gd.tax_journal, payable, party))[0][0]
	for row in frappe.get_all("Payment Entry", filters={"custom_import_document": gd.import_document, "party_type": "Government",
			"party": party, "docstatus": ["<", 2]}, fields=["name", "paid_amount"]):
		frappe.throw(_("Payment {0} of {1} to {2} is already entered on this import.").format(row.name, row.paid_amount, party))
	if not flt(owed):
		frappe.throw(_("Nothing is payable to {0} on this declaration.").format(party))
	lc = frappe.db.get_value("ImportDoc", gd.import_document, "lc_no")
	bank = lc and frappe.db.get_value("Letter Of Credit", lc, "payment_bank_account")
	entry = frappe.new_doc("Payment Entry")
	entry.update({"payment_type": "Pay", "company": gd.company, "posting_date": today(), "party_type": "Government",
		"party": party, "party_name": party, "paid_to": payable, "paid_from": bank,
		"paid_amount": flt(owed), "received_amount": flt(owed), "source_exchange_rate": 1, "target_exchange_rate": 1,
		"paid_to_account_currency": frappe.get_cached_value("Account", payable, "account_currency"),
		"paid_from_account_currency": bank and frappe.get_cached_value("Account", bank, "account_currency"),
		"reference_no": gd.gd_no, "reference_date": today(), "custom_import_document": gd.import_document,
		"remarks": GOVERNMENT_PARTIES[party].format(gd.gd_no)})
	out = entry.as_dict()
	out["__islocal"] = 1
	return out


@frappe.whitelist(methods=["POST"])
def make_invoice_payment(import_document, invoices):
	"""An unsaved Payment Entry against the ticked invoices of one vendor, built by ERPNext."""
	from erpnext.accounts.doctype.payment_entry.payment_entry import get_payment_entry

	doc = _open_import(import_document)
	frappe.has_permission("Payment Entry", "create", throw=True)
	names = frappe.parse_json(invoices)
	if not names:
		frappe.throw(_("Tick at least one invoice."))
	docs = [frappe.get_doc("Purchase Invoice", n) for n in names]
	for pi in docs:
		pi.check_permission("read")
		if pi.docstatus != 1 or pi.custom_import_document != doc.name or flt(pi.outstanding_amount) <= 0:
			frappe.throw(_("{0} is not an unpaid, submitted invoice of this import.").format(pi.name))
	if len({(p.supplier, p.credit_to) for p in docs}) > 1:
		frappe.throw(_("Pay one vendor at a time."))
	entry = get_payment_entry("Purchase Invoice", docs[0].name)
	for pi in docs[1:]:
		other = get_payment_entry("Purchase Invoice", pi.name)
		for ref in other.references:
			row = ref.as_dict()
			for key in ("name", "parent", "idx"):
				row.pop(key, None)
			entry.append("references", row)
	if len(docs) > 1:
		total = flt(sum(r.allocated_amount for r in entry.references), 2)
		entry.paid_amount = entry.received_amount = total
		entry.set_amounts()
	entry.custom_import_document = doc.name
	out = entry.as_dict()
	out["__islocal"] = 1
	return out


# ---------------------------------------------------------------- money without an invoice
def _direct_doctypes():
	return VOUCHERS + ("Payment Entry",)


def _first_step(doctype):
	"""What the user can do to a document of this type right after saving it: the first
	action of its workflow, plain Submit without one, or nothing if their role has neither."""
	from frappe.model.workflow import get_workflow_name

	name = get_workflow_name(doctype)
	if not name:
		return "Submit" if frappe.has_permission(doctype, "submit") else None
	workflow = frappe.get_cached_doc("Workflow", name)
	first, roles = workflow.states[0].state, frappe.get_roles()
	return next((t.action for t in workflow.transitions if t.state == first and t.allowed in roles), None)


def _row_steps(doc):
	"""(actions this user may take on a saved, unsubmitted document, roles it is waiting for)."""
	from frappe.model.workflow import get_workflow, get_workflow_name, get_transitions, has_approval_access

	if doc.docstatus != 0:
		return [], []
	if not get_workflow_name(doc.doctype):
		return (["Submit"], []) if doc.has_permission("submit") else ([], [])
	workflow = get_workflow(doc.doctype)
	state = doc.get(workflow.workflow_state_field)
	if not state:
		return [], []
	cancelled = {s.state for s in workflow.states if str(s.doc_status) == "2"}
	actions = [t.action for t in get_transitions(doc, workflow)
		if t.next_state not in cancelled and has_approval_access(frappe.session.user, doc, t)]
	waiting = sorted({t.allowed for t in workflow.transitions if t.state == state and t.next_state not in cancelled})
	return list(dict.fromkeys(actions)), [] if actions else waiting


def _direct_rows(doc, docs):
	"""The vouchers and vendor advances of an import, one line each, with their next step."""
	rows = []
	for doctype, name, _docstatus in docs:
		if doctype not in _direct_doctypes() or not frappe.has_permission(doctype, "read", name):
			continue
		d = frappe.get_doc(doctype, name)
		if doctype == "Payment Entry":
			# a payment made against an invoice belongs with that invoice; money still unapplied does not
			if d.party_type != "Supplier" or (d.references and not flt(d.unallocated_amount)):
				continue
			incoming = d.payment_type == "Receive"
			row = {"account": d.paid_to if incoming else d.paid_from, "method": d.mode_of_payment, "charge": ADVANCE,
				"party": d.party, "description": d.remarks if d.custom_remarks else "", "reference": d.reference_no,
				"amount": d.base_paid_amount}
		else:
			bank = doctype.startswith("Bank")
			incoming = doctype.endswith("Receipt Voucher")
			party = d.get("party") or d.get("paid_to") or d.get("received_from_import_vendor") or d.get("received_from")
			row = {"account": d.get("gl_bank_account") if bank else d.voucher_account, "method": d.get("instrument_type") if bank else None,
				"charge": d.get("import_charge_type"), "party": party, "description": d.get("remarks"),
				"reference": d.get("cheque_number"), "amount": d.get("total_payment")}
		actions, waiting = _row_steps(d)
		row.update(doctype=doctype, name=name, docstatus=d.docstatus, date=d.posting_date,
			direction="in" if incoming else "out", status=d.get("workflow_state") or ("Submitted" if d.docstatus else "Draft"),
			actions=actions, waiting=waiting)
		rows.append(row)
	return sorted(rows, key=lambda r: (str(r["date"]), r["name"]))


@frappe.whitelist(methods=["POST"])
def expense_row_action(import_document, doctype, name, action):
	"""Submit one saved line from the import, or move it one step along its workflow."""
	from frappe.model.workflow import get_workflow_name

	imd = _open_import(import_document)
	if doctype not in _direct_doctypes():
		frappe.throw(_("{0} cannot be submitted from here.").format(doctype))
	doc = frappe.get_doc(doctype, name)
	doc.check_permission("read")
	if doc.get(LINKS[doctype]) != imd.name:
		frappe.throw(_("{0} does not belong to this import.").format(name))
	if doc.docstatus != 0:
		frappe.throw(_("{0} is already submitted or cancelled.").format(name))
	return _apply_step(doc, action, get_workflow_name(doctype))


def _apply_step(doc, action, workflow):
	if workflow:
		from frappe.model.workflow import apply_workflow
		doc = apply_workflow(doc.as_json(), action)
	elif action == "Submit":
		doc.submit()
	else:
		frappe.throw(_("{0} is not an action of {1}.").format(action, doc.doctype))
	return {"doctype": doc.doctype, "name": doc.name, "docstatus": doc.docstatus,
		"status": doc.get("workflow_state") or ("Submitted" if doc.docstatus else "Draft")}


def _voucher_key(row):
	return (row.get("date"), row.get("direction"), row.get("account"), row.get("method") or "", row.get("charge"),
		row.get("party") or "", row.get("reference") or "")


@frappe.whitelist(methods=["POST"])
def save_expense_rows(import_document, rows, submit=0):
	"""Vouchers for money paid or received without an invoice. One voucher has one charge
	type, so rows sharing date, account, method, charge, party and reference become one
	voucher. They stay drafts unless `submit` asks for each one's first step as well
	(submit, or send into its workflow); if that step fails, nothing is saved."""
	from frappe.model.workflow import get_workflow_name

	doc = _open_import(import_document)
	rows = [frappe._dict(r) for r in frappe.parse_json(rows) if flt(r.get("amount"))]
	if not rows:
		frappe.throw(_("Nothing to save."))
	groups = {}
	for i, row in enumerate(rows, 1):
		row.idx = i
		if flt(row.amount) <= 0 or not row.account or not row.date or row.direction not in ("out", "in") or not row.charge:
			frappe.throw(_("Row {0}: date, in or out, account, charge and a positive amount are needed.").format(i))
		groups.setdefault(_voucher_key(row), []).append(row)
	made = []
	for group in groups.values():
		voucher = _make_voucher(doc, group)
		if cint(submit):
			action = _first_step(voucher["doctype"])
			if not action:
				frappe.throw(_("Your role cannot submit a {0}. Save the line and ask an approver.").format(_(voucher["doctype"])))
			voucher.update(_apply_step(frappe.get_doc(voucher["doctype"], voucher["name"]), action,
				get_workflow_name(voucher["doctype"])))
		made.append(voucher)
	return made


def _make_voucher(imd, rows):
	first = rows[0]
	account = frappe.db.get_value("Account", first.account, ["account_type", "company"], as_dict=True)
	if not account or account.company != imd.company or account.account_type not in ("Cash", "Bank"):
		frappe.throw(_("Row {0}: choose a cash or bank account of {1}.").format(first.idx, imd.company))
	bank = account.account_type == "Bank"
	incoming = first.direction == "in"
	total = flt(sum(flt(r.amount) for r in rows), 2)
	if bank and not first.method:
		frappe.throw(_("Row {0}: choose the method.").format(first.idx))
	if first.charge == ADVANCE:
		return _make_advance(imd, first, total, bank, incoming)

	charge_account = frappe.db.get_value("Import Charge Type", first.charge, "account_head")
	if first.charge == MARGIN:
		# margin is money the bank holds for us, not a cost: it goes to the margin account, never into stock
		charge_account = frappe.db.get_single_value("Import Manager Settings", "lc_margin_account")
		if not charge_account or frappe.db.get_value("Account", charge_account, "account_type") in ("Bank", "Cash"):
			frappe.throw(_("Set the LC Margin Account in Import Manager Settings to the margin account, not a bank account."))
	if not charge_account:
		frappe.throw(_("Row {0}: set the account on Import Charge Type {1}.").format(first.idx, first.charge))
	cost_center = first.cost_center or frappe.get_cached_value("Company", imd.company, "cost_center")
	doctype = f"{'Bank' if bank else 'Cash'} {'Receipt' if incoming else 'Payment'} Voucher"
	doc = frappe.new_doc(doctype)
	remarks = (first.description or f"{first.charge} - {imd.name}")[:140]
	doc.update({"company": imd.company, "posting_date": first.date, "cost_center": cost_center, "remarks": remarks,
		"import_document": imd.name, "import_charge_type": first.charge})
	if bank:
		bank_account = frappe.db.get_value("Bank Account", {"account": first.account, "is_company_account": 1})
		if not bank_account:
			frappe.throw(_("Row {0}: there is no company Bank Account for {1}.").format(first.idx, first.account))
		doc.update({"voucher_account": bank_account, "gl_bank_account": first.account, "instrument_type": first.method})
		if first.method == "Cheque":
			if not (first.reference and first.party):
				frappe.throw(_("Row {0}: a cheque needs its number and a party.").format(first.idx))
			doc.update({"cheque_number": first.reference, "cheque_date": first.date, "party_type": first.party_type or "Supplier",
				"received_from" if incoming else "party": first.party})
			if incoming:
				doc.bank = frappe.db.get_value("Bank Account", bank_account, "bank")
	else:
		doc.voucher_account = first.account
	if first.party and doctype == "Cash Payment Voucher" and frappe.db.exists("Supplier", first.party):
		doc.paid_to = first.party
	for r in rows:
		narration = " ".join(x for x in (r.description, r.party if not r.party_type else None, r.reference) if x)
		doc.append("accounts", {"account": charge_account, "amount": flt(r.amount), "cost_center": cost_center, "narration": narration[:140]})
	doc.insert()
	return {"doctype": doctype, "name": doc.name, "amount": total}


def _make_advance(imd, row, amount, bank, incoming):
	"""Money given to (or returned by) a vendor ahead of their invoice: not a cost yet."""
	from erpnext.accounts.party import get_party_account

	if not row.party or not frappe.db.exists("Supplier", row.party):
		frappe.throw(_("Row {0}: choose the vendor for an advance.").format(row.idx))
	party_account = get_party_account("Supplier", row.party, imd.company)
	currency, cash_currency = (frappe.get_cached_value("Account", a, "account_currency") for a in (party_account, row.account))
	if currency != cash_currency:
		# one amount cannot be both: posted as typed, it would land on the supplier as foreign currency
		frappe.throw(_("Row {0}: {1} is owed in {2}, so an advance needs both the {3} paid and the {2} amount. Enter it with Pay Supplier, or as a Payment Entry naming this import.").format(
			row.idx, row.party, currency, cash_currency))
	entry = frappe.new_doc("Payment Entry")
	entry.update({"payment_type": "Receive" if incoming else "Pay", "company": imd.company, "posting_date": row.date,
		"party_type": "Supplier", "party": row.party, "paid_amount": amount, "received_amount": amount,
		"paid_from": party_account if incoming else row.account, "paid_to": row.account if incoming else party_account,
		"mode_of_payment": row.method or None, "custom_import_document": imd.name,
		"reference_no": row.reference or (imd.name if bank else None), "reference_date": row.date})
	if row.description:
		entry.update({"custom_remarks": 1, "remarks": row.description})
	entry.setup_party_account_field()
	entry.set_missing_values()
	entry.insert()
	return {"doctype": "Payment Entry", "name": entry.name, "amount": amount}


# ---------------------------------------------------------------- closing
def _close_state(imd):
	unallocated, margin_account, _warning = _accounts(imd.company)
	docs = _documents([imd.name])[imd.name]
	figures = _figures(imd.name, imd.company, docs, margin_account, unallocated)
	submitted = [(d, n) for d, n, s in docs if s == 1]
	# FATR mark-up is a financing cost: it is never swept into stock
	markup = 0
	for g in _gl(submitted, [unallocated]):
		if g.voucher_type in VOUCHERS + ("Journal Entry",):
			if (_voucher_info(g.voucher_type, g.voucher_no) or {}).get("import_charge_type") == MARKUP:
				markup = flt(markup + g.debit - g.credit, 2)
	sweep = flt(figures.waiting - markup, 2)
	receipts = [i for i in figures.goods if i.update_stock]
	items = frappe.db.sql(
		"""select i.name, i.parent, i.item_code, i.item_name, i.qty, i.base_net_amount as amount, i.valuation_rate
		from `tabPurchase Invoice Item` i join tabItem it on it.name = i.item_code
		where i.parent in %s and it.is_stock_item = 1 order by i.parent, i.idx""",
		(tuple([i.name for i in receipts] or [""]),), as_dict=True)
	base = sum(i.amount for i in items)
	running, done = 0, 0
	for n, item in enumerate(items):
		running += item.amount
		upto = sweep if n == len(items) - 1 else flt(sweep * running / base, 2) if base else 0
		item.charge = flt(upto - done, 2)
		done = upto
		item.new_rate = flt(item.valuation_rate + item.charge / item.qty, 4) if item.qty else item.valuation_rate
	problems = []
	if figures.drafts:
		problems.append(_("{0} draft or unapproved document(s) are still open.").format(len(figures.drafts)))
	if not receipts:
		problems.append(_("No Import invoice has brought the goods into stock."))
	if not figures.has_gd:
		problems.append(_("No Goods Declaration is submitted."))
	if figures.margin:
		problems.append(_("LC margin of {0} is still held.").format(figures.margin))
	if sweep < 0:
		problems.append(_("Refunds exceed the charges waiting for stock by {0}.").format(-sweep))
	return frappe._dict(problems=problems, lines=items, sweep=sweep, markup=markup, receipts=receipts, unallocated=unallocated)


@frappe.whitelist()
def close_preview(import_document):
	doc = frappe.get_doc("ImportDoc", import_document)
	doc.check_permission("read")
	state = _close_state(doc)
	return {k: state[k] for k in ("problems", "lines", "sweep", "markup")}


@frappe.whitelist(methods=["POST"])
def close_import(import_document, expected=None):
	"""Sweep the charges waiting for stock into the goods with a standard Landed Cost Voucher,
	then let the existing refresh, allocation ledger and workflow finish the ImportDoc."""
	doc = _open_import(import_document)
	frappe.has_permission("Landed Cost Voucher", "submit", throw=True)
	frappe.db.get_value("ImportDoc", doc.name, "name", for_update=True)
	state = _close_state(doc)
	if state.problems:
		frappe.throw("<br>".join(state.problems))
	if expected is not None and abs(flt(expected) - state.sweep) >= 0.01:
		frappe.throw(_("The charges changed since the preview. Check it again."))
	voucher = None
	if state.sweep:
		country = frappe.db.get_value("Goods Declaration", {"import_document": doc.name, "docstatus": 1}, "country_of_origin") \
			or frappe.db.get_value("Landed Cost Voucher", {"custom_import_document": doc.name, "docstatus": 1}, "custom_country_of_origin")
		lcv = frappe.new_doc("Landed Cost Voucher")
		lcv.update({"company": doc.company, "posting_date": today(), "custom_landed_cost_voucher_type": "Regular",
			"custom_import_document": doc.name, "custom_country_of_origin": country, "distribute_charges_based_on": "Distribute Manually"})
		for inv in state.receipts:
			lcv.append("purchase_receipts", {"receipt_document_type": "Purchase Invoice", "receipt_document": inv.name,
				"supplier": inv.supplier, "grand_total": inv.base_grand_total})
		lcv.get_items_from_purchase_receipts()
		charges = {i.name: i.charge for i in state.lines}
		for item in lcv.items:
			item.applicable_charges = charges.get(item.purchase_receipt_item, 0)
		lcv.append("taxes", {"expense_account": state.unallocated, "amount": state.sweep,
			"description": _("Import charges on closing {0}").format(doc.name)})
		lcv.insert()
		lcv.submit()
		voucher = lcv.name
	frappe.enqueue("importmanager.api.finish_close", queue="long", timeout=1800, enqueue_after_commit=True,
		import_document=doc.name, user=frappe.session.user)
	return {"voucher": voucher, "swept": state.sweep}


def finish_close(import_document, user):
	"""Background: rebuild the ImportDoc, write the allocation ledger and mark it Completed."""
	from frappe.model.workflow import apply_workflow, get_transitions
	from importmanager.import_utils import update_data_in_import_doc
	from importmanager.importmanager.doctype.importdoc.importdoc import lock_and_allocate_charges

	frappe.set_user(user)
	update_data_in_import_doc(import_document)
	if frappe.db.get_value("ImportDoc", import_document, "status") != "Locked":
		lock_and_allocate_charges(import_document)
	doc = frappe.get_doc("ImportDoc", import_document)
	if doc.meta.has_field("workflow_state"):
		if any(t.get("next_state") == "Completed" for t in get_transitions(doc)):
			apply_workflow(doc, "Mark Completed")
