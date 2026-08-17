// Ties the rails, canvas, mapper and runner together into one workspace.

import api from "./api";
import { Canvas } from "./canvas";
import { Mapper } from "./mapper";
import { SourcePanel, TargetPanel } from "./panels";
import { Runner } from "./runner";

export class Studio {
	constructor(wrapper, page) {
		this.page = page;
		this.project = null;
		this.projectName = "Untitled migration";
		this.dirty = false;

		this._layout(wrapper);
		this._boot();
	}

	_layout(wrapper) {
		const root = document.createElement("div");
		root.className = "emig-root";
		root.innerHTML = `
			<div class="emig-rail emig-rail--left" data-el="left"></div>
			<div class="emig-stage">
				<div class="emig-toolbar">
					<input class="emig-title-input" data-el="title" value="Untitled migration"/>
					<span class="emig-saved" data-el="saved"></span>
					<div class="emig-toolbar__spacer"></div>
					<button class="emig-btn emig-btn--sm" data-act="automatch">⚡ Auto-match all</button>
					<button class="emig-btn emig-btn--sm" data-act="dryrun">Dry run</button>
					<button class="emig-btn emig-btn--primary emig-btn--sm" data-act="import">Import</button>
					<span class="emig-toolbar__divider"></span>
					<button class="emig-icon-btn" data-act="fullscreen" title="Focus mode (F) — hide the desk chrome">⛶</button>
					<button class="emig-icon-btn" data-act="zoomout" title="Zoom out">−</button>
					<button class="emig-icon-btn" data-act="zoomin" title="Zoom in">+</button>
					<button class="emig-icon-btn" data-act="fit" title="Fit to screen">⤢</button>
				</div>
				<div class="emig-stage__body">
					<div class="emig-canvas-host" data-el="canvas"></div>
					<div class="emig-drawer" data-el="drawer" hidden></div>
				</div>
				<div class="emig-hintbar">
					<span>Click a table or DocType to place it</span>
					<span>Drag the ● on a source card onto a DocType to wire them</span>
					<span>Click a wire to map fields · Shift-drag to marquee · ⌘0 to fit</span>
				</div>
			</div>
			<div class="emig-rail emig-rail--right" data-el="right"></div>
		`;
		wrapper.appendChild(root);
		this.root = root;
		this.el = {};
		root.querySelectorAll("[data-el]").forEach((n) => (this.el[n.dataset.el] = n));

		root.addEventListener("click", (e) => {
			const act = e.target.closest("[data-act]")?.dataset.act;
			if (!act) return;
			({
				automatch: () => this.autoMatchAll(),
				dryrun: () => this.runner.dryRun(),
				import: () => this.runner.startImport(),
				zoomin: () => this.canvas.zoomBy(1.2),
				zoomout: () => this.canvas.zoomBy(1 / 1.2),
				fit: () => this.canvas.fit(),
				fullscreen: () => this.toggleFullscreen(),
			})[act]?.();
		});

		this.el.title.addEventListener("change", () => {
			this.projectName = this.el.title.value || "Untitled migration";
			this.markDirty();
		});
	}

	/** Focus mode: the studio takes the whole browser window. */
	toggleFullscreen(force) {
		const on = force ?? !document.body.classList.contains("emig-fullscreen");
		document.body.classList.toggle("emig-fullscreen", on);
		this.root.classList.toggle("is-full", on);
		// the canvas viewport just changed size, so the fit is now wrong
		setTimeout(() => this.canvas.fit(), 60);
		if (on && !this._escBound) {
			this._escBound = (e) => {
				// let the field picker have Escape first
				if (e.key === "Escape" && !document.querySelector(".emig-picker-pop:not([hidden])")) {
					this.toggleFullscreen(false);
				}
			};
			document.addEventListener("keydown", this._escBound);
		}
		if (!on && this._escBound) {
			document.removeEventListener("keydown", this._escBound);
			this._escBound = null;
		}
	}

