// The node canvas: pan, zoom, node dragging, and wire drawing.
//
// Coordinate spaces
//   screen  -- clientX/clientY from pointer events
//   world   -- what nodes are positioned in; screen = world * k + offset
// `toWorld` is the only place the two are reconciled.

const SVG_NS = "http://www.w3.org/2000/svg";
const NODE_WIDTH = 268;
const MIN_SCALE = 0.2;
const MAX_SCALE = 2.4;
const GRID = 24;

let idCounter = 0;
export const uid = (prefix = "n") => `${prefix}${Date.now().toString(36)}${(idCounter++).toString(36)}`;

export class Canvas {
	constructor(host, options = {}) {
		this.host = host;
		this.on = options.on || {};
		this.view = { x: 80, y: 80, k: 1 };
		this.nodes = new Map(); // id -> node model
		this.links = new Map(); // id -> link model
		this.elements = new Map(); // id -> {el, portOut, portIn}
		this.selection = new Set();
		this.pendingWire = null;

		this._build();
		this._bindPointer();
		this._bindKeys();
	}

	// ------------------------------------------------------------------ //
	// scaffolding
	// ------------------------------------------------------------------ //
	_build() {
		this.host.classList.add("emig-canvas");
		this.host.innerHTML = `
			<div class="emig-grid"></div>
			<svg class="emig-wires">
				<defs class="emig-defs">
					<filter id="emig-glow" x="-50%" y="-50%" width="200%" height="200%">
						<feGaussianBlur stdDeviation="3" result="b"/>
						<feMerge><feMergeNode in="b"/><feMergeNode in="SourceGraphic"/></feMerge>
					</filter>
				</defs>
				<g class="emig-wire-layer"></g>
			</svg>
			<div class="emig-world"></div>
			<div class="emig-marquee" hidden></div>
		`;
		this.grid = this.host.querySelector(".emig-grid");
		this.svg = this.host.querySelector(".emig-wires");
		this.wireLayer = this.host.querySelector(".emig-wire-layer");
		this.world = this.host.querySelector(".emig-world");
		this.marquee = this.host.querySelector(".emig-marquee");
		this._applyView();
	}

	_applyView() {
		const { x, y, k } = this.view;
		const t = `translate(${x}px, ${y}px) scale(${k})`;
		this.world.style.transform = t;
		this.wireLayer.setAttribute("transform", `translate(${x} ${y}) scale(${k})`);
		this.grid.style.backgroundSize = `${GRID * k}px ${GRID * k}px`;
		this.grid.style.backgroundPosition = `${x}px ${y}px`;
		this.on.viewChange?.(this.view);
	}

	toWorld(clientX, clientY) {
		const rect = this.host.getBoundingClientRect();
		return {
			x: (clientX - rect.left - this.view.x) / this.view.k,
			y: (clientY - rect.top - this.view.y) / this.view.k,
		};
	}

	// ------------------------------------------------------------------ //
	// nodes
	// ------------------------------------------------------------------ //
	addNode(model) {
		const node = {
			id: model.id || uid(model.kind === "source" ? "s" : "t"),
			kind: model.kind,
			x: model.x ?? 0,
			y: model.y ?? 0,
			...model,
		};
		this.nodes.set(node.id, node);
		this._renderNode(node);
		this.drawWires();
		this.on.change?.();
		return node;
	}

	_renderNode(node) {
		const el = document.createElement("div");
		el.className = `emig-node emig-node--${node.kind}`;
		el.dataset.id = node.id;
		el.style.left = `${node.x}px`;
		el.style.top = `${node.y}px`;
		el.style.width = `${NODE_WIDTH}px`;
		el.innerHTML = this._nodeMarkup(node);
		this.world.appendChild(el);
		this.elements.set(node.id, {
			el,
			portOut: el.querySelector(".emig-port--out"),
			portIn: el.querySelector(".emig-port--in"),
		});
	}

