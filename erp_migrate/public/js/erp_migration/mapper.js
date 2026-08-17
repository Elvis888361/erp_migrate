// The drawer that opens when a wire is selected: per-column field mapping,
// naming strategy, conflict handling and transforms.

import api from "./api";
import { close as closeFieldPicker, openFieldPicker } from "./fieldpicker";

const SCORE_CLASS = (s) => (s >= 80 ? "is-strong" : s >= 55 ? "is-fair" : "is-weak");

export class Mapper {
	constructor(host, { canvas, onChange }) {
		this.host = host;
		this.canvas = canvas;
		this.onChange = onChange;
		this.link = null;
		this.cache = new Map(); // doctype -> fields
		this.host.classList.add("emig-drawer");
		this.close();
	}

	close() {
		closeFieldPicker();
		this.link = null;
		this.host.hidden = true;
		this.host.innerHTML = "";
	}

	/** Which target fields are already claimed, and by which source column. */
	_usedBy(exceptColumn) {
		const out = {};
		for (const m of this.link.field_map || []) {
			if (!m.target_field || m.source_column === exceptColumn) continue;
			out[m.target_field] = m.source_column || "constant";
		}
		return out;
	}

	/** Render the searchable trigger that replaces a native <select>. */
	_picker(attr, column, selectedFieldname) {
		const field = this.target.fields.find((f) => f.fieldname === selectedFieldname);
		const label = field
			? `${field.label}${field.reqd ? " *" : ""} · ${field.fieldtype}`
			: "— not mapped —";
		return `
			<button type="button" class="emig-picker ${field ? "" : "is-empty"}"
				${attr}="${frappe.utils.escape_html(column)}"
				title="${frappe.utils.escape_html(label)}">
				<span class="emig-picker__label">${frappe.utils.escape_html(label)}</span>
				<span class="emig-picker__caret">▾</span>
			</button>`;
	}

	async open(link, source) {
		if (!link) return this.close();
		this.link = link;
		this.source = source;
		this.host.hidden = false;
		this.host.innerHTML = `<div class="emig-drawer__loading">Loading mapping…</div>`;

		const from = this.canvas.nodes.get(link.from);
		const to = this.canvas.nodes.get(link.to);
		if (!from || !to) return this.close();
		this.from = from;
		this.to = to;

		const [profile, target] = await Promise.all([
			api.profileTable(source, from.database, from.label, from.schema),
			this._fields(to.label),
		]);
		this.profile = profile;
		this.target = target;

		if (!link.field_map?.length) await this.autoMap({ silent: true });
		this.render();
	}

	async _fields(doctype) {
		if (!this.cache.has(doctype)) this.cache.set(doctype, await api.doctypeFields(doctype));
		return this.cache.get(doctype);
	}

	async autoMap({ silent = false } = {}) {
		const result = await api.matchFields(this.profile.columns, this.to.label, this.profile.samples);
		this.suggestions = result;
		const map = [];
		for (const [column, s] of Object.entries(result.suggestions)) {
			if (s.best && s.best.score >= 55) {
				map.push({
					source_column: column,
					target_field: s.best.fieldname,
					transform: s.best.transform || "",
					score: s.best.score,
					reason: s.best.reason,
				});
			}
		}
		this.link.field_map = map;

		// a mostly-unique source column makes the best document name
		const unique = this.profile.columns.find((c) => c.profile?.unique && c.profile.shape !== "empty");
		if (unique && this.link.options.name_strategy === "hash") {
			this.link.options.name_strategy = "source_column";
			this.link.options.name_column = unique.name;
		}

		this.link.score = map.length
			? Math.round(map.reduce((a, m) => a + (m.score || 0), 0) / map.length)
			: 0;
		this.canvas.drawWires();
		this.onChange?.();
		if (!silent) {
			this.render();
			frappe.show_alert({
				message: __("Mapped {0} of {1} columns", [map.length, this.profile.columns.length]),
				indicator: "green",
			});
		}
	}

