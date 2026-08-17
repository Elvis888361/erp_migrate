"""The importer, in two flavours chosen per mapping.

**raw** -- rows go straight into `tab<DocType>` with batched multi-row INSERTs.
Fast (hundreds of thousands of rows a minute) and deliberately outside the
Document lifecycle. Everything Frappe needs to consider a row well-formed is
filled in for you: `name`, `owner`, `creation`, `modified`, `modified_by`,
`docstatus`, `idx`, and for child tables `parent`, `parenttype`, `parentfield`.
See `RAW_WRITE_CAVEATS` before trusting it with transactional data.

**orm** -- each row becomes a real Document via `frappe.get_doc().insert()`, so
validation, mandatory checks, naming series, link checks and hooks all run, and
submittable DocTypes produce their GL and Stock entries. Much slower, and each
row is wrapped in its own savepoint so one bad row cannot poison the batch.

Pick per table->DocType link: master data is usually fine raw, anything that
must hit the ledger wants orm.
"""

import json
import re
import time
from datetime import date, datetime
from decimal import Decimal, InvalidOperation

import frappe
from frappe import _
from frappe.utils import cint, cstr, flt, now_datetime

from ..connectors import get_connector
from .depends import build_graph, describe_unmet, find_unmet_links
from .target import doctype_fields, table_name

ORM_WRITE_NOTES = [
	"Validation, mandatory fields, link checks and custom hooks all run.",
	"Submittable DocTypes are submitted when you map docstatus 1, producing GL and Stock entries.",
	"Naming series are consumed normally unless you supply the name yourself.",
	"Far slower than a direct write -- expect thousands of rows a minute, not hundreds of thousands.",
	"A row that fails validation is rolled back to its own savepoint and reported, not silently dropped.",
]

RAW_WRITE_CAVEATS = [
	"Validation, mandatory checks and custom hooks do not run.",
	"No GL Entries or Stock Ledger Entries are created for transactional DocTypes.",
	"Link field targets are not verified to exist unless 'Validate links' is on.",
	"Submitted documents are written with the docstatus you map; nothing is submitted.",
	"Naming series are not consumed -- the `name` column comes from your mapping or a generated id.",
]

BATCH_SIZE = 1000
# Raw writes are outside the framework's transaction story, so "undo" means
# deleting exactly the names we wrote. Past this many rows we stop tracking and
# mark the run non-revertible rather than store a multi-megabyte name list.
MAX_TRACKED_NAMES = 200_000
TRUE_VALUES = {"1", "t", "true", "yes", "y", "on"}
FALSE_VALUES = {"0", "f", "false", "no", "n", "off", ""}

DATE_FORMATS = (
	"%Y-%m-%d %H:%M:%S.%f",
	"%Y-%m-%d %H:%M:%S",
	"%Y-%m-%dT%H:%M:%S.%f",
	"%Y-%m-%dT%H:%M:%S",
	"%Y-%m-%d",
	"%d/%m/%Y %H:%M:%S",
	"%d/%m/%Y",
	"%m/%d/%Y %H:%M:%S",
	"%m/%d/%Y",
	"%d-%m-%Y",
	"%d.%m.%Y",
)


class ImportAbort(frappe.ValidationError):
	pass


# --------------------------------------------------------------------------- #
# transforms
# --------------------------------------------------------------------------- #

# A deliberately small, non-eval transform vocabulary. Anything expressive
# enough to need eval() is a remote-code-execution hole in a tool whose whole
# job is to accept untrusted database content.
TRANSFORMS = {
	"": "leave the value as-is",
	"upper": "UPPERCASE",
	"lower": "lowercase",
	"title": "Title Case",
	"trim": "strip surrounding whitespace",
	"not": "invert a true/false flag (active -> disabled)",
	"abs": "absolute value",
	"neg": "flip the sign",
	"round2": "round to 2 decimals",
	"int": "truncate to a whole number",
	"date_only": "drop the time part",
	"strip_html": "remove HTML tags",
	"slug": "lowercase, non-alphanumerics to dashes",
	"first_word": "keep the first word only",
	"digits": "keep digits only (phone numbers, tax ids)",
}

# parameterised forms: prefix:, suffix:, default:, replace:a=>b, map:t=1,f=0, truncate:N
PARAM_TRANSFORMS = ("prefix:", "suffix:", "default:", "replace:", "map:", "truncate:")

HTML_TAG_RE = re.compile(r"<[^>]+>")


