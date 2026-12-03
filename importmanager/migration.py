# Copyright (c) 2026, SpotLedger
"""Bring declarations typed the old way ("Import" Landed Cost Vouchers) into Goods Declarations.

Nothing is posted. Each submitted Import voucher gets a submitted Goods Declaration that carries
the same figures line for line and points at the voucher (and its tax journal) which already did
the accounting; the figures are then read from the declaration instead of the voucher. Stock
ledger, GL and tax ledger are not touched, and the old voucher stays.

Run it yourself, first as a dry run:
    bench --site <site> execute importmanager.migration.run
    bench --site <site> execute importmanager.migration.run --kwargs "{'dry_run': 0}"
It is safe to run again: vouchers already brought over are skipped.
"""

import frappe
from frappe import _
from frappe.utils import flt

from importmanager.import_utils import get_import_tax_rows
from importmanager.importmanager.doctype.goods_declaration.goods_declaration import AMOUNT_FIELDS

SUMS = ("custom_cd", "custom_acd", "custom_cess_amount", "custom_stamnt", "custom_ast", "custom_it",
	"custom_base_assessed_value", "custom_base_assessment_difference")


def run(dry_run=1):
	"""Returns (and prints) what was, or would be, done."""
	dry_run = frappe.utils.cint(dry_run)
	vouchers = frappe.db.sql(
		"""select v.name from `tabLanded Cost Voucher` v
		where v.docstatus = 1 and v.custom_landed_cost_voucher_type = 'Import'
		and not exists (select 1 from `tabGoods Declaration` g where g.migrated_from = v.name)
		order by v.posting_date, v.name""", pluck=True)
	report = {"dry_run": dry_run, "migrated": [], "skipped": [], "imports_updated": []}
	used_journals = set(frappe.get_all("Goods Declaration", filters={"tax_journal": ["is", "set"]}, pluck="tax_journal"))
	for name in vouchers:
		lcv = frappe.get_doc("Landed Cost Voucher", name)
		try:
			declaration, notes = _build(lcv, used_journals)
		except frappe.ValidationError as e:
			report["skipped"].append({"voucher": name, "why": str(e)})
			continue
		if not dry_run:
			_insert_as_submitted(declaration, lcv)
		report["migrated"].append({"voucher": name, "import": declaration.import_document, "gd_no": declaration.gd_no,
			"duty": declaration.total_duty, "taxes": declaration.total_taxes, "tax_journal": declaration.tax_journal,
			"declaration": declaration.name, "notes": notes})
	report["imports_updated"] = _fill_import_headers(dry_run)
	if not dry_run:
		frappe.db.commit()
	_print(report)
	return report


def _invoice_line(row, taken):
	"""The purchase invoice line an old voucher row stands for."""
	if row.purchase_receipt_item and frappe.db.get_value("Purchase Invoice Item", row.purchase_receipt_item, "parent") == row.receipt_document:
		return row.purchase_receipt_item
	lines = frappe.get_all("Purchase Invoice Item", filters={"parent": row.receipt_document, "item_code": row.item_code},
		fields=["name", "qty"], order_by="idx")
	lines = [line for line in lines if line.name not in taken]
	same_qty = [line for line in lines if abs(flt(line.qty) - flt(row.qty)) < 0.001]
	if len(same_qty) >= 1:
		return same_qty[0].name
	if len(lines) == 1:
		return lines[0].name
	return None