	/** Update just the row-count chip once an exact count arrives. */
	setNodeRows(id, rows, { counting = false } = {}) {
		const node = this.nodes.get(id);
		const entry = this.elements.get(id);
		if (!node || !entry) return;
		node.rows = rows;
		node.counting = counting;
		const stats = entry.el.querySelector(".emig-node__stats");
		const chip = stats?.querySelector("[data-rows]");
		if (chip) chip.innerHTML = Canvas.rowsLabel(node);
	}

	static rowsLabel(node) {
		if (node.counting) return `<span class="emig-counting">counting…</span>`;
		if (node.rows == null) return `<b>—</b> rows`;
		return `<b>${Number(node.rows).toLocaleString()}</b> rows`;
	}

	_nodeMarkup(node) {
		const cols = node.columns?.length ?? node.field_count ?? 0;
		const sub =
			node.kind === "source"
				? `${node.database || ""}${node.schema ? " · " + node.schema : ""}`
				: node.module || "";
		const icon = node.kind === "source" ? "▤" : "◆";
		const badge = node.istable ? `<span class="emig-chip emig-chip--child">child table</span>` : "";

		return `
			<div class="emig-node__bar"></div>
			<div class="emig-node__head" data-drag="1">
				<span class="emig-node__icon">${icon}</span>
				<div class="emig-node__titles">
					<div class="emig-node__title" title="${frappe.utils.escape_html(node.label)}">
						${frappe.utils.escape_html(node.label)}
					</div>
					<div class="emig-node__sub">${frappe.utils.escape_html(sub)}</div>
				</div>
				<button class="emig-node__close" title="Remove from canvas">×</button>
			</div>
			<div class="emig-node__stats">
				<span data-rows>${Canvas.rowsLabel(node)}</span>
				<span data-cols><b>${cols}</b> ${node.kind === "source" ? "columns" : "fields"}</span>
				${badge}
			</div>
			<div class="emig-node__cols"></div>
			${node.kind === "source" ? '<div class="emig-port emig-port--out" title="Drag to a DocType"></div>' : ""}
			${node.kind === "target" ? '<div class="emig-port emig-port--in"></div>' : ""}
		`;
	}

	/** Show the first few column names inside the card. */
	setNodeColumns(id, columns) {
		const node = this.nodes.get(id);
		const entry = this.elements.get(id);
		if (!node || !entry) return;
		node.columns = columns;
		const box = entry.el.querySelector(".emig-node__cols");
		box.innerHTML = columns
			.slice(0, 6)
			.map(
				(c) => `
				<div class="emig-col">
					<span class="emig-col__name">${frappe.utils.escape_html(c.name || c.fieldname)}</span>
					<span class="emig-col__type">${frappe.utils.escape_html(
						(c.type || c.fieldtype || "").toString().slice(0, 18)
					)}</span>
				</div>`
			)
			.join("");
		if (columns.length > 6) {
			box.insertAdjacentHTML(
				"beforeend",
				`<div class="emig-col emig-col--more">+ ${columns.length - 6} more</div>`
			);
		}
		const colChip = entry.el.querySelector("[data-cols]");
		if (colChip) {
			colChip.innerHTML = `<b>${columns.length}</b> ${node.kind === "source" ? "columns" : "fields"}`;
		}
		this.drawWires();
	}

	removeNode(id) {
		for (const [lid, link] of this.links) {
			if (link.from === id || link.to === id) this.links.delete(lid);
		}
		this.elements.get(id)?.el.remove();
		this.elements.delete(id);
		this.nodes.delete(id);
		this.selection.delete(id);
		this.drawWires();
		this.on.change?.();
	}

	hasSourceNode(table, database) {
		for (const n of this.nodes.values()) {
			if (n.kind === "source" && n.label === table && n.database === database) return n;
		}
		return null;
	}

	hasTargetNode(doctype) {
		for (const n of this.nodes.values()) {
			if (n.kind === "target" && n.label === doctype) return n;
		}
		return null;
	}