	_boot() {
		this.canvas = new Canvas(this.el.canvas, {
			on: {
				change: () => this.markDirty(),
				linkSelected: (link) => this.mapper.open(link, this.source),
				linkOpened: (link) => this.mapper.open(link, this.source),
				cleared: () => this.mapper.close(),
			},
		});

		this.mapper = new Mapper(this.el.drawer, {
			canvas: this.canvas,
			onChange: () => this.markDirty(),
		});

		this.runner = new Runner({
			canvas: this.canvas,
			getSource: () => this.source,
			getProject: () => this.project,
		});

		this.sourcePanel = new SourcePanel(this.el.left, {
			onSourceChange: (s) => (this.source = s),
			onAdd: (table, database) => this.addSourceTable(table, database),
		});

		this.targetPanel = new TargetPanel(this.el.right, {
			onAdd: (doctype) => this.addTargetDoctype(doctype),
		});

		this._pageActions();
		this._autosave();

		document.addEventListener("keydown", (e) => {
			if (!this.root.isConnected) return;
			const typing = /input|textarea|select/i.test(e.target.tagName) || e.target.isContentEditable;
			if (typing || e.metaKey || e.ctrlKey || e.altKey) return;
			if (e.key === "f" || e.key === "F") {
				e.preventDefault();
				this.toggleFullscreen();
			}
		});
	}

	_pageActions() {
		this.page.set_primary_action(__("Save"), () => this.save(), "es-line-add");
		this.page.add_menu_item(__("Open project…"), () => this.openProject());
		this.page.add_menu_item(__("New project"), () => this.newProject());
		this.page.add_menu_item(__("Recent runs"), () => frappe.set_route("List", "Migration Run"));
		this.page.add_menu_item(__("Sources"), () => frappe.set_route("List", "Migration Source"));
	}

	// ------------------------------------------------------------------ //
	// placing nodes
	// ------------------------------------------------------------------ //
	async addSourceTable(table, database) {
		const existing = this.canvas.hasSourceNode(table.name, database);
		if (existing) return this._flash(existing.id);

		const slot = this.canvas.nextSlot("source");
		const node = this.canvas.addNode({
			kind: "source",
			label: table.name,
			database,
			schema: table.schema,
			rows: table.rows,
			...slot,
		});
		const columns = await api.listColumns(this.source, database, table.name, table.schema);
		this.canvas.setNodeColumns(node.id, columns || []);
		// the card only reaches its real height once columns are in
		this.canvas.avoidOverlap(node.id);

		// The rail shows the planner's estimate (and Postgres reports nothing at
		// all for a table it has never ANALYZEd). Now that this one is on the
		// canvas, get the real number -- without blocking the placement.
		this.canvas.setNodeRows(node.id, null, { counting: true });
		api
			.tableCount(this.source, database, table.name, table.schema)
			.then((r) => this.canvas.setNodeRows(node.id, r ? r.rows : null))
			.catch(() => this.canvas.setNodeRows(node.id, null));
		return node;
	}

	async addTargetDoctype(doctype) {
		const existing = this.canvas.hasTargetNode(doctype.name);
		if (existing) return this._flash(existing.id);

		const slot = this.canvas.nextSlot("target");
		const node = this.canvas.addNode({
			kind: "target",
			label: doctype.name,
			module: doctype.module,
			istable: doctype.istable,
			rows: doctype.rows,
			...slot,
		});
		const meta = await api.doctypeFields(doctype.name);
		this.canvas.setNodeColumns(node.id, meta?.fields || []);
		// doctype_fields returns an exact count, unlike the palette's estimate
		this.canvas.setNodeRows(node.id, meta?.rows ?? null);
		this.canvas.avoidOverlap(node.id);
		return node;
	}

	_flash(id) {
		const el = this.canvas.elements.get(id)?.el;
		if (!el) return;
		el.classList.add("is-flash");
		setTimeout(() => el.classList.remove("is-flash"), 700);
	}