def apply_transform(value, spec: str):
	"""Apply one transform spec to a raw source value."""
	if not spec:
		return value

	# Only bare transforms are whitespace-insensitive -- `prefix:INV ` means the
	# user wants that trailing space, so parameterised specs are left alone.
	if not spec.startswith(PARAM_TRANSFORMS):
		spec = spec.strip()

	if spec.startswith("default:"):
		fallback = spec[8:]
		return fallback if value is None or cstr(value).strip() == "" else value

	if value is None:
		return None

	if spec.startswith("prefix:"):
		return f"{spec[7:]}{cstr(value)}"
	if spec.startswith("suffix:"):
		return f"{cstr(value)}{spec[7:]}"
	if spec.startswith("truncate:"):
		try:
			return cstr(value)[: int(spec[9:])]
		except ValueError:
			return value
	if spec.startswith("replace:"):
		body = spec[8:]
		if "=>" in body:
			old, new = body.split("=>", 1)
			return cstr(value).replace(old, new)
		return value
	if spec.startswith("map:"):
		# map:t=1,f=0,unknown=0
		table = {}
		for pair in spec[4:].split(","):
			if "=" in pair:
				k, v = pair.split("=", 1)
				table[k.strip().lower()] = v.strip()
		return table.get(cstr(value).strip().lower(), value)

	if spec == "upper":
		return cstr(value).upper()
	if spec == "lower":
		return cstr(value).lower()
	if spec == "title":
		return cstr(value).title()
	if spec == "trim":
		return cstr(value).strip()
	if spec == "not":
		s = cstr(value).strip().lower()
		if s in TRUE_VALUES:
			return 0
		if s in FALSE_VALUES:
			return 1
		try:
			return 0 if float(s) != 0 else 1
		except ValueError:
			return 1
	if spec == "abs":
		return abs(_numeric(value))
	if spec == "neg":
		return -_numeric(value)
	if spec == "round2":
		return round(_numeric(value), 2)
	if spec == "int":
		return int(_numeric(value))
	if spec == "date_only":
		dt = _to_datetime(value, "Datetime")
		return dt.date() if dt else None
	if spec == "strip_html":
		return HTML_TAG_RE.sub("", cstr(value)).strip()
	if spec == "slug":
		return re.sub(r"[^a-z0-9]+", "-", cstr(value).lower()).strip("-")
	if spec == "first_word":
		parts = cstr(value).strip().split()
		return parts[0] if parts else ""
	if spec == "digits":
		return re.sub(r"\D", "", cstr(value))

	# unknown spec: fail loudly at plan time rather than silently mangle data
	frappe.throw(_("Unknown transform `{0}`").format(spec))


@frappe.whitelist()
def list_transforms() -> dict:
	return {
		"simple": TRANSFORMS,
		"parameterised": {
			"prefix:TEXT": "put TEXT in front of the value",
			"suffix:TEXT": "put TEXT after the value",
			"default:TEXT": "use TEXT when the source is null or blank",
			"truncate:N": "keep the first N characters",
			"replace:old=>new": "substring replacement",
			"map:t=1,f=0": "value lookup table",
		},
	}


# --------------------------------------------------------------------------- #
# value coercion
# --------------------------------------------------------------------------- #


def coerce(value, field: dict, row_ctx: dict | None = None):
	"""Turn a source value into something the target column will accept."""
	ftype = field.get("fieldtype")
	nullable = field.get("nullable", True)

	if value is None or (isinstance(value, str) and value.strip() == ""):
		if ftype in ("Int", "Check"):
			return 0 if not nullable or ftype == "Check" else None
		if ftype in ("Float", "Currency", "Percent"):
			return 0.0 if not nullable else None
		if not nullable:
			return ""
		return None

	if ftype == "Check":
		s = cstr(value).strip().lower()
		if s in TRUE_VALUES:
			return 1
		if s in FALSE_VALUES:
			return 0
		try:
			return 1 if float(s) != 0 else 0
		except ValueError:
			return 0

	if ftype == "Int":
		return cint(_numeric(value))

	if ftype in ("Float", "Currency", "Percent"):
		return flt(_numeric(value), field.get("precision") or None)

	if ftype in ("Date", "Datetime", "Time"):
		return _to_datetime(value, ftype)

	if isinstance(value, (dict, list)):
		return json.dumps(value, default=str)

	if isinstance(value, bytes):
		value = value.decode("utf-8", errors="replace")

	s = cstr(value)
	max_len = field.get("max_length")
	if max_len and len(s) > max_len:
		s = s[:max_len]
	return s


def _numeric(value):
	if isinstance(value, (int, float, Decimal)):
		return value
	s = cstr(value).strip()
	if not s:
		return 0
	# tolerate "1,234.56", "$1234", "(500)" for negatives, "45%"
	neg = s.startswith("(") and s.endswith(")")
	s = re.sub(r"[^\d.\-eE]", "", s.strip("()"))
	if not s or s in ("-", ".", "-."):
		return 0
	try:
		out = float(Decimal(s))
	except (InvalidOperation, ValueError):
		try:
			out = float(s)
		except ValueError:
			return 0
	return -out if neg else out