	// ------------------------------------------------------------------ //
	// links
	// ------------------------------------------------------------------ //
	addLink(fromId, toId, extra = {}) {
		const from = this.nodes.get(fromId);
		const to = this.nodes.get(toId);
		if (!from || !to) return null;
		if (from.kind !== "source" || to.kind !== "target") {
			frappe.show_alert({ message: __("Wires run from a source table to a DocType."), indicator: "orange" });
			return null;
		}
		for (const l of this.links.values()) {
			if (l.from === fromId && l.to === toId) return l;
		}
		const link = {
			id: uid("l"),
			from: fromId,
			to: toId,
			field_map: [],
			options: { write_mode: "raw", name_strategy: "hash", on_conflict: "skip", docstatus: 0 },
			score: null,
			...extra,
		};
		this.links.set(link.id, link);
		this.drawWires();
		this.on.change?.();
		this.on.linkAdded?.(link);
		return link;
	}

	removeLink(id) {
		this.links.delete(id);
		this.drawWires();
		this.on.change?.();
	}

	anchor(nodeId, side) {
		const node = this.nodes.get(nodeId);
		const entry = this.elements.get(nodeId);
		if (!node || !entry) return { x: 0, y: 0 };
		const h = entry.el.offsetHeight || 120;
		return {
			x: side === "out" ? node.x + NODE_WIDTH : node.x,
			y: node.y + h / 2,
		};
	}

	drawWires() {
		const paths = [];
		const gradients = [];
		for (const link of this.links.values()) {
			const a = this.anchor(link.from, "out");
			const b = this.anchor(link.to, "in");
			const score = link.score;
			const cls = score == null ? "" : score >= 80 ? "is-strong" : score >= 55 ? "is-fair" : "is-weak";
			const selected = this.selection.has(link.id) ? " is-selected" : "";
			const mapped = (link.field_map || []).length;
			const mid = { x: (a.x + b.x) / 2, y: (a.y + b.y) / 2 };
			// user-space gradient per wire: objectBoundingBox units collapse on a
			// horizontal path (zero-height bbox) and the stroke vanishes
			const gid = `emig-grad-${link.id}`;
			gradients.push(
				`<linearGradient id="${gid}" gradientUnits="userSpaceOnUse"
					x1="${a.x}" y1="${a.y}" x2="${b.x}" y2="${b.y}">
					<stop offset="0%" stop-color="var(--emig-source)"/>
					<stop offset="100%" stop-color="var(--emig-target)"/>
				</linearGradient>`
			);
			// fair/weak wires get a flat warning colour from CSS -- an inline
			// style would outrank those rules, so only gradient the good ones
			const stroke = cls === "is-fair" || cls === "is-weak" ? "" : ` style="stroke: url(#${gid})"`;
			paths.push(`
				<g class="emig-wire ${cls}${selected}" data-link="${link.id}">
					<path class="emig-wire__hit" d="${bezier(a, b)}"/>
					<path class="emig-wire__line"${stroke} d="${bezier(a, b)}"/>
					<circle class="emig-wire__dot" r="3.5">
						<animateMotion dur="2.6s" repeatCount="indefinite" path="${bezier(a, b)}"/>
					</circle>
					<g class="emig-wire__badge" transform="translate(${mid.x} ${mid.y})">
						<rect x="-30" y="-13" width="60" height="26" rx="13"/>
						<text y="4" text-anchor="middle">${mapped} ${mapped === 1 ? "field" : "fields"}</text>
					</g>
				</g>
			`);
		}
		if (this.pendingWire) {
			paths.push(
				`<path class="emig-wire__ghost" d="${bezier(this.pendingWire.a, this.pendingWire.b)}"/>`
			);
		}
		// keep the glow filter, swap the per-wire gradients
		const defs = this.host.querySelector(".emig-defs");
		defs.querySelectorAll("linearGradient").forEach((g) => g.remove());
		defs.insertAdjacentHTML("beforeend", gradients.join(""));
		this.wireLayer.innerHTML = paths.join("");
	}

