// Step-by-step setup guidance, rendered into the New Source dialog and the
// Migration Source form. The content changes with the selected source type (and
// with the preset, which is more specific), because "Host" means a different
// thing and lives in a different place for every provider.

const GUIDES = {
	postgres: {
		title: "PostgreSQL",
		lead: "Also covers Supabase, Neon, AWS RDS, Cloud SQL and Timescale — same wire protocol.",
		steps: [
			"<b>Host</b> and <b>Port</b> come from your provider's connection panel. Port is normally <code>5432</code>.",
			"<b>Username</b> / <b>Password</b> are the <i>database role</i>, not your dashboard login.",
			"Tick <b>Use SSL</b> for any hosted provider. A local server usually does not need it.",
			"Leave <b>Default database</b> blank to browse every database on the server.",
		],
		warn:
			"Using a connection pooler? Choose the <b>session</b> pooler (usually port 5432). " +
			"A <b>transaction</b> pooler (6543) cannot hold the server-side cursor this app uses to stream " +
			"large tables — browsing works, then the import fails partway.",
	},

	mysql: {
		title: "MySQL / MariaDB",
		lead: "Including PlanetScale and other hosted MySQL.",
		steps: [
			"<b>Host</b> and <b>Port</b> (default <code>3306</code>).",
			"A user with <code>SELECT</code> on the database you want to read. Nothing more is needed — the source is never written to.",
			"Tick <b>Use SSL</b> for hosted providers.",
			"Leave <b>Default database</b> blank to list every schema on the server.",
		],
	},

	frappe_db: {
		title: "ERPNext / Frappe site — database",
		lead: "Reads another Frappe site straight from its MariaDB. Fast, complete, and tables appear as DocType names so you map <code>Customer → Customer</code>.",
		steps: [
			"Open the source site's config: <code>sites/&lt;site-name&gt;/site_config.json</code>",
			"Copy <code>db_name</code> into <b>both</b> <b>Database user</b> and <b>Site database name</b> — Frappe uses the same value for each.",
			"Copy <code>db_password</code> into <b>Database password</b>.",
			"If that site is on this machine, <b>Host</b> is <code>127.0.0.1</code> and <b>Port</b> is <code>3306</code>.",
		],
		command: "grep db_ sites/<site-name>/site_config.json",
		warn:
			"On macOS the per-site database user is often granted for the local socket only. " +
			"If you get <i>Access denied</i>, use your MariaDB <b>root</b> user with the same database name.",
	},

	frappe_api: {
		title: "ERPNext / Frappe site — REST API",
		lead: "For Frappe Cloud and other managed hosts where the database port is closed.",
		steps: [
			"On the <b>remote</b> site, click your avatar → <b>My Settings</b> → scroll to <b>API Access</b> → <b>Generate Keys</b>.",
			"Copy the <b>api_key</b> into <b>API Key</b>.",
			"The <b>api_secret</b> is shown <i>once</i> — copy it into <b>API Secret</b> before closing the dialog.",
			"<b>Site URL</b> is the full address including <code>https://</code>, e.g. <code>https://old.frappe.cloud</code>.",
			"That user needs read permission on the DocTypes you intend to migrate.",
		],
		warn:
			"The REST API is paginated and considerably slower than a direct database read. " +
			"If you can reach the database port, use <b>ERPNext / Frappe site — database</b> instead.",
	},

	mongodb: {
		title: "MongoDB",
		lead: "Collections become tables. The schema is inferred by sampling documents, and nested keys are flattened to <code>address.city</code> so they map like any other column.",
		steps: [
			"<b>Atlas:</b> Connect → Drivers → copy the <code>mongodb+srv://…</code> string into <b>Connection URI</b>. Host, port and credentials are then ignored.",
			"<b>Self-hosted:</b> fill Host, Port (<code>27017</code>), Username, Password and <b>Auth Database</b> (usually <code>admin</code>).",
			"Leave <b>Default database</b> blank to list every database.",
			"The source filter box takes a JSON query document, e.g. <code>{\"status\": \"posted\"}</code>.",
		],
		warn:
			"Atlas blocks unknown IPs — add this machine under <b>Network Access</b> first, " +
			"or the connection will simply time out.",
	},

	clickhouse: {
		title: "ClickHouse",
		lead: "Connects over the HTTP interface, so no extra driver is required.",
		steps: [
			"<b>Port</b> is <code>8123</code> for HTTP, or <code>8443</code> with <b>Use SSL</b> ticked.",
			"A user with read access is enough; queries are sent with <code>readonly=1</code>.",
			"Leave <b>Default database</b> blank to list all databases.",
			"The source filter box takes a normal SQL <code>WHERE</code> expression.",
		],
		warn:
			"Do <b>not</b> use port <code>9000</code> — that is the native protocol port and will not respond to HTTP.",
	},

	quickbooks: {
		title: "QuickBooks Online",
		lead: "Reads a QuickBooks company over the Accounting API. Entities (Customer, Invoice, Item, Account…) appear as tables, and nested JSON is flattened to <code>BillAddr.City</code> so every value is mappable.",
		steps: [
			"<b>Client ID</b> and <b>Client Secret</b> come from your app at developer.intuit.com → <b>Keys &amp; credentials</b>.",
			"Pick the <b>Environment</b>. Development keys reach only the sandbox company; a real company needs <b>production</b> keys.",
			"Save, then press <b>Connect to QuickBooks</b> on the source. Authorise the company, and the Realm ID and tokens are filled in for you.",
			"No public HTTPS address on this bench? Use Intuit's <b>OAuth Playground</b> instead and paste the refresh token and Realm ID — same result.",
			"Then <b>Test</b>: it should report your company name.",
		],
		warn:
			"The refresh token rotates on every refresh and expires after ~100 days unused — this connector writes the new one back automatically, so let it, and do not paste a stale token over it.",
	},

	sqlite: {
		title: "Upload a dump file",
		lead: "No server and no credentials needed. A <code>.sql</code> dump is translated into a scratch database you can browse like any other source.",
		steps: [
			"Produce a dump on the old system:",
			"Attach the file below — <code>.sql</code>, <code>.sql.gz</code>, <code>.sqlite</code> or <code>.db</code>.",
			"Press <b>Create</b>, then <b>Ingest dump</b>. Translation runs in the background.",
			"Wait for the status to read <b>Ready</b>, then pick a database and start placing tables.",
		],
		command: "mysqldump -u USER -p DBNAME > dump.sql\npg_dump -U USER -d DBNAME > dump.sql",
		warn:
			"Indexes, constraints, triggers and views are dropped during translation — " +
			"table names, column names, column order, original types and all rows are kept, " +
			"which is everything the import needs.",
	},
};

