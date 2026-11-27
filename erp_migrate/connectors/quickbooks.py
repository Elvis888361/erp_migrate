"""QuickBooks Online as a migration source.

Reads a QBO company over the Accounting API v3. Entities (Customer, Invoice,
Item, Account...) are presented as "tables" so the canvas treats QuickBooks
exactly like any SQL source, and the nested JSON each record comes back as is
flattened to dot paths (`BillAddr.City`, `CustomerRef.value`) so every leaf is
mappable to an ERPNext field.

Auth is OAuth 2.0. The access token lasts about an hour and the refresh token
about 100 days -- and the refresh token ROTATES on every refresh, so the new one
is written straight back to the Migration Source. Miss that and the connection
dies silently weeks later.
"""

import json
from datetime import datetime, timedelta

import frappe
from frappe import _
from frappe.utils import now_datetime

from .base import (
	DEFAULT_BATCH_SIZE,
	DEFAULT_SAMPLE_LIMIT,
	BaseConnector,
	ConnectorError,
)

TOKEN_URL = "https://oauth.platform.intuit.com/oauth2/v1/tokens/bearer"
AUTH_URL = "https://appcenter.intuit.com/connect/oauth2"
SCOPE = "com.intuit.quickbooks.accounting"

HOSTS = {
	"sandbox": "https://sandbox-quickbooks.api.intuit.com",
	"production": "https://quickbooks.api.intuit.com",
}

# Pin the API version: QBO changes field behaviour between minor versions.
MINOR_VERSION = "75"

# QBO caps a query page at 1000 rows.
MAX_PAGE = 1000

# The entities worth migrating, in rough dependency order. QBO exposes more
# (Attachable, Budget, Preferences...) but they are not ERP master or
# transaction data and only add noise to the canvas.
ENTITIES = [
	"Account",
	"Class",
	"Department",
	"PaymentMethod",
	"Term",
	"TaxCode",
	"TaxRate",
	"TaxAgency",
	"Customer",
	"CustomerType",
	"Vendor",
	"Employee",
	"Item",
	"Estimate",
	"Invoice",
	"SalesReceipt",
	"CreditMemo",
	"RefundReceipt",
	"Payment",
	"PurchaseOrder",
	"Bill",
	"BillPayment",
	"VendorCredit",
	"Purchase",
	"Deposit",
	"Transfer",
	"JournalEntry",
	"TimeActivity",
]

# Fields whose QBO type we know, so the canvas shows something better than
# "string" and the matcher can reason about them.
TYPE_HINTS = {
	"Id": "Id",
	"SyncToken": "SyncToken",
	"TxnDate": "Date",
	"DueDate": "Date",
	"MetaData.CreateTime": "DateTime",
	"MetaData.LastUpdatedTime": "DateTime",
	"TotalAmt": "Decimal",
	"Balance": "Decimal",
	"Active": "Boolean",
}