	// ------------------------------------------------------------------ //
	// interaction
	// ------------------------------------------------------------------ //
	_bindPointer() {
		let mode = null; // pan | node | wire | marquee
		let start = null;
		let dragNodes = [];
		let wireFrom = null;
		let moved = false;

		const down = (e) => {
			if (e.button === 2) return;
			const nodeEl = e.target.closest(".emig-node");
			const port = e.target.closest(".emig-port--out");
			const wire = e.target.closest(".emig-wire");
			const close = e.target.closest(".emig-node__close");
			moved = false;

			if (close && nodeEl) {
				this.removeNode(nodeEl.dataset.id);
				e.preventDefault();
				return;
			}

			if (port && nodeEl) {
				mode = "wire";
				wireFrom = nodeEl.dataset.id;
				const a = this.anchor(wireFrom, "out");
				this.pendingWire = { a, b: a, from: wireFrom };
				this.host.classList.add("is-wiring");
				e.preventDefault();
				return;
			}

			if (wire) {
				this.selection.clear();
				this.selection.add(wire.dataset.link);
				this.drawWires();
				this.on.linkSelected?.(this.links.get(wire.dataset.link));
				e.preventDefault();
				return;
			}

			if (nodeEl && e.target.closest("[data-drag]")) {
				mode = "node";
				const id = nodeEl.dataset.id;
				if (!this.selection.has(id)) {
					if (!e.shiftKey) this.selection.clear();
					this.selection.add(id);
				}
				this._paintSelection();
				dragNodes = [...this.selection]
					.filter((sid) => this.nodes.has(sid))
					.map((sid) => ({ id: sid, ox: this.nodes.get(sid).x, oy: this.nodes.get(sid).y }));
				start = this.toWorld(e.clientX, e.clientY);
				this.on.nodeSelected?.(this.nodes.get(id));
				e.preventDefault();
				return;
			}

			if (!nodeEl) {
				mode = e.shiftKey ? "marquee" : "pan";
				start = { x: e.clientX, y: e.clientY, vx: this.view.x, vy: this.view.y };
				if (mode === "pan") this.host.classList.add("is-panning");
				if (mode === "marquee") {
					this.marquee.hidden = false;
					const rect = this.host.getBoundingClientRect();
					start.mx = e.clientX - rect.left;
					start.my = e.clientY - rect.top;
				}
			}
		};

		const move = (e) => {
			if (!mode) return;
			moved = true;

			if (mode === "pan") {
				this.view.x = start.vx + (e.clientX - start.x);
				this.view.y = start.vy + (e.clientY - start.y);
				this._applyView();
				return;
			}

			if (mode === "node") {
				const now = this.toWorld(e.clientX, e.clientY);
				const dx = now.x - start.x;
				const dy = now.y - start.y;
				for (const d of dragNodes) {
					const node = this.nodes.get(d.id);
					node.x = e.altKey ? d.ox + dx : Math.round((d.ox + dx) / GRID) * GRID;
					node.y = e.altKey ? d.oy + dy : Math.round((d.oy + dy) / GRID) * GRID;
					const el = this.elements.get(d.id).el;
					el.style.left = `${node.x}px`;
					el.style.top = `${node.y}px`;
				}
				this.drawWires();
				return;
			}

			if (mode === "wire") {
				this.pendingWire.b = this.toWorld(e.clientX, e.clientY);
				const over = e.target.closest(".emig-node--target");
				this.host.querySelectorAll(".emig-node--target").forEach((n) =>
					n.classList.toggle("is-drop-target", n === over)
				);
				this.drawWires();
				return;
			}

			if (mode === "marquee") {
				const rect = this.host.getBoundingClientRect();
				const cx = e.clientX - rect.left;
				const cy = e.clientY - rect.top;
				Object.assign(this.marquee.style, {
					left: `${Math.min(cx, start.mx)}px`,
					top: `${Math.min(cy, start.my)}px`,
					width: `${Math.abs(cx - start.mx)}px`,
					height: `${Math.abs(cy - start.my)}px`,
				});
			}
		};

		const up = (e) => {
			if (mode === "wire") {
				const target = e.target.closest(".emig-node--target");
				if (target) this.addLink(wireFrom, target.dataset.id);
				this.pendingWire = null;
				this.host.classList.remove("is-wiring");
				this.host.querySelectorAll(".is-drop-target").forEach((n) =>
					n.classList.remove("is-drop-target")
				);
				this.drawWires();
			}

			if (mode === "marquee") {
				const box = this.marquee.getBoundingClientRect();
				this.selection.clear();
				for (const [id, entry] of this.elements) {
					const r = entry.el.getBoundingClientRect();
					if (r.left < box.right && r.right > box.left && r.top < box.bottom && r.bottom > box.top)
						this.selection.add(id);
				}
				this.marquee.hidden = true;
				this._paintSelection();
			}

			if (mode === "pan" && !moved) {
				this.selection.clear();
				this._paintSelection();
				this.drawWires();
				this.on.cleared?.();
			}

			if (mode === "node" && moved) this.on.change?.();

			this.host.classList.remove("is-panning");
			mode = null;
			dragNodes = [];
		};

		this.host.addEventListener("mousedown", down);
		window.addEventListener("mousemove", move);
		window.addEventListener("mouseup", up);

		this.host.addEventListener(
			"wheel",
			(e) => {
				e.preventDefault();
				const rect = this.host.getBoundingClientRect();
				const px = e.clientX - rect.left;
				const py = e.clientY - rect.top;
				if (e.ctrlKey || e.metaKey || Math.abs(e.deltaY) > Math.abs(e.deltaX)) {
					const factor = Math.exp(-e.deltaY * 0.0015);
					this.zoomAt(px, py, this.view.k * factor);
				} else {
					this.view.x -= e.deltaX;
					this.view.y -= e.deltaY;
					this._applyView();
				}
			},
			{ passive: false }
		);

		this.host.addEventListener("dblclick", (e) => {
			const wire = e.target.closest(".emig-wire");
			if (wire) this.on.linkOpened?.(this.links.get(wire.dataset.link));
		});
	}

