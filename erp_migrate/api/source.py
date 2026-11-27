"""Everything the left-hand (source) side of the canvas calls."""

import os

import frappe
from frappe import _
from frappe.utils import cint

from ..connectors import get_connector, vendor_options
from .match import profile_values


def _guard():
	frappe.only_for("System Manager")


def _config(source: str) -> dict:
	return frappe.get_doc("Migration Source", source).get_config()


@frappe.whitelist()
def vendors() -> list[dict]:
	_guard()
	return vendor_options()


@frappe.whitelist()
def test_source(source: str) -> dict:
	_guard()
	doc = frappe.get_doc("Migration Source", source)
	result = doc.run_test()
	return result


@frappe.whitelist()
def list_databases(source: str) -> list[dict]:
	_guard()
	with get_connector(_config(source)) as conn:
		return conn.list_databases()


@frappe.whitelist()
def list_tables(source: str, database: str) -> list[dict]:
	_guard()
	with get_connector(_config(source)) as conn:
		return conn.list_tables(database)


@frappe.whitelist()
def list_columns(source: str, database: str, table: str, schema: str | None = None) -> list[dict]:
	_guard()
	with get_connector(_config(source)) as conn:
		return conn.list_columns(database, table, schema)


@frappe.whitelist()
def preview(
	source: str, database: str, table: str, schema: str | None = None, limit: int = 25
) -> dict:
	_guard()
	with get_connector(_config(source)) as conn:
		data = conn.sample(database, table, schema, cint(limit) or 25)
		try:
			data["total_rows"] = conn.count(database, table, schema)
		except Exception:
			data["total_rows"] = None
	return data


@frappe.whitelist()
def table_count(source: str, database: str, table: str, schema: str | None = None) -> dict:
	"""Exact COUNT(*) for one table.

	The table list uses the planner's approximate counts because an exact count
	across hundreds of tables would be far too slow -- but once a table is on
	the canvas it is worth one real count so you know what you are importing.
	"""
	_guard()
	with get_connector(_config(source)) as conn:
		return {"table": table, "rows": conn.count(database, table, schema)}


@frappe.whitelist()
def profile_table(
	source: str, database: str, table: str, schema: str | None = None, sample: int = 200
) -> dict:
	"""Columns plus a value profile per column -- feeds the auto-matcher."""
	_guard()
	with get_connector(_config(source)) as conn:
		columns = conn.list_columns(database, table, schema)
		names = [c["name"] for c in columns]
		rows = []
		if names:
			# a plain LIMIT, not a streaming cursor -- see BaseConnector.head
			rows = conn.head(database, table, names, schema, limit=cint(sample) or 200)
		try:
			total = conn.count(database, table, schema)
		except Exception:
			total = None

	samples = {name: [r[i] for r in rows] for i, name in enumerate(names)}
	for c in columns:
		c["profile"] = profile_values(samples.get(c["name"], []))
	return {
		"table": table,
		"schema": schema,
		"database": database,
		"total_rows": total,
		"sampled": len(rows),
		"columns": columns,
		"samples": {k: [_jsonable(v) for v in vals[:8]] for k, vals in samples.items()},
	}


def _jsonable(value):
	if isinstance(value, bytes):
		return value.decode("utf-8", errors="replace")[:200]
	if value is None or isinstance(value, (str, int, float, bool)):
		return value
	return str(value)


# --------------------------------------------------------------------------- #
# dump ingestion
# --------------------------------------------------------------------------- #


@frappe.whitelist()
def ingest_dump(source: str) -> dict:
	"""Queue translation of an uploaded .sql dump into a scratch SQLite file."""
	_guard()
	doc = frappe.get_doc("Migration Source", source)
	if not doc.dump_file:
		frappe.throw(_("Attach a dump file first."))
	doc.db_set("ingest_status", "Queued")
	frappe.enqueue(
		"erp_migrate.api.source.run_ingest",
		queue="long",
		timeout=18000,
		source=source,
		enqueue_after_commit=True,
	)
	return {"queued": True}


