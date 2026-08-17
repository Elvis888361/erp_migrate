"""Turn an uploaded .sql dump into a browsable SQLite scratch database.

Why SQLite: it needs no server, no credentials and no privileges, so an
uploaded mysqldump or pg_dump becomes explorable on the canvas within seconds
of the upload finishing -- and the scratch file is disposable.

What survives the translation: table names, column names, column order, the
original vendor type string (kept in a sidecar table so the canvas can show
`character varying(255)` rather than `TEXT`), and all row data.

What is deliberately dropped: indexes, constraints, foreign keys, sequences,
triggers, views, grants. None of them matter for reading rows out.
"""

import gzip
import os
import re
import sqlite3

from .tokenizer import (
	COPY_END,
	COPY_ROW,
	COPY_START,
	STMT,
	SQLScanner,
	split_values,
	unquote_ident,
)

CREATE_RE = re.compile(
	r"^\s*CREATE\s+(?:UNLOGGED\s+|TEMP\s+|TEMPORARY\s+)?TABLE\s+(?:IF\s+NOT\s+EXISTS\s+)?"
	r"(?P<name>[\w.\"`\[\]]+)\s*\((?P<body>.*)\)[^)]*$",
	re.IGNORECASE | re.DOTALL,
)
INSERT_RE = re.compile(
	r"^\s*(?:INSERT|REPLACE)\s+(?:LOW_PRIORITY\s+|DELAYED\s+|HIGH_PRIORITY\s+|IGNORE\s+)*"
	r"INTO\s+(?P<name>[\w.\"`\[\]]+)\s*(?:\((?P<cols>[^)]*)\))?\s*VALUES\s*(?P<vals>.*)$",
	re.IGNORECASE | re.DOTALL,
)

# constraint lines inside CREATE TABLE that are not columns
NOT_A_COLUMN = re.compile(
	r"^\s*(PRIMARY\s+KEY|UNIQUE(\s+KEY|\s+INDEX)?|KEY|INDEX|CONSTRAINT|FOREIGN\s+KEY"
	r"|FULLTEXT|SPATIAL|CHECK|EXCLUDE|PERIOD)\b",
	re.IGNORECASE,
)

TYPE_MAP = [
	(re.compile(r"\b(int|integer|bigint|smallint|tinyint|mediumint|serial|bigserial)\b", re.I), "INTEGER"),
	(re.compile(r"\b(decimal|numeric|float|double|real|money)\b", re.I), "REAL"),
	(re.compile(r"\b(blob|bytea|binary|varbinary|image)\b", re.I), "BLOB"),
	(re.compile(r"\b(bool|boolean)\b", re.I), "INTEGER"),
]

SIDECAR = "_erp_migrate_columns"


def _split_top_level(body: str) -> list[str]:
	"""Split a CREATE TABLE body on commas that sit outside parens and quotes."""
	parts, cur, depth = [], [], 0
	in_s = in_d = in_b = False
	esc = False
	for ch in body:
		if esc:
			cur.append(ch)
			esc = False
			continue
		if ch == "\\" and (in_s or in_d):
			cur.append(ch)
			esc = True
			continue
		if ch == "'" and not in_d and not in_b:
			in_s = not in_s
		elif ch == '"' and not in_s and not in_b:
			in_d = not in_d
		elif ch == "`" and not in_s and not in_d:
			in_b = not in_b
		elif not (in_s or in_d or in_b):
			if ch == "(":
				depth += 1
			elif ch == ")":
				depth -= 1
			elif ch == "," and depth == 0:
				parts.append("".join(cur))
				cur = []
				continue
		cur.append(ch)
	if "".join(cur).strip():
		parts.append("".join(cur))
	return parts


