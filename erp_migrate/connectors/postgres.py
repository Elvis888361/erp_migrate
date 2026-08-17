"""PostgreSQL source connector (psycopg2)."""

import frappe
from frappe import _

from .base import (
	DEFAULT_BATCH_SIZE,
	DEFAULT_SAMPLE_LIMIT,
	BaseConnector,
	ConnectorError,
	assert_ident,
)

SYSTEM_SCHEMAS = ("pg_catalog", "information_schema", "pg_toast")


class PostgresConnector(BaseConnector):
	label = "PostgreSQL"
	key = "postgres"
	default_port = 5432
	multi_database = True

	def _psycopg2(self):
		try:
			import psycopg2
			import psycopg2.extras  # noqa: F401

			return psycopg2
		except ImportError:
			frappe.throw(
				_("psycopg2 is not installed in this bench. Run: ./env/bin/pip install psycopg2-binary"),
				ConnectorError,
			)

	def connect(self, database: str | None = None):
		psycopg2 = self._psycopg2()
		db = database or self.database or "postgres"
		if self._conn is not None and self._conn_db == db:
			return self._conn
		self.close()
		# Hosted Postgres (Supabase, Neon, RDS, Cloud SQL) refuses plaintext, so
		# TLS is required rather than optional there.
		sslmode = self.config.get("sslmode") or ("require" if self.config.get("use_ssl") else None)
		try:
			self._conn = psycopg2.connect(
				host=self.host,
				port=self.port or 5432,
				user=self.user,
				password=self.password,
				dbname=db,
				connect_timeout=int(self.config.get("timeout") or 10),
				# belt and braces: we never intend to write to a source
				options="-c default_transaction_read_only=on",
				**({"sslmode": sslmode} if sslmode else {}),
			)
			# NOT autocommit: server-side (named) cursors, which iter_rows uses to
			# stream large tables, only work inside a transaction. The session is
			# read-only, so every operation ends with a rollback to release it
			# rather than leaving the connection idle-in-transaction.
			self._conn.set_session(readonly=True, autocommit=False)
			self._conn_db = db
		except Exception as e:
			frappe.throw(_("PostgreSQL connection failed: {0}{1}").format(e, self._diagnose(e)), ConnectorError)
		return self._conn

	def _diagnose(self, error: Exception) -> str:
		"""Turn a vendor error into the thing the user should actually change."""
		text = str(error).lower()
		host = (self.host or "").lower()
		hints = []

		if "pooler.supabase.com" in host:
			if "password authentication failed" in text and "." not in (self.user or ""):
				hints.append(
					_(
						"The Supabase pooler identifies your project from the username, so it must be "
						"`postgres.<project-ref>` — a bare `postgres` always fails here. The project ref "
						"is in Settings → General → Project ID."
					)
				)
			if "tenant" in text and "not found" in text:
				hints.append(
					_(
						"That pooler cluster does not host this project. Copy the exact host from "
						"Dashboard → Connect → Session pooler (aws-0 and aws-1 are different clusters)."
					)
				)
		elif ".supabase.co" in host and "timeout" in text:
			hints.append(
				_(
					"The direct Supabase host is IPv6-only. If this machine has no IPv6 route, "
					"use the session pooler host instead."
				)
			)

		if "no pg_hba.conf entry" in text and "ssl" in text:
			hints.append(_("The server requires TLS — tick `Use SSL / TLS` on this source."))

		return ("\n\n" + "\n\n".join(hints)) if hints else ""

	def quote(self, ident: str) -> str:
		return '"' + ident.replace('"', '""') + '"'

	def _release(self):
		"""End the read-only transaction opened by the last statement."""
		try:
			if self._conn is not None and not self._conn.closed:
				self._conn.rollback()
		except Exception:
			pass

	# ------------------------------------------------------------------ #
	def test(self) -> dict:
		conn = self.connect()
		with conn.cursor() as cur:
			cur.execute("SELECT version()")
			version = cur.fetchone()[0]
		self._release()
		dbs = self.list_databases()
		return {
			"ok": True,
			"vendor": "PostgreSQL",
			"version": version.split(" on ")[0],
			"database_count": len(dbs),
			"databases": [d["name"] for d in dbs],
		}

	def list_databases(self) -> list[dict]:
		conn = self.connect()
		out = []
		with conn.cursor() as cur:
			cur.execute(
				"""
				SELECT datname, pg_database_size(datname)
				FROM pg_database
				WHERE datistemplate = false AND datallowconn = true
				ORDER BY datname
				"""
			)
			for name, size in cur.fetchall():
				out.append(
					{
						"name": name,
						"size_mb": round((size or 0) / 1048576.0, 2),
						"table_count": None,  # filled lazily -- needs a per-db connection
					}
				)
		self._release()
		return out

	def list_tables(self, database: str) -> list[dict]:
		conn = self.connect(database)
		out = []
		with conn.cursor() as cur:
			cur.execute(
				"""
				SELECT
					c.relname,
					n.nspname,
					c.reltuples::bigint AS approx_rows,
					pg_total_relation_size(c.oid) AS bytes,
					CASE c.relkind WHEN 'r' THEN 'table' WHEN 'p' THEN 'table' ELSE 'view' END
				FROM pg_class c
				JOIN pg_namespace n ON n.oid = c.relnamespace
				WHERE c.relkind IN ('r', 'p', 'v', 'm')
				  AND n.nspname NOT IN %s
				ORDER BY n.nspname, c.relname
				""",
				(SYSTEM_SCHEMAS,),
			)
			for name, schema, rows, size, kind in cur.fetchall():
				# reltuples is -1 on a table that has never been ANALYZEd (and on
				# a freshly restored database that is most of them). Report it as
				# unknown rather than claiming zero rows.
				known = rows is not None and rows >= 0
				out.append(
					{
						"name": name,
						"schema": schema,
						"rows": int(rows) if known else None,
						"size_mb": round((size or 0) / 1048576.0, 2),
						"kind": kind,
						"approx": True,
					}
				)
		self._release()
		return out

	def list_columns(self, database: str, table: str, schema: str | None = None) -> list[dict]:
		conn = self.connect(database)
		schema = schema or "public"
		assert_ident(table, "table name")
		assert_ident(schema, "schema name")
		out = []
		with conn.cursor() as cur:
			cur.execute(
				"""
				SELECT
					a.attname,
					format_type(a.atttypid, a.atttypmod),
					NOT a.attnotnull,
					COALESCE(i.indisprimary, false),
					pg_get_expr(d.adbin, d.adrelid),
					a.attnum
				FROM pg_attribute a
				JOIN pg_class c ON c.oid = a.attrelid
				JOIN pg_namespace n ON n.oid = c.relnamespace
				LEFT JOIN pg_attrdef d ON d.adrelid = c.oid AND d.adnum = a.attnum
				LEFT JOIN pg_index i ON i.indrelid = c.oid AND a.attnum = ANY(i.indkey) AND i.indisprimary
				WHERE n.nspname = %s AND c.relname = %s AND a.attnum > 0 AND NOT a.attisdropped
				ORDER BY a.attnum
				""",
				(schema, table),
			)
			for name, dtype, nullable, pk, default, pos in cur.fetchall():
				out.append(
					{
						"name": name,
						"type": dtype,
						"nullable": bool(nullable),
						"pk": bool(pk),
						"default": default,
						"position": pos,
					}
				)
		self._release()
		return out

	def sample(self, database, table, schema=None, limit=DEFAULT_SAMPLE_LIMIT) -> dict:
		conn = self.connect(database)
		rel = self.qualified(table, schema or "public")
		limit = max(1, min(int(limit or DEFAULT_SAMPLE_LIMIT), 500))
		with conn.cursor() as cur:
			cur.execute(f"SELECT * FROM {rel} LIMIT {limit}")
			cols = [d[0] for d in cur.description]
			rows = [list(r) for r in cur.fetchall()]
		self._release()
		return {"columns": cols, "rows": rows}

	def count(self, database, table, schema=None, where="") -> int:
		conn = self.connect(database)
		rel = self.qualified(table, schema or "public")
		with conn.cursor() as cur:
			cur.execute(f"SELECT COUNT(*) FROM {rel}{self.where_clause(where)}")
			total = int(cur.fetchone()[0])
		self._release()
		return total

	def head(self, database, table, columns, schema=None, where="", limit=DEFAULT_SAMPLE_LIMIT):
		conn = self.connect(database)
		rel = self.qualified(table, schema or "public")
		cols = ", ".join(self.quote(assert_ident(c, "column")) for c in columns)
		limit = max(1, min(int(limit or DEFAULT_SAMPLE_LIMIT), 5000))
		with conn.cursor() as cur:
			cur.execute(f"SELECT {cols} FROM {rel}{self.where_clause(where)} LIMIT {limit}")
			rows = [list(r) for r in cur.fetchall()]
		self._release()
		return rows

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
		conn = self.connect(database)
		rel = self.qualified(table, schema or "public")
		cols = ", ".join(self.quote(assert_ident(c, "column")) for c in columns)
		order = ""
		if order_by:
			order = f" ORDER BY {self.quote(assert_ident(order_by, 'column'))}"
		sql = f"SELECT {cols} FROM {rel}{self.where_clause(where)}{order}"
		# server-side cursor keeps a 10M row table off the heap
		name = f"erp_migrate_{frappe.generate_hash(length=8)}"
		try:
			with conn.cursor(name=name) as cur:
				cur.itersize = batch_size
				cur.execute(sql)
				while True:
					rows = cur.fetchmany(batch_size)
					if not rows:
						break
					yield [list(r) for r in rows]
		finally:
			# runs on normal exhaustion and on GeneratorExit if a caller walks
			# away early, so the transaction is never left hanging
			self._release()
