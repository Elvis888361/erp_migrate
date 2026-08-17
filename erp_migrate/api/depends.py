"""Work out what has to be imported before what, and what is missing.

Two separate questions, both answered here:

**Ordering.** You cannot import Items before Item Groups, Sales Invoices before
Customers, or a child table before its parent. Every Link field on a target
DocType points at another DocType; if some *other* mapping in the same run
targets that DocType, it has to run first. That is a dependency graph, and the
execution order is its topological sort.

**Unmet prerequisites.** A Link value that neither already exists in this site
nor is supplied by another mapping in the run will fail (ORM) or create a
dangling reference (raw). Rather than discover that halfway through 400k rows,
we sample the source column up front and report exactly which values are
missing and how many rows they affect.

Nothing here is ERPNext-specific: the graph is built from whatever Link fields
the target DocTypes actually declare, so a custom app's DocTypes order
themselves correctly too.
"""

import frappe
from frappe import _

# how many distinct link values to name in a report before summarising
MAX_EXAMPLES = 8
# how many source rows to sample when hunting for missing link targets
LINK_SAMPLE = 500


def build_graph(plans: list[dict]) -> dict:
	"""Given the built plans, return execution order and the edges behind it.

	`plans[i]` corresponds to `mappings[i]`; the returned order is a list of
	indices into that same list.
	"""
	targets: dict[str, list[int]] = {}
	for i, plan in enumerate(plans):
		targets.setdefault(plan["doctype"], []).append(i)

	edges: list[dict] = []
	# dependents[i] = set of indices that must run before i
	before: dict[int, set[int]] = {i: set() for i in range(len(plans))}

	for i, plan in enumerate(plans):
		for dep_doctype, reason, field in _dependencies_of(plan):
			for j in targets.get(dep_doctype, []):
				if j == i:
					continue  # self-reference (e.g. parent Item Group) -- not an ordering constraint
				before[i].add(j)
				edges.append(
					{
						"from": j,
						"to": i,
						"doctype": dep_doctype,
						"field": field,
						"reason": reason,
					}
				)

	order, cycles = _toposort(before, len(plans))
	return {
		"order": order,
		"edges": edges,
		"cycles": cycles,
		"explain": _explain(plans, order, edges, cycles),
	}


def _dependencies_of(plan: dict):
	"""Yield (doctype, reason, fieldname) this plan depends on."""
	meta = plan["target_meta"]
	mapped = {p["field"]["fieldname"] for p in plan["pairs"]}

	for field in meta["fields"]:
		if field["fieldtype"] != "Link" or not field.get("options"):
			continue
		# only fields we are actually writing create an ordering constraint
		if field["fieldname"] not in mapped:
			continue
		yield field["options"], f"`{field['label']}` links to", field["fieldname"]

	# a child table has to follow its parent
	if plan["istable"] and plan.get("parent_doctype"):
		yield plan["parent_doctype"], "child rows need their parent", "parent"


def _toposort(before: dict[int, set[int]], n: int) -> tuple[list[int], list[list[int]]]:
	"""Kahn's algorithm, stable, with leftover nodes reported as cycles."""
	remaining = {i: set(deps) for i, deps in before.items()}
	order: list[int] = []

	while True:
		ready = sorted(i for i, deps in remaining.items() if not deps)
		if not ready:
			break
		for i in ready:
			order.append(i)
			del remaining[i]
		for deps in remaining.values():
			deps.difference_update(ready)

	cycles: list[list[int]] = []
	if remaining:
		# everything left is tangled; keep it in original order so the run can
		# still proceed, and report it so the user can decide
		leftovers = sorted(remaining)
		cycles.append(leftovers)
		order.extend(leftovers)

	return order, cycles


def _explain(plans, order, edges, cycles) -> list[str]:
	lines = []
	if edges:
		seen = set()
		for e in edges:
			key = (e["from"], e["to"], e["doctype"])
			if key in seen:
				continue
			seen.add(key)
			lines.append(
				_("{0} runs before {1} — {2} {3}").format(
					plans[e["from"]]["doctype"],
					plans[e["to"]]["doctype"],
					e["reason"],
					e["doctype"],
				)
			)
	if cycles:
		for cycle in cycles:
			names = ", ".join(plans[i]["doctype"] for i in cycle)
			lines.append(
				_(
					"Circular dependency between {0} — they reference each other, so no order "
					"is fully safe. They will run in the order shown; import the least dependent "
					"one first, or map its link field in a second pass."
				).format(names)
			)
	if not lines:
		lines.append(_("No ordering constraints between these mappings."))
	return lines