	render() {
		const link = this.link;
		const opts = link.options;
		const targetFields = this.target.fields;
		const mapped = new Map(link.field_map.map((m) => [m.source_column, m]));
		const constants = link.field_map.filter((m) => !m.source_column);

		const requiredMissing = targetFields.filter(
			(f) =>
				f.reqd &&
				!f.auto_filled &&
				!link.field_map.some((m) => m.target_field === f.fieldname) &&
				!(this.target.istable && ["parent", "parenttype", "parentfield"].includes(f.fieldname))
		);

		this.host.innerHTML = `
			<div class="emig-drawer__head">
				<div>
					<div class="emig-drawer__title">
						<span class="emig-pill emig-pill--source">${frappe.utils.escape_html(this.from.label)}</span>
						<span class="emig-arrow">→</span>
						<span class="emig-pill emig-pill--target">${frappe.utils.escape_html(this.to.label)}</span>
					</div>
					<div class="emig-drawer__sub">
						${this.profile.total_rows?.toLocaleString() ?? "?"} source rows ·
						${link.field_map.length} mapped ·
						${this.target.fields.length} target fields
					</div>
				</div>
				<button class="emig-icon-btn" data-act="close">×</button>
			</div>

			<div class="emig-drawer__tools">
				<button class="emig-btn emig-btn--primary emig-btn--sm" data-act="automap">Auto-map</button>
				<button class="emig-btn emig-btn--sm" data-act="clear">Clear</button>
				<button class="emig-btn emig-btn--sm" data-act="constant">+ Constant</button>
				<button class="emig-btn emig-btn--sm emig-btn--danger" data-act="unlink">Delete wire</button>
			</div>

			${
				requiredMissing.length
					? `<div class="emig-warn">
							<b>${requiredMissing.length} required field${requiredMissing.length === 1 ? "" : "s"} unmapped:</b>
							${requiredMissing.map((f) => frappe.utils.escape_html(f.label)).join(", ")}.
							Use <i>+ Constant</i> if the source has no equivalent.
						</div>`
					: ""
			}

			<div class="emig-drawer__section">How to write</div>
			<div class="emig-modes">
				<label class="emig-mode ${(opts.write_mode || "raw") === "raw" ? "is-on" : ""}">
					<input type="radio" name="wm-${link.id}" data-opt="write_mode" value="raw"
						${(opts.write_mode || "raw") === "raw" ? "checked" : ""}/>
					<span class="emig-mode__name">Direct SQL</span>
					<span class="emig-mode__desc">Straight INSERT. Very fast. No validation, no hooks,
						no GL/Stock entries. Best for master data.</span>
				</label>
				<label class="emig-mode ${opts.write_mode === "orm" ? "is-on" : ""} ${this.target.istable ? "is-disabled" : ""}">
					<input type="radio" name="wm-${link.id}" data-opt="write_mode" value="orm"
						${opts.write_mode === "orm" ? "checked" : ""} ${this.target.istable ? "disabled" : ""}/>
					<span class="emig-mode__name">ERPNext ORM</span>
					<span class="emig-mode__desc">${
						this.target.istable
							? "Unavailable: child rows belong to a parent Document."
							: "Real Documents. Validation, naming series and hooks run; submitting creates GL / Stock entries. Slower."
					}</span>
				</label>
			</div>

			<div class="emig-drawer__section">Row options</div>
			<div class="emig-opts">
				<label>Document name
					<select data-opt="name_strategy">
						<option value="hash" ${opts.name_strategy === "hash" ? "selected" : ""}>Generated id</option>
						<option value="source_column" ${opts.name_strategy === "source_column" ? "selected" : ""}>From a source column</option>
						<option value="prefix_counter" ${opts.name_strategy === "prefix_counter" ? "selected" : ""}>Prefix + counter</option>
					</select>
				</label>
				<label class="${opts.name_strategy === "source_column" ? "" : "is-hidden"}">Name column
					<select data-opt="name_column">
						${this.profile.columns
							.map(
								(c) =>
									`<option value="${c.name}" ${c.name === opts.name_column ? "selected" : ""}>${
										frappe.utils.escape_html(c.name)
									}${c.profile?.unique ? " (unique)" : ""}</option>`
							)
							.join("")}
					</select>
				</label>
				<label class="${opts.name_strategy === "prefix_counter" ? "" : "is-hidden"}">Prefix
					<input data-opt="name_prefix" value="${frappe.utils.escape_html(opts.name_prefix || "")}" placeholder="CUST"/>
				</label>
				<label>If it already exists
					<select data-opt="on_conflict">
						<option value="skip" ${opts.on_conflict === "skip" ? "selected" : ""}>Skip the row</option>
						<option value="update" ${opts.on_conflict === "update" ? "selected" : ""}>Update it</option>
					</select>
				</label>
				<label>Docstatus
					<select data-opt="docstatus">
						<option value="0" ${String(opts.docstatus) === "0" ? "selected" : ""}>Draft (0)</option>
						<option value="1" ${String(opts.docstatus) === "1" ? "selected" : ""}>Submitted (1)</option>
						<option value="2" ${String(opts.docstatus) === "2" ? "selected" : ""}>Cancelled (2)</option>
					</select>
				</label>
				<label>Row limit
					<input data-opt="limit" type="number" min="0" value="${opts.limit || 0}" placeholder="0 = all"/>
				</label>
				<label class="emig-opts__wide">Source filter (SQL WHERE)
					<input data-opt="where" value="${frappe.utils.escape_html(opts.where || "")}" placeholder="state = 'posted' AND date &gt;= '2024-01-01'"/>
				</label>
				<label class="emig-opts__inline">
					<input type="checkbox" data-opt="validate_links" ${opts.validate_links ? "checked" : ""}/>
					Validate Link targets exist (slower, safer)
				</label>
			</div>

			${this.target.istable ? this._childOptions(opts) : ""}

			<div class="emig-drawer__section">
				Column mapping
				<span class="emig-hint">source → target · transform</span>
			</div>
			<div class="emig-map">
				${this.profile.columns.map((c) => this._row(c, mapped.get(c.name))).join("")}
			</div>

			${
				constants.length
					? `<div class="emig-drawer__section">Constants</div>
						<div class="emig-map">${constants.map((m, i) => this._constantRow(m, i)).join("")}</div>`
					: ""
			}
		`;

		this._bind();
	}