// Presets are more specific than the type they are built on, so they win.
const PRESET_GUIDES = {
	supabase: {
		title: "Supabase",
		lead: "Supabase is PostgreSQL. What matters is picking the right host — there are three, and only one works for streaming imports.",
		steps: [
			"Dashboard → <b>Connect</b> (top bar) → <b>Direct</b> → <b>Connection string</b> → choose <b>Session pooler</b>.",
			"Copy its host into <b>Host</b> — it looks like <code>aws-1-&lt;region&gt;.pooler.supabase.com</code>. Note <code>aws-0</code> and <code>aws-1</code> are different clusters; the wrong one reports <i>tenant not found</i>.",
			"<b>Username</b> must be <code>postgres.&lt;project-ref&gt;</code> — the ref is in Settings → General → <b>Project ID</b>. A bare <code>postgres</code> fails with <i>password authentication failed</i>.",
			"<b>Password</b> is the database password — reset it under Settings → Database if you never noted it.",
			"<b>Default database</b> is <code>postgres</code>, and <b>Use SSL</b> stays ticked.",
		],
		warn:
			"Two traps: the <b>transaction</b> pooler (port 6543) cannot stream large tables, so stay on " +
			"<b>5432</b>; and the direct host <code>db.&lt;ref&gt;.supabase.co</code> is <b>IPv6-only</b>, " +
			"which most machines cannot reach.",
	},
	neon: {
		title: "Neon",
		lead: "Neon is PostgreSQL with compulsory TLS.",
		steps: [
			"Neon dashboard → your project → <b>Connection Details</b>.",
			"Copy the host (<code>ep-…-pooler.&lt;region&gt;.aws.neon.tech</code>) into <b>Host</b>.",
			"Copy the role and password into <b>Username</b> and <b>Password</b>.",
			"<b>Default database</b> is usually <code>neondb</code>. Keep <b>Use SSL</b> ticked.",
		],
	},
	rds_postgres: {
		title: "AWS RDS (PostgreSQL)",
		steps: [
			"RDS console → your instance → <b>Endpoint</b> and <b>Port</b>.",
			"Use the master user, or any role with <code>SELECT</code>.",
			"Keep <b>Use SSL</b> ticked.",
		],
		warn:
			"RDS is firewalled by default — add this machine's IP to the instance's " +
			"<b>security group</b> inbound rules, or the connection will hang and time out.",
	},
	planetscale: {
		title: "PlanetScale / hosted MySQL",
		steps: [
			"Create a password in the PlanetScale dashboard (Settings → Passwords).",
			"Copy host, username and password into the fields below.",
			"Keep <b>Use SSL</b> ticked — PlanetScale refuses plaintext connections.",
		],
	},
	mongo_atlas: {
		title: "MongoDB Atlas",
		steps: [
			"Atlas → <b>Network Access</b> → add this machine's IP address first.",
			"Atlas → <b>Connect</b> → <b>Drivers</b> → copy the <code>mongodb+srv://…</code> string.",
			"Paste it into <b>Connection URI</b> and replace <code>&lt;password&gt;</code> with the real one.",
			"Host, Port and Username are ignored when a URI is set.",
		],
	},
	frappe_cloud: {
		title: "Frappe Cloud site",
		lead: "Frappe Cloud does not expose the database port, so this goes over the REST API.",
		steps: [
			"Log in to the <b>source</b> site (not this one).",
			"Avatar → <b>My Settings</b> → <b>API Access</b> → <b>Generate Keys</b>.",
			"Copy the <b>api_key</b> into <b>API Key</b>, and the <b>api_secret</b> — shown only once — into <b>API Secret</b>.",
			"<b>Site URL</b> is the full <code>https://…</code> address of that site.",
		],
	},
};

/** Build the guide HTML for a source type, optionally overridden by a preset. */
export function guideHtml(sourceType, preset) {
	const guide = (preset && PRESET_GUIDES[preset]) || GUIDES[sourceType];
	if (!guide) return "";

	const steps = (guide.steps || [])
		.map((step, i) => `<li><span class="emig-guide__n">${i + 1}</span><span>${step}</span></li>`)
		.join("");

	return `
		<div class="emig-guide">
			<div class="emig-guide__head">
				<span class="emig-guide__badge">Setup</span>
				<span class="emig-guide__title">${frappe.utils.escape_html(guide.title)}</span>
			</div>
			${guide.lead ? `<div class="emig-guide__lead">${guide.lead}</div>` : ""}
			<ol class="emig-guide__steps">${steps}</ol>
			${
				guide.command
					? `<pre class="emig-guide__cmd">${frappe.utils.escape_html(guide.command)}</pre>`
					: ""
			}
			${guide.warn ? `<div class="emig-guide__warn">${guide.warn}</div>` : ""}
		</div>`;
}

export { GUIDES, PRESET_GUIDES };
