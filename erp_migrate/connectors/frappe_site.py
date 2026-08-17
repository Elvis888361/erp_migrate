"""Another Frappe / ERPNext site as a source.

Two ways in, because the right one depends on where the old site lives:

**frappe_db** -- straight at its MariaDB. Fast, complete, and it can stream
millions of rows. Tables are presented as DocType names rather than `tabSales
Invoice`, so the canvas shows `Sales Invoice -> Sales Invoice`.

**frappe_api** -- over the REST API with an api_key:api_secret token. Slower and
paginated, but it is the only option for Frappe Cloud and other managed hosts
that do not expose the database port.
"""

import json

import frappe
from frappe import _

from .base import (
	DEFAULT_BATCH_SIZE,
	DEFAULT_SAMPLE_LIMIT,
	BaseConnector,
	ConnectorError,
)
from .mysql import MySQLConnector

# Framework tables that are never worth migrating.
NOISE_DOCTYPES = {
	"Version",
	"Access Log",
	"Activity Log",
	"Error Log",
	"Error Snapshot",
	"Scheduled Job Log",
	"Route History",
	"View Log",
	"Session Default",
	"Energy Point Log",
	"Notification Log",
	"Document Follow",
	"Prepared Report",
	"Data Import Log",
	"Webhook Request Log",
	"Console Log",
}


class FrappeDBConnector(MySQLConnector):
	"""A Frappe site read through its own MariaDB."""

	label = "ERPNext / Frappe site (database)"
	key = "frappe_db"
	default_port = 3306
	multi_database = True

	def list_tables(self, database: str) -> list[dict]:
		"""Only `tab*` tables, presented under their DocType names."""
		tables = super().list_tables(database)
		out = []
		for t in tables:
			if not t["name"].startswith("tab"):
				continue
			doctype = t["name"][3:]
			if doctype in NOISE_DOCTYPES:
				continue
			t["name"] = doctype
			t["physical_table"] = f"tab{doctype}"
			t["kind"] = "doctype"
			out.append(t)
		return out

	# every read below re-attaches the `tab` prefix before touching the server
	def _physical(self, table: str) -> str:
		return table if table.startswith("tab") else f"tab{table}"

	def list_columns(self, database, table, schema=None):
		return super().list_columns(database, self._physical(table), schema)

	def sample(self, database, table, schema=None, limit=DEFAULT_SAMPLE_LIMIT):
		return super().sample(database, self._physical(table), schema, limit)

	def count(self, database, table, schema=None, where=""):
		return super().count(database, self._physical(table), schema, where)

	def head(self, database, table, columns, schema=None, where="", limit=DEFAULT_SAMPLE_LIMIT):
		return super().head(database, self._physical(table), columns, schema, where, limit)

	def iter_rows(
		self, database, table, columns, schema=None, where="", batch_size=DEFAULT_BATCH_SIZE, order_by=""
	):
		yield from super().iter_rows(
			database, self._physical(table), columns, schema, where, batch_size, order_by
		)


