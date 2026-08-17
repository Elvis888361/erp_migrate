"""Everything the left-hand (source) side of the canvas calls."""

import os

import frappe
from frappe import _
from frappe.utils import cint

from ..connectors import get_connector, vendor_options
from .match import profile_values


def _guard():
	frappe.only_for("System Manager")


def _config(source: str) -> dict:
	return frappe.get_doc("Migration Source", source).get_config()


@frappe.whitelist()
def vendors() -> list[dict]:
	_guard()
	return vendor_options()


@frappe.whitelist()
def test_source(source: str) -> dict:
	_guard()
	doc = frappe.get_doc("Migration Source", source)
	result = doc.run_test()
	return result


@frappe.whitelist()
def list_databases(source: str) -> list[dict]:
	_guard()
	with get_connector(_config(source)) as conn:
		return conn.list_databases()


@frappe.whitelist()
def list_tables(source: str, database: str) -> list[dict]:
	_guard()
	with get_connector(_config(source)) as conn:
		return conn.list_tables(database)


@frappe.whitelist()
def list_columns(source: str, database: str, table: str, schema: str | None = None) -> list[dict]:
	_guard()
	with get_connector(_config(source)) as conn:
		return conn.list_columns(database, table, schema)


@frappe.whitelist()
def preview(
	source: str, database: str, table: str, schema: str | None = None, limit: int = 25
) -> dict:
	_guard()
	with get_connector(_config(source)) as conn:
		data = conn.sample(database, table, schema, cint(limit) or 25)
		try:
			data["total_rows"] = conn.count(database, table, schema)
		except Exception:
			data["total_rows"] = None
	return data


@frappe.whitelist()
def table_count(source: str, database: str, table: str, schema: str | None = None) -> dict:
	"""Exact COUNT(*) for one table.

	The table list uses the planner's approximate counts because an exact count
	across hundreds of tables would be far too slow -- but once a table is on
	the canvas it is worth one real count so you know what you are importing.
	"""
	_guard()
	with get_connector(_config(source)) as conn:
		return {"table": table, "rows": conn.count(database, table, schema)}


@frappe.whitelist()
def profile_table(
	source: str, database: str, table: str, schema: str | None = None, sample: int = 200
) -> dict:
	"""Columns plus a value profile per column -- feeds the auto-matcher."""
	_guard()
	with get_connector(_config(source)) as conn:
		columns = conn.list_columns(database, table, schema)
		names = [c["name"] for c in columns]
		rows = []
		if names:
			# a plain LIMIT, not a streaming cursor -- see BaseConnector.head
			rows = conn.head(database, table, names, schema, limit=cint(sample) or 200)
		try:
			total = conn.count(database, table, schema)
		except Exception:
			total = None

	samples = {name: [r[i] for r in rows] for i, name in enumerate(names)}
	for c in columns:
		c["profile"] = profile_values(samples.get(c["name"], []))
	return {
		"table": table,
		"schema": schema,
		"database": database,
		"total_rows": total,
		"sampled": len(rows),
		"columns": columns,
		"samples": {k: [_jsonable(v) for v in vals[:8]] for k, vals in samples.items()},
	}


def _jsonable(value):
	if isinstance(value, bytes):
		return value.decode("utf-8", errors="replace")[:200]
	if value is None or isinstance(value, (str, int, float, bool)):
		return value
	return str(value)


# --------------------------------------------------------------------------- #
# dump ingestion
# --------------------------------------------------------------------------- #


@frappe.whitelist()
def ingest_dump(source: str) -> dict:
	"""Queue translation of an uploaded .sql dump into a scratch SQLite file."""
	_guard()
	doc = frappe.get_doc("Migration Source", source)
	if not doc.dump_file:
		frappe.throw(_("Attach a dump file first."))
	doc.db_set("ingest_status", "Queued")
	frappe.enqueue(
		"erp_migrate.api.source.run_ingest",
		queue="long",
		timeout=18000,
		source=source,
		enqueue_after_commit=True,
	)
	return {"queued": True}


def run_ingest(source: str):
	from ..dump import DumpLoader

	doc = frappe.get_doc("Migration Source", source)
	doc.db_set("ingest_status", "Running")
	frappe.db.commit()

	dump_path = doc.dump_file_path()
	scratch_dir = frappe.get_site_path("private", "files", "erp_migrate")
	os.makedirs(scratch_dir, exist_ok=True)
	out_path = os.path.join(scratch_dir, f"{frappe.scrub(source)}.sqlite")

	def progress(**kw):
		frappe.publish_realtime(
			"erp_migrate_ingest", {"source": source, **kw}, user=doc.owner, after_commit=False
		)

	try:
		if dump_path.endswith((".sqlite", ".db", ".sqlite3")):
			# already a SQLite file -- just point at it
			doc.db_set("scratch_path", dump_path)
			stats = {"tables": None, "rows": None, "note": "used the uploaded SQLite file directly"}
		else:
			stats = DumpLoader(dump_path, out_path, progress=progress).load()
			doc.db_set("scratch_path", out_path)
		doc.db_set("ingest_status", "Ready")
		doc.db_set("ingest_log", frappe.as_json(stats))
		frappe.db.commit()
		progress(percent=100.0, done=True, **{k: v for k, v in stats.items() if k != "per_table"})
	except Exception as e:
		doc.db_set("ingest_status", "Failed")
		doc.db_set("ingest_log", frappe.get_traceback())
		frappe.db.commit()
		progress(percent=0, failed=True, error=str(e))
		raise