def _build(lcv, used_journals):
	if not lcv.custom_import_document or not frappe.db.exists("ImportDoc", lcv.custom_import_document):
		frappe.throw("the voucher names no import")
	notes, taken = [], set()
	imd = frappe.db.get_value("ImportDoc", lcv.custom_import_document, ["name", "gd_no", "company"], as_dict=True)
	gd = frappe.new_doc("Goods Declaration")
	rates = {flt(i.custom_exchange_rate) for i in lcv.items if flt(i.custom_exchange_rate)}
	invoice_gd = next((n for n in (frappe.db.get_value("Purchase Invoice", r.receipt_document, "custom_gd_number")
		for r in lcv.purchase_receipts) if n), None)
	gd.update({"import_document": imd.name, "company": lcv.company, "posting_date": lcv.posting_date,
		"gd_no": imd.gd_no or invoice_gd or lcv.name, "country_of_origin": lcv.custom_country_of_origin,
		"exchange_rate": rates.pop() if len(rates) == 1 else 0, "migrated_from": lcv.name})
	if not (imd.gd_no or invoice_gd):
		notes.append("no GD number recorded: the voucher number is used")
	# one HS line per HS code, as on the GD; the items under it keep exactly the figures they were
	# declared with. An item with no HS code recorded anywhere stays on a line of its own.
	groups = {}
	for row in lcv.items:
		line = _invoice_line(row, taken)
		if row.receipt_document_type != "Purchase Invoice" or not line:
			frappe.throw(f"row {row.idx} ({row.item_code}) cannot be matched to a purchase invoice line")
		if line != row.purchase_receipt_item:
			notes.append(f"row {row.idx}: invoice line matched by item and quantity")
		taken.add(line)
		figures = {"assessed_value": flt(row.custom_base_assessed_value), "cd": flt(row.custom_cd), "acd": flt(row.custom_acd),
			"rd": 0, "sales_tax": flt(row.custom_stamnt), "ast": flt(row.custom_ast), "income_tax": flt(row.custom_it),
			"cess": flt(row.custom_cess_amount)}
		item = frappe.db.get_value("Item", row.item_code, ["item_name", "customs_tariff_number"], as_dict=True)
		hs_code = frappe.db.get_value("Purchase Invoice Item", line, "custom_hs_code") or item.customs_tariff_number
		if not hs_code:
			notes.append(f"row {row.idx} ({row.item_code}): no HS code recorded, kept on its own line")
		groups.setdefault(hs_code or ("", row.idx), []).append((row, line, item, figures))
	for line_no, (key, members) in enumerate(groups.items(), 1):
		hs_code = key if isinstance(key, str) else None
		totals = {f: flt(sum(m[3][f] for m in members), 2) for f in members[0][3]}
		gd.append("lines", dict(totals, hs_code=hs_code, customs_description=_description(hs_code, members)))
		for row, line, item, figures in members:
			gd.append("items", dict(figures, line_no=line_no, purchase_invoice=row.receipt_document, purchase_invoice_item=line,
				item_code=row.item_code, item_name=item.item_name, qty=flt(row.qty), amount=flt(row.amount),
				assessment_difference=flt(row.custom_base_assessment_difference)))
	gd.set_totals()
	gd.printed_total = gd.total_payable
	# cess has its own challan, so a journal may carry it or leave it out
	gd.tax_journal = _find_journal(lcv, flt(gd.total_payable + gd.total_cess), used_journals) \
		or _find_journal(lcv, flt(gd.total_payable), used_journals)
	if gd.tax_journal:
		used_journals.add(gd.tax_journal)
	elif gd.total_payable or gd.total_cess:
		notes.append(f"NO TAX JOURNAL found for {flt(gd.total_payable + gd.total_cess)}: check this import's accounts")
	return gd, notes


def _description(hs_code, members):
	"""The old vouchers hold no customs wording: one item gives its own, several take the tariff's."""
	text = members[0][0].description
	if len(members) > 1:
		text = frappe.db.get_value("Customs Tariff Number", hs_code, "description") or text
	return frappe.utils.strip_html(text or "")[:140]


@frappe.whitelist(methods=["POST"])
def regroup(name):
	"""Re-read HS codes for a migrated declaration, after they were filled in on the items.
	Only the HS lines are rebuilt: every item keeps its figures and nothing is posted."""
	gd = frappe.get_doc("Goods Declaration", name)
	gd.check_permission("submit")
	if not gd.migrated_from or gd.docstatus != 1:
		frappe.throw(_("Only a declaration brought over from an old voucher is regrouped; cancel and amend others."))
	old = {line.idx: line for line in gd.lines}
	groups = {}
	for row in gd.items:
		line = old.get(row.line_no)
		hs_code = (line and line.hs_code) \
			or frappe.db.get_value("Purchase Invoice Item", row.purchase_invoice_item, "custom_hs_code") \
			or frappe.db.get_value("Item", row.item_code, "customs_tariff_number")
		groups.setdefault(hs_code or ("", row.idx), []).append((row, line))
	if len(groups) == len(gd.lines) and all((k if isinstance(k, str) else None) == m[0][1].hs_code for k, m in groups.items()):
		return False
	before = _tax_totals(gd.import_document)
	frappe.db.delete("GD HS Line", {"parenttype": gd.doctype, "parent": gd.name})
	gd.set("lines", [])
	for line_no, (key, members) in enumerate(groups.items(), 1):
		hs_code = key if isinstance(key, str) else None
		kept = next((line for _row, line in members if line and line.hs_code == hs_code), None)
		values = {f: flt(sum(flt(row.get(f)) for row, _line in members), 2) for f in AMOUNT_FIELDS}
		description = kept.customs_description if kept and hs_code else _description(hs_code,
			[(frappe._dict(description=line and line.customs_description or row.item_name),) for row, line in members])
		child = gd.append("lines", dict(values, hs_code=hs_code, customs_description=description, docstatus=1))
		child.idx = line_no
		child.set_new_name()
		child.db_insert()
		for row, _line in members:
			row.db_set("line_no", line_no, update_modified=False)
	if _tax_totals(gd.import_document) != before:
		frappe.db.rollback()
		frappe.throw(_("The declared figures would change; nothing was saved."))
	gd.db_set("modified", frappe.utils.now(), update_modified=False)
	gd.add_comment("Info", _("HS lines regrouped from the item HS codes. Nothing was posted."))
	return True


