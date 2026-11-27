// The two rails flanking the canvas: source explorer (left), DocType palette (right).

import api from "./api";
import { guideHtml } from "./guides";

const fmt = (n) => (n == null ? "—" : Number(n).toLocaleString());

export class SourcePanel {
	constructor(host, { onAdd, onSourceChange }) {
		this.host = host;
		this.onAdd = onAdd;
		this.onSourceChange = onSourceChange;
		this.source = null;
		this.database = null;
		this.tables = [];
		this._build();
		this.refreshSources();
	}

	_build() {
		this.host.innerHTML = `
			<div class="emig-rail__head">
				<div class="emig-rail__title">Source</div>
				<button class="emig-icon-btn" data-act="new" title="New source">+</button>
			</div>
			<div class="emig-rail__body">
				<select class="emig-select" data-el="source"></select>
				<div class="emig-rail__actions">
					<button class="emig-btn emig-btn--sm" data-act="test">Test</button>
					<button class="emig-btn emig-btn--sm" data-act="ingest">Ingest dump</button>
					<button class="emig-btn emig-btn--sm" data-act="edit">Edit</button>
				</div>
				<div class="emig-status" data-el="status"></div>
				<div class="emig-rail__label">Databases</div>
				<div class="emig-list emig-list--dbs" data-el="dbs"></div>
				<div class="emig-rail__label">
					Tables <span class="emig-count" data-el="tcount"></span>
				</div>
				<input class="emig-input" data-el="tsearch" placeholder="Filter tables…"/>
				<div class="emig-list emig-list--tables" data-el="tables"></div>
			</div>
		`;
		this.el = {};
		this.host.querySelectorAll("[data-el]").forEach((n) => (this.el[n.dataset.el] = n));

		this.host.addEventListener("click", (e) => {
			const act = e.target.closest("[data-act]")?.dataset.act;
			if (act === "new") this.newSource();
			if (act === "test") this.testSource();
			if (act === "ingest") this.ingest();
			if (act === "edit" && this.source)
				frappe.set_route("Form", "Migration Source", this.source);

			const db = e.target.closest("[data-db]");
			if (db) this.selectDatabase(db.dataset.db);

			const row = e.target.closest("[data-table]");
			if (row) {
				const t = this.tables.find((x) => x.name === row.dataset.table);
				if (t) this.onAdd(t, this.database);
			}
		});

		this.el.source.addEventListener("change", () => this.selectSource(this.el.source.value));
		this.el.tsearch.addEventListener("input", () => this.renderTables());
	}

	async refreshSources(preferred) {
		const sources = (await api.listSources()) || [];
		this.sources = sources;
		this.el.source.innerHTML =
			`<option value="">Choose a source…</option>` +
			sources
				.map(
					(s) =>
						`<option value="${frappe.utils.escape_html(s.name)}">${frappe.utils.escape_html(
							s.source_name
						)} — ${s.source_type}</option>`
				)
				.join("");
		const pick = preferred || this.source;
		if (pick && sources.some((s) => s.name === pick)) {
			this.el.source.value = pick;
			await this.selectSource(pick);
		}
	}

	async selectSource(name) {
		this.source = name || null;
		this.database = null;
		this.tables = [];
		this.el.dbs.innerHTML = "";
		this.el.tables.innerHTML = "";
		this.el.tcount.textContent = "";
		this.onSourceChange?.(this.source);
		if (!name) return this.setStatus("");

		const meta = this.sources.find((s) => s.name === name);
		if (meta?.source_type === "sqlite" && meta.ingest_status !== "Ready") {
			return this.setStatus(
				`Dump not ingested yet (${meta.ingest_status || "Not Started"}). Press <b>Ingest dump</b>.`,
				"warn"
			);
		}

		this.setStatus("Loading databases…");
		try {
			const dbs = await api.listDatabases(name);
			this.databases = dbs;
			this.el.dbs.innerHTML = dbs
				.map(
					(d) => `
					<div class="emig-item" data-db="${frappe.utils.escape_html(d.name)}">
						<span class="emig-item__name">${frappe.utils.escape_html(d.name)}</span>
						<span class="emig-item__meta">${d.table_count == null ? "" : d.table_count + " tbl"} ${
							d.size_mb ? "· " + d.size_mb + " MB" : ""
						}</span>
					</div>`
				)
				.join("");
			this.setStatus(`${dbs.length} database${dbs.length === 1 ? "" : "s"}`, "ok");
			if (dbs.length === 1) this.selectDatabase(dbs[0].name);
		} catch (e) {
			this.setStatus(e.message || "Could not list databases", "err");
		}
	}

