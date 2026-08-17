// Dry run report and the live import monitor.

import api from "./api";

const fmt = (n) => (n == null ? "—" : Number(n).toLocaleString());

export class Runner {
	constructor({ canvas, getSource, getProject }) {
		this.canvas = canvas;
		this.getSource = getSource;
		this.getProject = getProject;
	}

	/** Turn canvas links into the mapping payload the backend expects. */
	buildMappings() {
		const out = [];
		for (const link of this.canvas.links.values()) {
			const from = this.canvas.nodes.get(link.from);
			const to = this.canvas.nodes.get(link.to);
			if (!from || !to) continue;
			const o = link.options || {};
			out.push({
				source_table: from.label,
				source_database: from.database,
				source_schema: from.schema || null,
				target_doctype: to.label,
				field_map: link.field_map || [],
				write_mode: o.write_mode || "raw",
				name_strategy: o.name_strategy || "hash",
				name_column: o.name_column,
				name_prefix: o.name_prefix,
				on_conflict: o.on_conflict || "skip",
				docstatus: Number(o.docstatus || 0),
				where: o.where || "",
				limit: Number(o.limit || 0),
				validate_links: !!o.validate_links,
				parent_doctype: o.parent_doctype,
				parent_field: o.parent_field,
				parent_column: o.parent_column,
			});
		}
		return out;
	}

	async dryRun() {
		const mappings = this.buildMappings();
		if (!mappings.length) {
			return frappe.msgprint(__("Draw at least one wire from a source table to a DocType first."));
		}

		const dialog = new frappe.ui.Dialog({
			title: __("Dry run"),
			size: "extra-large",
			fields: [{ fieldtype: "HTML", fieldname: "body" }],
		});
		dialog.fields_dict.body.$wrapper.html(
			`<div class="emig-report"><div class="emig-drawer__loading">Checking every mapping against live data…</div></div>`
		);
		dialog.show();

		let report;
		try {
			report = await api.dryRun(this.getSource(), mappings);
		} catch (e) {
			dialog.fields_dict.body.$wrapper.html(
				`<div class="emig-report"><div class="emig-warn is-err">${frappe.utils.escape_html(
					e.message || String(e)
				)}</div></div>`
			);
			return;
		}

		dialog.fields_dict.body.$wrapper.html(this._reportHtml(report));
		if (report.ok) {
			dialog.set_primary_action(__("Import now"), () => {
				dialog.hide();
				this.startImport();
			});
		}
	}

	_reportHtml(report) {
		const rows = report.results
			.map(
				(r) => `
			<div class="emig-report__table ${r.ok ? "is-ok" : "is-bad"}">
				<div class="emig-report__head">
					<span class="emig-step">${r.position || ""}</span>
					<span class="emig-pill emig-pill--source">${frappe.utils.escape_html(r.source_table)}</span>
					<span class="emig-arrow">→</span>
					<span class="emig-pill emig-pill--target">${frappe.utils.escape_html(r.target_doctype)}</span>
					<span class="emig-mode-tag ${r.write_mode === "orm" ? "is-orm" : "is-raw"}">${
						r.write_mode === "orm" ? "ORM" : "Direct SQL"
					}</span>
					<span class="emig-report__count">${fmt(r.source_rows)} rows · ${r.mapped_fields} fields</span>
				</div>
				${r.issues.map((i) => `<div class="emig-warn is-err">✕ ${frappe.utils.escape_html(i)}</div>`).join("")}
				${r.warnings.map((w) => `<div class="emig-warn">! ${frappe.utils.escape_html(w)}</div>`).join("")}
				${r.preview.length ? this._previewTable(r.preview) : ""}
			</div>`
			)
			.join("");

		const orderBlock =
			(report.order || []).length > 1
				? `<div class="emig-order">
						<div class="emig-order__title">Import order</div>
						<ol class="emig-order__list">${report.order
							.map((d) => `<li>${frappe.utils.escape_html(d)}</li>`)
							.join("")}</ol>
						<details class="emig-order__why">
							<summary>Why this order</summary>
							<ul>${(report.order_explained || [])
								.map((l) => `<li>${frappe.utils.escape_html(l)}</li>`)
								.join("")}</ul>
						</details>
						${
							(report.cycles || []).length
								? `<div class="emig-warn">Circular dependency: ${report.cycles
										.map((c) => frappe.utils.escape_html(c.join(" ↔ ")))
										.join("; ")}. Import one side first, then re-run to fill the links.</div>`
								: ""
						}
					</div>`
				: "";

		return `
			<div class="emig-report">
				${orderBlock}
				<div class="emig-report__summary ${report.ok ? "is-ok" : "is-bad"}">
					${
						report.ok
							? `Ready to import <b>${fmt(report.total_rows)}</b> rows across ${report.results.length} table(s).`
							: `Fix the blocking issues below before importing.`
					}
				</div>
				${
					(report.modes_used || []).includes("raw")
						? `<details class="emig-caveats">
								<summary>What Direct SQL does not do</summary>
								<ul>${report.caveats.map((c) => `<li>${frappe.utils.escape_html(c)}</li>`).join("")}</ul>
							</details>`
						: ""
				}
				${
					(report.modes_used || []).includes("orm")
						? `<details class="emig-caveats">
								<summary>What ERPNext ORM mode does</summary>
								<ul>${(report.orm_notes || []).map((c) => `<li>${frappe.utils.escape_html(c)}</li>`).join("")}</ul>
							</details>`
						: ""
				}
				${rows}
			</div>`;
	}