def _to_datetime(value, ftype: str):
	if isinstance(value, datetime):
		dt = value
	elif isinstance(value, date):
		dt = datetime(value.year, value.month, value.day)
	else:
		s = cstr(value).strip()
		if not s or s.startswith("0000-00-00"):
			return None
		dt = None
		for fmt in DATE_FORMATS:
			try:
				dt = datetime.strptime(s, fmt)
				break
			except ValueError:
				continue
		if dt is None:
			# unix epoch?
			try:
				n = float(s)
				if 10**8 < n < 10**11:
					dt = datetime.fromtimestamp(n)
				elif 10**11 <= n < 10**14:
					dt = datetime.fromtimestamp(n / 1000.0)
			except ValueError:
				pass
		if dt is None:
			return None
	if ftype == "Date":
		return dt.date()
	if ftype == "Time":
		return dt.time()
	return dt


# --------------------------------------------------------------------------- #
# planning / dry run
# --------------------------------------------------------------------------- #


def build_plan(mapping: dict) -> dict:
	"""Resolve one table->doctype mapping into an executable plan.

	mapping = {
	  source_table, source_schema, source_database, target_doctype,
	  field_map: [{source_column, target_field, transform}],
	  name_strategy: 'source_column' | 'hash' | 'prefix_counter',
	  name_column, name_prefix,
	  on_conflict: 'skip' | 'update' | 'error',
	  where, limit, docstatus,
	  parent_doctype, parent_field, parent_column   # child tables only
	}
	"""
	doctype = mapping["target_doctype"]
	target = doctype_fields(doctype)
	fields_by_name = {f["fieldname"]: f for f in target["fields"]}

	pairs = []
	for fm in mapping.get("field_map") or []:
		tf = fm.get("target_field")
		sc = fm.get("source_column")
		constant = fm.get("constant")
		if not tf:
			continue
		# a pair is either fed by a source column or pinned to a constant --
		# constants are how you satisfy required fields the source has no
		# equivalent for (company, customer_type, default UOM, ...)
		if not sc and constant in (None, ""):
			continue
		field = fields_by_name.get(tf)
		if not field:
			frappe.throw(_("{0} has no field `{1}`").format(doctype, tf))
		transform = fm.get("transform") or ""
		check = transform if transform.startswith(PARAM_TRANSFORMS) else transform.strip()
		if check and check not in TRANSFORMS and not check.startswith(PARAM_TRANSFORMS):
			frappe.throw(_("Unknown transform `{0}` on `{1}`").format(check, sc or tf))
		pairs.append(
			{
				"kind": "constant" if not sc else "column",
				"source_column": sc,
				"constant": constant,
				"field": field,
				"transform": transform,
			}
		)

	if not pairs:
		frappe.throw(_("Mapping for `{0}` has no linked fields.").format(mapping.get("source_table")))

	source_columns = []
	for p in pairs:
		if p["kind"] == "column" and p["source_column"] not in source_columns:
			source_columns.append(p["source_column"])

	name_strategy = mapping.get("name_strategy") or "hash"
	name_column = mapping.get("name_column")
	if name_strategy == "source_column":
		if not name_column:
			frappe.throw(_("Choose the source column that provides the document name."))
		if name_column not in source_columns:
			source_columns.append(name_column)

	parent_column = mapping.get("parent_column")
	if target["istable"]:
		if not mapping.get("parent_doctype") or not mapping.get("parent_field"):
			frappe.throw(
				_("`{0}` is a child table -- set the parent DocType and parent field.").format(doctype)
			)
		if not parent_column:
			frappe.throw(_("Child table `{0}` needs a source column holding the parent name.").format(doctype))
		if parent_column not in source_columns:
			source_columns.append(parent_column)

	return {
		"doctype": doctype,
		"table": table_name(doctype),
		"istable": target["istable"],
		"pairs": pairs,
		"source_columns": source_columns,
		"name_strategy": name_strategy,
		"name_column": name_column,
		"name_prefix": mapping.get("name_prefix") or doctype[:3].upper(),
		"on_conflict": mapping.get("on_conflict") or "skip",
		"docstatus": cint(mapping.get("docstatus") or 0),
		"where": mapping.get("where") or "",
		"limit": cint(mapping.get("limit") or 0),
		"parent_doctype": mapping.get("parent_doctype"),
		"parent_field": mapping.get("parent_field"),
		"parent_column": parent_column,
		"validate_links": bool(mapping.get("validate_links")),
		"write_mode": _resolve_write_mode(mapping, target),
		"submit": cint(mapping.get("docstatus") or 0) == 1,
		"target_meta": target,
	}


def _resolve_write_mode(mapping: dict, target: dict) -> str:
	"""`raw` (direct INSERT) or `orm` (real Documents). Defaults to raw."""
	mode = (mapping.get("write_mode") or "raw").lower()
	if mode not in ("raw", "orm"):
		frappe.throw(_("write_mode must be `raw` or `orm`, got `{0}`").format(mode))
	if mode == "orm" and target["istable"]:
		frappe.throw(
			_(
				"`{0}` is a child table. Child rows belong to a parent Document, so they "
				"cannot be created through the ORM on their own -- use Direct SQL for this "
				"mapping, or map the parent DocType instead."
			).format(target["doctype"])
		)
	return mode


