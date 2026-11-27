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

		if (frm.doc.source_type === "quickbooks" && !frm.is_new()) {
			frm.add_custom_button(__("Connect to QuickBooks"), () => connectQuickBooks(frm))
				.addClass("btn-primary");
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


// QuickBooks needs an OAuth round trip. Intuit will only redirect to an HTTPS
// address, which a local bench does not have -- so both routes are offered:
// the real redirect, and pasting what the OAuth Playground hands you.
function connectQuickBooks(frm) {
	frappe
		.call("erp_migrate.api.source.quickbooks_auth_url", { source: frm.doc.name })
		.then((r) => {
			const { url, redirect_uri } = r.message || {};
			const d = new frappe.ui.Dialog({
				title: __("Connect to QuickBooks"),
				size: "large",
				fields: [
					{ fieldtype: "HTML", fieldname: "intro" },
					{ fieldtype: "Section Break", label: __("Option A — authorise now") },
					{
						fieldtype: "Data",
						fieldname: "callback_url",
						label: __("Paste the URL Intuit redirected you to"),
						description: __("It contains ?code=…&realmId=… — copy the whole address bar."),
					},
					{ fieldtype: "Section Break", label: __("Option B — paste from the OAuth Playground") },
					{ fieldtype: "Data", fieldname: "refresh_token", label: __("Refresh Token") },
					{ fieldtype: "Data", fieldname: "realm_id", label: __("Realm ID (Company ID)") },
				],
				primary_action_label: __("Save connection"),
				primary_action: async (values) => {
					try {
						if (values.callback_url) {
							await frappe.call("erp_migrate.api.source.quickbooks_exchange", {
								source: frm.doc.name,
								callback_url: values.callback_url,
							});
						} else if (values.refresh_token && values.realm_id) {
							await frappe.call("erp_migrate.api.source.quickbooks_set_tokens", {
								source: frm.doc.name,
								refresh_token: values.refresh_token,
								realm_id: values.realm_id,
							});
						} else {
							frappe.throw(__("Fill in either the redirect URL, or the refresh token and Realm ID."));
						}
						d.hide();
						frappe.show_alert({ message: __("QuickBooks connected"), indicator: "green" });
						frm.reload_doc();
					} catch (e) {
						// the server message already explains it; keep the dialog open
					}
				},
			});

			d.fields_dict.intro.$wrapper.html(`
				<div class="emig-guide">
					<div class="emig-guide__head">
						<span class="emig-guide__badge">Connect</span>
						<span class="emig-guide__title">Authorise this app against your company</span>
					</div>
					<ol class="emig-guide__steps">
						<li><span class="emig-guide__n">1</span><span>
							Add this exact <b>Redirect URI</b> to your app at developer.intuit.com
							(Keys &amp; credentials):<br>
							<code>${frappe.utils.escape_html(redirect_uri || "")}</code>
						</span></li>
						<li><span class="emig-guide__n">2</span><span>
							<a href="${url}" target="_blank" rel="noopener"><b>Open the QuickBooks authorisation page</b></a>
							and pick the company.
						</span></li>
						<li><span class="emig-guide__n">3</span><span>
							Copy the URL it lands on into <b>Option A</b> below and save.
						</span></li>
					</ol>
					<div class="emig-guide__warn">
						No public HTTPS address for this bench? Intuit cannot redirect back to it. Use
						<b>Option B</b>: get a refresh token from Intuit's OAuth Playground and paste it
						with the Realm ID — the connector refreshes it from then on.
					</div>
				</div>`);
			d.show();
		});
}
