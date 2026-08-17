// A searchable dropdown for choosing a target field.
//
// A native <select> is hopeless once a DocType has 137 fields, and the mapping
// drawer scrolls, so the popup is appended to <body> and positioned fixed --
// otherwise it would be clipped by the drawer's own overflow.

let popup = null;
let state = null;

function ensurePopup() {
	if (popup) return popup;
	popup = document.createElement("div");
	popup.className = "emig-picker-pop";
	popup.hidden = true;
	popup.innerHTML = `
		<input class="emig-picker-pop__search" placeholder="Search fields…" autocomplete="off"/>
		<div class="emig-picker-pop__list"></div>
		<div class="emig-picker-pop__foot">
			<span>↑↓ move · ↵ select · esc close</span>
			<span class="emig-picker-pop__count"></span>
		</div>
	`;
	document.body.appendChild(popup);

	const search = popup.querySelector(".emig-picker-pop__search");
	const list = popup.querySelector(".emig-picker-pop__list");

	search.addEventListener("input", () => render());
	search.addEventListener("keydown", (e) => {
		if (e.key === "Escape") {
			e.preventDefault();
			close();
		} else if (e.key === "ArrowDown" || e.key === "ArrowUp") {
			e.preventDefault();
			move(e.key === "ArrowDown" ? 1 : -1);
		} else if (e.key === "Enter") {
			e.preventDefault();
			commit();
		}
	});

	list.addEventListener("click", (e) => {
		const row = e.target.closest("[data-value]");
		if (!row) return;
		state.active = state.filtered.findIndex((f) => optionValue(f) === row.dataset.value);
		commit();
	});

	// a click anywhere else dismisses; capture phase so it beats other handlers
	document.addEventListener(
		"mousedown",
		(e) => {
			if (!popup || popup.hidden) return;
			if (popup.contains(e.target) || (state && state.anchor.contains(e.target))) return;
			close();
		},
		true
	);
	window.addEventListener("resize", () => close());

	// The popup is position:fixed, so scrolling the drawer underneath it would
	// strand it next to the wrong row. Reposition instead of closing -- and
	// ignore scrolls that come from *inside* the popup, because filtering the
	// list scrolls it, which would otherwise make the picker close the instant
	// you typed anything.
	window.addEventListener(
		"scroll",
		(e) => {
			if (!popup || popup.hidden || !state) return;
			if (popup.contains(e.target)) return;
			const r = state.anchor.getBoundingClientRect();
			if (r.bottom < 0 || r.top > window.innerHeight) return close();
			place(state.anchor);
		},
		true
	);

	return popup;
}

const optionValue = (f) => (f.fieldname === null ? "" : f.fieldname);

function optionLabel(f) {
	if (f.fieldname === null) return "— not mapped —";
	return `${f.label}${f.reqd ? " *" : ""}`;
}

function score(field, query) {
	if (!query) return 0;
	const q = query.toLowerCase();
	const name = (field.fieldname || "").toLowerCase();
	const label = (field.label || "").toLowerCase();
	const type = (field.fieldtype || "").toLowerCase();
	if (name === q || label === q) return 100;
	if (name.startsWith(q) || label.startsWith(q)) return 80;
	if (name.includes(q) || label.includes(q)) return 60;

	// multi-word queries: every word must appear somewhere
	const words = q.split(/\s+/).filter(Boolean);
	if (words.length > 1 && words.every((w) => name.includes(w) || label.includes(w))) return 50;

	if (type.includes(q)) return 30;

	// Subsequence match, so "cusnam" finds customer_name and "suppinv" finds
	// Supplier Invoice No -- which lives under the fieldname `bill_no`, so the
	// label has to be searched too or label-only matches are invisible.
	const tight = q.replace(/[^a-z0-9]/g, "");
	for (const hay of [name.replace(/[^a-z0-9]/g, ""), label.replace(/[^a-z0-9]/g, "")]) {
		let i = 0;
		for (const ch of hay) if (ch === tight[i]) i++;
		if (i === tight.length) return 20;
	}
	return -1;
}