@frappe.whitelist()
def dry_run(source: str, mappings, sample_size: int = 200) -> dict:
	"""Run every mapping against a sample and report what *would* happen."""
	frappe.only_for("System Manager")
	mappings = frappe.parse_json(mappings) if isinstance(mappings, str) else mappings
	config = _source_config(source)
	results = []

	# build every plan up front: ordering and prerequisite checks need to see
	# the whole run, not one mapping at a time
	plans = [build_plan(m) for m in mappings]
	graph = build_graph(plans)

	with get_connector(config) as conn:
		for position, index in enumerate(graph["order"]):
			mapping = mappings[index]
			plan = plans[index]
			report = {
				"source_table": mapping["source_table"],
				"target_doctype": plan["doctype"],
				"mapped_fields": len(plan["pairs"]),
				"write_mode": plan["write_mode"],
				"index": index,
				"position": position + 1,
				"issues": [],
				"warnings": [],
				"blockers": [],
				"preview": [],
			}

			try:
				total = conn.count(
					mapping.get("source_database"),
					mapping["source_table"],
					mapping.get("source_schema"),
					plan["where"],
				)
			except Exception as e:
				report["issues"].append(_("Could not count source rows: {0}").format(e))
				total = 0
			report["source_rows"] = total

			# required target columns nobody is filling
			for f in plan["target_meta"]["fields"]:
				if not f["reqd"] or f.get("auto_filled"):
					continue
				if f["fieldname"] in (p["field"]["fieldname"] for p in plan["pairs"]):
					continue
				if f["fieldname"] in ("parent", "parenttype", "parentfield") and plan["istable"]:
					continue
				report["issues"].append(
					_("Required field `{0}` ({1}) is not mapped").format(f["label"], f["fieldname"])
				)

			# sample-based coercion check -- LIMIT, never a streaming cursor
			rows = conn.head(
				mapping.get("source_database"),
				mapping["source_table"],
				plan["source_columns"],
				mapping.get("source_schema"),
				plan["where"],
				limit=int(sample_size),
			)
			col_index = {c: i for i, c in enumerate(plan["source_columns"])}
			nulls: dict[str, int] = {}
			truncations: dict[str, int] = {}

			for row in rows[: int(sample_size)]:
				out = {}
				for p in plan["pairs"]:
					source = p["constant"] if p["kind"] == "constant" else row[col_index[p["source_column"]]]
					raw = apply_transform(source, p["transform"])
					val = coerce(raw, p["field"])
					fn = p["field"]["fieldname"]
					if val is None and not p["field"]["nullable"]:
						nulls[fn] = nulls.get(fn, 0) + 1
					if (
						isinstance(raw, str)
						and p["field"].get("max_length")
						and len(raw) > p["field"]["max_length"]
					):
						truncations[fn] = truncations.get(fn, 0) + 1
					out[fn] = val
				if len(report["preview"]) < 8:
					report["preview"].append(out)

			for fn, n in nulls.items():
				# in ORM mode the framework applies defaults and mandatory checks,
				# so a NULL here is a warning to look at, not a hard blocker
				bucket = "issues" if plan["write_mode"] == "raw" else "warnings"
				report[bucket].append(
					_("`{0}` is NOT NULL but {1} of {2} sampled rows produce NULL").format(
						fn, n, len(rows)
					)
				)
			for fn, n in truncations.items():
				report["warnings"].append(
					_("`{0}` will truncate {1} of {2} sampled values").format(fn, n, len(rows))
				)

			# name collisions
			if plan["name_strategy"] == "source_column" and rows:
				idx = col_index[plan["name_column"]]
				names = [cstr(r[idx]) for r in rows if r[idx] is not None]
				if len(set(names)) != len(names):
					report["warnings"].append(
						_("The name column `{0}` has duplicates in the sample").format(plan["name_column"])
					)
				existing = 0
				if names:
					existing = frappe.db.count(plan["doctype"], {"name": ("in", names[:500])})
				if existing:
					report["warnings"].append(
						_("{0} sampled name(s) already exist in {1} -- on-conflict is `{2}`").format(
							existing, plan["doctype"], plan["on_conflict"]
						)
					)

			if plan["istable"]:
				report["warnings"].append(
					_("Child rows are written directly; parent totals are not recalculated.")
				)

			# link targets that neither exist nor are created by this run
			try:
				unmet = find_unmet_links(conn, plan, mapping, plans)
			except Exception as e:
				unmet = []
				report["warnings"].append(_("Could not check link targets: {0}").format(e))
			report["unmet_links"] = unmet
			for problem in unmet:
				text = describe_unmet(problem)
				if problem["covered_by_run"]:
					report["warnings"].append(text)
				elif plan["write_mode"] == "orm":
					# the ORM will refuse the row outright
					report["issues"].append(text)
					report["blockers"].append(problem)
				else:
					# a raw write succeeds but leaves a dangling reference
					report["warnings"].append(text)

			if plan["write_mode"] == "orm":
				report["warnings"].append(
					_(
						"ORM mode: {0} rows will each run full validation. This is much slower "
						"than a direct write and rows that fail validation will be reported and skipped."
					).format(total)
				)
				if plan["submit"]:
					report["warnings"].append(
						_("Documents will be SUBMITTED, creating GL / Stock entries where applicable.")
					)

			report["ok"] = not report["issues"]
			results.append(report)

	return {
		"results": results,
		"ok": all(r["ok"] for r in results),
		"order": [plans[i]["doctype"] for i in graph["order"]],
		"order_explained": graph["explain"],
		"edges": graph["edges"],
		"cycles": [[plans[i]["doctype"] for i in c] for c in graph["cycles"]],
		"total_rows": sum(r.get("source_rows") or 0 for r in results),
		"caveats": RAW_WRITE_CAVEATS,
		"orm_notes": ORM_WRITE_NOTES,
		"modes_used": sorted({r["write_mode"] for r in results}),
	}