	async selectDatabase(db) {
		this.database = db;
		this.host.querySelectorAll("[data-db]").forEach((n) =>
			n.classList.toggle("is-active", n.dataset.db === db)
		);
		this.setStatus(`Loading tables in ${db}…`);
		try {
			this.tables = await api.listTables(this.source, db);
			this.renderTables();
			this.setStatus(`${this.tables.length} tables in ${db}`, "ok");
		} catch (e) {
			this.setStatus(e.message || "Could not list tables", "err");
		}
	}

	renderTables() {
		const q = (this.el.tsearch.value || "").toLowerCase();
		const shown = this.tables.filter((t) => !q || t.name.toLowerCase().includes(q));
		this.el.tcount.textContent = `${shown.length}/${this.tables.length}`;
		this.el.tables.innerHTML =
			shown
				.map(
					(t) => `
				<div class="emig-item emig-item--table" data-table="${frappe.utils.escape_html(t.name)}" draggable="true">
					<span class="emig-item__name">${frappe.utils.escape_html(t.name)}</span>
					<span class="emig-item__meta">${t.rows == null ? "?" : fmt(t.rows) + (t.approx ? "~" : "")}</span>
				</div>`
				)
				.join("") || `<div class="emig-empty">No tables match.</div>`;
	}

	setStatus(html, kind = "") {
		this.el.status.className = `emig-status ${kind ? "is-" + kind : ""}`;
		this.el.status.innerHTML = html;
	}

	async testSource() {
		if (!this.source) return;
		this.setStatus("Testing…");
		try {
			const r = await api.testSource(this.source);
			this.setStatus(`${r.vendor} ${r.version || ""} · ${r.database_count} database(s)`, "ok");
			await this.selectSource(this.source);
		} catch (e) {
			this.setStatus(e.message || "Connection failed", "err");
		}
	}

	async ingest() {
		if (!this.source) return;
		await api.ingestDump(this.source);
		this.setStatus("Ingesting dump… this runs in the background.", "warn");
		frappe.realtime.on("erp_migrate_ingest", (d) => {
			if (d.source !== this.source) return;
			if (d.failed) return this.setStatus(`Ingest failed: ${d.error}`, "err");
			if (d.done || d.percent >= 100) {
				this.setStatus(`Ingested ${d.tables ?? "?"} tables, ${fmt(d.rows)} rows.`, "ok");
				this.refreshSources(this.source);
			} else {
				this.setStatus(`Ingesting… ${d.percent}% · ${d.tables || 0} tables`, "warn");
			}
		});
	}