def _find_journal(lcv, amount, used):
	"""The customs journal of this import whose total is the voucher's duty and taxes: the system's
	own if there is one, else one entered by hand."""
	if not amount:
		return None
	payable = frappe.get_cached_value("Company", lcv.company, "custom_default_gov_payable_account")
	rows = frappe.db.sql(
		"""select j.name, j.posting_date, j.is_system_generated from `tabJournal Entry` j
		where j.docstatus = 1 and j.custom_import_document = %(imd)s
		and abs(j.total_debit - %(amount)s) <= 10
		and exists (select 1 from `tabJournal Entry Account` a where a.parent = j.name and a.account = %(payable)s and a.credit > 0)""",
		{"imd": lcv.custom_import_document, "amount": amount, "payable": payable}, as_dict=True)
	rows = [r for r in rows if r.name not in used]
	rows.sort(key=lambda r: (not r.is_system_generated, r.posting_date != lcv.posting_date))
	return rows[0].name if rows else None


def _insert_as_submitted(gd, lcv):
	"""Written straight to the database: submitting normally would post everything a second time."""
	before = _tax_totals(gd.import_document)
	gd.set_new_name()
	gd.set_parent_in_children()
	gd.docstatus = 1
	gd.owner = lcv.owner
	gd.creation = gd.modified = frappe.utils.now()
	gd.modified_by = frappe.session.user
	gd.landed_cost_voucher = lcv.name
	gd.db_insert()
	for child in gd.get_all_children():
		child.name = None
		child.docstatus = 1
		child.set_new_name()
		child.db_insert()
	after = _tax_totals(gd.import_document)
	if any(abs(before[k] - after[k]) > 0.01 for k in SUMS):
		frappe.db.rollback()
		frappe.throw(f"{lcv.name}: the declared figures changed on migration ({before} -> {after}); nothing was saved.")
	gd.add_comment("Info", f"Brought over from Landed Cost Voucher {lcv.name}. Nothing was posted.")


def _tax_totals(import_document):
	rows = get_import_tax_rows(import_document)
	return {k: flt(sum(flt(r.get(k)) for r in rows), 2) for k in SUMS}


def _fill_import_headers(dry_run):
	"""Reference and "paid by" for imports made before those fields existed. Only blanks are filled."""
	changed = []
	for doc in frappe.get_all("ImportDoc", fields=["name", "lc_no", "reference", "paid_by", "gd_no"]):
		values = {}
		if not doc.reference and (doc.lc_no or doc.name):
			values["reference"] = doc.lc_no or doc.name
		if not doc.paid_by and doc.lc_no and frappe.db.exists("Letter Of Credit", doc.lc_no):
			values["paid_by"] = "Letter Of Credit"
		if not doc.gd_no:
			numbers = frappe.get_all("Goods Declaration", filters={"import_document": doc.name, "docstatus": 1,
				"gd_no": ["not like", "%LCV%"]}, pluck="gd_no")
			if numbers:
				values["gd_no"] = numbers[0]
		if values:
			if not dry_run:
				frappe.db.set_value("ImportDoc", doc.name, values, update_modified=False)
			changed.append(dict(values, name=doc.name))
	return changed


def _print(report):
	print("DRY RUN, nothing saved" if report["dry_run"] else "Migrated")
	for row in report["migrated"]:
		print(f"  {row['voucher']} -> {row['declaration'] or '(new)'} | import {row['import']} | GD {row['gd_no']} | duty {row['duty']} | taxes {row['taxes']} | journal {row['tax_journal'] or '-'}")
		for note in row["notes"]:
			print(f"      {note}")
	for row in report["skipped"]:
		print(f"  SKIPPED {row['voucher']}: {row['why']}")
	print(f"  {len(report['migrated'])} voucher(s), {len(report['skipped'])} skipped, {len(report['imports_updated'])} import header(s) to fill")