function render() {
	const search = popup.querySelector(".emig-picker-pop__search");
	const list = popup.querySelector(".emig-picker-pop__list");
	const query = search.value.trim();

	const scored = state.fields
		.map((f) => ({ f, s: score(f, query) }))
		.filter((x) => x.s >= 0)
		.sort((a, b) => b.s - a.s);
	state.filtered = scored.map((x) => x.f);

	if (state.active >= state.filtered.length) state.active = state.filtered.length - 1;
	if (state.active < 0) state.active = 0;

	list.innerHTML =
		state.filtered
			.map((f, i) => {
				const value = optionValue(f);
				const used = state.usedBy?.[value];
				return `
				<div class="emig-picker-opt ${i === state.active ? "is-active" : ""} ${
					value === state.selected ? "is-selected" : ""
				} ${f.fieldname === null ? "is-clear" : ""}" data-value="${frappe.utils.escape_html(value)}">
					<span class="emig-picker-opt__label">${frappe.utils.escape_html(optionLabel(f))}</span>
					<span class="emig-picker-opt__meta">
						${used ? `<span class="emig-picker-opt__used">${frappe.utils.escape_html(used)}</span>` : ""}
						${f.fieldtype ? `<span class="emig-picker-opt__type">${frappe.utils.escape_html(f.fieldtype)}</span>` : ""}
					</span>
					${
						f.fieldname
							? `<span class="emig-picker-opt__name">${frappe.utils.escape_html(f.fieldname)}</span>`
							: ""
					}
				</div>`;
			})
			.join("") || `<div class="emig-picker-pop__empty">No field matches “${frappe.utils.escape_html(query)}”</div>`;

	popup.querySelector(".emig-picker-pop__count").textContent =
		`${state.filtered.length} of ${state.fields.length}`;
	scrollActiveIntoView();
}

function scrollActiveIntoView() {
	const el = popup.querySelector(".emig-picker-opt.is-active");
	if (!el) return;
	// Adjust the list's own scrollTop rather than calling scrollIntoView, which
	// is allowed to scroll every ancestor as well -- including the drawer and
	// the window, which is not what we want here.
	const list = popup.querySelector(".emig-picker-pop__list");
	const top = el.offsetTop;
	const bottom = top + el.offsetHeight;
	if (top < list.scrollTop) list.scrollTop = top;
	else if (bottom > list.scrollTop + list.clientHeight) list.scrollTop = bottom - list.clientHeight;
}

function move(delta) {
	if (!state.filtered.length) return;
	state.active = (state.active + delta + state.filtered.length) % state.filtered.length;
	popup.querySelectorAll(".emig-picker-opt").forEach((el, i) => {
		el.classList.toggle("is-active", i === state.active);
	});
	scrollActiveIntoView();
}

function commit() {
	const field = state.filtered[state.active];
	if (!field) return close();
	const { onPick } = state;
	const value = optionValue(field);
	close();
	onPick(value || null);
}

function place(anchor) {
	const r = anchor.getBoundingClientRect();
	const width = Math.max(r.width, 320);
	popup.style.width = `${width}px`;
	popup.hidden = false;

	const h = popup.offsetHeight;
	const below = window.innerHeight - r.bottom;
	const top = below >= h + 8 || below >= r.top ? r.bottom + 4 : Math.max(8, r.top - h - 4);

	let left = r.left;
	if (left + width > window.innerWidth - 8) left = Math.max(8, window.innerWidth - width - 8);

	popup.style.left = `${left}px`;
	popup.style.top = `${top}px`;
}

export function close() {
	if (!popup || popup.hidden) return;
	popup.hidden = true;
	state?.anchor?.classList.remove("is-open");
	state = null;
}

/**
 * @param anchor   element the popup hangs off (and that shows the selection)
 * @param fields   [{fieldname, label, fieldtype, reqd}] -- a null fieldname
 *                 entry is prepended automatically as "not mapped"
 * @param selected currently chosen fieldname, or null
 * @param usedBy   {fieldname: "source column"} to flag fields already taken
 * @param onPick   called with the chosen fieldname, or null to clear
 */
export function openFieldPicker(anchor, { fields, selected, usedBy, onPick }) {
	ensurePopup();
	state = {
		anchor,
		fields: [{ fieldname: null, label: "", fieldtype: "" }, ...fields],
		selected: selected || "",
		usedBy: usedBy || {},
		onPick,
		filtered: [],
		active: 0,
	};
	anchor.classList.add("is-open");

	const search = popup.querySelector(".emig-picker-pop__search");
	search.value = "";
	render();

	// start on the current selection so ↵ is a no-op rather than a surprise
	const idx = state.filtered.findIndex((f) => optionValue(f) === state.selected);
	state.active = idx > 0 ? idx : 0;

	place(anchor);
	render();
	// preventScroll: focusing inside a fixed popup can otherwise make the
	// browser scroll the drawer to "reveal" it, yanking the page around
	search.focus({ preventScroll: true });
}
