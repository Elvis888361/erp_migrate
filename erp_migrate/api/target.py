"""Introspection of the ERPNext side of the canvas.

The right-hand palette lists DocTypes; each one resolves to a real `tab<Name>`
table plus the writable columns on it. Because the chosen import mode is a
direct table write, what matters here is the *column* truth (NOT NULL, length,
default) rather than the form-level metadata -- so we read both the DocType
meta and information_schema and merge them.
"""

import frappe
from frappe import _
from frappe.model import no_value_fields

# Columns Frappe puts on every doctype table. The importer fills these itself.
STANDARD_COLUMNS = {
	"name": {"type": "varchar(140)", "reqd": True, "auto": True},
	"owner": {"type": "varchar(140)", "reqd": False, "auto": True},
	"creation": {"type": "datetime(6)", "reqd": False, "auto": True},
	"modified": {"type": "datetime(6)", "reqd": False, "auto": True},
	"modified_by": {"type": "varchar(140)", "reqd": False, "auto": True},
	"docstatus": {"type": "int(1)", "reqd": False, "auto": True},
	"idx": {"type": "int(8)", "reqd": False, "auto": True},
	"_user_tags": {"type": "text", "reqd": False, "auto": True},
	"_comments": {"type": "text", "reqd": False, "auto": True},
	"_assign": {"type": "text", "reqd": False, "auto": True},
	"_liked_by": {"type": "text", "reqd": False, "auto": True},
}

CHILD_COLUMNS = {
	"parent": {"type": "varchar(140)", "reqd": True, "auto": False},
	"parentfield": {"type": "varchar(140)", "reqd": True, "auto": False},
	"parenttype": {"type": "varchar(140)", "reqd": True, "auto": False},
}


def table_name(doctype: str) -> str:
	return f"tab{doctype}"


@frappe.whitelist()
def list_doctypes(search: str = "", module: str = "", limit: int = 400) -> list[dict]:
	"""DocTypes that can actually receive rows (has a table, not virtual)."""
	filters = {"issingle": 0, "is_virtual": 0}
	if module:
		filters["module"] = module

	or_filters = {}
	if search:
		or_filters = {"name": ("like", f"%{search}%"), "module": ("like", f"%{search}%")}

	rows = frappe.get_all(
		"DocType",
		filters=filters,
		or_filters=or_filters,
		fields=["name", "module", "istable", "is_submittable", "autoname", "naming_rule", "description"],
		order_by="istable asc, module asc, name asc",
		limit_page_length=int(limit),
	)

	counts = _row_counts([r["name"] for r in rows])
	for r in rows:
		r["table"] = table_name(r["name"])
		r["rows"] = counts.get(r["name"], 0)
		r["kind"] = "child" if r["istable"] else "doctype"
	return rows


def _row_counts(doctypes: list[str]) -> dict[str, int]:
	"""Approximate row counts for many DocTypes in one query.

	Deliberately avoids a huge `IN (...)` list -- with 2000+ DocTypes that
	builds a multi-kilobyte statement and makes the server chew through
	information_schema per name. Scanning the schema once and filtering in
	python is both cheaper and flat in cost.
	"""
	if not doctypes:
		return {}
	wanted = {table_name(d): d for d in doctypes}
	rows = frappe.db.sql(
		"""
		SELECT table_name, table_rows
		FROM information_schema.tables
		WHERE table_schema = DATABASE() AND table_name LIKE 'tab%'
		""",
		as_dict=True,
	)
	out = {}
	for r in rows:
		doctype = wanted.get(r["table_name"])
		if doctype:
			out[doctype] = int(r["table_rows"] or 0)
	return out


@frappe.whitelist()
def doctype_fields(doctype: str) -> dict:
	"""Merged view: DocType meta + real table columns."""
	if not frappe.db.exists("DocType", doctype):
		frappe.throw(_("DocType {0} not found").format(doctype))

	meta = frappe.get_meta(doctype)
	if meta.issingle:
		frappe.throw(_("{0} is a Single DocType and has no table to import into.").format(doctype))

	columns = _table_columns(table_name(doctype))
	by_name = {c["name"]: c for c in columns}

	fields = []
	for df in meta.fields:
		if df.fieldtype in no_value_fields:
			continue
		col = by_name.get(df.fieldname)
		if not col:
			continue  # field exists in meta but not (yet) in the table
		fields.append(
			{
				"fieldname": df.fieldname,
				"label": df.label or df.fieldname,
				"fieldtype": df.fieldtype,
				"options": df.options,
				"reqd": bool(df.reqd),
				"unique": bool(df.unique),
				"read_only": bool(df.read_only),
				"default": df.default,
				"column_type": col["type"],
				"nullable": col["nullable"],
				"max_length": col["max_length"],
				"precision": df.precision,
				"in_list_view": bool(df.in_list_view),
				"standard": False,
			}
		)

	known = {f["fieldname"] for f in fields}
	standard = dict(STANDARD_COLUMNS)
	if meta.istable:
		standard.update(CHILD_COLUMNS)

	for colname, info in standard.items():
		if colname in known or colname not in by_name:
			continue
		col = by_name[colname]
		fields.append(
			{
				"fieldname": colname,
				"label": colname,
				"fieldtype": "Data",
				"options": None,
				"reqd": info["reqd"],
				"unique": colname == "name",
				"read_only": False,
				"default": None,
				"column_type": col["type"],
				"nullable": col["nullable"],
				"max_length": col["max_length"],
				"precision": None,
				"in_list_view": False,
				"standard": True,
				"auto_filled": info["auto"],
			}
		)

	return {
		"doctype": doctype,
		"table": table_name(doctype),
		"istable": bool(meta.istable),
		"is_submittable": bool(meta.is_submittable),
		"autoname": meta.autoname,
		"title_field": meta.title_field,
		# exact, not the information_schema estimate -- this is a single table
		# and you need to know what is already in it before importing
		"rows": frappe.db.count(doctype),
		"fields": fields,
		"link_fields": [
			{"fieldname": f["fieldname"], "options": f["options"]}
			for f in fields
			if f["fieldtype"] == "Link" and f["options"]
		],
	}


def _table_columns(table: str) -> list[dict]:
	rows = frappe.db.sql(
		"""
		SELECT column_name, column_type, is_nullable, character_maximum_length,
		       column_default, numeric_precision, numeric_scale
		FROM information_schema.columns
		WHERE table_schema = DATABASE() AND table_name = %s
		ORDER BY ordinal_position
		""",
		(table,),
		as_dict=True,
	)
	return [
		{
			"name": r["column_name"],
			"type": r["column_type"],
			"nullable": r["is_nullable"] == "YES",
			"max_length": r["character_maximum_length"],
			"default": r["column_default"],
			"precision": r["numeric_precision"],
			"scale": r["numeric_scale"],
		}
		for r in rows
	]


@frappe.whitelist()
def list_modules() -> list[str]:
	rows = frappe.get_all(
		"DocType",
		filters={"issingle": 0, "is_virtual": 0},
		fields=["distinct module as module"],
		order_by="module asc",
	)
	return [r["module"] for r in rows if r["module"]]
