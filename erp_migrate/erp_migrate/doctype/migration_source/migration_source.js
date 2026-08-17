// The Migration Source form relabels its connection fields to match the source
// type, so a REST source asks for an API Key rather than a "Username".

const LABELS = {
	frappe_api: {
		host: "Site URL",
		username: "API Key",
		password: "API Secret",
		database_name: "Not used for REST sources",
	},
	frappe_db: {
		host: "Database host",
		username: "Database user",
		password: "Database password",
		database_name: "Site database name",
	},
	clickhouse: { host: "HTTP host (port 8123)" },
	mongodb: { database_name: "Default database (optional)" },
};

const DEFAULTS = {
	host: "Host",
	port: "Port",
	username: "Username",
	password: "Password",
	database_name: "Default Database",
};

const HINTS = {
	frappe_api:
		"Host is the full site URL, e.g. <code>https://old.frappe.cloud</code>. Generate the API Key and Secret on that site under <b>My Settings → API Access</b>.",
	frappe_db:
		"Point at the MariaDB of the other Frappe site. Its user, password and database name are in that site's <code>site_config.json</code>. Tables appear as DocType names.",
	mongodb:
		"Collections become tables. Paste a full <code>mongodb+srv://</code> string in Connection URI for Atlas.",
	clickhouse: "Use the HTTP port (8123), not the native 9000 port.",
	postgres:
		"Supabase, Neon and RDS are PostgreSQL — tick <b>Use SSL</b>. For Supabase use the <i>session pooler</i> host and the <code>postgres.&lt;project-ref&gt;</code> username.",
};

function applyLabels(frm) {
	const overrides = LABELS[frm.doc.source_type] || {};
	for (const field of Object.keys(DEFAULTS)) {
		frm.set_df_property(field, "label", overrides[field] || DEFAULTS[field]);
	}
	renderGuide(frm);
}

// The same step-by-step guidance the New Source dialog shows, rendered into the
// form's HTML field. It lives in the studio bundle, so pull that in on demand.
function renderGuide(frm) {
	const wrapper = frm.fields_dict.setup_guide && frm.fields_dict.setup_guide.$wrapper;
	if (!wrapper) return;
	const draw = () => {
		if (window.erp_migrate && erp_migrate.guideHtml) {
			wrapper.html(erp_migrate.guideHtml(frm.doc.source_type));
		} else if (HINTS[frm.doc.source_type]) {
			wrapper.html(`<div class="emig-dialog-hint">${HINTS[frm.doc.source_type]}</div>`);
		}
	};
	if (window.erp_migrate && erp_migrate.guideHtml) return draw();
	frappe.require(["erp_migration.bundle.js", "erp_migration.bundle.css"]).then(draw).catch(draw);
}

frappe.ui.form.on("Migration Source", {
	refresh(frm) {
		applyLabels(frm);

		frm.add_custom_button(__("Test Connection"), () =>
			frm.call("run_test").then((r) => {
				const m = r.message || {};
				frappe.msgprint({
					title: __("Connection OK"),
					indicator: "green",
					message: `${m.vendor || ""} ${m.version || ""}<br>${m.database_count || 0} database(s) visible.`,
				});
				frm.reload_doc();
			})
		);

		if (frm.doc.source_type === "sqlite" && frm.doc.dump_file) {
			frm.add_custom_button(__("Ingest Dump"), () =>
				frappe
					.call("erp_migrate.api.source.ingest_dump", { source: frm.doc.name })
					.then(() => frappe.show_alert({ message: __("Ingest queued"), indicator: "blue" }))
			);
		}

		frm.add_custom_button(__("Open Migration Studio"), () => frappe.set_route("erp-migration"));
	},

	source_type(frm) {
		applyLabels(frm);
		const ports = { postgres: 5432, mysql: 3306, frappe_db: 3306, mongodb: 27017, clickhouse: 8123 };
		if (ports[frm.doc.source_type]) frm.set_value("port", ports[frm.doc.source_type]);
		if (frm.doc.source_type === "frappe_api") frm.set_value("port", 0);
	},
});
