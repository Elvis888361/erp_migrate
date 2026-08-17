"""A small streaming SQL scanner good enough for vendor dump files.

We are not writing a general SQL parser -- we only need to walk a dump and pull
out three things: CREATE TABLE shapes, INSERT rows and PostgreSQL COPY blocks.
Everything else (SET, LOCK TABLES, sequence fiddling, owner grants) is noise we
skip.

The scanner streams, so a 4 GB dump costs one statement of memory at a time.
"""

import re

# statement kinds we hand back to the loader
STMT = "stmt"
COPY_START = "copy_start"
COPY_ROW = "copy_row"
COPY_END = "copy_end"

# PostgreSQL COPY text-format escapes
COPY_ESCAPES = {"n": "\n", "t": "\t", "r": "\r", "\\": "\\", "b": "\b", "f": "\f", "v": "\v"}


def decode_copy_field(field: str):
	"""Decode one tab-separated COPY field. `\\N` is NULL."""
	if field == "\\N":
		return None
	if "\\" not in field:
		return field
	out = []
	i = 0
	n = len(field)
	while i < n:
		ch = field[i]
		if ch == "\\" and i + 1 < n:
			nxt = field[i + 1]
			if nxt in COPY_ESCAPES:
				out.append(COPY_ESCAPES[nxt])
				i += 2
				continue
		out.append(ch)
		i += 1
	return "".join(out)

COPY_RE = re.compile(
	r"^\s*COPY\s+(?P<table>[\w.\"]+)\s*(?:\((?P<cols>[^)]*)\))?\s*FROM\s+stdin",
	re.IGNORECASE,
)


class SQLScanner:
	"""Yield (kind, payload) tuples from a dump file object."""

	def __init__(self, fh, chunk_size: int = 1 << 20):
		self.fh = fh
		self.chunk_size = chunk_size

	def __iter__(self):
		buf = []
		# quoting state carried across lines -- a string literal may contain \n
		in_single = in_double = in_backtick = False
		in_block_comment = False
		escaped = False
		in_copy = False

		for line in self.fh:
			# A PostgreSQL COPY block is line-oriented raw data. We consume it
			# here rather than in the char loop so rows stream one at a time
			# instead of buffering a whole table.
			if in_copy:
				stripped = line.rstrip("\n").rstrip("\r")
				if stripped == "\\.":
					in_copy = False
					yield COPY_END, None
					continue
				yield COPY_ROW, [decode_copy_field(f) for f in stripped.split("\t")]
				continue

			i = 0
			n = len(line)
			while i < n:
				ch = line[i]

				if in_block_comment:
					if ch == "*" and i + 1 < n and line[i + 1] == "/":
						in_block_comment = False
						buf.append("*/")
						i += 2
						continue
					buf.append(ch)
					i += 1
					continue

				if escaped:
					buf.append(ch)
					escaped = False
					i += 1
					continue

				if ch == "\\" and (in_single or in_double):
					# MySQL backslash escapes inside string literals
					buf.append(ch)
					escaped = True
					i += 1
					continue

				if ch == "'" and not in_double and not in_backtick:
					# '' is an escaped quote in standard SQL
					if in_single and i + 1 < n and line[i + 1] == "'":
						buf.append("''")
						i += 2
						continue
					in_single = not in_single
					buf.append(ch)
					i += 1
					continue

				if ch == '"' and not in_single and not in_backtick:
					in_double = not in_double
					buf.append(ch)
					i += 1
					continue

				if ch == "`" and not in_single and not in_double:
					in_backtick = not in_backtick
					buf.append(ch)
					i += 1
					continue

				if not (in_single or in_double or in_backtick):
					if ch == "-" and i + 1 < n and line[i + 1] == "-":
						break  # line comment: drop the rest of the line
					if ch == "#" and not buf:
						break  # MySQL hash comment
					if ch == "/" and i + 1 < n and line[i + 1] == "*":
						in_block_comment = True
						buf.append("/*")
						i += 2
						continue
					if ch == ";":
						stmt = "".join(buf).strip()
						buf = []
						if stmt:
							m = COPY_RE.match(stmt)
							if m:
								cols = m.group("cols") or ""
								yield (
									COPY_START,
									(
										unquote_ident(m.group("table")),
										[unquote_ident(c) for c in cols.split(",") if c.strip()],
									),
								)
								in_copy = True
								# the rest of this physical line is COPY data
								rest = line[i + 1 :].strip("\n").strip("\r")
								if rest:
									if rest == "\\.":
										in_copy = False
										yield COPY_END, None
									else:
										yield COPY_ROW, [decode_copy_field(f) for f in rest.split("\t")]
								break
							yield STMT, stmt
						i += 1
						continue

				buf.append(ch)
				i += 1

		tail = "".join(buf).strip()
		if tail:
			yield STMT, tail


def split_values(payload: str) -> list[list]:
	"""Parse the `(...),(...)` tail of an INSERT into python values.

	Handles single-quoted strings with both '' and backslash escapes, numeric
	literals, NULL, and MySQL's 0x hex blobs.
	"""
	rows: list[list] = []
	row: list = []
	cur: list[str] = []
	in_string = False
	quoted = False  # this value was a string literal, so keep it a string
	depth = 0
	escaped = False
	i = 0
	n = len(payload)

	def flush_value():
		nonlocal cur, quoted
		raw = "".join(cur)
		cur = []
		if quoted:
			quoted = False
			return raw
		token = raw.strip()
		if token == "" or token.upper() == "NULL":
			return None
		if token.upper() in ("TRUE", "FALSE"):
			return 1 if token.upper() == "TRUE" else 0
		if token.startswith("0x") or token.startswith("0X"):
			try:
				return bytes.fromhex(token[2:])
			except ValueError:
				return token
		try:
			return int(token)
		except ValueError:
			pass
		try:
			return float(token)
		except ValueError:
			return token

	while i < n:
		ch = payload[i]

		if in_string:
			if escaped:
				cur.append({"n": "\n", "t": "\t", "r": "\r", "0": "\0"}.get(ch, ch))
				escaped = False
				i += 1
				continue
			if ch == "\\":
				escaped = True
				i += 1
				continue
			if ch == "'":
				if i + 1 < n and payload[i + 1] == "'":
					cur.append("'")
					i += 2
					continue
				in_string = False
				i += 1
				continue
			cur.append(ch)
			i += 1
			continue

		if ch == "'":
			in_string = True
			quoted = True
			i += 1
			continue

		if ch == "(":
			depth += 1
			if depth == 1:
				row = []
				cur = []
				i += 1
				continue

		if ch == ")":
			depth -= 1
			if depth == 0:
				row.append(flush_value())
				rows.append(row)
				row = []
				i += 1
				continue

		if ch == "," and depth == 1:
			row.append(flush_value())
			i += 1
			continue

		if depth >= 1:
			cur.append(ch)
		i += 1

	return rows


def unquote_ident(ident: str) -> str:
	"""`db`.`tbl` / "public"."tbl" / tbl  ->  tbl"""
	ident = (ident or "").strip()
	part = ident.split(".")[-1].strip()
	if len(part) >= 2 and part[0] == part[-1] and part[0] in "`\"'":
		part = part[1:-1]
	return part.replace('""', '"').replace("``", "`")
