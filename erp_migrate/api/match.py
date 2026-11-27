"""Auto-matching: source tables -> DocTypes, and source columns -> fields.

Three signals are combined, in increasing order of cleverness:

1. **Name similarity** -- normalised token overlap plus a sequence ratio, so
   `res_partner` and `partner` score well and `customers` matches `Customer`
   despite the plural.
2. **Known vocabulary** -- a hand-built alias table for the systems people
   actually migrate off (Odoo, QuickBooks, Tally, WooCommerce, generic SQL).
   `account_move` meaning "Sales Invoice" is knowledge no string metric has.
3. **Value shape** -- we sample real rows from the source column and profile
   them (email? phone? date? money? boolean? mostly-unique id?). A column called
   `f_03` full of `x@y.com` still matches `email_id`, which name matching alone
   would never find.

Scores are 0-100 and the UI colour-codes them; nothing is ever auto-applied
without the score being visible.
"""

import re
from difflib import SequenceMatcher

import frappe

from .target import doctype_fields

# --------------------------------------------------------------------------- #
# vocabulary
# --------------------------------------------------------------------------- #

# source table (normalised) -> candidate DocTypes, best first
TABLE_ALIASES: dict[str, list[str]] = {
	# --- Odoo ---
	"res partner": ["Customer", "Supplier", "Contact", "Address"],
	"res users": ["User"],
	"res company": ["Company"],
	"res currency": ["Currency"],
	"res country": ["Country"],
	"product template": ["Item"],
	"product product": ["Item"],
	"product category": ["Item Group"],
	"product pricelist": ["Price List"],
	"account move": ["Sales Invoice", "Purchase Invoice", "Journal Entry"],
	"account move line": ["Sales Invoice Item", "GL Entry"],
	"account account": ["Account"],
	"account payment": ["Payment Entry"],
	"account tax": ["Sales Taxes and Charges Template"],
	"sale order": ["Sales Order"],
	"sale order line": ["Sales Order Item"],
	"purchase order": ["Purchase Order"],
	"purchase order line": ["Purchase Order Item"],
	"stock picking": ["Delivery Note", "Purchase Receipt"],
	"stock move": ["Stock Entry Detail", "Stock Ledger Entry"],
	"stock location": ["Warehouse"],
	"stock quant": ["Bin"],
	"hr employee": ["Employee"],
	"hr department": ["Department"],
	"crm lead": ["Lead", "Opportunity"],
	"project project": ["Project"],
	"project task": ["Task"],
	"uom uom": ["UOM"],
	# --- QuickBooks / Xero / Sage ---
	"customer": ["Customer"],
	"vendor": ["Supplier"],
	"supplier": ["Supplier"],
	"invoice": ["Sales Invoice"],
	"invoice line": ["Sales Invoice Item"],
	"bill": ["Purchase Invoice"],
	"credit memo": ["Sales Invoice"],
	"item": ["Item"],
	"inventory": ["Item"],
	"account": ["Account"],
	"journal": ["Journal Entry"],
	"journal entry": ["Journal Entry"],
	"payment": ["Payment Entry"],
	"employee": ["Employee"],
	"estimate": ["Quotation"],
	"quote": ["Quotation"],
	"quotation": ["Quotation"],
	"purchase order": ["Purchase Order"],
	"sales receipt": ["POS Invoice", "Sales Invoice"],
	# --- QuickBooks Online (entity names as the API returns them) ---
	"credit memo": ["Sales Invoice"],
	"refund receipt": ["Sales Invoice"],
	"bill payment": ["Payment Entry"],
	"vendor credit": ["Purchase Invoice"],
	"purchase": ["Purchase Invoice"],
	"deposit": ["Journal Entry"],
	"transfer": ["Journal Entry"],
	"time activity": ["Timesheet"],
	"customer type": ["Customer Group"],
	"payment method": ["Mode of Payment"],
	"tax code": ["Sales Taxes and Charges Template"],
	"tax rate": ["Sales Taxes and Charges Template"],
	"tax agency": ["Supplier"],
	"term": ["Payment Term"],
	"class": ["Cost Center"],
	"department": ["Department"],
	# --- Tally ---
	"ledger": ["Account"],
	"stock item": ["Item"],
	"voucher": ["Journal Entry"],
	"godown": ["Warehouse"],
	# --- WooCommerce / Shopify / generic e-com ---
	"wp posts": ["Item"],
	"order": ["Sales Order"],
	"order item": ["Sales Order Item"],
	"product": ["Item"],
	"product variant": ["Item"],
	"category": ["Item Group"],
	"user": ["User", "Customer"],
	"address": ["Address"],
	"contact": ["Contact"],
	"warehouse": ["Warehouse"],
	"currency": ["Currency"],
	"tax": ["Sales Taxes and Charges Template"],
	"company": ["Company"],
	"branch": ["Branch"],
	"lead": ["Lead"],
	"opportunity": ["Opportunity"],
	"task": ["Task"],
	"project": ["Project"],
	"asset": ["Asset"],
	"batch": ["Batch"],
	"serial": ["Serial No"],
	"uom": ["UOM"],
	"price list": ["Price List"],
	"payment term": ["Payment Term"],
	"cost center": ["Cost Center"],
	"salary": ["Salary Slip"],
	"attendance": ["Attendance"],
	"leave": ["Leave Application"],
}