def _column_name_and_type(part: str) -> tuple[str, str] | None:
	part = part.strip()
	if not part or NOT_A_COLUMN.match(part):
		return None
	# name is the first token, possibly quoted
	if part[0] in "`\"[":
		close = {"`": "`", '"': '"', "[": "]"}[part[0]]
		end = part.find(close, 1)
		if end == -1:
			return None
		name = part[1:end]
		rest = part[end + 1 :].strip()
	else:
		m = re.match(r"^([\w$]+)\s*(.*)$", part, re.DOTALL)
		if not m:
			return None
		name, rest = m.group(1), m.group(2).strip()
	# type runs up to the first constraint keyword
	m = re.match(
		r"^([\w\s]*?(?:\([^)]*\))?(?:\s*\[\])?)"
		r"(?=\s+(?:NOT\s+NULL|NULL|DEFAULT|AUTO_INCREMENT|PRIMARY|UNIQUE|COMMENT|"
		r"COLLATE|CHARACTER\s+SET|GENERATED|REFERENCES|CHECK|ON\s+UPDATE)\b|\s*$)",
		rest,
		re.IGNORECASE,
	)
	dtype = (m.group(1).strip() if m else rest.split()[0] if rest else "TEXT") or "TEXT"
	return name, dtype


def sqlite_affinity(vendor_type: str) -> str:
	for pattern, affinity in TYPE_MAP:
		if pattern.search(vendor_type or ""):
			return affinity
	return "TEXT"


def open_dump(path: str):
	if path.endswith(".gz"):
		return gzip.open(path, "rt", encoding="utf-8", errors="replace")
	return open(path, encoding="utf-8", errors="replace")


