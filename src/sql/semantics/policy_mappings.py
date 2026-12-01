"""Read bounded, static column-value policy definitions from local procedure scripts.

Some databases keep useful application knowledge in a procedure such as
``Policy_GetColumnValueMappings``, or (the common client form) in a read-only view
``policy_column_value_mappings`` made of literal rows.  A sync already reads local
``procedures/*.sql`` files as *text*, but it must never execute them: a policy script can
also contain administrative procedures that query live rows.  This module recognizes only
the literal rows of those two specifically named objects: a ``FROM (VALUES ...)`` table, or
``SELECT 'a', 'b' ... UNION ALL SELECT ...`` literal selects.  It never opens a database
connection and never evaluates SQL.  Only the one named view is read, never the other
``policy_*`` views of the same file.

The resulting small metadata records are validated against the generated catalog and
are saved beside the existing generated column hints.  The prompt builder can then
use a query-relevant subset as SQL-generation guidance.
"""

from __future__ import annotations

import re
from collections.abc import Iterable

from src.sql.mining.catalog_index import CatalogIndex
from src.sql.sa.routines import Routine

POLICY_MAPPINGS_KEY = "policy_mappings"
POLICY_PROCEDURE = "policy_getcolumnvaluemappings"
POLICY_VIEW = "policy_column_value_mappings"
MAX_POLICY_ROWS = 500
MAX_FIELD_CHARS = 1_200
_VALUES_START = re.compile(r"\bFROM\s*\(\s*VALUES\b", re.IGNORECASE)
_POLICY_NAME = re.compile(r"[^a-z0-9]+")
_CONFIDENCE = frozenset({"CONFIRMED", "INFERRED", "UNRESOLVED"})
_VIEW_HEADER = re.compile(
    r"\bCREATE\s+(?:OR\s+(?:REPLACE|ALTER)\s+)?(?:ALGORITHM\s*=\s*\w+\s+)?(?:DEFINER\s*=\s*\S+\s+)?(?:SQL\s+SECURITY\s+\w+\s+)?"
    r"VIEW\s+(?:IF\s+NOT\s+EXISTS\s+)?[\[\]\w\"`.$#@]*?" + re.escape(POLICY_VIEW) + r"[\]\"`]*",
    re.IGNORECASE,
)
_GO_LINE = re.compile(r"[ \t]*GO[ \t]*(?:\n|$)", re.IGNORECASE)
_SELECT_ITEM = re.compile(r"(?:N)?'((?:''|[^'])*)'(?:\s+AS\s+[\w`\"\[\]]+)?", re.IGNORECASE | re.DOTALL)


def _normalized_name(value: str) -> str:
    return _POLICY_NAME.sub("", value.lower())


def _skip_quoted(text: str, start: int) -> int:
    """Return the character after a T-SQL single-quoted literal, including ``''`` escapes."""
    index = start + 1
    while index < len(text):
        if text[index] != "'":
            index += 1
            continue
        if index + 1 < len(text) and text[index + 1] == "'":
            index += 2
            continue
        return index + 1
    return len(text)


def _values_bodies(definition: str) -> Iterable[str]:
    """Yield the contents of every literal ``FROM (VALUES ...)`` table in text.

    This is intentionally a tiny delimiter scanner rather than a SQL executor or a
    general SQL parser.  It understands only parentheses and SQL string literals,
    which is enough to preserve commas and parentheses inside policy prose.
    """
    for match in _VALUES_START.finditer(definition):
        outer_open = definition.find("(", match.start(), match.end())
        if outer_open < 0:
            continue
        depth = 1
        index = outer_open + 1
        while index < len(definition):
            if definition[index] == "'":
                index = _skip_quoted(definition, index)
                continue
            if definition[index] == "(":
                depth += 1
            elif definition[index] == ")":
                depth -= 1
                if depth == 0:
                    yield definition[outer_open + 1:index]
                    break
            index += 1


def _top_level_rows(body: str) -> Iterable[str]:
    """Yield parenthesized rows from a ``VALUES`` body without interpreting SQL."""
    depth = 0
    start: int | None = None
    index = 0
    while index < len(body):
        char = body[index]
        if char == "'":
            index = _skip_quoted(body, index)
            continue
        if char == "(":
            if depth == 0:
                start = index + 1
            depth += 1
        elif char == ")" and depth:
            depth -= 1
            if depth == 0 and start is not None:
                yield body[start:index]
                start = None
        index += 1


def _row_fields(row: str) -> list[str] | None:
    """Parse the seven simple string literals that make up one policy row."""
    fields: list[str] = []
    token_start = 0
    index = 0
    while index <= len(row):
        if index == len(row) or row[index] == ",":
            token = row[token_start:index].strip()
            match = re.fullmatch(r"(?:N)?'((?:''|[^'])*)'", token, flags=re.IGNORECASE | re.DOTALL)
            if not match:
                return None
            value = match.group(1).replace("''", "'")
            if not value or len(value) > MAX_FIELD_CHARS:
                return None
            fields.append(value)
            token_start = index + 1
        elif row[index] == "'":
            index = _skip_quoted(row, index) - 1
        index += 1
    return fields if len(fields) == 7 else None


def _statement_end(text: str, start: int) -> int:
    """End of the statement that begins at ``start``: a top-level ``;``, a ``GO`` line, or the end of the text.

    Quoted text, comments and parentheses are respected, so a ``;`` or the word GO inside a policy sentence is not an end.
    """
    depth = 0
    index = start
    while index < len(text):
        char = text[index]
        if char == "'":
            index = _skip_quoted(text, index)
            continue
        if text.startswith("--", index):
            nl = text.find("\n", index)
            index = len(text) if nl < 0 else nl
            continue
        if text.startswith("/*", index):
            close = text.find("*/", index + 2)
            index = len(text) if close < 0 else close + 2
            continue
        if char == "(":
            depth += 1
        elif char == ")" and depth:
            depth -= 1
        elif char == ";" and depth == 0 or char == "\n" and depth == 0 and _GO_LINE.match(text, index + 1):
            return index
        index += 1
    return len(text)