# source column (normalised) -> candidate ERPNext fieldnames, best first
FIELD_ALIASES: dict[str, list[str]] = {
	"id": ["name"],
	"code": ["name", "item_code"],
	"ref": ["name"],
	"reference": ["name"],
	"number": ["name"],
	"no": ["name"],
	"name": ["customer_name", "supplier_name", "item_name", "full_name", "employee_name", "name"],
	"display name": ["customer_name", "item_name", "full_name"],
	"title": ["item_name", "customer_name", "subject"],
	"description": ["description", "item_name"],
	"note": ["remarks", "description"],
	"notes": ["remarks", "description"],
	"comment": ["remarks"],
	"email": ["email_id", "email"],
	"email address": ["email_id"],
	"mail": ["email_id"],
	"phone": ["mobile_no", "phone"],
	"telephone": ["phone"],
	"mobile": ["mobile_no"],
	"cell": ["mobile_no"],
	"fax": ["fax"],
	"website": ["website"],
	"street": ["address_line1"],
	"street2": ["address_line2"],
	"address": ["address_line1"],
	"address1": ["address_line1"],
	"address2": ["address_line2"],
	"city": ["city"],
	"state": ["state"],
	"province": ["state"],
	"zip": ["pincode"],
	"postcode": ["pincode"],
	"postal code": ["pincode"],
	"country": ["country"],
	"vat": ["tax_id"],
	"tin": ["tax_id"],
	"pin": ["tax_id"],
	"tax number": ["tax_id"],
	"gstin": ["gstin", "tax_id"],
	"currency": ["currency", "default_currency"],
	"price": ["rate", "standard_rate", "price_list_rate"],
	"unit price": ["rate"],
	"cost": ["valuation_rate", "rate"],
	"amount": ["amount", "grand_total"],
	"total": ["grand_total", "total"],
	"subtotal": ["net_total", "total"],
	"grand total": ["grand_total"],
	"balance": ["outstanding_amount"],
	"outstanding": ["outstanding_amount"],
	"paid": ["paid_amount"],
	"discount": ["discount_amount", "discount_percentage"],
	"tax": ["total_taxes_and_charges"],
	"qty": ["qty"],
	"quantity": ["qty"],
	"stock": ["actual_qty", "qty"],
	"uom": ["uom", "stock_uom"],
	"unit": ["uom", "stock_uom"],
	"barcode": ["barcode"],
	"sku": ["item_code"],
	"date": ["posting_date", "transaction_date", "date"],
	"invoice date": ["posting_date"],
	"order date": ["transaction_date"],
	"due date": ["due_date"],
	"created": ["creation"],
	"created at": ["creation"],
	"create date": ["creation"],
	"updated": ["modified"],
	"updated at": ["modified"],
	"write date": ["modified"],
	"active": ["disabled", "enabled"],
	"status": ["status"],
	"state": ["status"],
	"customer": ["customer", "customer_name"],
	"supplier": ["supplier", "supplier_name"],
	"vendor": ["supplier"],
	"partner": ["customer", "party"],
	"item": ["item_code", "item_name"],
	"product": ["item_code", "item_name"],
	"warehouse": ["warehouse"],
	"company": ["company"],
	"branch": ["branch"],
	"group": ["customer_group", "item_group"],
	"category": ["item_group", "customer_group"],
	"type": ["item_group", "customer_type"],
	"remark": ["remarks"],
	"remarks": ["remarks"],
	"salesperson": ["sales_person"],
	"terms": ["payment_terms_template", "tc_name"],
}