# --------------------------------------------------------------------------- #
# execution
# --------------------------------------------------------------------------- #


def _source_config(source: str) -> dict:
	doc = frappe.get_doc("Migration Source", source)
	return doc.get_config()


def _generate_name(plan: dict, row: list, col_index: dict, counter: int) -> str:
	if plan["name_strategy"] == "source_column":
		raw = row[col_index[plan["name_column"]]]
		if raw is None or cstr(raw).strip() == "":
			return frappe.generate_hash(length=10)
		return cstr(raw).strip()[:140]
	if plan["name_strategy"] == "prefix_counter":
		return f"{plan['name_prefix']}-{counter:07d}"
	return frappe.generate_hash(length=10)


def run_mapping(conn, plan: dict, mapping: dict, run_doc=None, progress=None) -> dict:
	"""Stream one source table into its target, by the chosen write mode."""
	if plan["write_mode"] == "orm":
		return run_mapping_orm(conn, plan, mapping, progress)
	return run_mapping_raw(conn, plan, mapping, progress)


def _row_values(plan: dict, row: list, col_index: dict) -> dict:
	"""Coerce one source row into {fieldname: value} using the mapping."""
	out = {}
	for p in plan["pairs"]:
		source = p["constant"] if p["kind"] == "constant" else row[col_index[p["source_column"]]]
		out[p["field"]["fieldname"]] = coerce(apply_transform(source, p["transform"]), p["field"])
	return out


def run_mapping_orm(conn, plan: dict, mapping: dict, progress=None) -> dict:
	"""Insert through frappe.get_doc().insert() -- validation and hooks run.

	Far slower than the raw writer (each row is a full Document lifecycle) but
	it produces correct documents: mandatory checks, naming series, link
	validation, and for submittable DocTypes the GL/Stock entries that a direct
	table write can never create.
	"""
	col_index = {c: i for i, c in enumerate(plan["source_columns"])}
	stats = {
		"source_table": mapping["source_table"],
		"target_doctype": plan["doctype"],
		"write_mode": "orm",
		"read": 0,
		"written": 0,
		"skipped": 0,
		"errors": [],
		"written_names": [],
		"revertible": True,
	}
	limit = plan["limit"]
	counter = frappe.db.count(plan["doctype"]) or 0

	for batch in conn.iter_rows(
		mapping.get("source_database"),
		mapping["source_table"],
		plan["source_columns"],
		mapping.get("source_schema"),
		plan["where"],
		batch_size=BATCH_SIZE,
	):
		for row in batch:
			stats["read"] += 1
			counter += 1
			if limit and stats["written"] >= limit:
				break

			savepoint = f"emig_{frappe.generate_hash(length=8)}"
			try:
				values = _row_values(plan, row, col_index)
				name = None
				if plan["name_strategy"] != "hash" or "name" in values:
					name = values.pop("name", None) or _generate_name(plan, row, col_index, counter)

				# one savepoint per row: a failure rolls back just that row and
				# leaves everything already imported intact
				frappe.db.savepoint(savepoint)

				existing = name and frappe.db.exists(plan["doctype"], name)
				if existing and plan["on_conflict"] == "skip":
					stats["skipped"] += 1
					continue
				if existing and plan["on_conflict"] == "update":
					doc = frappe.get_doc(plan["doctype"], name)
					doc.update(values)
					doc.save(ignore_permissions=True)
				else:
					doc = frappe.get_doc({"doctype": plan["doctype"], **values})
					if name:
						doc.name = name
						doc.flags.name_set = True
					doc.insert(ignore_permissions=True)
					if plan["submit"] and doc.meta.is_submittable:
						doc.submit()

				stats["written"] += 1
				_track_names(stats, [doc.name])
			except Exception as e:
				frappe.db.rollback(save_point=savepoint)
				stats["skipped"] += 1
				if len(stats["errors"]) < 100:
					stats["errors"].append(
						{"row": stats["read"], "error": str(e)[:400], "type": type(e).__name__}
					)

		frappe.db.commit()
		if progress:
			progress(stats)
		if limit and stats["written"] >= limit:
			break

	return stats