	_previewTable(preview) {
		const cols = Object.keys(preview[0] || {});
		return `
			<div class="emig-preview">
				<table>
					<thead><tr>${cols.map((c) => `<th>${frappe.utils.escape_html(c)}</th>`).join("")}</tr></thead>
					<tbody>
						${preview
							.map(
								(row) =>
									`<tr>${cols
										.map(
											(c) =>
												`<td>${
													row[c] === null || row[c] === undefined
														? '<span class="emig-null">null</span>'
														: frappe.utils.escape_html(String(row[c]).slice(0, 60))
												}</td>`
										)
										.join("")}</tr>`
							)
							.join("")}
					</tbody>
				</table>
			</div>`;
	}

	async startImport() {
		const mappings = this.buildMappings();
		if (!mappings.length) return;

		const total = mappings.length;
		const raw = mappings.filter((m) => (m.write_mode || "raw") === "raw").length;
		const orm = total - raw;
		const detail = [
			raw ? __("{0} via Direct SQL (no validation, no hooks, no GL/Stock entries)", [raw]) : "",
			orm ? __("{0} via the ERPNext ORM (full validation; submitted docs post to the ledger)", [orm]) : "",
		]
			.filter(Boolean)
			.join("<br>");
		const confirmed = await new Promise((resolve) => {
			frappe.confirm(
				__("Import {0} table mapping(s)?", [total]) + "<br><br>" + detail,
				() => resolve(true),
				() => resolve(false)
			);
		});
		if (!confirmed) return;

		const { run } = await api.startImport(this.getSource(), mappings, this.getProject());
		this._monitor(run, mappings);
	}

	_monitor(runName, mappings) {
		const dialog = new frappe.ui.Dialog({
			title: __("Importing"),
			size: "large",
			fields: [{ fieldtype: "HTML", fieldname: "body" }],
		});
		const $body = dialog.fields_dict.body.$wrapper;
		const state = mappings.map((m) => ({
			table: m.source_table,
			doctype: m.target_doctype,
			read: 0,
			written: 0,
			skipped: 0,
			done: false,
		}));

		const paint = (status = "Running") => {
			$body.html(`
				<div class="emig-run">
					<div class="emig-run__status">${frappe.utils.escape_html(status)} · <code>${runName}</code></div>
					${state
						.map(
							(s) => `
						<div class="emig-run__row ${s.done ? "is-done" : ""}">
							<div class="emig-run__name">
								<span class="emig-pill emig-pill--source">${frappe.utils.escape_html(s.table)}</span>
								<span class="emig-arrow">→</span>
								<span class="emig-pill emig-pill--target">${frappe.utils.escape_html(s.doctype)}</span>
							</div>
							<div class="emig-run__bar"><div style="width:${
								s.read ? Math.min(100, (s.written / Math.max(s.read, 1)) * 100) : 0
							}%"></div></div>
							<div class="emig-run__nums">
								<b>${fmt(s.written)}</b> written
								${s.skipped ? `· <span class="emig-skip">${fmt(s.skipped)} skipped</span>` : ""}
							</div>
							${
								s.error
									? `<div class="emig-warn is-err">${frappe.utils.escape_html(s.error)}</div>`
									: ""
							}
						</div>`
						)
						.join("")}
				</div>`);
		};
		paint("Queued");
		dialog.show();

		const handler = (d) => {
			if (d.run !== runName) return;
			const row = state[d.index];
			if (row && (d.stage === "progress" || d.stage === "table_done")) {
				row.read = d.read ?? row.read;
				row.written = d.written ?? row.written;
				row.skipped = d.skipped ?? row.skipped;
				if (d.stage === "table_done") row.done = true;
			}
			if (d.stage === "table_failed") {
				const row = state[d.index];
				if (row) {
					row.done = true;
					row.failed = true;
					row.error = d.error;
				}
				paint();
				return;
			}
			if (d.stage === "done") {
				paint(d.status);
				frappe.realtime.off("erp_migrate_progress", handler);
				const anyFailed = state.some((s) => s.failed) || /Partial|Failed/i.test(d.status || "");
				if (anyFailed) {
					dialog.set_primary_action(__("Retry failed tables"), async () => {
						const r = await api.retryRun(runName);
						dialog.hide();
						frappe.show_alert({
							message: __("Retrying {0} table(s)", [r.tables]),
							indicator: "blue",
						});
						this._monitor(r.run, mappings.filter((m) => true));
					});
				} else {
					dialog.set_primary_action(__("Open run log"), () => {
						dialog.hide();
						frappe.set_route("Form", "Migration Run", runName);
					});
				}
				dialog.set_secondary_action_label(__("Undo this run"));
				dialog.set_secondary_action(async () => {
					const r = await api.undoRun(runName);
					frappe.show_alert({
						message: __("Removed {0} rows", [r.deleted]),
						indicator: "orange",
					});
					dialog.hide();
				});
				return;
			}
			if (d.stage === "failed") {
				paint(`Failed: ${d.error}`);
				frappe.realtime.off("erp_migrate_progress", handler);
				return;
			}
			paint();
		};
		frappe.realtime.on("erp_migrate_progress", handler);
	}
}