class DumpLoader:
	"""Translate `dump_path` into the SQLite file at `out_path`."""

	def __init__(self, dump_path: str, out_path: str, progress=None, commit_every: int = 5000):
		self.dump_path = dump_path
		self.out_path = out_path
		self.progress = progress or (lambda **kw: None)
		self.commit_every = commit_every
		self.tables: dict[str, list[str]] = {}  # table -> column order
		self.vendor_types: dict[str, list[tuple[str, str, int]]] = {}
		self.row_counts: dict[str, int] = {}
		self.errors: list[str] = []
		self.skipped = 0

	# ------------------------------------------------------------------ #
	def load(self) -> dict:
		if os.path.exists(self.out_path):
			os.remove(self.out_path)
		conn = sqlite3.connect(self.out_path)
		conn.execute("PRAGMA journal_mode=OFF")
		conn.execute("PRAGMA synchronous=OFF")
		conn.execute(
			f'CREATE TABLE "{SIDECAR}" '
			"(table_name TEXT, column_name TEXT, source_type TEXT, position INTEGER)"
		)

		total_bytes = os.path.getsize(self.dump_path)
		pending = 0
		copy_table = None
		copy_cols: list[str] = []
		copy_buffer: list[list] = []

		with open_dump(self.dump_path) as fh:
			for kind, payload in SQLScanner(fh):
				if kind == STMT:
					pending += self._handle_statement(conn, payload)

				elif kind == COPY_START:
					copy_table, copy_cols = payload
					copy_buffer = []
					if copy_table not in self.tables:
						self.skipped += 1
						copy_table = None

				elif kind == COPY_ROW:
					if copy_table:
						copy_buffer.append(payload)
						if len(copy_buffer) >= 1000:
							pending += self._insert_rows(conn, copy_table, copy_cols, copy_buffer)
							copy_buffer = []

				elif kind == COPY_END:
					if copy_table and copy_buffer:
						pending += self._insert_rows(conn, copy_table, copy_cols, copy_buffer)
					copy_table, copy_buffer = None, []

				if pending >= self.commit_every:
					conn.commit()
					pending = 0
					try:
						pos = fh.buffer.tell() if hasattr(fh, "buffer") else fh.tell()
					except Exception:
						pos = 0
					self.progress(
						percent=round(min(99.0, pos * 100.0 / max(total_bytes, 1)), 1),
						tables=len(self.tables),
						rows=sum(self.row_counts.values()),
					)

		# persist the original vendor types for the canvas to display
		for table, cols in self.vendor_types.items():
			conn.executemany(
				f'INSERT INTO "{SIDECAR}" VALUES (?, ?, ?, ?)',
				[(table, c, t, p) for c, t, p in cols],
			)
		conn.commit()
		conn.execute("VACUUM")
		conn.close()

		self.progress(percent=100.0, tables=len(self.tables), rows=sum(self.row_counts.values()))
		return {
			"tables": len(self.tables),
			"rows": sum(self.row_counts.values()),
			"per_table": self.row_counts,
			"skipped_statements": self.skipped,
			"errors": self.errors[:50],
			"error_count": len(self.errors),
			"size_mb": round(os.path.getsize(self.out_path) / 1048576.0, 2),
		}

	# ------------------------------------------------------------------ #
	def _handle_statement(self, conn, stmt: str) -> int:
		head = stmt.lstrip()[:12].upper()
		if head.startswith("CREATE"):
			m = CREATE_RE.match(stmt)
			if m:
				return self._create_table(conn, m)
			self.skipped += 1
			return 0
		if head.startswith(("INSERT", "REPLACE")):
			m = INSERT_RE.match(stmt)
			if m:
				return self._insert_statement(conn, m)
			self.skipped += 1
			return 0
		self.skipped += 1
		return 0

	def _create_table(self, conn, m) -> int:
		table = unquote_ident(m.group("name"))
		if table in self.tables:
			return 0
		cols, types = [], []
		for part in _split_top_level(m.group("body")):
			parsed = _column_name_and_type(part)
			if not parsed:
				continue
			name, vendor_type = parsed
			cols.append(name)
			types.append(vendor_type)
		if not cols:
			self.skipped += 1
			return 0

		ddl_cols = ", ".join(
			f'"{c}" {sqlite_affinity(t)}' for c, t in zip(cols, types, strict=False)
		)
		try:
			conn.execute(f'CREATE TABLE "{table}" ({ddl_cols})')
		except Exception as e:
			self.errors.append(f"CREATE {table}: {e}")
			return 0
		self.tables[table] = cols
		self.vendor_types[table] = [
			(c, t, i + 1) for i, (c, t) in enumerate(zip(cols, types, strict=False))
		]
		self.row_counts.setdefault(table, 0)
		return 1

	def _insert_statement(self, conn, m) -> int:
		table = unquote_ident(m.group("name"))
		if table not in self.tables:
			self.skipped += 1
			return 0
		cols = [unquote_ident(c) for c in (m.group("cols") or "").split(",") if c.strip()]
		rows = split_values(m.group("vals"))
		return self._insert_rows(conn, table, cols, rows)

	def _insert_rows(self, conn, table: str, cols: list[str], rows: list[list]) -> int:
		if not rows:
			return 0
		target = cols or self.tables.get(table) or []
		if not target:
			return 0
		width = len(target)
		clean = [r for r in rows if len(r) == width]
		if len(clean) != len(rows):
			self.errors.append(
				f"{table}: {len(rows) - len(clean)} row(s) had a column-count mismatch and were skipped"
			)
		if not clean:
			return 0
		placeholders = ", ".join("?" * width)
		col_sql = ", ".join(f'"{c}"' for c in target)
		try:
			conn.executemany(
				f'INSERT INTO "{table}" ({col_sql}) VALUES ({placeholders})',
				[[_coerce(v) for v in r] for r in clean],
			)
			self.row_counts[table] = self.row_counts.get(table, 0) + len(clean)
		except Exception as e:
			self.errors.append(f"INSERT {table}: {e}")
			return 0
		return len(clean)


def _coerce(value):
	"""SQLite only binds str/bytes/int/float/None."""
	if value is None or isinstance(value, (str, int, float, bytes)):
		return value
	return str(value)


def read_vendor_types(sqlite_path: str) -> dict[str, dict[str, str]]:
	"""Read the sidecar table written by the loader."""
	out: dict[str, dict[str, str]] = {}
	if not os.path.exists(sqlite_path):
		return out
	conn = sqlite3.connect(f"file:{sqlite_path}?mode=ro", uri=True)
	try:
		rows = conn.execute(
			f'SELECT table_name, column_name, source_type FROM "{SIDECAR}"'
		).fetchall()
		for table, column, stype in rows:
			out.setdefault(table, {})[column] = stype
	except Exception:
		pass
	finally:
		conn.close()
	return out