def run_mapping_raw(conn, plan: dict, mapping: dict, progress=None) -> dict:
	"""Stream one source table straight into its target table."""
	user = frappe.session.user
	stamp = now_datetime()
	col_index = {c: i for i, c in enumerate(plan["source_columns"])}
	target_columns = [p["field"]["fieldname"] for p in plan["pairs"]]

	meta_columns = ["name", "owner", "creation", "modified", "modified_by", "docstatus", "idx"]
	if plan["istable"]:
		meta_columns += ["parent", "parenttype", "parentfield"]
	# mapping wins if the user explicitly mapped a metadata column
	meta_columns = [c for c in meta_columns if c not in target_columns]
	insert_columns = meta_columns + target_columns

	quoted = ", ".join(f"`{c}`" for c in insert_columns)
	placeholders = "(" + ", ".join(["%s"] * len(insert_columns)) + ")"
	verb = "INSERT IGNORE" if plan["on_conflict"] == "skip" else "INSERT"
	suffix = ""
	if plan["on_conflict"] == "update":
		updates = ", ".join(f"`{c}`=VALUES(`{c}`)" for c in target_columns)
		suffix = f" ON DUPLICATE KEY UPDATE {updates}, `modified`=VALUES(`modified`)"

	link_cache: dict[tuple[str, str], bool] = {}
	link_fields = [
		p for p in plan["pairs"] if p["field"]["fieldtype"] == "Link" and p["field"].get("options")
	]

	name_idx = insert_columns.index("name")
	stats = {
		"source_table": mapping["source_table"],
		"target_doctype": plan["doctype"],
		"write_mode": "raw",
		"read": 0,
		"written": 0,
		"skipped": 0,
		"errors": [],
		"written_names": [],
		"revertible": True,
	}
	counter = frappe.db.count(plan["doctype"]) or 0
	seen_names: set[str] = set()
	limit = plan["limit"]

	batches = conn.iter_rows(
		mapping.get("source_database"),
		mapping["source_table"],
		plan["source_columns"],
		mapping.get("source_schema"),
		plan["where"],
		batch_size=BATCH_SIZE,
	)

	for batch in batches:
		values = []
		for row in batch:
			stats["read"] += 1
			counter += 1

			if limit and stats["written"] >= limit:
				break

			try:
				name = _generate_name(plan, row, col_index, counter)
				if name in seen_names:
					stats["skipped"] += 1
					continue
				seen_names.add(name)

				payload = []
				for c in meta_columns:
					if c == "name":
						payload.append(name)
					elif c == "owner":
						payload.append(user)
					elif c in ("creation", "modified"):
						payload.append(stamp)
					elif c == "modified_by":
						payload.append(user)
					elif c == "docstatus":
						payload.append(plan["docstatus"])
					elif c == "idx":
						payload.append(0)
					elif c == "parent":
						payload.append(cstr(row[col_index[plan["parent_column"]]]))
					elif c == "parenttype":
						payload.append(plan["parent_doctype"])
					elif c == "parentfield":
						payload.append(plan["parent_field"])

				bad_link = None
				for p in plan["pairs"]:
					source = p["constant"] if p["kind"] == "constant" else row[col_index[p["source_column"]]]
					val = coerce(apply_transform(source, p["transform"]), p["field"])
					if plan["validate_links"] and p in link_fields and val:
						key = (p["field"]["options"], cstr(val))
						if key not in link_cache:
							link_cache[key] = bool(
								frappe.db.exists(p["field"]["options"], cstr(val))
							)
						if not link_cache[key]:
							bad_link = f"{p['field']['fieldname']}={val} not found in {p['field']['options']}"
							break
					payload.append(val)

				if bad_link:
					stats["skipped"] += 1
					if len(stats["errors"]) < 100:
						stats["errors"].append({"row": stats["read"], "error": bad_link})
					continue

				values.append(payload)
			except Exception as e:
				stats["skipped"] += 1
				if len(stats["errors"]) < 100:
					stats["errors"].append({"row": stats["read"], "error": str(e)})

		if values:
			try:
				frappe.db.sql(
					f"{verb} INTO `{plan['table']}` ({quoted}) VALUES "
					+ ", ".join([placeholders] * len(values))
					+ suffix,
					[v for row in values for v in row],
				)
				stats["written"] += len(values)
				_track_names(stats, [r[name_idx] for r in values])
			except Exception as e:
				# fall back to row-at-a-time so one bad row cannot lose the batch
				ok_rows, errors = _insert_one_by_one(plan, quoted, placeholders, suffix, verb, values)
				stats["written"] += len(ok_rows)
				stats["skipped"] += len(values) - len(ok_rows)
				_track_names(stats, [r[name_idx] for r in ok_rows])
				for err in errors[: 100 - len(stats["errors"])]:
					stats["errors"].append(err)
				if not ok_rows:
					stats["errors"].append({"row": stats["read"], "error": f"batch failed: {e}"})
			frappe.db.commit()

		if progress:
			progress(stats)
		if limit and stats["written"] >= limit:
			break

	return stats