	_bindKeys() {
		this._keyHandler = (e) => {
			if (!this.host.isConnected || this.host.closest(".hide") ) return;
			const typing = /input|textarea|select/i.test(e.target.tagName) || e.target.isContentEditable;
			if (typing) return;
			if (e.key === "Delete" || e.key === "Backspace") {
				if (!this.selection.size) return;
				e.preventDefault();
				for (const id of [...this.selection]) {
					if (this.nodes.has(id)) this.removeNode(id);
					else if (this.links.has(id)) this.removeLink(id);
				}
				this.selection.clear();
			}
			if (e.key === "0" && (e.metaKey || e.ctrlKey)) {
				e.preventDefault();
				this.fit();
			}
		};
		document.addEventListener("keydown", this._keyHandler);
	}

	_paintSelection() {
		for (const [id, entry] of this.elements) {
			entry.el.classList.toggle("is-selected", this.selection.has(id));
		}
	}

	// ------------------------------------------------------------------ //
	// view helpers
	// ------------------------------------------------------------------ //
	zoomAt(px, py, k) {
		const next = Math.min(MAX_SCALE, Math.max(MIN_SCALE, k));
		const wx = (px - this.view.x) / this.view.k;
		const wy = (py - this.view.y) / this.view.k;
		this.view.k = next;
		this.view.x = px - wx * next;
		this.view.y = py - wy * next;
		this._applyView();
	}

	zoomBy(factor) {
		const rect = this.host.getBoundingClientRect();
		this.zoomAt(rect.width / 2, rect.height / 2, this.view.k * factor);
	}