	newSource() {
		const d = new frappe.ui.Dialog({
			title: __("New migration source"),
			size: "large",
			fields: [
				{ fieldname: "source_name", label: __("Name"), fieldtype: "Data", reqd: 1 },
				{
					fieldname: "preset",
					label: __("Preset (optional)"),
					fieldtype: "Select",
					options: [
						{ value: "", label: __("— none —") },
						{ value: "supabase", label: "Supabase" },
						{ value: "neon", label: "Neon" },
						{ value: "rds_postgres", label: "AWS RDS (PostgreSQL)" },
						{ value: "planetscale", label: "PlanetScale / hosted MySQL" },
						{ value: "mongo_atlas", label: "MongoDB Atlas" },
						{ value: "quickbooks_sandbox", label: "QuickBooks Online (sandbox)" },
						{ value: "quickbooks_production", label: "QuickBooks Online (live company)" },
						{ value: "frappe_cloud", label: "Frappe Cloud site" },
					],
					onchange: () => applyPreset(),
				},
				{
					fieldname: "source_type",
					label: __("Type"),
					fieldtype: "Select",
					options: [
						{ value: "postgres", label: "PostgreSQL  (also Supabase, Neon, RDS)" },
						{ value: "mysql", label: "MySQL / MariaDB" },
						{ value: "frappe_db", label: "ERPNext / Frappe site — database" },
						{ value: "frappe_api", label: "ERPNext / Frappe site — REST API" },
						{ value: "mongodb", label: "MongoDB" },
						{ value: "clickhouse", label: "ClickHouse" },
						{ value: "quickbooks", label: "QuickBooks Online" },
						{ value: "sqlite", label: "Upload a dump file" },
					],
					default: "postgres",
					reqd: 1,
					onchange: () => hint(),
				},
				{ fieldtype: "HTML", fieldname: "hint" },

				// One section only. Frappe hides a section whose fields were all
				// hidden at first render and never reconsiders it, so every source
				// type must leave at least one field visible in here -- which a
				// single shared section guarantees.
				{ fieldtype: "Section Break", label: __("Connection") },
				{
					fieldname: "host",
					label: __("Host"),
					fieldtype: "Data",
					default: "127.0.0.1",
					depends_on: "eval:!['sqlite','quickbooks'].includes(doc.source_type)",
					onchange: () => checkPoolerUser(),
				},
				{
					fieldname: "port",
					label: __("Port"),
					fieldtype: "Int",
					depends_on: "eval:!['sqlite','frappe_api','quickbooks'].includes(doc.source_type)",
				},
				{
					fieldname: "database_name",
					label: __("Default database (optional)"),
					fieldtype: "Data",
					depends_on:
						"eval:['postgres','mysql','frappe_db','mongodb','clickhouse'].includes(doc.source_type)",
				},
				{ fieldtype: "Column Break" },
				{
					fieldname: "username",
					label: __("Username"),
					fieldtype: "Data",
					depends_on: "eval:doc.source_type != 'sqlite'",
					onchange: () => checkPoolerUser(),
				},
				{
					fieldname: "password",
					label: __("Password"),
					fieldtype: "Password",
					depends_on: "eval:doc.source_type != 'sqlite'",
				},
				{
					fieldname: "use_ssl",
					label: __("Use SSL / TLS"),
					fieldtype: "Check",
					depends_on:
						"eval:['postgres','mysql','mongodb','clickhouse'].includes(doc.source_type)",
				},
				{
					fieldname: "uri",
					label: __("Connection URI"),
					fieldtype: "Data",
					depends_on: "eval:doc.source_type == 'mongodb'",
					description: __("mongodb+srv://… — overrides host, port and credentials"),
				},
				{
					fieldname: "dump_file",
					label: __("Dump file (.sql, .sql.gz, .sqlite, .db)"),
					fieldtype: "Attach",
					depends_on: "eval:doc.source_type == 'sqlite'",
				},
			],
			primary_action_label: __("Create"),
			primary_action: async (values) => {
				delete values.preset;
				d.hide();
				const doc = await frappe.db.insert({ doctype: "Migration Source", ...values });
				await this.refreshSources(doc.name);
				this.el.source.value = doc.name;
				await this.selectSource(doc.name);
				if (values.source_type === "sqlite") this.ingest();
				else this.testSource();
			},
		});

		const PRESETS = {
			// NB: no username here on purpose. The Supabase pooler identifies the
			// project from a `postgres.<project-ref>` username, and prefilling a
			// bare "postgres" produces "password authentication failed".
			supabase: { source_type: "postgres", port: 5432, database_name: "postgres", use_ssl: 1 },
			neon: { source_type: "postgres", port: 5432, use_ssl: 1 },
			rds_postgres: { source_type: "postgres", port: 5432, use_ssl: 1 },
			planetscale: { source_type: "mysql", port: 3306, use_ssl: 1 },
			mongo_atlas: { source_type: "mongodb", use_ssl: 1 },
			quickbooks_sandbox: { source_type: "quickbooks" },
			quickbooks_production: { source_type: "quickbooks" },
			frappe_cloud: { source_type: "frappe_api" },
		};

		const DEFAULT_PORTS = { postgres: 5432, mysql: 3306, frappe_db: 3306, mongodb: 27017, clickhouse: 8123 };

		// What these four fields actually mean changes with the source type --
		// a box labelled "Username" that wants an api_key is just wrong.
		const LABELS = {
			frappe_api: {
				host: __("Site URL"),
				username: __("API Key"),
				password: __("API Secret"),
			},
			frappe_db: {
				host: __("Database host"),
				username: __("Database user"),
				password: __("Database password"),
				database_name: __("Site database name (e.g. _f736aabe49cb2eec)"),
			},
			mongodb: {
				username: __("Username"),
				password: __("Password"),
				database_name: __("Default database (optional)"),
			},
			clickhouse: { host: __("HTTP host"), username: __("Username"), password: __("Password") },
			quickbooks: {
				username: __("Client ID"),
				password: __("Client Secret"),
			},
		};
		const DEFAULT_LABELS = {
			host: __("Host"),
			port: __("Port"),
			username: __("Username"),
			password: __("Password"),
			database_name: __("Default database (optional)"),
		};

		// Supavisor rejects a bare `postgres` user with a confusing
		// "password authentication failed", so catch it while they are typing.
		const checkPoolerUser = () => {
			const host = (d.get_value("host") || "").toLowerCase();
			const user = (d.get_value("username") || "").trim();
			const control = d.fields_dict.username;
			if (!control) return;
			const isPooler = host.includes("pooler.supabase.com");
			const needsSuffix = isPooler && user && !user.includes(".");
			control.df.description = needsSuffix
				? `<span style="color:var(--red-500,#dc2626)">The Supabase pooler needs
					<b>postgres.&lt;project-ref&gt;</b> — try <code>${frappe.utils.escape_html(user)}.your-project-ref</code>
					(the ref is in Settings → General → Project ID).</span>`
				: isPooler
					? "Format: <code>postgres.&lt;project-ref&gt;</code>"
					: "";
			control.refresh_description?.();
		};

		const relabel = (type) => {
			const overrides = LABELS[type] || {};
			for (const field of Object.keys(DEFAULT_LABELS)) {
				const control = d.fields_dict[field];
				if (!control) continue;
				control.df.label = overrides[field] || DEFAULT_LABELS[field];
				control.refresh();
			}
		};

		const hint = () => {
			const type = d.get_value("source_type");
			// step-by-step guidance, specialised by preset where there is one
			d.fields_dict.hint.$wrapper.html(guideHtml(type, d.get_value("preset")));
			relabel(type);
			checkPoolerUser();
			// The REST connector wants a URL and everything else wants a hostname,
			// so swap the placeholder when moving between them -- but never
			// overwrite something the user actually typed.
			const host = (d.get_value("host") || "").trim();
			const PLACEHOLDERS = ["", "127.0.0.1", "https://"];
			if (PLACEHOLDERS.includes(host)) {
				d.set_value("host", type === "frappe_api" ? "https://" : "127.0.0.1");
			}

			// Frappe stamps `empty-section` (display:none) on a section whose
			// fields were all hidden when the dialog first rendered, and does not
			// re-evaluate it when depends_on later turns them on. Re-running the
			// section refresh puts Options (Default database, SSL, URI) back.
			(d.layout?.sections || []).forEach((section) => section.refresh?.());
			// Same rule as the host: replace a port we put there ourselves, but
			// never a number the user deliberately typed.
			const port = Number(d.get_value("port") || 0);
			const AUTO_PORTS = Object.values(DEFAULT_PORTS).concat([0, 8443, 6543]);
			if (DEFAULT_PORTS[type] && AUTO_PORTS.includes(port)) {
				d.set_value("port", DEFAULT_PORTS[type]);
			}
		};

		const applyPreset = () => {
			const preset = PRESETS[d.get_value("preset")];
			if (!preset) return;
			for (const [k, v] of Object.entries(preset)) d.set_value(k, v);
			hint();
		};

		d.show();
		hint();
	}

}