def run_ingest(source: str):
	from ..dump import DumpLoader

	doc = frappe.get_doc("Migration Source", source)
	doc.db_set("ingest_status", "Running")
	frappe.db.commit()

	dump_path = doc.dump_file_path()
	scratch_dir = frappe.get_site_path("private", "files", "erp_migrate")
	os.makedirs(scratch_dir, exist_ok=True)
	out_path = os.path.join(scratch_dir, f"{frappe.scrub(source)}.sqlite")

	def progress(**kw):
		frappe.publish_realtime(
			"erp_migrate_ingest", {"source": source, **kw}, user=doc.owner, after_commit=False
		)

	try:
		if dump_path.endswith((".sqlite", ".db", ".sqlite3")):
			# already a SQLite file -- just point at it
			doc.db_set("scratch_path", dump_path)
			stats = {"tables": None, "rows": None, "note": "used the uploaded SQLite file directly"}
		else:
			stats = DumpLoader(dump_path, out_path, progress=progress).load()
			doc.db_set("scratch_path", out_path)
		doc.db_set("ingest_status", "Ready")
		doc.db_set("ingest_log", frappe.as_json(stats))
		frappe.db.commit()
		progress(percent=100.0, done=True, **{k: v for k, v in stats.items() if k != "per_table"})
	except Exception as e:
		doc.db_set("ingest_status", "Failed")
		doc.db_set("ingest_log", frappe.get_traceback())
		frappe.db.commit()
		progress(percent=0, failed=True, error=str(e))
		raise


# --------------------------------------------------------------------------- #
# QuickBooks OAuth
# --------------------------------------------------------------------------- #


@frappe.whitelist()
def quickbooks_auth_url(source: str, redirect_uri: str | None = None) -> dict:
	"""The URL to send the user to so Intuit can authorise this app."""
	_guard()
	from ..connectors.quickbooks import AUTH_URL, SCOPE

	doc = frappe.get_doc("Migration Source", source)
	if not doc.get("username"):
		frappe.throw(_("Set the Client ID on this source first."))

	redirect_uri = redirect_uri or _default_redirect_uri()
	state = frappe.generate_hash(length=24)
	frappe.cache().set_value(f"erp_migrate_qbo_state:{source}", state, expires_in_sec=900)
	# reverse lookup: the callback only gets `state` back, not the source name
	frappe.cache().set_value(f"erp_migrate_qbo_src:{state}", source, expires_in_sec=900)

	from urllib.parse import urlencode

	params = {
		"client_id": doc.username,
		"response_type": "code",
		"scope": SCOPE,
		"redirect_uri": redirect_uri,
		"state": state,
	}
	return {"url": f"{AUTH_URL}?{urlencode(params)}", "redirect_uri": redirect_uri, "state": state}


def _default_redirect_uri() -> str:
	return frappe.utils.get_url("/api/method/erp_migrate.api.source.quickbooks_callback")


@frappe.whitelist()
def quickbooks_exchange(source: str, callback_url: str, redirect_uri: str | None = None) -> dict:
	"""Exchange an authorisation code for tokens.

	Takes the whole URL Intuit redirected to, so the user can simply copy it out
	of the address bar -- which is what you do when the redirect target is not a
	site this bench can serve (a local bench, typically).
	"""
	_guard()
	from urllib.parse import parse_qs, urlparse

	parsed = parse_qs(urlparse(callback_url).query)
	code = (parsed.get("code") or [None])[0]
	realm_id = (parsed.get("realmId") or [None])[0]
	state = (parsed.get("state") or [None])[0]

	if not code:
		frappe.throw(_("That URL has no `code` parameter — paste the full URL Intuit redirected to."))

	expected = frappe.cache().get_value(f"erp_migrate_qbo_state:{source}")
	if expected and state and state != expected:
		frappe.throw(_("The `state` does not match this source. Start the connection again."))

	tokens = _exchange_code(source, code, redirect_uri or _default_redirect_uri())
	return _store_quickbooks_tokens(source, tokens, realm_id)


def _exchange_code(source: str, code: str, redirect_uri: str) -> dict:
	import base64

	import requests

	from ..connectors.quickbooks import TOKEN_URL

	doc = frappe.get_doc("Migration Source", source)
	client_id = doc.get("username")
	client_secret = doc.get_password("password", raise_exception=False)
	if not client_id or not client_secret:
		frappe.throw(_("Set the Client ID and Client Secret on this source first."))

	basic = base64.b64encode(f"{client_id}:{client_secret}".encode()).decode()
	resp = requests.post(
		TOKEN_URL,
		data={"grant_type": "authorization_code", "code": code, "redirect_uri": redirect_uri},
		headers={
			"Authorization": f"Basic {basic}",
			"Content-Type": "application/x-www-form-urlencoded",
			"Accept": "application/json",
		},
		timeout=30,
	)
	if resp.status_code != 200:
		frappe.throw(
			_("Intuit rejected the code (HTTP {0}): {1}").format(resp.status_code, resp.text[:300])
		)
	return resp.json()