	fit(padding = 90) {
		if (!this.nodes.size) {
			this.view = { x: 80, y: 80, k: 1 };
			return this._applyView();
		}
		let minX = Infinity, minY = Infinity, maxX = -Infinity, maxY = -Infinity;
		for (const [id, node] of this.nodes) {
			const h = this.elements.get(id)?.el.offsetHeight || 140;
			minX = Math.min(minX, node.x);
			minY = Math.min(minY, node.y);
			maxX = Math.max(maxX, node.x + NODE_WIDTH);
			maxY = Math.max(maxY, node.y + h);
		}
		const rect = this.host.getBoundingClientRect();
		const k = Math.min(
			MAX_SCALE,
			Math.max(
				MIN_SCALE,
				Math.min((rect.width - padding * 2) / (maxX - minX), (rect.height - padding * 2) / (maxY - minY))
			)
		);
		this.view.k = k;
		this.view.x = (rect.width - (maxX - minX) * k) / 2 - minX * k;
		this.view.y = (rect.height - (maxY - minY) * k) / 2 - minY * k;
		this._applyView();
	}

	/** Drop position for a new node so cards never land on top of each other.
	 *  Measures the real height of existing cards -- a 40-column table is much
	 *  taller than a 3-column one, so a fixed row pitch overlaps. */
	nextSlot(kind) {
		const rect = this.host.getBoundingClientRect();
		const baseX = kind === "source" ? 40 : 40 + Math.max(520, (rect.width / this.view.k) * 0.45);
		let y = 40;
		for (const node of this.nodes.values()) {
			if (node.kind !== kind) continue;
			const h = this.elements.get(node.id)?.el.offsetHeight || 200;
			y = Math.max(y, node.y + h + 32);
		}
		return { x: baseX, y };
	}

	/** Push a node down until it no longer overlaps others in its column. */
	avoidOverlap(id) {
		const node = this.nodes.get(id);
		const entry = this.elements.get(id);
		if (!node || !entry) return;
		const h = entry.el.offsetHeight || 200;
		let moved = true;
		let guard = 0;
		while (moved && guard++ < 50) {
			moved = false;
			for (const [otherId, other] of this.nodes) {
				if (otherId === id || other.kind !== node.kind) continue;
				const oh = this.elements.get(otherId)?.el.offsetHeight || 200;
				const overlaps = node.y < other.y + oh + 16 && other.y < node.y + h + 16;
				if (overlaps) {
					node.y = other.y + oh + 32;
					moved = true;
				}
			}
		}
		entry.el.style.top = `${node.y}px`;
		this.drawWires();
	}

	serialize() {
		return {
			nodes: [...this.nodes.values()].map((n) => ({
				id: n.id,
				kind: n.kind,
				x: n.x,
				y: n.y,
				label: n.label,
				database: n.database,
				schema: n.schema,
				module: n.module,
				istable: n.istable,
				rows: n.rows,
			})),
			links: [...this.links.values()],
			view: this.view,
		};
	}

	load(state) {
		this.nodes.clear();
		this.links.clear();
		this.elements.clear();
		this.selection.clear();
		this.world.innerHTML = "";
		for (const n of state.nodes || []) {
			this.nodes.set(n.id, n);
			this._renderNode(n);
		}
		for (const l of state.links || []) this.links.set(l.id, l);
		if (state.view) this.view = state.view;
		this._applyView();
		this.drawWires();
	}

	destroy() {
		document.removeEventListener("keydown", this._keyHandler);
	}
}

/** Horizontal cubic bezier between two anchor points. */
function bezier(a, b) {
	const dx = Math.max(60, Math.abs(b.x - a.x) * 0.5);
	return `M ${a.x} ${a.y} C ${a.x + dx} ${a.y}, ${b.x - dx} ${b.y}, ${b.x} ${b.y}`;
}