# Columns the importer always fills itself -- offering them as match targets
# would just produce mappings that get overwritten.
RESERVED_FOR_IMPORTER = {
	"name",
	"modified",
	"modified_by",
	"_user_tags",
	"_comments",
	"_assign",
	"_liked_by",
}

# Credential-ish source columns. These are never auto-mapped: a password hash
# or API token landing in some ERPNext text field because the names rhymed is a
# data leak, not a convenience. They stay selectable by hand.
SENSITIVE_SOURCE_COLUMNS = {
	"password",
	"passwd",
	"pwd",
	"password hash",
	"pass hash",
	"hashed password",
	"secret",
	"salt",
	"token",
	"api key",
	"api secret",
	"access token",
	"refresh token",
	"session key",
	"private key",
	"otp",
	"pin",
	"security answer",
	"card number",
	"cvv",
}

# Pairings where the meaning flips between systems. Suggested alongside the
# match so the mapping is correct rather than merely plausible.
INVERTED_PAIRS = {
	("active", "disabled"),
	("is active", "disabled"),
	("enabled", "disabled"),
	("disabled", "enabled"),
	("inactive", "enabled"),
}

# noise tokens stripped before comparison
PREFIXES = ("tbl", "tb", "t", "res", "ir", "sys", "dbo", "wp", "erp", "app", "core", "public")
STOPWORDS = {"the", "a", "of", "for", "and", "id", "fk", "pk", "col", "field", "value", "data"}

PLURAL_RULES = [
	(re.compile(r"ies$"), "y"),
	(re.compile(r"ses$"), "s"),
	(re.compile(r"xes$"), "x"),
	(re.compile(r"ches$"), "ch"),
	(re.compile(r"shes$"), "sh"),
	(re.compile(r"([^s])s$"), r"\1"),
]


def singularize(word: str) -> str:
	# Short words are almost never plurals and the rules mangle them
	# ("res" -> "re", "gas" -> "ga"), which then breaks alias lookup.
	if len(word) <= 3:
		return word
	for pattern, repl in PLURAL_RULES:
		if pattern.search(word):
			return pattern.sub(repl, word)
	return word


def normalize(text: str, drop_prefix: bool = True, singular: bool = True) -> str:
	"""`res_partner_id` -> `partner`, `CustomerName` -> `customer name`."""
	if not text:
		return ""
	# split camelCase before lowering
	text = re.sub(r"(?<=[a-z0-9])(?=[A-Z])", " ", str(text))
	text = re.sub(r"[^A-Za-z0-9]+", " ", text).lower().strip()
	tokens = [t for t in text.split() if t]
	if drop_prefix and len(tokens) > 1 and tokens[0] in PREFIXES:
		tokens = tokens[1:]
	tokens = [t for t in tokens if t not in STOPWORDS]
	if singular:
		tokens = [singularize(t) for t in tokens]
	return " ".join(tokens)