# --------------------------------------------------------------------------- #
# unmet prerequisites
# --------------------------------------------------------------------------- #


def find_unmet_links(conn, plan: dict, mapping: dict, plans: list[dict], sample: int = LINK_SAMPLE) -> list[dict]:
	"""Sample the source and report Link values that will not resolve.

	A value is fine if it already exists in this site, or if another mapping in
	the same run creates it. Anything else is going to fail.
	"""
	from .importer import apply_transform, coerce  # local import avoids a cycle

	link_pairs = [
		p
		for p in plan["pairs"]
		if p["field"]["fieldtype"] == "Link" and p["field"].get("options") and p["kind"] == "column"
	]
	constants = [
		p
		for p in plan["pairs"]
		if p["field"]["fieldtype"] == "Link" and p["field"].get("options") and p["kind"] == "constant"
	]
	if not link_pairs and not constants:
		return []

	supplied_by_run = {p["doctype"] for p in plans}
	problems: list[dict] = []

	# constants are one value each -- cheap to check exactly
	for p in constants:
		value = coerce(apply_transform(p["constant"], p["transform"]), p["field"])
		if not value:
			continue
		if frappe.db.exists(p["field"]["options"], value):
			continue
		problems.append(
			{
				"field": p["field"]["fieldname"],
				"label": p["field"]["label"],
				"links_to": p["field"]["options"],
				"missing": [str(value)],
				"missing_count": 1,
				"sampled_rows": 1,
				"affected_rows": None,
				"covered_by_run": p["field"]["options"] in supplied_by_run,
				"kind": "constant",
			}
		)

	if not link_pairs:
		return problems

	columns = [p["source_column"] for p in link_pairs]
	try:
		rows = conn.head(
			mapping.get("source_database"),
			mapping["source_table"],
			columns,
			mapping.get("source_schema"),
			plan["where"],
			limit=sample,
		)
	except Exception:
		return problems

	for idx, p in enumerate(link_pairs):
		doctype = p["field"]["options"]
		counts: dict[str, int] = {}
		for row in rows:
			value = coerce(apply_transform(row[idx], p["transform"]), p["field"])
			if value in (None, ""):
				continue
			counts[str(value)] = counts.get(str(value), 0) + 1
		if not counts:
			continue

		existing = set()
		values = list(counts)
		for chunk in (values[i : i + 500] for i in range(0, len(values), 500)):
			existing.update(
				r[0] for r in frappe.db.get_all(doctype, filters={"name": ("in", chunk)}, as_list=True)
			)
		missing = [v for v in values if v not in existing]
		if not missing:
			continue

		problems.append(
			{
				"field": p["field"]["fieldname"],
				"label": p["field"]["label"],
				"links_to": doctype,
				"source_column": p["source_column"],
				"missing": sorted(missing)[:MAX_EXAMPLES],
				"missing_count": len(missing),
				"sampled_rows": len(rows),
				"affected_rows": sum(counts[v] for v in missing),
				"covered_by_run": doctype in supplied_by_run,
				"kind": "column",
			}
		)

	return problems


def describe_unmet(problem: dict) -> str:
	"""One human sentence for a dry-run report."""
	head = _("`{0}` links to {1}: {2} value(s) in the sample do not exist").format(
		problem.get("source_column") or problem["label"], problem["links_to"], problem["missing_count"]
	)
	examples = ", ".join(problem["missing"][:MAX_EXAMPLES])
	if problem["missing_count"] > MAX_EXAMPLES:
		examples += ", …"
	tail = (
		_(" — but {0} is also being imported in this run, so it will exist by then.").format(
			problem["links_to"]
		)
		if problem["covered_by_run"]
		else _(" — import {0} first, or create these records.").format(problem["links_to"])
	)
	return f"{head} ({examples}){tail}"