	_childOptions(opts) {
		return `
			<div class="emig-drawer__section">Child table wiring</div>
			<div class="emig-opts">
				<label>Parent DocType
					<input data-opt="parent_doctype" value="${frappe.utils.escape_html(opts.parent_doctype || "")}" placeholder="Sales Invoice"/>
				</label>
				<label>Parent field
					<input data-opt="parent_field" value="${frappe.utils.escape_html(opts.parent_field || "")}" placeholder="items"/>
				</label>
				<label>Source column holding the parent name
					<select data-opt="parent_column">
						<option value="">— choose —</option>
						${this.profile.columns
							.map(
								(c) =>
									`<option value="${c.name}" ${c.name === opts.parent_column ? "selected" : ""}>${
										frappe.utils.escape_html(c.name)
									}</option>`
							)
							.join("")}
					</select>
				</label>
			</div>
		`;
	}

	_row(column, mapping) {
		const p = column.profile || {};
		const hint = this.suggestions?.suggestions?.[column.name];
		const suggestion = hint?.best;
		const score = mapping?.score ?? suggestion?.score;
		const sample = (this.profile.samples?.[column.name] || [])
			.filter((v) => v !== null && v !== "")
			.slice(0, 2)
			.map((v) => String(v).slice(0, 22))
			.join(" · ");

		return `
			<div class="emig-maprow ${mapping ? "is-mapped" : ""}" data-column="${frappe.utils.escape_html(column.name)}">
				<div class="emig-maprow__src">
					<div class="emig-maprow__name">${frappe.utils.escape_html(column.name)}</div>
					<div class="emig-maprow__meta">
						<span class="emig-type">${frappe.utils.escape_html((column.type || "").slice(0, 24))}</span>
						${p.shape && p.shape !== "text" ? `<span class="emig-shape">${p.shape}</span>` : ""}
						${column.pk ? `<span class="emig-shape">pk</span>` : ""}
						${hint?.sensitive ? `<span class="emig-shape emig-shape--warn" title="${frappe.utils.escape_html(hint.note || "")}">credential</span>` : ""}
					</div>
					${sample ? `<div class="emig-maprow__sample">${frappe.utils.escape_html(sample)}</div>` : ""}
				</div>
				<div class="emig-maprow__link">
					${
						score != null
							? `<span class="emig-score ${SCORE_CLASS(score)}" title="${frappe.utils.escape_html(
									mapping?.reason || suggestion?.reason || ""
								)}">${Math.round(score)}</span>`
							: `<span class="emig-score is-none">–</span>`
					}
				</div>
				<div class="emig-maprow__tgt">
					${this._picker("data-map", column.name, mapping?.target_field)}
					<input class="emig-transform" data-transform="${frappe.utils.escape_html(column.name)}"
						value="${frappe.utils.escape_html(mapping?.transform || "")}"
						placeholder="transform (upper, not, prefix:X…)"/>
				</div>
			</div>
		`;
	}

	_constantRow(mapping, index) {
		return `
			<div class="emig-maprow is-constant" data-constant="${index}">
				<div class="emig-maprow__src">
					<input class="emig-constval" data-constval="${index}"
						value="${frappe.utils.escape_html(mapping.constant ?? "")}" placeholder="fixed value"/>
					<div class="emig-maprow__meta"><span class="emig-shape">constant</span></div>
				</div>
				<div class="emig-maprow__link"><span class="emig-score is-const">=</span></div>
				<div class="emig-maprow__tgt">
					${this._picker("data-constfield", String(index), mapping.target_field)}
					<button class="emig-btn emig-btn--sm emig-btn--danger" data-delconst="${index}">Remove</button>
				</div>
			</div>
		`;
	}

	_bind() {
		const link = this.link;

		this.host.querySelector('[data-act="close"]').onclick = () => this.close();
		this.host.querySelector('[data-act="automap"]').onclick = () => this.autoMap();
		this.host.querySelector('[data-act="clear"]').onclick = () => {
			link.field_map = [];
			link.score = 0;
			this.canvas.drawWires();
			this.onChange?.();
			this.render();
		};
		this.host.querySelector('[data-act="unlink"]').onclick = () => {
			this.canvas.removeLink(link.id);
			this.close();
		};
		this.host.querySelector('[data-act="constant"]').onclick = () => {
			link.field_map.push({ source_column: null, target_field: "", constant: "" });
			this.onChange?.();
			this.render();
		};

		this.host.querySelectorAll("[data-opt]").forEach((el) => {
			el.onchange = () => {
				const key = el.dataset.opt;
				link.options[key] = el.type === "checkbox" ? el.checked : el.value;
				this.onChange?.();
				if (key === "name_strategy") this.render();
			};
		});

		this.host.querySelectorAll("[data-map]").forEach((el) => {
			el.onclick = () => {
				const column = el.dataset.map;
				const current = link.field_map.find((m) => m.source_column === column);
				openFieldPicker(el, {
					fields: this.target.fields,
					selected: current?.target_field,
					usedBy: this._usedBy(column),
					onPick: (value) => {
						const existing = link.field_map.find((m) => m.source_column === column);
						if (!value) {
							link.field_map = link.field_map.filter((m) => m.source_column !== column);
						} else if (existing) {
							existing.target_field = value;
							existing.score = null;
						} else {
							link.field_map.push({ source_column: column, target_field: value, transform: "" });
						}
						this._recount();
						this.render();
					},
				});
			};
		});

		this.host.querySelectorAll("[data-transform]").forEach((el) => {
			el.onchange = () => {
				const column = el.dataset.transform;
				const existing = link.field_map.find((m) => m.source_column === column);
				if (existing) {
					existing.transform = el.value;
					this.onChange?.();
				}
			};
		});

		this.host.querySelectorAll("[data-constfield]").forEach((el) => {
			el.onclick = () => {
				const index = Number(el.dataset.constfield);
				const consts = link.field_map.filter((m) => !m.source_column);
				openFieldPicker(el, {
					fields: this.target.fields,
					selected: consts[index]?.target_field,
					usedBy: this._usedBy(null),
					onPick: (value) => {
						const rows = link.field_map.filter((m) => !m.source_column);
						if (rows[index]) rows[index].target_field = value || "";
						this._recount();
						this.render();
					},
				});
			};
		});
		this.host.querySelectorAll("[data-constval]").forEach((el) => {
			el.onchange = () => {
				const consts = link.field_map.filter((m) => !m.source_column);
				consts[Number(el.dataset.constval)].constant = el.value;
				this.onChange?.();
			};
		});
		this.host.querySelectorAll("[data-delconst]").forEach((el) => {
			el.onclick = () => {
				const consts = link.field_map.filter((m) => !m.source_column);
				const victim = consts[Number(el.dataset.delconst)];
				link.field_map = link.field_map.filter((m) => m !== victim);
				this._recount();
				this.render();
			};
		});
	}

	_recount() {
		const scored = this.link.field_map.filter((m) => m.score);
		this.link.score = scored.length
			? Math.round(scored.reduce((a, m) => a + m.score, 0) / scored.length)
			: this.link.field_map.length
				? 70
				: 0;
		this.canvas.drawWires();
		this.onChange?.();
	}
}