def alias_keys(text: str) -> list[str]:
	"""Every spelling of `text` worth looking up in the alias tables.

	`res_partner` should find the "res partner" entry as well as "partner", so
	we try the prefix-stripped form, the full form, and the raw lowercase form.
	"""
	seen, keys = set(), []
	for candidate in (
		normalize(text),
		normalize(text, drop_prefix=False),
		normalize(text, drop_prefix=False, singular=False),
		normalize(text, singular=False),
		re.sub(r"[^a-z0-9]+", " ", str(text or "").lower()).strip(),
	):
		if candidate and candidate not in seen:
			seen.add(candidate)
			keys.append(candidate)
	return keys


def name_score(a: str, b: str) -> float:
	"""0-100 similarity between two already-normalised names."""
	if not a or not b:
		return 0.0
	if a == b:
		return 100.0
	ta, tb = set(a.split()), set(b.split())
	if not ta or not tb:
		return 0.0
	overlap = len(ta & tb) / len(ta | tb)
	ratio = SequenceMatcher(None, a, b).ratio()
	# containment is a strong signal: "partner" inside "partner name"
	contained = 1.0 if (a in b or b in a) else 0.0
	score = 100.0 * (0.45 * overlap + 0.40 * ratio + 0.15 * contained)
	return round(min(score, 99.0), 1)


# --------------------------------------------------------------------------- #
# value profiling
# --------------------------------------------------------------------------- #

EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[A-Za-z]{2,}$")
PHONE_RE = re.compile(r"^[+()\d][\d\s\-().]{5,}$")
DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}([ T]\d{2}:\d{2}(:\d{2})?)?")
DATE_ALT_RE = re.compile(r"^\d{1,2}[/-]\d{1,2}[/-]\d{2,4}")
URL_RE = re.compile(r"^https?://", re.I)
BOOL_VALUES = {"t", "f", "true", "false", "yes", "no", "y", "n", "0", "1"}
CURRENCY_CODE_RE = re.compile(r"^[A-Z]{3}$")


def profile_values(values: list) -> dict:
	"""Describe what a column actually holds."""
	clean = [v for v in values if v is not None and str(v).strip() != ""]
	total = len(clean)
	if not total:
		return {"shape": "empty", "fill_rate": 0.0, "distinct_ratio": 0.0, "samples": []}

	strs = [str(v).strip() for v in clean]
	hits = {
		"email": sum(1 for s in strs if EMAIL_RE.match(s)),
		"url": sum(1 for s in strs if URL_RE.match(s)),
		"date": sum(1 for s in strs if DATE_RE.match(s) or DATE_ALT_RE.match(s)),
		"phone": sum(1 for s in strs if PHONE_RE.match(s) and len(re.sub(r"\D", "", s)) >= 7),
		"boolean": sum(1 for s in strs if s.lower() in BOOL_VALUES),
		"currency_code": sum(1 for s in strs if CURRENCY_CODE_RE.match(s)),
	}
	numeric = 0
	decimal = 0
	for s in strs:
		try:
			f = float(s)
			numeric += 1
			if "." in s or f != int(f):
				decimal += 1
		except ValueError:
			pass

	shape = "text"
	for key in ("email", "url", "date", "phone", "currency_code"):
		if hits[key] / total >= 0.8:
			shape = key
			break
	else:
		if hits["boolean"] / total >= 0.95 and len({s.lower() for s in strs}) <= 3:
			shape = "boolean"
		elif numeric / total >= 0.95:
			shape = "decimal" if decimal else "integer"

	distinct = len(set(strs))
	return {
		"shape": shape,
		"fill_rate": round(total / max(len(values), 1), 3),
		"distinct_ratio": round(distinct / total, 3),
		"unique": distinct == total and total > 1,
		"avg_length": round(sum(len(s) for s in strs) / total, 1),
		"max_length": max(len(s) for s in strs),
		"samples": strs[:5],
	}


