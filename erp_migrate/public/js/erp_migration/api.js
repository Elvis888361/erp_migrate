// Thin wrappers over the whitelisted python endpoints.
// Everything returns a promise resolving to `message`.

// A frappe.call that is aborted mid-flight (page transition, navigation)
// resolves with undefined rather than rejecting, so unwrap defensively --
// otherwise callers blow up on `undefined.map(...)`.
const call = (method, args = {}, opts = {}) =>
	frappe
		.call({ method: `erp_migrate.api.${method}`, args, ...opts })
		.then((r) => (r && r.message !== undefined ? r.message : null));

export const api = {
	// ---- sources -----------------------------------------------------
	vendors: () => call("source.vendors"),
	listSources: () => call("project.list_sources"),
	testSource: (source) => call("source.test_source", { source }),
	listDatabases: (source) => call("source.list_databases", { source }),
	listTables: (source, database) => call("source.list_tables", { source, database }),
	listColumns: (source, database, table, schema) =>
		call("source.list_columns", { source, database, table, schema }),
	preview: (source, database, table, schema, limit = 25) =>
		call("source.preview", { source, database, table, schema, limit }),
	tableCount: (source, database, table, schema) =>
		call("source.table_count", { source, database, table, schema }, { freeze: false }),
	profileTable: (source, database, table, schema, sample = 200) =>
		call("source.profile_table", { source, database, table, schema, sample }),
	ingestDump: (source) => call("source.ingest_dump", { source }),

	// ---- erpnext target ----------------------------------------------
	listDoctypes: (search = "", module = "", limit = 400) =>
		call("target.list_doctypes", { search, module, limit }),
	doctypeFields: (doctype) => call("target.doctype_fields", { doctype }),
	listModules: () => call("target.list_modules"),

	// ---- matching ------------------------------------------------------
	matchTables: (tables, doctypes = null, limit = 5) =>
		call("match.match_tables", { tables, doctypes, limit }),
	matchFields: (source_columns, doctype, samples = null) =>
		call("match.match_fields", { source_columns, doctype, samples }),

	// ---- projects ------------------------------------------------------
	listProjects: () => call("project.list_projects"),
	loadProject: (name) => call("project.load_project", { name }),
	saveProject: (name, project_name, source, canvas) =>
		call("project.save_project", { name, project_name, source, canvas }),
	deleteProject: (name) => call("project.delete_project", { name }),

	// ---- import --------------------------------------------------------
	transforms: () => call("importer.list_transforms"),
	dryRun: (source, mappings, sample_size = 200) =>
		call("importer.dry_run", { source, mappings, sample_size }, { freeze: false }),
	planOrder: (source, mappings) => call("importer.plan_order", { source, mappings }),
	startImport: (source, mappings, project, stop_on_error = 0) =>
		call("importer.start_import", { source, mappings, project, stop_on_error }),
	retryRun: (run_name, only_failed = 1) =>
		call("importer.retry_run", { run_name, only_failed }),
	recentRuns: (limit = 10) => call("project.recent_runs", { limit }),
	runDetail: (name) => call("project.run_detail", { name }),
	undoRun: (name) => call("project.undo_run", { name }),
};

export default api;