def _first_error(stats: dict) -> str:
	"""The first error message, for the run log's at-a-glance column."""
	errors = stats.get("errors") or []
	return (errors[0].get("error") or "")[:300] if errors else ""


def _track_names(stats: dict, names: list):
	"""Remember inserted names so the run can be reverted -- up to a ceiling."""
	if not stats["revertible"]:
		return
	if len(stats["written_names"]) + len(names) > MAX_TRACKED_NAMES:
		stats["revertible"] = False
		stats["written_names"] = []
		return
	stats["written_names"].extend(cstr(n) for n in names)


def _insert_one_by_one(plan, quoted, placeholders, suffix, verb, values):
	"""Return (rows that landed, errors) so callers can track names accurately."""
	ok_rows = []
	errors = []
	for i, row in enumerate(values):
		try:
			frappe.db.sql(
				f"{verb} INTO `{plan['table']}` ({quoted}) VALUES {placeholders}{suffix}", row
			)
			ok_rows.append(row)
		except Exception as e:
			errors.append({"row": i, "error": str(e)[:300]})
	return ok_rows, errors


@frappe.whitelist()
def start_import(source: str, mappings, project: str | None = None, stop_on_error: int = 0) -> dict:
	"""Queue the import and return the Migration Run to watch."""
	frappe.only_for("System Manager")
	mappings = frappe.parse_json(mappings) if isinstance(mappings, str) else mappings
	if not mappings:
		frappe.throw(_("Nothing is linked on the canvas yet."))

	run = frappe.new_doc("Migration Run")
	run.source = source
	run.project = project
	run.status = "Queued"
	run.started_on = now_datetime()
	run.stop_on_error = cint(stop_on_error)
	run.mappings_json = json.dumps(mappings, default=str)
	run.insert(ignore_permissions=True)
	frappe.db.commit()

	frappe.enqueue(
		"erp_migrate.api.importer.execute_run",
		queue="long",
		timeout=36000,
		run_name=run.name,
		enqueue_after_commit=True,
	)
	return {"run": run.name}


def claim_run(run_name: str) -> bool:
	"""Atomically take ownership of a Queued run.

	A raw-write import is not idempotent, so a duplicated or retried job must
	never replay one. The conditional UPDATE only succeeds for the first caller;
	everyone else reads back a token that is not theirs and backs off.
	"""
	token = frappe.generate_hash(length=12)
	frappe.db.sql(
		"""
		UPDATE `tabMigration Run`
		SET status = 'Running', run_token = %(token)s
		WHERE name = %(name)s AND status = 'Queued'
		""",
		{"token": token, "name": run_name},
	)
	frappe.db.commit()
	return frappe.db.get_value("Migration Run", run_name, "run_token") == token


@frappe.whitelist()
def retry_run(run_name: str, only_failed: bool = True) -> dict:
	"""Queue a new run containing just the tables that did not finish.

	Each table row stores the exact mapping it used, so a retry needs no canvas
	and no re-mapping -- fix the underlying problem (create the missing Item
	Group, widen a column) and re-run only what broke.
	"""
	frappe.only_for("System Manager")
	source_run = frappe.get_doc("Migration Run", run_name)

	wanted = []
	for t in source_run.tables:
		if only_failed and t.status not in ("Failed", "Partial"):
			continue
		if not t.mapping_json:
			continue
		wanted.append(json.loads(t.mapping_json))

	if not wanted:
		frappe.throw(
			_("Nothing to retry — every table in {0} completed.").format(run_name)
			if only_failed
			else _("This run has no stored mappings to retry.")
		)

	run = frappe.new_doc("Migration Run")
	run.source = source_run.source
	run.project = source_run.project
	run.retry_of = run_name
	run.status = "Queued"
	run.started_on = now_datetime()
	run.stop_on_error = source_run.stop_on_error
	run.mappings_json = json.dumps(wanted, default=str)
	run.insert(ignore_permissions=True)
	frappe.db.commit()

	frappe.enqueue(
		"erp_migrate.api.importer.execute_run",
		queue="long",
		timeout=36000,
		run_name=run.name,
		enqueue_after_commit=True,
	)
	return {"run": run.name, "tables": len(wanted)}


@frappe.whitelist()
def plan_order(source: str, mappings) -> dict:
	"""Just the ordering, without touching any data -- used by the canvas."""
	frappe.only_for("System Manager")
	mappings = frappe.parse_json(mappings) if isinstance(mappings, str) else mappings
	plans = [build_plan(m) for m in mappings]
	graph = build_graph(plans)
	return {
		"order": [
			{
				"index": i,
				"source_table": mappings[i]["source_table"],
				"target_doctype": plans[i]["doctype"],
				"position": pos + 1,
			}
			for pos, i in enumerate(graph["order"])
		],
		"explain": graph["explain"],
		"edges": graph["edges"],
		"cycles": [[plans[i]["doctype"] for i in c] for c in graph["cycles"]],
	}