# shape -> fieldtypes it is compatible with, and a bonus when they agree
SHAPE_FIELDTYPES = {
	"email": ({"Data"}, {"email_id", "email", "email_address"}),
	"url": ({"Data", "Small Text"}, {"website", "url", "image"}),
	"date": ({"Date", "Datetime"}, set()),
	"phone": ({"Data", "Phone"}, {"mobile_no", "phone", "contact_no"}),
	"boolean": ({"Check"}, set()),
	"integer": ({"Int", "Float", "Currency", "Check"}, set()),
	"decimal": ({"Float", "Currency", "Percent"}, set()),
	"currency_code": ({"Link", "Data"}, {"currency", "default_currency"}),
	"text": ({"Data", "Small Text", "Text", "Long Text", "Text Editor", "Select", "Link"}, set()),
}


def shape_bonus(shape: str, field: dict) -> float:
	"""How much the observed data shape supports this target field."""
	if not shape or shape == "empty":
		return 0.0
	compatible, favoured = SHAPE_FIELDTYPES.get(shape, (set(), set()))
	ftype = field.get("fieldtype")
	fname = field.get("fieldname")
	bonus = 0.0
	if fname in favoured:
		bonus += 22.0
	if ftype in compatible:
		bonus += 8.0
	elif compatible:
		bonus -= 25.0  # actively wrong: dates into an Int column, etc.
	return bonus


def type_penalty(source_type: str, field: dict) -> float:
	"""Discourage obviously lossy column pairings."""
	st = (source_type or "").lower()
	ftype = field.get("fieldtype")
	numeric_source = bool(re.search(r"int|numeric|decimal|float|double|real|money", st))
	date_source = bool(re.search(r"date|time", st))
	text_target = ftype in ("Data", "Small Text", "Text", "Long Text", "Text Editor")
	numeric_target = ftype in ("Int", "Float", "Currency", "Percent", "Check")
	date_target = ftype in ("Date", "Datetime", "Time")

	if date_source and numeric_target:
		return -30.0
	if numeric_source and date_target:
		return -30.0
	if date_source and text_target:
		return -5.0
	if numeric_source and text_target:
		return -5.0
	if numeric_source and numeric_target:
		return 6.0
	if date_source and date_target:
		return 10.0
	return 0.0


# --------------------------------------------------------------------------- #
# public matching entry points
# --------------------------------------------------------------------------- #


def score_table_to_doctype(table: str, doctype: str, doctype_module: str = "") -> tuple[float, str]:
	"""Return (score, reason)."""
	nt = normalize(table)
	nd = normalize(doctype, drop_prefix=False)

	for key in alias_keys(table):
		aliases = TABLE_ALIASES.get(key)
		if aliases and doctype in aliases:
			rank = aliases.index(doctype)
			return (round(97.0 - rank * 6, 1), f"known mapping for `{table}`")

	score = name_score(nt, nd)
	reason = "name similarity"
	if score >= 90:
		reason = "near-exact name match"
	return score, reason


@frappe.whitelist()
def match_tables(tables, doctypes=None, limit: int = 5) -> dict:
	"""For each source table, rank the best DocType candidates."""
	tables = frappe.parse_json(tables) if isinstance(tables, str) else tables
	if doctypes:
		doctypes = frappe.parse_json(doctypes) if isinstance(doctypes, str) else doctypes
		candidates = [{"name": d, "module": ""} for d in doctypes]
	else:
		candidates = frappe.get_all(
			"DocType",
			filters={"issingle": 0, "is_virtual": 0, "istable": 0},
			fields=["name", "module"],
			limit_page_length=0,
		)

	out = {}
	for t in tables:
		tname = t.get("name") if isinstance(t, dict) else t
		scored = []
		for c in candidates:
			score, reason = score_table_to_doctype(tname, c["name"], c.get("module", ""))
			if score >= 35:
				scored.append(
					{"doctype": c["name"], "module": c.get("module"), "score": score, "reason": reason}
				)
		scored.sort(key=lambda x: -x["score"])
		out[tname] = scored[: int(limit)]
	return out