export class TargetPanel {
	constructor(host, { onAdd }) {
		this.host = host;
		this.onAdd = onAdd;
		this.doctypes = [];
		this._build();
		this.load();
	}

	_build() {
		this.host.innerHTML = `
			<div class="emig-rail__head">
				<div class="emig-rail__title">ERPNext</div>
				<span class="emig-count" data-el="count"></span>
			</div>
			<div class="emig-rail__body">
				<input class="emig-input" data-el="search" placeholder="Search DocTypes…"/>
				<select class="emig-select" data-el="module"></select>
				<label class="emig-check">
					<input type="checkbox" data-el="withrows"/> only DocTypes with data
				</label>
				<div class="emig-list emig-list--doctypes" data-el="list"></div>
			</div>
		`;
		this.el = {};
		this.host.querySelectorAll("[data-el]").forEach((n) => (this.el[n.dataset.el] = n));

		this.host.addEventListener("click", (e) => {
			const row = e.target.closest("[data-doctype]");
			if (row) {
				const dt = this.doctypes.find((d) => d.name === row.dataset.doctype);
				if (dt) this.onAdd(dt);
			}
		});
		this.el.search.addEventListener("input", frappe.utils.debounce(() => this.render(), 150));
		this.el.module.addEventListener("change", () => this.render());
		this.el.withrows.addEventListener("change", () => this.render());
	}