	// ------------------------------------------------------------------ //
	// auto-match everything on the canvas
	// ------------------------------------------------------------------ //
	async autoMatchAll() {
		const sources = [...this.canvas.nodes.values()].filter((n) => n.kind === "source");
		if (!sources.length) {
			return frappe.msgprint(__("Place some source tables on the canvas first."));
		}

		frappe.show_alert({ message: __("Matching {0} tables…", [sources.length]), indicator: "blue" });
		const matches = (await api.matchTables(sources.map((n) => ({ name: n.label })))) || {};

		let wired = 0;
		for (const node of sources) {
			const best = (matches[node.label] || [])[0];
			if (!best || best.score < 55) continue;

			let target = this.canvas.hasTargetNode(best.doctype);
			if (!target) {
				target = await this.addTargetDoctype({
					name: best.doctype,
					module: best.module,
					istable: 0,
					rows: null,
				});
				// line the DocType card up with the table it was matched to,
				// then nudge it down if that lands it on another card
				target.y = node.y;
				this.canvas.elements.get(target.id).el.style.top = `${target.y}px`;
				this.canvas.avoidOverlap(target.id);
			}

			const existing = [...this.canvas.links.values()].find(
				(l) => l.from === node.id && l.to === target.id
			);
			const link = existing || this.canvas.addLink(node.id, target.id);
			if (!link) continue;
			link.score = best.score;

			// fill the field map through the same path the drawer uses
			const profile = await api.profileTable(this.source, node.database, node.label, node.schema);
			if (!profile) continue;
			const result = await api.matchFields(profile.columns, best.doctype, profile.samples);
			if (!result) continue;
			link.field_map = Object.entries(result.suggestions)
				.filter(([, s]) => s.best && s.best.score >= 55)
				.map(([column, s]) => ({
					source_column: column,
					target_field: s.best.fieldname,
					transform: s.best.transform || "",
					score: s.best.score,
					reason: s.best.reason,
				}));
			const unique = profile.columns.find((c) => c.profile?.unique);
			if (unique) {
				link.options.name_strategy = "source_column";
				link.options.name_column = unique.name;
			}
			wired++;
		}

		this.canvas.drawWires();
		this.canvas.fit();
		this.markDirty();
		frappe.show_alert({
			message: __("Wired {0} of {1} tables", [wired, sources.length]),
			indicator: wired ? "green" : "orange",
		});
	}

	// ------------------------------------------------------------------ //
	// persistence
	// ------------------------------------------------------------------ //
	markDirty() {
		this.dirty = true;
		this.el.saved.textContent = "unsaved";
		this.el.saved.className = "emig-saved is-dirty";
	}

	_autosave() {
		setInterval(() => {
			if (this.dirty && this.source) this.save({ silent: true });
		}, 20000);
		window.addEventListener("beforeunload", (e) => {
			if (this.dirty) {
				e.preventDefault();
				e.returnValue = "";
			}
		});
	}

	async save({ silent = false } = {}) {
		if (!this.source) {
			if (!silent) frappe.msgprint(__("Choose a source before saving."));
			return;
		}
		const res = await api.saveProject(
			this.project,
			this.projectName,
			this.source,
			this.canvas.serialize()
		);
		this.project = res.name;
		this.dirty = false;
		this.el.saved.textContent = `saved ${frappe.datetime.str_to_user(res.modified).split(" ")[1] || ""}`;
		this.el.saved.className = "emig-saved";
		if (!silent) frappe.show_alert({ message: __("Project saved"), indicator: "green" });
	}

	async openProject() {
		const projects = await api.listProjects();
		if (!projects.length) return frappe.msgprint(__("No saved projects yet."));
		const d = new frappe.ui.Dialog({
			title: __("Open project"),
			fields: [
				{
					fieldname: "project",
					fieldtype: "Select",
					label: __("Project"),
					options: projects.map((p) => ({
						value: p.name,
						label: `${p.project_name} — ${p.link_count} link(s)`,
					})),
					reqd: 1,
				},
			],
			primary_action_label: __("Open"),
			primary_action: async ({ project }) => {
				d.hide();
				const data = await api.loadProject(project);
				this.project = data.name;
				this.projectName = data.project_name;
				this.el.title.value = data.project_name;
				this.canvas.load(data.canvas || {});
				if (data.source) {
					this.source = data.source;
					await this.sourcePanel.refreshSources(data.source);
				}
				this.dirty = false;
				this.el.saved.textContent = "saved";
				this.el.saved.className = "emig-saved";
			},
		});
		d.show();
	}

	newProject() {
		this.project = null;
		this.projectName = "Untitled migration";
		this.el.title.value = this.projectName;
		this.canvas.load({ nodes: [], links: [] });
		this.mapper.close();
		this.dirty = false;
	}
}
