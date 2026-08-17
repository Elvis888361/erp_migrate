"""MongoDB source connector.

Mongo has no schema, so "columns" are inferred by sampling documents and taking
the union of their keys. Nested documents are flattened with dot notation
(`address.city`), which is also how values are read back out, so a nested field
maps onto an ERPNext field like any other column.

Arrays are not flattened -- an array-valued key is reported as type `array` and
its value is serialised to JSON on import. Mapping the elements of an array into
a child table is a genuinely different operation and is out of scope here.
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

SCHEMA_SAMPLE = 200
SYSTEM_DBS = ("admin", "config", "local")


class MongoConnector(BaseConnector):
	label = "MongoDB"
	key = "mongodb"
	default_port = 27017
	multi_database = True

	def _pymongo(self):
		try:
			import pymongo

			return pymongo
		except ImportError:
			frappe.throw(
				_("pymongo is not installed in this bench. Run: ./env/bin/pip install pymongo"),
				ConnectorError,
			)

	def connect(self, database: str | None = None):
		pymongo = self._pymongo()
		if self._conn is not None:
			return self._conn
		uri = self.config.get("uri") or ""
		try:
			if uri:
				# a full connection string covers Atlas, replica sets and TLS
				self._conn = pymongo.MongoClient(uri, serverSelectionTimeoutMS=self._timeout_ms())
			else:
				self._conn = pymongo.MongoClient(
					host=self.host,
					port=self.port or 27017,
					username=self.user or None,
					password=self.password or None,
					authSource=self.config.get("auth_source") or "admin",
					tls=bool(self.config.get("use_ssl")),
					serverSelectionTimeoutMS=self._timeout_ms(),
				)
			self._conn.server_info()  # force a real connection now
		except Exception as e:
			frappe.throw(_("MongoDB connection failed: {0}").format(e), ConnectorError)
		return self._conn

	def _timeout_ms(self) -> int:
		return int(self.config.get("timeout") or 10) * 1000

	def quote(self, ident: str) -> str:
		return ident

	# ------------------------------------------------------------------ #
	def test(self) -> dict:
		client = self.connect()
		info = client.server_info()
		dbs = self.list_databases()
		return {
			"ok": True,
			"vendor": "MongoDB",
			"version": info.get("version"),
			"database_count": len(dbs),
			"databases": [d["name"] for d in dbs],
		}

	def list_databases(self) -> list[dict]:
		client = self.connect()
		out = []
		for info in client.list_databases():
			if info["name"] in SYSTEM_DBS:
				continue
			out.append(
				{
					"name": info["name"],
					"size_mb": round(float(info.get("sizeOnDisk") or 0) / 1048576.0, 2),
					"table_count": None,
				}
			)
		return out

	def list_tables(self, database: str) -> list[dict]:
		db = self.connect()[database]
		out = []
		for name in db.list_collection_names():
			try:
				rows = db[name].estimated_document_count()
			except Exception:
				rows = None
			out.append(
				{
					"name": name,
					"schema": None,
					"rows": rows,
					"size_mb": 0.0,
					"kind": "collection",
					"approx": True,
				}
			)
		return sorted(out, key=lambda t: t["name"])

	def list_columns(self, database: str, table: str, schema: str | None = None) -> list[dict]:
		"""Infer a schema from a sample of documents."""
		db = self.connect()[database]
		seen: dict[str, dict] = {}
		count = 0
		for doc in db[table].find(limit=SCHEMA_SAMPLE):
			count += 1
			for path, value in _flatten(doc).items():
				entry = seen.setdefault(
					path, {"name": path, "types": set(), "present": 0, "nulls": 0}
				)
				entry["present"] += 1
				if value is None:
					entry["nulls"] += 1
				else:
					entry["types"].add(_mongo_type(value))

		out = []
		for i, (path, entry) in enumerate(seen.items()):
			types = sorted(entry["types"]) or ["null"]
			out.append(
				{
					"name": path,
					"type": "/".join(types),
					# a key missing from some documents behaves like a nullable column
					"nullable": entry["present"] < count or entry["nulls"] > 0,
					"pk": path == "_id",
					"default": None,
					"position": i + 1,
					"presence": round(entry["present"] / max(count, 1), 3),
				}
			)
		# _id first, then most-populated keys
		out.sort(key=lambda c: (c["name"] != "_id", -c["presence"], c["name"]))
		for i, c in enumerate(out):
			c["position"] = i + 1
		return out

	def sample(self, database, table, schema=None, limit=DEFAULT_SAMPLE_LIMIT) -> dict:
		cols = [c["name"] for c in self.list_columns(database, table)]
		rows = self.head(database, table, cols, limit=limit)
		return {"columns": cols, "rows": rows}

	def count(self, database, table, schema=None, where="") -> int:
		db = self.connect()[database]
		return int(db[table].count_documents(_filter(where)))

	def head(self, database, table, columns, schema=None, where="", limit=DEFAULT_SAMPLE_LIMIT):
		db = self.connect()[database]
		limit = max(1, min(int(limit or DEFAULT_SAMPLE_LIMIT), 5000))
		out = []
		for doc in db[table].find(_filter(where), limit=limit):
			flat = _flatten(doc)
			out.append([_jsonable(flat.get(c)) for c in columns])
		return out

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
		db = self.connect()[database]
		cursor = db[table].find(_filter(where), batch_size=batch_size)
		if order_by:
			cursor = cursor.sort(order_by, 1)
		batch = []
		for doc in cursor:
			flat = _flatten(doc)
			batch.append([_jsonable(flat.get(c)) for c in columns])
			if len(batch) >= batch_size:
				yield batch
				batch = []
		if batch:
			yield batch

	def where_clause(self, where: str) -> str:  # not SQL here
		return where or ""


def _filter(where: str) -> dict:
	"""The source filter box takes a Mongo query document as JSON."""
	where = (where or "").strip()
	if not where:
		return {}
	try:
		parsed = json.loads(where)
	except json.JSONDecodeError as e:
		frappe.throw(
			_("MongoDB filters are JSON query documents, e.g. {0}. Parse error: {1}").format(
				'{"status": "posted"}', e
			),
			ConnectorError,
		)
	if not isinstance(parsed, dict):
		frappe.throw(_("A MongoDB filter must be a JSON object."), ConnectorError)
	return parsed


def _flatten(doc, prefix="") -> dict:
	"""{'a': {'b': 1}} -> {'a.b': 1}. Arrays are left whole."""
	out = {}
	for key, value in (doc or {}).items():
		path = f"{prefix}{key}"
		if isinstance(value, dict) and value and not _is_special(value):
			out.update(_flatten(value, f"{path}."))
		else:
			out[path] = value
	return out


def _is_special(value: dict) -> bool:
	"""BSON extended types that should stay atomic rather than be walked into."""
	return any(k.startswith("$") for k in value)


def _mongo_type(value) -> str:
	if isinstance(value, bool):
		return "bool"
	if isinstance(value, int):
		return "int"
	if isinstance(value, float):
		return "double"
	if isinstance(value, str):
		return "string"
	if isinstance(value, list):
		return "array"
	if isinstance(value, dict):
		return "object"
	name = type(value).__name__
	return {"ObjectId": "objectId", "datetime": "date", "Decimal128": "decimal"}.get(name, name)


def _jsonable(value):
	if value is None or isinstance(value, (str, int, float, bool)):
		return value
	if isinstance(value, (list, dict)):
		return json.dumps(value, default=str)
	return str(value)