def _store_quickbooks_tokens(source: str, tokens: dict, realm_id: str | None) -> dict:
	from datetime import timedelta

	from frappe.utils import now_datetime
	from frappe.utils.password import set_encrypted_password

	doc = frappe.get_doc("Migration Source", source)
	expires = now_datetime() + timedelta(seconds=int(tokens.get("expires_in") or 3600))
	doc.db_set("access_token", tokens.get("access_token"), update_modified=False)
	doc.db_set("token_expires", expires, update_modified=False)
	if realm_id:
		doc.db_set("realm_id", realm_id, update_modified=False)
	if tokens.get("refresh_token"):
		set_encrypted_password("Migration Source", source, tokens["refresh_token"], "refresh_token")
	frappe.db.commit()

	return {
		"connected": True,
		"realm_id": realm_id or doc.get("realm_id"),
		"expires": str(expires),
	}


@frappe.whitelist()
def quickbooks_set_tokens(
	source: str, refresh_token: str, realm_id: str, access_token: str | None = None
) -> dict:
	"""Paste tokens straight from Intuit's OAuth Playground.

	The playground is the quickest way to connect a bench that has no public
	HTTPS address for Intuit to redirect back to.
	"""
	_guard()
	if not refresh_token or not realm_id:
		frappe.throw(_("Both the refresh token and the Realm ID are required."))
	# an access token without an expiry is treated as already stale, so the
	# first call refreshes it -- which also proves the refresh token works
	return _store_quickbooks_tokens(
		source,
		{"access_token": access_token, "refresh_token": refresh_token, "expires_in": 0},
		realm_id,
	)


@frappe.whitelist()
def quickbooks_callback(code: str | None = None, state: str | None = None,
                        realmId: str | None = None, error: str | None = None, **kwargs):
	"""Where Intuit sends the browser back after the user authorises.

	Intuit hands back `code`, `state` and `realmId`. The source name is not in
	that payload, so it is recovered from the state we stashed when the
	authorisation URL was built.
	"""
	_guard()

	if error:
		return _callback_page(
			"Authorisation refused",
			f"QuickBooks returned: <code>{frappe.utils.escape_html(error)}</code>",
			ok=False,
		)
	if not code or not state:
		return _callback_page(
			"Nothing to exchange",
			"This URL has no <code>code</code> or <code>state</code>. Start again from "
			"<b>Migration Source → Connect to QuickBooks</b>.",
			ok=False,
		)

	source = frappe.cache().get_value(f"erp_migrate_qbo_src:{state}")
	if not source:
		return _callback_page(
			"This authorisation has expired",
			"The link is valid for 15 minutes. Press <b>Connect to QuickBooks</b> again.",
			ok=False,
		)
	if isinstance(source, bytes):
		source = source.decode()

	try:
		tokens = _exchange_code(source, code, _default_redirect_uri())
		result = _store_quickbooks_tokens(source, tokens, realmId)
	except Exception as e:
		return _callback_page("Could not exchange the code", frappe.utils.escape_html(str(e)[:400]), ok=False)

	frappe.cache().delete_value(f"erp_migrate_qbo_src:{state}")
	return _callback_page(
		"QuickBooks connected",
		f"Source <b>{frappe.utils.escape_html(source)}</b> is linked to company "
		f"<code>{frappe.utils.escape_html(str(result.get('realm_id')))}</code>. "
		"You can close this tab and press <b>Test</b> on the source.",
		ok=True,
		source=source,
	)


def _callback_page(title: str, body: str, ok: bool, source: str | None = None):
	"""A plain HTML response -- this is a browser redirect, not an API call."""
	colour = "#0d9488" if ok else "#dc2626"
	link = (
		f'<p><a href="/app/migration-source/{frappe.utils.escape_html(source)}">Back to the source</a>'
		f' &middot; <a href="/app/erp-migration">Open the migration studio</a></p>'
		if source
		else '<p><a href="/app/erp-migration">Open the migration studio</a></p>'
	)
	frappe.local.response["type"] = "page"
	frappe.local.response["page_name"] = "erp_migrate_qbo_callback"
	frappe.respond_as_web_page(
		title,
		f'<div style="font-size:15px;line-height:1.6"><p>{body}</p>{link}</div>',
		indicator_color="green" if ok else "red",
	)
