"""SQLite source connector.

Serves two jobs:
  1. a directly uploaded .sqlite / .db file, and
  2. the scratch database we build when a .sql dump is ingested
     (see erp_migrate.dump.loader).

A SQLite file is a single database, so `list_databases` reports exactly one
entry named after the file.
"""

import os
import sqlite3

import frappe
from frappe import _

from .base import (
	DEFAULT_BATCH_SIZE,
	DEFAULT_SAMPLE_LIMIT,
	BaseConnector,
	ConnectorError,
	assert_ident,
)


class SQLiteConnector(BaseConnector):
	label = "SQLite / uploaded dump"
	key = "sqlite"
	default_port = 0
	multi_database = False

	def resolve_path(self) -> str:
		path = self.file_path
		if not path:
			frappe.throw(_("No database file is attached to this source."), ConnectorError)
		if path.startswith("/files/") or path.startswith("/private/files/"):
			path = frappe.get_site_path(path.lstrip("/") if path.startswith("/private") else "public" + path)
		if not os.path.exists(path):
			frappe.throw(_("Database file not found: {0}").format(path), ConnectorError)
		return path

	def connect(self, database: str | None = None):
		if self._conn is not None:
			return self._conn
		path = self.resolve_path()
		try:
			# read-only URI so we can never corrupt the user's upload
			self._conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=15)
			self._conn.text_factory = lambda b: b.decode("utf-8", errors="replace")
			self._conn_db = database or os.path.basename(path)
		except Exception as e:
			frappe.throw(_("SQLite open failed: {0}").format(e), ConnectorError)
		return self._conn

	def quote(self, ident: str) -> str:
		return '"' + ident.replace('"', '""') + '"'

	# ------------------------------------------------------------------ #
	def test(self) -> dict:
		conn = self.connect()
		cur = conn.execute("SELECT sqlite_version()")
		version = cur.fetchone()[0]
		dbs = self.list_databases()
		return {
			"ok": True,
			"vendor": "SQLite",
			"version": version,
			"database_count": len(dbs),
			"databases": [d["name"] for d in dbs],
		}

	def list_databases(self) -> list[dict]:
		path = self.resolve_path()
		name = self.config.get("logical_name") or os.path.splitext(os.path.basename(path))[0]
		conn = self.connect()
		count = conn.execute(
			"SELECT COUNT(*) FROM sqlite_master WHERE type IN ('table','view')"
			" AND name NOT LIKE 'sqlite_%' AND name NOT LIKE '\\_erp\\_migrate\\_%' ESCAPE '\\'"
		).fetchone()[0]
		return [
			{
				"name": name,
				"size_mb": round(os.path.getsize(path) / 1048576.0, 2),
				"table_count": int(count),
			}
		]

	def list_tables(self, database: str) -> list[dict]:
		conn = self.connect()
		out = []
		rows = conn.execute(
			"""
			SELECT name, type FROM sqlite_master
			WHERE type IN ('table','view')
			  AND name NOT LIKE 'sqlite_%'
			  AND name NOT LIKE '\\_erp\\_migrate\\_%' ESCAPE '\\'
			ORDER BY name
			"""
		).fetchall()
		for name, kind in rows:
			try:
				n = conn.execute(f"SELECT COUNT(*) FROM {self.quote(name)}").fetchone()[0]
			except Exception:
				n = 0
			out.append(
				{
					"name": name,
					"schema": None,
					"rows": int(n),
					"size_mb": 0.0,
					"kind": kind,
					"approx": False,  # SQLite counts are exact and cheap enough
				}
			)
		return out

	def list_columns(self, database: str, table: str, schema: str | None = None) -> list[dict]:
		conn = self.connect()
		assert_ident(table, "table name")
		# When this file was built from a .sql dump we kept the original vendor
		# types in a sidecar, so the canvas can show `numeric(10,2)` rather than
		# SQLite's flattened REAL affinity.
		vendor = self._vendor_types().get(table, {})
		out = []
		for cid, name, ctype, notnull, default, pk in conn.execute(
			f"PRAGMA table_info({self.quote(table)})"
		).fetchall():
			out.append(
				{
					"name": name,
					"type": vendor.get(name) or ctype or "TEXT",
					"storage_type": ctype or "TEXT",
					"nullable": not notnull,
					"pk": bool(pk),
					"default": default,
					"position": cid + 1,
				}
			)
		return out

	def _vendor_types(self) -> dict[str, dict[str, str]]:
		if getattr(self, "_vendor_cache", None) is None:
			from erp_migrate.dump.loader import read_vendor_types

			self._vendor_cache = read_vendor_types(self.resolve_path())
		return self._vendor_cache

	def sample(self, database, table, schema=None, limit=DEFAULT_SAMPLE_LIMIT) -> dict:
		conn = self.connect()
		rel = self.qualified(table)
		limit = max(1, min(int(limit or DEFAULT_SAMPLE_LIMIT), 500))
		cur = conn.execute(f"SELECT * FROM {rel} LIMIT {limit}")
		cols = [d[0] for d in cur.description]
		rows = [list(r) for r in cur.fetchall()]
		return {"columns": cols, "rows": rows}

	def count(self, database, table, schema=None, where="") -> int:
		conn = self.connect()
		rel = self.qualified(table)
		return int(conn.execute(f"SELECT COUNT(*) FROM {rel}{self.where_clause(where)}").fetchone()[0])

	def head(self, database, table, columns, schema=None, where="", limit=DEFAULT_SAMPLE_LIMIT):
		conn = self.connect()
		rel = self.qualified(table)
		cols = ", ".join(self.quote(assert_ident(c, "column")) for c in columns)
		limit = max(1, min(int(limit or DEFAULT_SAMPLE_LIMIT), 5000))
		cur = conn.execute(f"SELECT {cols} FROM {rel}{self.where_clause(where)} LIMIT {limit}")
		return [list(r) for r in cur.fetchall()]

	def iter_rows(
		self,
		database,
		table,
		columns,
		schema=None,
		where="",
		batch_size=DEFAULT_BATCH_SIZE,
		order_by="",
	):
		conn = self.connect()
		rel = self.qualified(table)
		cols = ", ".join(self.quote(assert_ident(c, "column")) for c in columns)
		order = ""
		if order_by:
			order = f" ORDER BY {self.quote(assert_ident(order_by, 'column'))}"
		cur = conn.execute(f"SELECT {cols} FROM {rel}{self.where_clause(where)}{order}")
		while True:
			rows = cur.fetchmany(batch_size)
			if not rows:
				break
			yield [list(r) for r in rows]
