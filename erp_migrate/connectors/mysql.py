"""MySQL / MariaDB source connector (PyMySQL)."""

import frappe
from frappe import _

from .base import (
	DEFAULT_BATCH_SIZE,
	DEFAULT_SAMPLE_LIMIT,
	BaseConnector,
	ConnectorError,
	assert_ident,
)

SYSTEM_SCHEMAS = ("information_schema", "performance_schema", "mysql", "sys")


class MySQLConnector(BaseConnector):
	label = "MySQL / MariaDB"
	key = "mysql"
	default_port = 3306
	multi_database = True

	def _pymysql(self):
		try:
			import pymysql

			return pymysql
		except ImportError:
			frappe.throw(
				_("pymysql is not installed in this bench. Run: ./env/bin/pip install pymysql"),
				ConnectorError,
			)

	def connect(self, database: str | None = None):
		pymysql = self._pymysql()
		db = database or self.database or None
		if self._conn is not None and self._conn_db == db:
			try:
				self._conn.ping(reconnect=True)
				return self._conn
			except Exception:
				self.close()
		self.close()
		try:
			self._conn = pymysql.connect(
				host=self.host,
				port=self.port or 3306,
				user=self.user,
				password=self.password,
				database=db,
				connect_timeout=int(self.config.get("timeout") or 10),
				charset=self.config.get("charset") or "utf8mb4",
				autocommit=True,
				# read-only intent; MySQL has no per-session readonly flag we can
				# rely on across versions, so this is advisory only.
				init_command="SET SESSION TRANSACTION ISOLATION LEVEL READ COMMITTED",
			)
			self._conn_db = db
		except Exception as e:
			frappe.throw(_("MySQL connection failed: {0}").format(e), ConnectorError)
		return self._conn

	def quote(self, ident: str) -> str:
		return "`" + ident.replace("`", "``") + "`"

	# ------------------------------------------------------------------ #
	def test(self) -> dict:
		conn = self.connect()
		with conn.cursor() as cur:
			cur.execute("SELECT VERSION()")
			version = cur.fetchone()[0]
		dbs = self.list_databases()
		return {
			"ok": True,
			"vendor": "MariaDB" if "maria" in version.lower() else "MySQL",
			"version": version,
			"database_count": len(dbs),
			"databases": [d["name"] for d in dbs],
		}

	def list_databases(self) -> list[dict]:
		conn = self.connect()
		out = []
		with conn.cursor() as cur:
			cur.execute(
				"""
				SELECT s.schema_name,
				       COALESCE(SUM(t.data_length + t.index_length), 0),
				       COUNT(t.table_name)
				FROM information_schema.schemata s
				LEFT JOIN information_schema.tables t ON t.table_schema = s.schema_name
				WHERE s.schema_name NOT IN %s
				GROUP BY s.schema_name
				ORDER BY s.schema_name
				""",
				(SYSTEM_SCHEMAS,),
			)
			for name, size, tables in cur.fetchall():
				out.append(
					{
						"name": name,
						"size_mb": round(float(size or 0) / 1048576.0, 2),
						"table_count": int(tables or 0),
					}
				)
		return out

	def list_tables(self, database: str) -> list[dict]:
		conn = self.connect()
		out = []
		with conn.cursor() as cur:
			cur.execute(
				"""
				SELECT table_name, table_rows, (data_length + index_length), table_type
				FROM information_schema.tables
				WHERE table_schema = %s
				ORDER BY table_name
				""",
				(database,),
			)
			for name, rows, size, ttype in cur.fetchall():
				out.append(
					{
						"name": name,
						"schema": database,
						"rows": int(rows or 0),
						"size_mb": round(float(size or 0) / 1048576.0, 2),
						"kind": "view" if ttype == "VIEW" else "table",
						"approx": True,
					}
				)
		return out

	def list_columns(self, database: str, table: str, schema: str | None = None) -> list[dict]:
		conn = self.connect()
		out = []
		with conn.cursor() as cur:
			cur.execute(
				"""
				SELECT column_name, column_type, is_nullable, column_key,
				       column_default, ordinal_position, character_maximum_length
				FROM information_schema.columns
				WHERE table_schema = %s AND table_name = %s
				ORDER BY ordinal_position
				""",
				(schema or database, table),
			)
			for name, ctype, nullable, key, default, pos, maxlen in cur.fetchall():
				out.append(
					{
						"name": name,
						"type": ctype,
						"nullable": nullable == "YES",
						"pk": key == "PRI",
						"default": default,
						"position": pos,
						"max_length": maxlen,
					}
				)
		return out

	def sample(self, database, table, schema=None, limit=DEFAULT_SAMPLE_LIMIT) -> dict:
		conn = self.connect(database)
		rel = self.qualified(table)
		limit = max(1, min(int(limit or DEFAULT_SAMPLE_LIMIT), 500))
		with conn.cursor() as cur:
			cur.execute(f"SELECT * FROM {rel} LIMIT {limit}")
			cols = [d[0] for d in cur.description]
			rows = [list(r) for r in cur.fetchall()]
		return {"columns": cols, "rows": rows}

	def count(self, database, table, schema=None, where="") -> int:
		conn = self.connect(database)
		rel = self.qualified(table)
		with conn.cursor() as cur:
			cur.execute(f"SELECT COUNT(*) FROM {rel}{self.where_clause(where)}")
			return int(cur.fetchone()[0])

	def head(self, database, table, columns, schema=None, where="", limit=DEFAULT_SAMPLE_LIMIT):
		conn = self.connect(database)
		rel = self.qualified(table)
		cols = ", ".join(self.quote(assert_ident(c, "column")) for c in columns)
		limit = max(1, min(int(limit or DEFAULT_SAMPLE_LIMIT), 5000))
		with conn.cursor() as cur:
			cur.execute(f"SELECT {cols} FROM {rel}{self.where_clause(where)} LIMIT {limit}")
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
		import pymysql.cursors

		conn = self.connect(database)
		rel = self.qualified(table)
		cols = ", ".join(self.quote(assert_ident(c, "column")) for c in columns)
		order = ""
		if order_by:
			order = f" ORDER BY {self.quote(assert_ident(order_by, 'column'))}"
		sql = f"SELECT {cols} FROM {rel}{self.where_clause(where)}{order}"
		# SSCursor streams instead of buffering the whole result set client-side
		with conn.cursor(pymysql.cursors.SSCursor) as cur:
			cur.execute(sql)
			while True:
				rows = cur.fetchmany(batch_size)
				if not rows:
					break
				yield [list(r) for r in rows]