class FrappeAPIConnector(BaseConnector):
	"""A Frappe site read over its REST API.

	Configure `host` as the full site URL (https://old.example.com), `username`
	as the api_key and `password` as the api_secret.
	"""

	label = "ERPNext / Frappe site (REST API)"
	key = "frappe_api"
	default_port = 0
	multi_database = False

	def connect(self, database: str | None = None):
		if self._conn is None:
			import requests

			self._conn = requests.Session()
			self._conn.headers.update(
				{
					"Authorization": f"token {self.user}:{self.password}",
					"Accept": "application/json",
				}
			)
		return self._conn

	def base_url(self) -> str:
		url = (self.host or "").strip().rstrip("/")
		if not url:
			frappe.throw(_("Set Host to the site URL, e.g. https://old.example.com"), ConnectorError)
		if not url.startswith(("http://", "https://")):
			url = f"https://{url}"
		return url

	def _get(self, path: str, params: dict | None = None):
		session = self.connect()
		try:
			resp = session.get(
				f"{self.base_url()}{path}",
				params=params or {},
				timeout=int(self.config.get("timeout") or 30),
			)
		except Exception as e:
			frappe.throw(_("Could not reach {0}: {1}").format(self.base_url(), e), ConnectorError)

		if resp.status_code in (401, 403):
			frappe.throw(
				_("The remote site rejected the API token (HTTP {0}). Check api_key and api_secret.").format(
					resp.status_code
				),
				ConnectorError,
			)
		if resp.status_code != 200:
			frappe.throw(
				_("Remote site returned HTTP {0}: {1}").format(resp.status_code, resp.text[:300]),
				ConnectorError,
			)
		try:
			return resp.json()
		except json.JSONDecodeError:
			frappe.throw(
				_("Remote site did not return JSON -- is {0} a Frappe site?").format(self.base_url()),
				ConnectorError,
			)

	def quote(self, ident: str) -> str:
		return ident

	def close(self):
		if self._conn is not None:
			try:
				self._conn.close()
			except Exception:
				pass
			self._conn = None

	# ------------------------------------------------------------------ #
	def test(self) -> dict:
		who = self._get("/api/method/frappe.auth.get_logged_user")
		user = who.get("message")
		if not user or user == "Guest":
			frappe.throw(_("The API token authenticated as Guest -- check its permissions."), ConnectorError)
		return {
			"ok": True,
			"vendor": "Frappe / ERPNext (REST)",
			"version": self._version(),
			"database_count": 1,
			"databases": [self.base_url()],
			"logged_in_as": user,
		}

	def _version(self) -> str:
		try:
			data = self._get("/api/method/frappe.utils.change_log.get_versions")
			apps = data.get("message") or {}
			return ", ".join(f"{k} {v.get('version')}" for k, v in list(apps.items())[:3])
		except Exception:
			return "unknown"

	def list_databases(self) -> list[dict]:
		return [{"name": self.base_url(), "size_mb": 0.0, "table_count": None}]

	def list_tables(self, database: str) -> list[dict]:
		rows = self._get(
			"/api/resource/DocType",
			{
				"fields": json.dumps(["name", "module", "istable", "issingle"]),
				"filters": json.dumps([["issingle", "=", 0], ["is_virtual", "=", 0]]),
				"limit_page_length": 0,
			},
		).get("data", [])
		out = []
		for r in rows:
			if r["name"] in NOISE_DOCTYPES:
				continue
			out.append(
				{
					"name": r["name"],
					"schema": None,
					"rows": None,  # a count per DocType would be hundreds of calls
					"size_mb": 0.0,
					"kind": "child" if r.get("istable") else "doctype",
					"approx": True,
					"module": r.get("module"),
				}
			)
		return sorted(out, key=lambda t: t["name"])

	def list_columns(self, database: str, table: str, schema: str | None = None) -> list[dict]:
		meta = self._get(f"/api/resource/DocType/{table}").get("data", {})
		out = [
			{
				"name": "name",
				"type": "Data",
				"nullable": False,
				"pk": True,
				"default": None,
				"position": 1,
			}
		]
		skip = {
			"Section Break",
			"Column Break",
			"Tab Break",
			"HTML",
			"Button",
			"Heading",
			"Fold",
			"Table",
			"Table MultiSelect",
		}
		for i, df in enumerate(meta.get("fields") or []):
			if df.get("fieldtype") in skip or not df.get("fieldname"):
				continue
			out.append(
				{
					"name": df["fieldname"],
					"type": df.get("fieldtype") or "Data",
					"nullable": not df.get("reqd"),
					"pk": False,
					"default": df.get("default"),
					"position": i + 2,
					"label": df.get("label"),
				}
			)
		for standard in ("owner", "creation", "modified", "modified_by", "docstatus", "idx"):
			out.append(
				{
					"name": standard,
					"type": "Data",
					"nullable": True,
					"pk": False,
					"default": None,
					"position": len(out) + 1,
				}
			)
		return out

	def _fetch(self, doctype: str, fields: list[str], where: str, start: int, page: int) -> list[list]:
		params = {
			"fields": json.dumps(fields),
			"limit_start": start,
			"limit_page_length": page,
			"order_by": "modified asc",
		}
		if where:
			params["filters"] = where  # already JSON, validated by _filters()
		data = self._get(f"/api/resource/{doctype}", params).get("data", [])
		return [[row.get(f) for f in fields] for row in data]

	def sample(self, database, table, schema=None, limit=DEFAULT_SAMPLE_LIMIT) -> dict:
		cols = [c["name"] for c in self.list_columns(database, table)]
		return {"columns": cols, "rows": self.head(database, table, cols, limit=limit)}

	def count(self, database, table, schema=None, where="") -> int:
		params = {"doctype": table}
		if where:
			params["filters"] = _filters(where)
		data = self._get("/api/method/frappe.client.get_count", params)
		return int(data.get("message") or 0)

	def head(self, database, table, columns, schema=None, where="", limit=DEFAULT_SAMPLE_LIMIT):
		limit = max(1, min(int(limit or DEFAULT_SAMPLE_LIMIT), 500))
		return self._fetch(table, list(columns), _filters(where), 0, limit)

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
		page = min(int(batch_size or DEFAULT_BATCH_SIZE), 500)  # most sites cap the page size
		start = 0
		filters = _filters(where)
		while True:
			rows = self._fetch(table, list(columns), filters, start, page)
			if not rows:
				break
			yield rows
			if len(rows) < page:
				break
			start += page

	def where_clause(self, where: str) -> str:  # filters are JSON, not SQL
		return where or ""


def _filters(where: str) -> str:
	"""Validate the filter box as a Frappe filter list."""
	where = (where or "").strip()
	if not where:
		return ""
	try:
		parsed = json.loads(where)
	except json.JSONDecodeError as e:
		frappe.throw(
			_(
				"REST sources filter with Frappe's JSON filter syntax, e.g. "
				'[["status","=","Paid"]]. Parse error: {0}'
			).format(e),
			ConnectorError,
		)
	if not isinstance(parsed, list):
		frappe.throw(_('A Frappe filter must be a JSON list, e.g. [["status","=","Paid"]]'), ConnectorError)
	return json.dumps(parsed)
