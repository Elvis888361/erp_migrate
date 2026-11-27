"""Connector registry.

Add a vendor by dropping a BaseConnector subclass in here and registering it in
CONNECTORS -- the UI picker, the Migration Source doctype options and the
importer all read from this one map.
"""

import frappe
from frappe import _

from .base import BaseConnector, ConnectorError  # noqa: F401
from .clickhouse import ClickHouseConnector
from .frappe_site import FrappeAPIConnector, FrappeDBConnector
from .mongodb import MongoConnector
from .mysql import MySQLConnector
from .postgres import PostgresConnector
from .quickbooks import QuickBooksConnector
from .sqlite import SQLiteConnector

CONNECTORS: dict[str, type[BaseConnector]] = {
	PostgresConnector.key: PostgresConnector,
	MySQLConnector.key: MySQLConnector,
	FrappeDBConnector.key: FrappeDBConnector,
	FrappeAPIConnector.key: FrappeAPIConnector,
	MongoConnector.key: MongoConnector,
	ClickHouseConnector.key: ClickHouseConnector,
	QuickBooksConnector.key: QuickBooksConnector,
	SQLiteConnector.key: SQLiteConnector,
}

# Presets are just a vendor plus sensible defaults. Supabase, Neon and RDS are
# all PostgreSQL -- what differs is the port and that TLS is compulsory -- so
# they are presets rather than separate connectors.
PRESETS: dict[str, dict] = {
	"supabase": {
		"vendor": "postgres",
		"label": "Supabase",
		"hint": "Use the Postgres connection details from Project Settings → Database. "
		"The direct connection is port 5432; the pooler is 6543.",
		"defaults": {"port": 5432, "username": "postgres", "use_ssl": 1, "database_name": "postgres"},
	},
	"neon": {
		"vendor": "postgres",
		"label": "Neon",
		"hint": "TLS is required. Copy host and role from the Neon dashboard.",
		"defaults": {"port": 5432, "use_ssl": 1},
	},
	"rds_postgres": {
		"vendor": "postgres",
		"label": "AWS RDS (PostgreSQL)",
		"hint": "Make sure this machine's IP is allowed by the security group.",
		"defaults": {"port": 5432, "use_ssl": 1},
	},
	"planetscale": {
		"vendor": "mysql",
		"label": "PlanetScale / hosted MySQL",
		"hint": "TLS is required.",
		"defaults": {"port": 3306, "use_ssl": 1},
	},
	"mongo_atlas": {
		"vendor": "mongodb",
		"label": "MongoDB Atlas",
		"hint": "Paste the full SRV connection string into the URI field; host and port are ignored.",
		"defaults": {"use_ssl": 1},
	},
	"quickbooks_sandbox": {
		"vendor": "quickbooks",
		"label": "QuickBooks Online (sandbox)",
		"hint": "Development keys from developer.intuit.com. They only reach the sandbox company.",
		"defaults": {"environment": "sandbox"},
	},
	"quickbooks_production": {
		"vendor": "quickbooks",
		"label": "QuickBooks Online (live company)",
		"hint": "Production keys. Required to reach a real QuickBooks company.",
		"defaults": {"environment": "production"},
	},
	"frappe_cloud": {
		"vendor": "frappe_api",
		"label": "Frappe Cloud site",
		"hint": "Host is the full site URL. Username is the api_key and Password the api_secret "
		"(generate them on the remote site under User → API Access).",
		"defaults": {},
	},
}


def get_connector_class(vendor: str) -> type[BaseConnector]:
	cls = CONNECTORS.get((vendor or "").lower())
	if not cls:
		frappe.throw(
			_("Unknown source type `{0}`. Available: {1}").format(vendor, ", ".join(CONNECTORS)),
			ConnectorError,
		)
	return cls


def get_connector(config: dict) -> BaseConnector:
	return get_connector_class(config.get("source_type") or config.get("vendor"))(config)


def vendor_options() -> list[dict]:
	return [
		{
			"key": cls.key,
			"label": cls.label,
			"default_port": cls.default_port,
			"multi_database": cls.multi_database,
			"needs_file": cls.key == "sqlite",
			"needs_uri": cls.key == "mongodb",
			"is_api": cls.key in ("frappe_api", "quickbooks"),
			"is_oauth": cls.key == "quickbooks",
		}
		for cls in CONNECTORS.values()
	]


def preset_options() -> list[dict]:
	return [{"key": k, **v} for k, v in PRESETS.items()]
