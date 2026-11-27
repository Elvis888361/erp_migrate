import os

import frappe
from frappe import _
from frappe.model.document import Document
from frappe.utils import now_datetime


class MigrationSource(Document):
	def validate(self):
		if self.source_type == "sqlite":
			if not self.dump_file:
				frappe.throw(_("Attach a .sql, .sql.gz, .sqlite or .db file."))
		else:
			if not self.host:
				self.host = "127.0.0.1"
			if not self.port:
				from erp_migrate.connectors import get_connector_class

				self.port = get_connector_class(self.source_type).default_port

	def on_trash(self):
		"""Remove the scratch database we generated for this source."""
		if self.scratch_path and "erp_migrate" in self.scratch_path and os.path.exists(self.scratch_path):
			try:
				os.remove(self.scratch_path)
			except OSError:
				pass

	# ------------------------------------------------------------------ #
	def dump_file_path(self) -> str:
		"""Absolute path of the attached dump."""
		if not self.dump_file:
			frappe.throw(_("No dump file attached."))
		path = self.dump_file
		if path.startswith("/private/files/"):
			return frappe.get_site_path(path.lstrip("/"))
		if path.startswith("/files/"):
			return frappe.get_site_path("public", path.lstrip("/"))
		return path

	def get_config(self) -> dict:
		"""The dict every connector is constructed from."""
		config = {
			"source_type": self.source_type,
			"host": self.host,
			"port": self.port,
			"username": self.username,
			"database": self.database_name,
			"timeout": self.timeout or 10,
			"logical_name": self.source_name,
			"use_ssl": bool(self.get("use_ssl")),
			"uri": self.get("uri"),
			"auth_source": self.get("auth_source"),
			# QuickBooks OAuth. source_name lets the connector write a rotated
			# refresh token back to this document.
			"source_name": self.name,
			"environment": self.get("environment"),
			"realm_id": self.get("realm_id"),
			"access_token": self.get("access_token"),
			"token_expires": self.get("token_expires"),
		}
		if self.source_type == "quickbooks":
			config["refresh_token"] = self.get_password("refresh_token", raise_exception=False) or ""
		if self.source_type != "sqlite":
			config["password"] = self.get_password("password", raise_exception=False) or ""
		else:
			if self.ingest_status != "Ready" or not self.scratch_path:
				frappe.throw(
					_("This dump has not been ingested yet (status: {0}). Run Ingest first.").format(
						self.ingest_status
					)
				)
			config["file_path"] = self.scratch_path
		return config

	@frappe.whitelist()
	def run_test(self) -> dict:
		frappe.only_for("System Manager")
		from erp_migrate.connectors import get_connector

		try:
			with get_connector(self.get_config()) as conn:
				result = conn.test()
			self.db_set("connection_ok", 1)
			self.db_set("server_version", (result.get("version") or "")[:140])
			self.db_set(
				"test_log",
				_("OK -- {0} database(s) visible").format(result.get("database_count")),
			)
		except Exception as e:
			self.db_set("connection_ok", 0)
			self.db_set("test_log", str(e)[:500])
			frappe.db.commit()
			raise
		finally:
			self.db_set("last_tested_on", now_datetime())
			frappe.db.commit()
		return result
