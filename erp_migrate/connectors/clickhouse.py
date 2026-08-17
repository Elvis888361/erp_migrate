"""ClickHouse source connector, over the HTTP interface.

Deliberately uses HTTP + `requests` rather than clickhouse-driver so the app
gains no new dependency -- `requests` is already in every bench. The HTTP port
is 8123 (8443 with TLS), not the native 9000 port.

Reads use FORMAT JSONCompact, which returns column metadata and rows together
and keeps large integers intact as strings.
"""

import json

import frappe
from frappe import _

from .base import (
	DEFAULT_BATCH_SIZE,
	DEFAULT_SAMPLE_LIMIT,
	BaseConnector,
	ConnectorError,
	assert_ident,
)

SYSTEM_DBS = ("system", "INFORMATION_SCHEMA", "information_schema")


class ClickHouseConnector(BaseConnector):
	label = "ClickHouse"
	key = "clickhouse"
	default_port = 8123
	multi_database = True

	def connect(self, database: str | None = None):
		# HTTP is stateless; "connecting" is just holding a session
		if self._conn is None:
			import requests

			self._conn = requests.Session()
			if self.user:
				self._conn.auth = (self.user, self.password or "")
		return self._conn

	def _base_url(self) -> str:
		scheme = "https" if self.config.get("use_ssl") else "http"
		return f"{scheme}://{self.host}:{self.port or 8123}/"

	def _query(self, sql: str, database: str | None = None) -> dict:
		"""Run a read query and return the parsed JSONCompact body."""
		session = self.connect()
		params = {
			"query": f"{sql} FORMAT JSONCompact",
			# defence in depth: this user should not be able to mutate anything
			"readonly": "1",
			"max_execution_time": str(int(self.config.get("timeout") or 30)),
		}
		if database:
			params["database"] = database
		try:
			resp = session.post(
				self._base_url(), params=params, timeout=int(self.config.get("timeout") or 30) + 5
			)
		except Exception as e:
			frappe.throw(_("ClickHouse request failed: {0}").format(e), ConnectorError)

		if resp.status_code != 200:
			frappe.throw(
				_("ClickHouse error {0}: {1}").format(resp.status_code, resp.text[:400]),
				ConnectorError,
			)
		if not resp.text.strip():
			return {"meta": [], "data": []}
		try:
			return json.loads(resp.text)
		except json.JSONDecodeError:
			frappe.throw(_("Unexpected ClickHouse response: {0}").format(resp.text[:200]), ConnectorError)

	def quote(self, ident: str) -> str:
		return "`" + ident.replace("`", "\\`") + "`"

	def close(self):
		if self._conn is not None:
			try:
				self._conn.close()
			except Exception:
				pass
			self._conn = None

	# ------------------------------------------------------------------ #
	def test(self) -> dict:
		version = self._query("SELECT version()")["data"][0][0]
		dbs = self.list_databases()
		return {
			"ok": True,
			"vendor": "ClickHouse",
			"version": version,
			"database_count": len(dbs),
			"databases": [d["name"] for d in dbs],
		}

	def list_databases(self) -> list[dict]:
		rows = self._query(
			"SELECT name FROM system.databases WHERE name NOT IN "
			"('system','INFORMATION_SCHEMA','information_schema')"
		)["data"]
		sizes = {}
		try:
			for db, total in self._query(
				"SELECT database, sum(bytes_on_disk) FROM system.parts "
				"WHERE active GROUP BY database"
			)["data"]:
				sizes[db] = float(total or 0)
		except Exception:
			pass
		return [
			{
				"name": r[0],
				"size_mb": round(sizes.get(r[0], 0) / 1048576.0, 2),
				"table_count": None,
			}
			for r in sorted(rows)
		]

	def list_tables(self, database: str) -> list[dict]:
		rows = self._query(
			f"SELECT name, engine, total_rows, total_bytes FROM system.tables "
			f"WHERE database = {_lit(database)} ORDER BY name"
		)["data"]
		out = []
		for name, engine, total_rows, total_bytes in rows:
			out.append(
				{
					"name": name,
					"schema": database,
					"rows": int(total_rows) if total_rows is not None else None,
					"size_mb": round(float(total_bytes or 0) / 1048576.0, 2),
					"kind": "view" if "View" in (engine or "") else "table",
					"approx": True,
				}
			)
		return out

	def list_columns(self, database: str, table: str, schema: str | None = None) -> list[dict]:
		rows = self._query(
			f"SELECT name, type, position, default_expression, is_in_primary_key "
			f"FROM system.columns WHERE database = {_lit(database)} AND table = {_lit(table)} "
			f"ORDER BY position"
		)["data"]
		out = []
		for name, ctype, position, default, in_pk in rows:
			out.append(
				{
					"name": name,
					"type": ctype,
					# ClickHouse encodes nullability in the type itself
					"nullable": str(ctype).startswith("Nullable("),
					"pk": str(in_pk) in ("1", "true", "True"),
					"default": default or None,
					"position": int(position),
				}
			)
		return out

	def sample(self, database, table, schema=None, limit=DEFAULT_SAMPLE_LIMIT) -> dict:
		limit = max(1, min(int(limit or DEFAULT_SAMPLE_LIMIT), 500))
		result = self._query(f"SELECT * FROM {self.qualified(table, database)} LIMIT {limit}")
		return {
			"columns": [c["name"] for c in result.get("meta", [])],
			"rows": [list(r) for r in result.get("data", [])],
		}

	def count(self, database, table, schema=None, where="") -> int:
		sql = f"SELECT count() FROM {self.qualified(table, database)}{self.where_clause(where)}"
		return int(self._query(sql)["data"][0][0])

	def head(self, database, table, columns, schema=None, where="", limit=DEFAULT_SAMPLE_LIMIT):
		cols = ", ".join(self.quote(assert_ident(c, "column")) for c in columns)
		limit = max(1, min(int(limit or DEFAULT_SAMPLE_LIMIT), 5000))
		sql = (
			f"SELECT {cols} FROM {self.qualified(table, database)}"
			f"{self.where_clause(where)} LIMIT {limit}"
		)
		return [list(r) for r in self._query(sql).get("data", [])]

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
		"""Page with LIMIT/OFFSET.

		ClickHouse streams happily over HTTP, but paging keeps memory flat on
		both ends and lets a failure resume at a known offset. An ORDER BY is
		applied when given so paging is stable.
		"""
		cols = ", ".join(self.quote(assert_ident(c, "column")) for c in columns)
		order = f" ORDER BY {self.quote(assert_ident(order_by, 'column'))}" if order_by else ""
		offset = 0
		while True:
			sql = (
				f"SELECT {cols} FROM {self.qualified(table, database)}"
				f"{self.where_clause(where)}{order} LIMIT {batch_size} OFFSET {offset}"
			)
			rows = self._query(sql).get("data", [])
			if not rows:
				break
			yield [list(r) for r in rows]
			if len(rows) < batch_size:
				break
			offset += batch_size

	def qualified(self, table: str, schema: str | None = None) -> str:
		assert_ident(table, "table name")
		if schema:
			assert_ident(schema, "database name")
			return f"{self.quote(schema)}.{self.quote(table)}"
		return self.quote(table)


def _lit(value: str) -> str:
	"""A single-quoted ClickHouse string literal."""
	return "'" + str(value).replace("\\", "\\\\").replace("'", "\\'") + "'"