def execute_run(run_name: str):
	"""Background worker entry point."""
	if not claim_run(run_name):
		frappe.logger("erp_migrate").info(
			f"Migration Run {run_name} is not Queued -- refusing to run it twice"
		)
		return

	run = frappe.get_doc("Migration Run", run_name)
	# a claimed run starts from a clean per-table log
	run.set("tables", [])
	mappings = json.loads(run.mappings_json)
	config = _source_config(run.source)
	started = time.time()
	all_stats = []

	def publish(payload):
		frappe.publish_realtime(
			"erp_migrate_progress",
			payload,
			user=run.owner,
			after_commit=False,
		)

	# Import in dependency order: Item Group before Item, Customer before Sales
	# Invoice, parents before their child tables.
	plans = [build_plan(m) for m in mappings]
	graph = build_graph(plans)
	run.db_set("order_explained", json.dumps(graph["explain"]))
	stop_on_error = bool(run.get("stop_on_error"))

	try:
		with get_connector(config) as conn:
			for position, i in enumerate(graph["order"]):
				mapping = mappings[i]
				plan = plans[i]
				publish(
					{
						"run": run_name,
						"stage": "table_start",
						"index": i,
						"position": position + 1,
						"total": len(mappings),
						"source_table": mapping["source_table"],
						"target_doctype": plan["doctype"],
					}
				)

				def on_progress(stats, _i=i, _m=mapping):
					publish(
						{
							"run": run_name,
							"stage": "progress",
							"index": _i,
							"total": len(mappings),
							"source_table": _m["source_table"],
							"read": stats["read"],
							"written": stats["written"],
							"skipped": stats["skipped"],
						}
					)

				try:
					stats = run_mapping(conn, plan, mapping, run, on_progress)
					stats["status"] = (
						"Failed"
						if stats["written"] == 0 and stats["read"] > 0
						else "Partial"
						if stats["skipped"]
						else "Done"
					)
				except Exception as e:
					# a whole-table failure (bad SQL, source vanished, plan
					# error) is recorded and the run continues -- the other
					# tables are still worth importing, and this one can be
					# retried on its own afterwards
					frappe.db.rollback()
					stats = {
						"source_table": mapping["source_table"],
						"target_doctype": plan["doctype"],
						"write_mode": plan["write_mode"],
						"read": 0,
						"written": 0,
						"skipped": 0,
						"errors": [{"row": None, "error": str(e)[:500], "type": type(e).__name__}],
						"written_names": [],
						"revertible": True,
						"status": "Failed",
						"failure": str(e)[:500],
					}
					publish({"run": run_name, "stage": "table_failed", "index": i, "error": str(e)[:300]})
				all_stats.append(stats)

				row = run.append("tables", {})
				row.source_table = mapping["source_table"]
				row.target_doctype = plan["doctype"]
				row.rows_read = stats["read"]
				row.rows_written = stats["written"]
				row.rows_skipped = stats["skipped"]
				row.errors_json = json.dumps(stats["errors"][:100], default=str)
				row.write_mode = stats.get("write_mode", "raw")
				row.status = stats.get("status", "Done")
				row.failure_reason = stats.get("failure") or _first_error(stats)
				row.mapping_json = json.dumps(mapping, default=str)
				row.revertible = 1 if stats["revertible"] else 0
				row.written_names_json = json.dumps(stats["written_names"]) if stats["revertible"] else "[]"
				run.save(ignore_permissions=True)
				frappe.db.commit()

				if stats.get("status") == "Failed" and stop_on_error:
					publish({"run": run_name, "stage": "halted", "index": i})
					break

				publish(
					{
						"run": run_name,
						"stage": "table_done",
						"index": i,
						# never ship the tracked-name list over the socket
						**{k: v for k, v in stats.items() if k != "written_names"},
					}
				)

		run.reload()
		failed = [s for s in all_stats if s.get("status") == "Failed"]
		partial = [s for s in all_stats if s.get("status") == "Partial"]
		if failed and any(s["written"] for s in all_stats):
			run.status = "Partially Completed"
		elif failed:
			run.status = "Failed"
		elif partial:
			run.status = "Completed with skips"
		else:
			run.status = "Completed"
		run.rows_written = sum(s["written"] for s in all_stats)
		run.rows_skipped = sum(s["skipped"] for s in all_stats)
		run.duration = round(time.time() - started, 2)
		run.finished_on = now_datetime()
		run.save(ignore_permissions=True)
		frappe.db.commit()
		publish({"run": run_name, "stage": "done", "status": run.status, "rows": run.rows_written})

	except Exception as e:
		frappe.db.rollback()
		run.reload()
		run.status = "Failed"
		run.error_log = frappe.get_traceback()
		run.finished_on = now_datetime()
		run.save(ignore_permissions=True)
		frappe.db.commit()
		publish({"run": run_name, "stage": "failed", "error": str(e)})
		raise