	async load({ retry = 1 } = {}) {
		this.el.list.innerHTML = `<div class="emig-empty">Loading DocTypes…</div>`;
		let rows = null;
		try {
			rows = await api.listDoctypes("", "", 2000);
		} catch (e) {
			rows = null;
		}
		if (!rows || !rows.length) {
			// the first call can be aborted by the desk's own page transition
			if (retry > 0) return setTimeout(() => this.load({ retry: retry - 1 }), 600);
			this.el.list.innerHTML = `<div class="emig-empty">Could not load DocTypes. <a href="#" data-reload="1">Retry</a></div>`;
			this.el.list.querySelector("[data-reload]")?.addEventListener("click", (e) => {
				e.preventDefault();
				this.load();
			});
			return;
		}
		this.doctypes = rows;
		const modules = [...new Set(rows.map((d) => d.module))].filter(Boolean).sort();
		this.el.module.innerHTML =
			`<option value="">All modules</option>` +
			modules.map((m) => `<option>${frappe.utils.escape_html(m)}</option>`).join("");
		this.render();
	}

	render() {
		const q = (this.el.search.value || "").toLowerCase();
		const mod = this.el.module.value;
		const withRows = this.el.withrows.checked;
		const shown = this.doctypes.filter(
			(d) =>
				(!q || d.name.toLowerCase().includes(q)) &&
				(!mod || d.module === mod) &&
				(!withRows || d.rows > 0)
		);
		this.el.count.textContent = `${shown.length}`;
		this.el.list.innerHTML =
			shown
				.slice(0, 400)
				.map(
					(d) => `
				<div class="emig-item emig-item--doctype" data-doctype="${frappe.utils.escape_html(d.name)}">
					<span class="emig-item__name">
						${frappe.utils.escape_html(d.name)}
						${d.istable ? '<span class="emig-tag">child</span>' : ""}
					</span>
					<span class="emig-item__meta">${fmt(d.rows)}</span>
				</div>`
				)
				.join("") || `<div class="emig-empty">Nothing matches.</div>`;
	}
}