class QuickBooksConnector(BaseConnector):
	label = "QuickBooks Online"
	key = "quickbooks"
	default_port = 0
	multi_database = False

	def __init__(self, config: dict):
		super().__init__(config)
		self.client_id = config.get("username") or ""
		self.client_secret = config.get("password") or ""
		self.realm_id = (config.get("realm_id") or config.get("database") or "").strip()
		self.environment = (config.get("environment") or "sandbox").lower()
		self.refresh_token = config.get("refresh_token") or ""
		self.access_token = config.get("access_token") or ""
		self.token_expires = config.get("token_expires")
		# so a rotated refresh token can be written back where it came from
		self.source_name = config.get("source_name")
		self._schema_cache: dict[str, list[dict]] = {}

	# ------------------------------------------------------------------ #
	# auth
	# ------------------------------------------------------------------ #
	def base_url(self) -> str:
		host = HOSTS.get(self.environment)
		if not host:
			frappe.throw(_("Environment must be `sandbox` or `production`."), ConnectorError)
		if not self.realm_id:
			frappe.throw(_("Set the Realm ID (Company ID) on this source."), ConnectorError)
		return host

	def connect(self, database: str | None = None):
		if self._conn is None:
			import requests

			self._conn = requests.Session()
		self._ensure_token()
		return self._conn

	def _token_valid(self) -> bool:
		if not self.access_token or not self.token_expires:
			return False
		expires = self.token_expires
		if isinstance(expires, str):
			try:
				expires = datetime.fromisoformat(expires)
			except ValueError:
				return False
		# refresh a minute early rather than racing the expiry
		return expires > now_datetime() + timedelta(seconds=60)

	def _ensure_token(self):
		if self._token_valid():
			return
		if not self.refresh_token:
			frappe.throw(
				_(
					"This QuickBooks source has no refresh token yet. Connect it first "
					"(Migration Source → Connect to QuickBooks, or paste the tokens from "
					"Intuit's OAuth Playground)."
				),
				ConnectorError,
			)
		self._refresh_access_token()

	def _refresh_access_token(self):
		import base64

		import requests

		if not self.client_id or not self.client_secret:
			frappe.throw(_("Set the QuickBooks Client ID and Client Secret."), ConnectorError)

		basic = base64.b64encode(f"{self.client_id}:{self.client_secret}".encode()).decode()
		try:
			resp = requests.post(
				TOKEN_URL,
				data={"grant_type": "refresh_token", "refresh_token": self.refresh_token},
				headers={
					"Authorization": f"Basic {basic}",
					"Content-Type": "application/x-www-form-urlencoded",
					"Accept": "application/json",
				},
				timeout=int(self.config.get("timeout") or 30),
			)
		except Exception as e:
			frappe.throw(_("Could not reach Intuit to refresh the token: {0}").format(e), ConnectorError)

		if resp.status_code != 200:
			frappe.throw(
				_(
					"QuickBooks refused the refresh token (HTTP {0}): {1}\n\n"
					"A refresh token expires after ~100 days of disuse, and is revoked if the "
					"connection was removed in QuickBooks. Reconnect the source."
				).format(resp.status_code, resp.text[:300]),
				ConnectorError,
			)

		payload = resp.json()
		self.access_token = payload.get("access_token")
		# the refresh token rotates -- keep the new one or the source dies later
		self.refresh_token = payload.get("refresh_token") or self.refresh_token
		self.token_expires = now_datetime() + timedelta(seconds=int(payload.get("expires_in") or 3600))
		self._persist_tokens()

	def _persist_tokens(self):
		if not self.source_name:
			return
		try:
			doc = frappe.get_doc("Migration Source", self.source_name)
			doc.db_set("access_token", self.access_token, update_modified=False)
			doc.db_set("token_expires", self.token_expires, update_modified=False)
			# Password fields have to go through the encrypted store
			from frappe.utils.password import set_encrypted_password

			set_encrypted_password(
				"Migration Source", self.source_name, self.refresh_token, "refresh_token"
			)
			frappe.db.commit()
		except Exception:
			# a failed write must not kill an in-flight import; worst case we
			# refresh again next time
			frappe.log_error(title="erp_migrate: could not persist QuickBooks tokens")

	# ------------------------------------------------------------------ #
	# requests
	# ------------------------------------------------------------------ #
	def _get(self, path: str, params: dict | None = None) -> dict:
		session = self.connect()
		params = dict(params or {})
		params["minorversion"] = MINOR_VERSION
		try:
			resp = session.get(
				f"{self.base_url()}{path}",
				params=params,
				headers={
					"Authorization": f"Bearer {self.access_token}",
					"Accept": "application/json",
				},
				timeout=int(self.config.get("timeout") or 30),
			)
		except Exception as e:
			frappe.throw(_("QuickBooks request failed: {0}").format(e), ConnectorError)

		if resp.status_code == 401:
			# token died mid-flight; refresh once and retry
			self.access_token = None
			self._refresh_access_token()
			resp = session.get(
				f"{self.base_url()}{path}",
				params=params,
				headers={
					"Authorization": f"Bearer {self.access_token}",
					"Accept": "application/json",
				},
				timeout=int(self.config.get("timeout") or 30),
			)

		if resp.status_code == 429:
			frappe.throw(
				_("QuickBooks rate limit hit (500 requests/minute per company). Retry shortly."),
				ConnectorError,
			)
		if resp.status_code != 200:
			frappe.throw(
				_("QuickBooks error {0}: {1}").format(resp.status_code, resp.text[:400]), ConnectorError
			)
		try:
			return resp.json()
		except json.JSONDecodeError:
			frappe.throw(_("QuickBooks returned a non-JSON response."), ConnectorError)

	def query(self, statement: str) -> dict:
		"""Run one QBO query statement and return its QueryResponse."""
		data = self._get(f"/v3/company/{self.realm_id}/query", {"query": statement})
		return data.get("QueryResponse", {}) or {}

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
	# introspection
	# ------------------------------------------------------------------ #
	def test(self) -> dict:
		info = self._get(f"/v3/company/{self.realm_id}/companyinfo/{self.realm_id}")
		company = (info.get("CompanyInfo") or {})
		return {
			"ok": True,
			"vendor": "QuickBooks Online",
			"version": f"{self.environment} · {company.get('Country') or '?'}",
			"database_count": 1,
			"databases": [company.get("CompanyName") or self.realm_id],
			"company": company.get("CompanyName"),
		}

	def list_databases(self) -> list[dict]:
		try:
			info = (self._get(f"/v3/company/{self.realm_id}/companyinfo/{self.realm_id}") or {}).get(
				"CompanyInfo", {}
			)
			name = info.get("CompanyName") or self.realm_id
		except Exception:
			name = self.realm_id
		return [{"name": name, "size_mb": 0.0, "table_count": len(ENTITIES)}]

	def list_tables(self, database: str) -> list[dict]:
		# A COUNT per entity would be ~30 API calls just to draw the rail, so
		# counts are left unknown here; the canvas fetches an exact count when a
		# table is actually placed.
		return [
			{
				"name": entity,
				"schema": None,
				"rows": None,
				"size_mb": 0.0,
				"kind": "entity",
				"approx": True,
			}
			for entity in ENTITIES
		]

	def list_columns(self, database: str, table: str, schema: str | None = None) -> list[dict]:
		"""QBO has no schema endpoint, so infer it from a sample of records."""
		if table in self._schema_cache:
			return self._schema_cache[table]

		self._assert_entity(table)
		records = self.query(f"SELECT * FROM {table} MAXRESULTS 50").get(table) or []

		seen: dict[str, dict] = {}
		for record in records:
			for path, value in _flatten(record).items():
				entry = seen.setdefault(path, {"present": 0, "types": set()})
				entry["present"] += 1
				if value is not None:
					entry["types"].add(_qbo_type(value))

		columns = []
		for i, (path, entry) in enumerate(seen.items()):
			types = TYPE_HINTS.get(path) or "/".join(sorted(entry["types"])) or "String"
			columns.append(
				{
					"name": path,
					"type": types,
					"nullable": entry["present"] < len(records),
					"pk": path == "Id",
					"default": None,
					"position": i + 1,
					"presence": round(entry["present"] / max(len(records), 1), 3),
				}
			)

		# Id first, then the most consistently populated fields
		columns.sort(key=lambda c: (c["name"] != "Id", -c["presence"], c["name"]))
		for i, c in enumerate(columns):
			c["position"] = i + 1

		if not columns:
			# an entity with no records still needs an identity column so it can
			# be placed on the canvas
			columns = [
				{
					"name": "Id",
					"type": "Id",
					"nullable": False,
					"pk": True,
					"default": None,
					"position": 1,
					"presence": 1.0,
				}
			]

		self._schema_cache[table] = columns
		return columns

	def _assert_entity(self, table: str):
		if table not in ENTITIES:
			frappe.throw(
				_("`{0}` is not a QuickBooks entity this connector reads. Available: {1}").format(
					table, ", ".join(ENTITIES)
				),
				ConnectorError,
			)

	# ------------------------------------------------------------------ #
	# reading
	# ------------------------------------------------------------------ #
	def sample(self, database, table, schema=None, limit=DEFAULT_SAMPLE_LIMIT) -> dict:
		columns = [c["name"] for c in self.list_columns(database, table)]
		return {"columns": columns, "rows": self.head(database, table, columns, limit=limit)}

	def count(self, database, table, schema=None, where="") -> int:
		self._assert_entity(table)
		statement = f"SELECT COUNT(*) FROM {table}{self.where_clause(where)}"
		return int(self.query(statement).get("totalCount") or 0)

	def head(self, database, table, columns, schema=None, where="", limit=DEFAULT_SAMPLE_LIMIT):
		self._assert_entity(table)
		limit = max(1, min(int(limit or DEFAULT_SAMPLE_LIMIT), MAX_PAGE))
		statement = f"SELECT * FROM {table}{self.where_clause(where)} MAXRESULTS {limit}"
		records = self.query(statement).get(table) or []
		return [_row(record, columns) for record in records]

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
		"""Page with STARTPOSITION/MAXRESULTS, which QBO is 1-based about."""
		self._assert_entity(table)
		page = max(1, min(int(batch_size or DEFAULT_BATCH_SIZE), MAX_PAGE))
		order = f" ORDERBY {order_by}" if order_by else ""
		start = 1
		while True:
			statement = (
				f"SELECT * FROM {table}{self.where_clause(where)}{order} "
				f"STARTPOSITION {start} MAXRESULTS {page}"
			)
			records = self.query(statement).get(table) or []
			if not records:
				break
			yield [_row(record, columns) for record in records]
			if len(records) < page:
				break
			start += page

	def where_clause(self, where: str) -> str:
		"""QBO's query language is a small SQL subset, not SQL."""
		where = (where or "").strip().rstrip(";")
		if not where:
			return ""
		lowered = where.lower()
		for banned in ("insert ", "update ", "delete ", "drop ", ";", "--"):
			if banned in lowered:
				frappe.throw(_("Filter may not contain `{0}`").format(banned.strip()), ConnectorError)
		return f" WHERE {where}"


# --------------------------------------------------------------------------- #
# helpers
# --------------------------------------------------------------------------- #


def _flatten(record, prefix="") -> dict:
	"""{'BillAddr': {'City': 'Nairobi'}} -> {'BillAddr.City': 'Nairobi'}.

	Lists are left whole: QBO line items are an array of objects, which is a
	child-table shaped problem rather than a column.
	"""
	out = {}
	for key, value in (record or {}).items():
		path = f"{prefix}{key}"
		if isinstance(value, dict) and value:
			out.update(_flatten(value, f"{path}."))
		else:
			out[path] = value
	return out


def _row(record: dict, columns) -> list:
	flat = _flatten(record)
	return [_jsonable(flat.get(c)) for c in columns]


def _qbo_type(value) -> str:
	if isinstance(value, bool):
		return "Boolean"
	if isinstance(value, int):
		return "Integer"
	if isinstance(value, float):
		return "Decimal"
	if isinstance(value, list):
		return "Array"
	return "String"


def _jsonable(value):
	if value is None or isinstance(value, (str, int, float, bool)):
		return value
	if isinstance(value, (list, dict)):
		return json.dumps(value, default=str)
	return str(value)