def _split_top_level(text: str, separator: str) -> list[str]:
    """Split on ``separator`` (a comma, or the words UNION ALL) outside quotes and parentheses."""
    parts: list[str] = []
    depth = 0
    start = 0
    index = 0
    word = separator.upper()
    while index < len(text):
        char = text[index]
        if char == "'":
            index = _skip_quoted(text, index)
            continue
        if char == "(":
            depth += 1
        elif char == ")" and depth:
            depth -= 1
        elif depth == 0 and text[index:index + len(word)].upper() == word and (
            word == "," or (not (text[index - 1:index].isalnum()) and not text[index + len(word):index + len(word) + 1].isalnum())
        ):
            parts.append(text[start:index])
            index += len(word)
            start = index
            continue
        index += 1
    parts.append(text[start:])
    return parts


def _select_row_fields(select_text: str) -> list[str] | None:
    """The seven literals of one ``SELECT 'a' AS x, 'b', ... [FROM dual]`` (UNION ALL form), or None."""
    body = re.sub(r"^\s*SELECT\s+", "", select_text, count=1, flags=re.IGNORECASE)
    body = re.sub(r"\s+FROM\s+dual\s*$", "", body.strip(), flags=re.IGNORECASE)
    fields: list[str] = []
    for item in _split_top_level(body, ","):
        match = _SELECT_ITEM.fullmatch(item.strip())
        if not match:
            return None
        value = match.group(1).replace("''", "'")
        if not value or len(value) > MAX_FIELD_CHARS:
            return None
        fields.append(value)
    return fields if len(fields) == 7 else None


def _view_row_fields(definition: str) -> Iterable[list[str]]:
    """Seven-field rows of the ``policy_column_value_mappings`` view, whichever literal form it uses."""
    for header in _VIEW_HEADER.finditer(definition):
        end = _statement_end(definition, header.end())
        statement = definition[header.end():end]
        as_match = re.search(r"\bAS\b", statement, re.IGNORECASE)
        if not as_match:
            continue
        query = statement[as_match.end():]
        if _VALUES_START.search(query):
            for body in _values_bodies(query):
                for raw_row in _top_level_rows(body):
                    fields = _row_fields(raw_row)
                    if fields is not None:
                        yield fields
        else:
            for piece in _split_top_level(query, "UNION ALL"):
                fields = _select_row_fields(piece)
                if fields is not None:
                    yield fields


def is_policy_view_script(routine: Routine) -> bool:
    """A folder script that defines only ``policy_*`` views: literal rows, nothing for the procedure miner to read."""
    if routine.source != "folder" or not routine.members:
        return False
    return all(member.lower().strip("[]\"`").rsplit(".", 1)[-1].startswith("policy_") for member in routine.members)


def _is_mapping_policy(routine: Routine) -> bool:
    if routine.source != "folder" or not routine.definition:
        return False
    members = tuple(_normalized_name(member) for member in routine.members)
    targets = (_normalized_name(POLICY_PROCEDURE), _normalized_name(POLICY_VIEW))
    if any(target in member for member in members for target in targets):
        return True
    normalized = _normalized_name(routine.definition)
    return any(target in normalized for target in targets)


def extract_policy_mappings(routines: Iterable[Routine], catalog: CatalogIndex | None) -> list[dict[str, str]]:
    """Extract catalog-backed records from the static local policy mapping procedure.

    ``UNRESOLVED`` rows are retained in the sync artifact for transparency but are
    deliberately excluded later when a prompt is built.  Unknown tables/columns and
    malformed rows are ignored rather than guessed.
    """
    if catalog is None:
        return []
    rows: list[dict[str, str]] = []
    seen: set[tuple[str, ...]] = set()
    for routine in routines:
        if not _is_mapping_policy(routine) or not routine.definition:
            continue
        all_rows: list[list[str]] = []
        if _VIEW_HEADER.search(routine.definition):
            all_rows.extend(_view_row_fields(routine.definition))  # the named view only, never the other policy_* views
        else:  # the procedure form: every literal VALUES table of the script, as before
            for body in _values_bodies(routine.definition):
                all_rows.extend(f for f in (_row_fields(r) for r in _top_level_rows(body)) if f is not None)
        for fields in all_rows:
            table_name, column, stored_value, meaning, confidence, evidence, query_hint = fields
            confidence = confidence.upper()
            table = catalog.resolve_table(table_name)
            if confidence not in _CONFIDENCE or table is None or not catalog.has_column(table, column):
                continue
            item = {
                "table": table,
                "column": column.lower(),
                "stored_value": stored_value,
                "meaning": meaning,
                "confidence": confidence,
                "evidence": evidence,
                "query_hint": query_hint,
                "source": routine.name,
            }
            key = tuple(item[field].lower() for field in ("table", "column", "stored_value", "meaning", "confidence", "query_hint"))
            if key not in seen:
                seen.add(key)
                rows.append(item)
            if len(rows) >= MAX_POLICY_ROWS:
                return rows
    return rows
    return rows


__all__ = ["MAX_POLICY_ROWS", "POLICY_MAPPINGS_KEY", "POLICY_PROCEDURE", "POLICY_VIEW", "extract_policy_mappings", "is_policy_view_script"]
