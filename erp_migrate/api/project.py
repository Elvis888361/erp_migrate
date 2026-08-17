"""Canvas persistence: node positions, wires and per-link field mappings."""

import json

import frappe
from frappe import _
from frappe.utils import now_datetime


def _guard():
	frappe.only_for("System Manager")


@frappe.whitelist()
def list_projects() -> list[dict]:
	_guard()
	return frappe.get_all(
		"Migration Project",
		fields=["name", "project_name", "source", "modified", "link_count"],
		order_by="modified desc",
		limit_page_length=50,
	)


@frappe.whitelist()
def load_project(name: str) -> dict:
	_guard()
	doc = frappe.get_doc("Migration Project", name)
	return {
		"name": doc.name,
		"project_name": doc.project_name,
		"source": doc.source,
		"canvas": json.loads(doc.canvas_json or "{}"),
		"modified": str(doc.modified),
	}


@frappe.whitelist()
def save_project(name: str | None, project_name: str, source: str, canvas) -> dict:
	_guard()
	canvas = frappe.parse_json(canvas) if isinstance(canvas, str) else canvas
	links = [n for n in canvas.get("links", [])]

	if name and frappe.db.exists("Migration Project", name):
		doc = frappe.get_doc("Migration Project", name)
	else:
		doc = frappe.new_doc("Migration Project")

	doc.project_name = project_name or "Untitled migration"
	doc.source = source
	doc.canvas_json = json.dumps(canvas, default=str)
	doc.link_count = len(links)
	doc.last_edited = now_datetime()
	doc.save(ignore_permissions=True)
	frappe.db.commit()
	return {"name": doc.name, "modified": str(doc.modified)}


@frappe.whitelist()
def delete_project(name: str) -> dict:
	_guard()
	frappe.delete_doc("Migration Project", name, ignore_permissions=True)
	frappe.db.commit()
	return {"deleted": name}


@frappe.whitelist()
def list_sources() -> list[dict]:
	_guard()
	return frappe.get_all(
		"Migration Source",
		fields=[
			"name",
			"source_name",
			"source_type",
			"host",
			"port",
			"database_name",
			"ingest_status",
			"last_tested_on",
			"connection_ok",
		],
		order_by="modified desc",
		limit_page_length=100,
	)


@frappe.whitelist()
def recent_runs(limit: int = 10) -> list[dict]:
	_guard()
	return frappe.get_all(
		"Migration Run",
		fields=[
			"name",
			"source",
			"project",
			"status",
			"rows_written",
			"rows_skipped",
			"duration",
			"started_on",
		],
		order_by="creation desc",
		limit_page_length=int(limit),
	)


@frappe.whitelist()
def run_detail(name: str) -> dict:
	_guard()
	doc = frappe.get_doc("Migration Run", name)
	return {
		"name": doc.name,
		"status": doc.status,
		"source": doc.source,
		"rows_written": doc.rows_written,
		"rows_skipped": doc.rows_skipped,
		"duration": doc.duration,
		"error_log": doc.error_log,
		"tables": [
			{
				"source_table": t.source_table,
				"target_doctype": t.target_doctype,
				"rows_read": t.rows_read,
				"rows_written": t.rows_written,
				"rows_skipped": t.rows_skipped,
				"errors": json.loads(t.errors_json or "[]"),
			}
			for t in doc.tables
		],
	}


@frappe.whitelist()
def undo_run(name: str) -> dict:
	"""Delete every row a run wrote.

	Raw writes cannot be rolled back by the framework, so each run records the
	names it inserted per table and this removes exactly those.
	"""
	_guard()
	doc = frappe.get_doc("Migration Run", name)
	if doc.status == "Reverted":
		frappe.throw(_("This run was already reverted."))

	deleted = 0
	failed = []
	for t in doc.tables:
		names = json.loads(t.written_names_json or "[]")
		if not names:
			continue

		if (t.write_mode or "raw") == "orm":
			# ORM-created documents may own child rows, comments, versions and
			# ledger entries, so they have to go back out through delete_doc --
			# a raw DELETE would leave all of that orphaned.
			for name in names:
				try:
					if frappe.db.exists(t.target_doctype, name):
						frappe.delete_doc(
							t.target_doctype, name, force=True, ignore_permissions=True, delete_permanently=True
						)
						deleted += 1
				except Exception as e:
					failed.append({"name": name, "error": str(e)[:200]})
			frappe.db.commit()
			continue

		table = f"tab{t.target_doctype}"
		for chunk in (names[i : i + 500] for i in range(0, len(names), 500)):
			frappe.db.sql(
				f"DELETE FROM `{table}` WHERE name IN %(names)s", {"names": chunk}
			)
			deleted += len(chunk)
	frappe.db.commit()

	doc.db_set("status", "Reverted")
	return {"deleted": deleted, "failed": failed[:50], "failed_count": len(failed)}
