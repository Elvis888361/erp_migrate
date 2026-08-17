"""Base contract every source connector implements.

A connector is a thin, read-only window onto a foreign database. It never writes
to the source. Everything the canvas needs -- databases, tables, columns, row
counts, sample rows and a streaming row iterator -- comes from here.
"""

import re

import frappe
from frappe import _

# Identifiers we are willing to interpolate into SQL. Connectors quote
# identifiers with their own vendor quoting, but we refuse anything that is not
# a plain identifier first so a malicious table name can never reach the server.
SAFE_IDENT = re.compile(r"^[A-Za-z_][A-Za-z0-9_$ .-]*$")

DEFAULT_SAMPLE_LIMIT = 25
DEFAULT_BATCH_SIZE = 2000


class ConnectorError(frappe.ValidationError):
	pass


def assert_ident(value: str, label: str = "identifier") -> str:
	"""Reject identifiers that could break out of vendor quoting."""
	if not value or not SAFE_IDENT.match(value):
		frappe.throw(_("Unsafe {0}: {1}").format(label, value), ConnectorError)
	return value


class BaseConnector:
	#: shown in the UI picker
	label = "Base"
	#: vendor key stored on Migration Source
	key = "base"
	#: default TCP port
	default_port = 0
	#: True when the server exposes several databases we can switch between
	multi_database = True

	def __init__(self, config: dict):
		self.config = config or {}
		self.host = self.config.get("host") or "127.0.0.1"
		self.port = int(self.config.get("port") or self.default_port or 0)
		self.user = self.config.get("username") or ""
		self.password = self.config.get("password") or ""
		self.database = self.config.get("database") or ""
		self.file_path = self.config.get("file_path") or ""
		self._conn = None
		self._conn_db = None

	# ------------------------------------------------------------------ #
	# lifecycle
	# ------------------------------------------------------------------ #
	def connect(self, database: str | None = None):
		raise NotImplementedError

	def close(self):
		if self._conn is not None:
			try:
				self._conn.close()
			except Exception:
				pass
			self._conn = None
			self._conn_db = None

	def __enter__(self):
		return self

	def __exit__(self, *exc):
		self.close()

	# ------------------------------------------------------------------ #
	# introspection -- implemented per vendor
	# ------------------------------------------------------------------ #
	def test(self) -> dict:
		"""Return {ok, version, databases} or raise."""
		raise NotImplementedError

	def list_databases(self) -> list[dict]:
		"""[{name, size_mb, table_count}]"""
		raise NotImplementedError

	def list_tables(self, database: str) -> list[dict]:
		"""[{name, schema, rows, size_mb, kind}]"""
		raise NotImplementedError

	def list_columns(self, database: str, table: str, schema: str | None = None) -> list[dict]:
		"""[{name, type, nullable, pk, default, max_length}]"""
		raise NotImplementedError

	def sample(
		self,
		database: str,
		table: str,
		schema: str | None = None,
		limit: int = DEFAULT_SAMPLE_LIMIT,
	) -> dict:
		"""{columns: [...], rows: [[...]]}"""
		raise NotImplementedError

	def count(self, database: str, table: str, schema: str | None = None, where: str = "") -> int:
		raise NotImplementedError

	def head(
		self,
		database: str,
		table: str,
		columns: list[str],
		schema: str | None = None,
		where: str = "",
		limit: int = DEFAULT_SAMPLE_LIMIT,
	) -> list[list]:
		"""First `limit` rows of specific columns, as a plain list.

		Deliberately separate from `iter_rows`: sampling must not open a
		streaming cursor that the caller then abandons half-read. Postgres
		named cursors need a live transaction, and an abandoned MySQL SSCursor
		drains the whole result set when it closes -- either way, reading 200
		rows out of ten million would be a disaster. This is a plain LIMIT.
		"""
		raise NotImplementedError

	def iter_rows(
		self,
		database: str,
		table: str,
		columns: list[str],
		schema: str | None = None,
		where: str = "",
		batch_size: int = DEFAULT_BATCH_SIZE,
		order_by: str = "",
	):
		"""Yield lists of row-tuples, `batch_size` at a time."""
		raise NotImplementedError

	# ------------------------------------------------------------------ #
	# helpers shared by vendors
	# ------------------------------------------------------------------ #
	def quote(self, ident: str) -> str:
		raise NotImplementedError

	def qualified(self, table: str, schema: str | None = None) -> str:
		assert_ident(table, "table name")
		if schema:
			assert_ident(schema, "schema name")
			return f"{self.quote(schema)}.{self.quote(table)}"
		return self.quote(table)

	def where_clause(self, where: str) -> str:
		"""Append a user-supplied filter.

		This is deliberately raw -- the whole point of the filter box is to let
		you write `state = 'posted' AND date > '2024-01-01'`. It is only ever
		run against the *source* database, which we open read-only, and only by
		users holding the System Manager role.
		"""
		where = (where or "").strip().rstrip(";")
		if not where:
			return ""
		lowered = where.lower()
		for banned in ("insert ", "update ", "delete ", "drop ", "alter ", "truncate ", "grant ", "--"):
			if banned in lowered:
				frappe.throw(_("Filter may not contain `{0}`").format(banned.strip()), ConnectorError)
		return f" WHERE {where}"
