# ERP Migrate

A visual database migration studio for ERPNext. Connect a foreign SQL database
(or upload a dump), see its tables and your DocTypes side by side on one canvas,
wire them together, and import.

Open it at **Desk → ERP Migration** (`/app/erp-migration`).

---

## What it does

**Sources**

| Type | Notes |
|---|---|
| **PostgreSQL** | Also covers **Supabase**, **Neon**, **AWS RDS**, **Cloud SQL** — same wire protocol. Tick *Use SSL* for any hosted one. |
| **MySQL / MariaDB** | Including PlanetScale and other hosted MySQL. |
| **ERPNext / Frappe site — database** | Another Frappe site read through its MariaDB. Tables are shown as **DocType names**, so you map `Customer → Customer`. |
| **ERPNext / Frappe site — REST API** | For **Frappe Cloud** and managed hosts with no DB port. Host is the site URL; username/password are api_key/api_secret. |
| **MongoDB** | Collections become tables. Schema is inferred by sampling documents; nested keys flatten to `address.city`. Filters are JSON query documents. Atlas via the SRV URI field. |
| **QuickBooks Online** | OAuth 2.0 against the Accounting API. Entities (Customer, Invoice, Item, Account…) appear as tables; nested JSON flattens to `BillAddr.City`. Refresh token rotates and is written back automatically. |
| **ClickHouse** | Over the **HTTP port (8123)**, not native 9000. No extra driver needed. |
| **Uploaded dump** | `.sql`, `.sql.gz`, `.sqlite`, `.db`. A `mysqldump` or `pg_dump` file is translated into a scratch SQLite database in the background, so it is browsable with no server and no credentials. Original vendor types (`numeric(16,2)`) are preserved. |

Presets in the New Source dialog pre-fill ports, SSL and defaults for Supabase,
Neon, RDS, PlanetScale, Atlas and Frappe Cloud. All connections are read-only;
a source is never written to.

Adding a vendor is one file — see *Adding another database vendor* below.

**Map it on a canvas**

Source tables sit on the left, ERPNext DocTypes on the right. Drag the dot on a
source card onto a DocType to wire them. Click a wire to open the field mapper.
Pan, zoom, marquee-select, `⌘0` to fit.

**Let it guess the mapping**

*Auto-match all* wires the whole canvas in one press. Three signals decide a match:

1. **Name similarity** — token overlap plus sequence ratio, with plural and
   prefix handling, so `customers` finds `Customer`.
2. **A built-in vocabulary** for the systems people actually migrate off —
   Odoo, QuickBooks, Tally, WooCommerce. `res_partner → Customer`,
   `account_move → Sales Invoice`, `stock_location → Warehouse`.
3. **Value shape** — real rows are sampled and profiled (email? phone? date?
   money? boolean? mostly-unique id?). A column called `f_03` full of
   `x@y.com` still finds `email_id`, which no string metric would.

Every suggestion carries a 0–100 score and the reason for it. Nothing is applied
without the score being visible. Known inversions (`active` → `disabled`) get a
`not` transform attached automatically.

**Check before you write**

*Dry run* executes every mapping against live sample data and reports: rows
found, required fields nobody is filling, NOT NULL columns that would receive
NULL, values that would be truncated, duplicate or already-existing names, plus
a preview table of exactly what would be written.

**Two write modes, chosen per link**

Each table→DocType wire picks its own mode in the mapping drawer:

- **Direct SQL** — batched multi-row INSERTs straight into `tab<DocType>`.
  Hundreds of thousands of rows a minute. No validation, no hooks, no GL or
  Stock entries. Right for master data.
- **ERPNext ORM** — each row becomes a real Document via `insert()`. Validation,
  mandatory checks, naming series, link checks and hooks all run, and mapping
  docstatus 1 **submits** the document, producing its GL and Stock entries.
  Thousands of rows a minute rather than hundreds of thousands. Right for
  anything that must hit the ledger. Each row gets its own savepoint, so one
  bad row is reported and skipped instead of poisoning the batch.

**Import order is worked out for you**

You cannot import Items before Item Groups, or Sales Invoices before Customers.
Every Link field on a target DocType points at another DocType; if another
mapping in the same run supplies it, that one runs first. The canvas is
topologically sorted before anything is written, child tables always follow
their parents, and the dry run shows you the resulting order **and the reason
for each step**. Circular references are detected and reported rather than
silently mis-ordered. None of this is hardcoded to ERPNext — it is read from
whatever Link fields your DocTypes declare, so custom apps order correctly too.

**Missing prerequisites are found before the import, not during it**

The dry run samples each Link column and checks the values actually resolve. It
tells you exactly which are missing, how many rows they affect, and whether
another mapping in the same run will create them:

> `grp` links to Item Group: 3 values in the sample do not exist
> (MIGGRP-A, MIGGRP-B, MIGGRP-NOPE) — but Item Group is also being imported in
> this run, so it will exist by then.

**Partial imports and retry**

A table that fails does not abort the run — it is logged with its reason and the
rest continues (tick *Stop on first failure* if you want the opposite). Every
table ends as **Done**, **Partial** or **Failed**, with the failure reason and
the first errors stored on the run. Because each table row stores the exact
mapping it used, **Retry failed tables** re-runs only what broke — fix the cause
(create the missing Item Group, widen a column) and retry, with no re-mapping.

Every run can be **undone**: it records the names it inserted, so undo removes
exactly those. ORM-written documents go back out through `delete_doc` so their
child rows and ledger entries go with them.

**Focus mode**

Press **F** (or the ⛶ button) and the studio takes the whole browser window —
desk navbar, sidebar and page head step aside. **Esc** returns.

---

## Important: what Direct SQL does not do

Direct SQL mode bypasses the Document lifecycle by design (it is what makes it
fast). Switch that link to **ERPNext ORM** if any of this matters. In Direct SQL:

- Validation, mandatory checks and custom hooks **do not run**.
- **No GL Entries or Stock Ledger Entries** are created for transactional
  DocTypes. Raw-inserted Sales Invoices will not affect your accounts or stock.
- Link targets are not verified unless you tick *Validate Link targets exist*.
- Nothing is submitted; documents get whatever `docstatus` you map.
- Naming series are not consumed — `name` comes from your mapping or a
  generated id.

It fills `name`, `owner`, `creation`, `modified`, `modified_by`, `docstatus`,
`idx` (and `parent`/`parenttype`/`parentfield` for child tables) for you.

**Rule of thumb:** master data (customers, suppliers, items, addresses,
contacts, accounts, employees) via Direct SQL; anything that must produce ledger
entries via the ORM.

---

## Transforms

Attach one to any mapping. There is no `eval` anywhere — the vocabulary is
fixed, because the tool's whole job is handling untrusted database content.

| Transform | Effect |
|---|---|
| `upper` `lower` `title` `trim` | text case and whitespace |
| `not` | invert a true/false flag (`active` → `disabled`) |
| `abs` `neg` `round2` `int` | numbers |
| `date_only` | drop the time part |
| `strip_html` `slug` `first_word` `digits` | text cleanup |
| `prefix:TEXT` `suffix:TEXT` | wrap the value |
| `default:TEXT` | value when the source is null or blank |
| `truncate:N` | keep the first N characters |
| `replace:old=>new` | substring replacement |
| `map:t=1,f=0` | value lookup table |

**Constants** (*+ Constant* in the mapper) pin a target field to a fixed value —
how you satisfy required fields the source has no equivalent for, such as
`company`, `customer_type` or `stock_uom`.

---

## Structure

```
erp_migrate/
  connectors/          read-only windows onto a source
    base.py            the contract + identifier safety
    postgres.py        server-side cursors, streams large tables
    mysql.py           SSCursor, streams large tables
    frappe_site.py     another Frappe/ERPNext site, by DB or by REST
    mongodb.py         collections, inferred schema, flattened nested keys
    clickhouse.py      HTTP interface, no extra driver
    quickbooks.py      QuickBooks Online over OAuth 2.0 + the v3 query API
    sqlite.py          uploaded .sqlite files and dump scratch DBs
  dump/
    tokenizer.py       streaming SQL scanner (statements + pg COPY blocks)
    loader.py          translates a dump into a scratch SQLite database
  api/
    source.py          connect, browse, preview, profile, ingest, exact counts
    target.py          DocType + real table-column introspection
    match.py           the three-signal matching engine
    depends.py         dependency graph, topological order, unmet-link detection
    importer.py        transforms, coercion, dry run, raw + ORM writers, retry
    project.py         canvas persistence, run history, mode-aware undo
  public/js/erp_migration/
    canvas.js          pan/zoom, node dragging, wire rendering
    panels.js          source explorer and DocType palette
    mapper.js          the field-mapping drawer
    fieldpicker.js     searchable target-field combobox
    runner.js          dry-run report and live import monitor
    studio.js          orchestration
```

**DocTypes**: Migration Source, Migration Project (the saved canvas),
Migration Run + Migration Run Table (history and undo data).

All endpoints require the **System Manager** role.

---

## Adding another database vendor

Subclass `BaseConnector`, implement `list_databases`, `list_tables`,
`list_columns`, `sample`, `count` and `iter_rows`, then register it in
`connectors/__init__.py`. The UI picker, the Migration Source options and the
importer all read from that one map.

---

## After changing frontend files

```bash
bench build --app erp_migrate
```