@frappe.whitelist()
def match_fields(source_columns, doctype: str, samples=None) -> dict:
	"""Rank a target field for every source column.

	`samples` is an optional {column: [values]} map from the source preview --
	when present, value-shape profiling joins the scoring.
	"""
	source_columns = (
		frappe.parse_json(source_columns) if isinstance(source_columns, str) else source_columns
	)
	samples = frappe.parse_json(samples) if isinstance(samples, str) else (samples or {})

	target = doctype_fields(doctype)
	fields = target["fields"]
	# `name` and the modified-by trail are the importer's business, but a
	# migration usually *does* want to carry over the original creation date and
	# author, so those stay open to matching.
	assignable = [f for f in fields if f["fieldname"] not in RESERVED_FOR_IMPORTER]

	suggestions = {}

	for col in source_columns:
		cname = col.get("name") if isinstance(col, dict) else col
		ctype = col.get("type", "") if isinstance(col, dict) else ""
		ncol = normalize(cname)
		prof = profile_values(samples.get(cname, [])) if samples.get(cname) else {}

		if any(key in SENSITIVE_SOURCE_COLUMNS for key in alias_keys(cname)):
			suggestions[cname] = {
				"profile": prof,
				"candidates": [],
				"best": None,
				"sensitive": True,
				"note": "credential column -- map it by hand if you really mean to",
			}
			continue

		alias_targets = []
		for key in alias_keys(cname):
			for target_field in FIELD_ALIASES.get(key, []):
				if target_field not in alias_targets:
					alias_targets.append(target_field)

		scored = []
		for f in assignable:
			base = max(
				name_score(ncol, normalize(f["fieldname"])),
				name_score(ncol, normalize(f["label"], drop_prefix=False)) * 0.95,
			)
			reason = "name similarity"

			if f["fieldname"] in alias_targets:
				rank = alias_targets.index(f["fieldname"])
				base = max(base, 92.0 - rank * 5)
				reason = "known field mapping"

			bonus = 0.0
			if prof:
				sb = shape_bonus(prof.get("shape"), f)
				bonus += sb
				if sb >= 20:
					reason = f"values look like {prof['shape']}"
			bonus += type_penalty(ctype, f)

			# a mostly-unique source column is a good candidate for `name`
			if f["fieldname"] == "name" and prof.get("unique"):
				bonus += 15.0

			total = max(0.0, min(100.0, base + bonus))
			if total >= 30:
				# a truthiness flip between the two systems needs a transform,
				# otherwise every active customer imports as disabled
				transform = ""
				if (ncol, normalize(f["fieldname"])) in INVERTED_PAIRS:
					transform = "not"
					reason = "inverted flag -- NOT transform applied"
				scored.append(
					{
						"fieldname": f["fieldname"],
						"label": f["label"],
						"fieldtype": f["fieldtype"],
						"reqd": f["reqd"],
						"options": f["options"],
						"score": round(total, 1),
						"reason": reason,
						"transform": transform,
					}
				)

		scored.sort(key=lambda x: -x["score"])
		suggestions[cname] = {
			"profile": prof,
			"candidates": scored[:6],
			"best": scored[0] if scored else None,
		}

	# resolve collisions: two source columns wanting the same field
	claims: dict[str, tuple[str, float]] = {}
	for cname, s in suggestions.items():
		if not s["best"]:
			continue
		fn, sc = s["best"]["fieldname"], s["best"]["score"]
		if fn not in claims or sc > claims[fn][1]:
			if fn in claims:
				loser = claims[fn][0]
				alt = next(
					(c for c in suggestions[loser]["candidates"] if c["fieldname"] not in claims),
					None,
				)
				suggestions[loser]["best"] = alt
			claims[fn] = (cname, sc)
		else:
			alt = next((c for c in s["candidates"] if c["fieldname"] not in claims), None)
			s["best"] = alt

	return {
		"doctype": doctype,
		"target_fields": fields,
		"suggestions": suggestions,
		"required_unmapped": [
			f["fieldname"]
			for f in fields
			if f["reqd"] and not f.get("auto_filled") and f["fieldname"] not in claims
		],
	}
