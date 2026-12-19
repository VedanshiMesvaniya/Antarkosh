"""Read bounded, static column-value and join-path policy definitions from local scripts.

Some databases keep useful application knowledge in a procedure such as
``Policy_GetColumnValueMappings``, or (the common client form) in read-only views
``policy_column_value_mappings`` and ``policy_confirmed_join_paths`` made of literal
rows.  A sync already reads local ``procedures/*.sql`` files as *text*, but it must
never execute them: a policy script can also contain administrative procedures that
query live rows.  This module recognizes only the literal rows of those specifically
named objects: a ``FROM (VALUES ...)`` table, or ``SELECT 'a', 'b' ... UNION ALL SELECT ...``
literal selects.  It never opens a database connection and never evaluates SQL.  Other
``policy_*`` views (such as ``policy_join_paths`` or ``policy_global_rules``) are left
ignored. ``policy_glossary`` is read only for its CONFIRMED terms that name real catalog
tables (see ``extract_policy_glossary``). ``policy_sensitive_columns``, ``policy_table_facts``, ``policy_metric_definitions`` and
``policy_column_semantics`` are read for what they describe (never for data); their text columns may be empty (``''`` or ``NULL``).

The resulting small metadata records are validated against the generated catalog and
are saved beside the existing generated column hints.  The prompt builder and approved
relationship graph can then use them without touching ``schema/relationships.json``.
"""

from __future__ import annotations

import re
from collections.abc import Iterable
from typing import Any

from src.sql.mining.catalog_index import CatalogIndex
from src.sql.sa.routines import Routine

POLICY_MAPPINGS_KEY = "policy_mappings"
POLICY_JOINS_KEY = "policy_joins"
POLICY_VALUE_ENCODINGS_KEY = "policy_value_encodings"
POLICY_COMPOSITE_JOINS_KEY = "policy_composite_joins"
POLICY_GLOSSARY_KEY = "policy_glossary"
POLICY_AMBIGUOUS_TERMS_KEY = "policy_ambiguous_terms"
POLICY_PROCEDURE = "policy_getcolumnvaluemappings"
POLICY_VIEW = "policy_column_value_mappings"
POLICY_JOIN_VIEW = "policy_confirmed_join_paths"
POLICY_VALUE_ENCODING_VIEW = "policy_value_encodings"
POLICY_COMPOSITE_JOIN_VIEW = "policy_confirmed_composite_join_paths"
POLICY_GLOSSARY_VIEW = "policy_glossary"
POLICY_SENSITIVE_KEY = "policy_sensitive_columns"
POLICY_TABLE_FACTS_KEY = "policy_table_facts"
POLICY_METRICS_KEY = "policy_metric_definitions"
POLICY_COLUMN_SEMANTICS_KEY = "policy_column_semantics"
POLICY_SENSITIVE_VIEW = "policy_sensitive_columns"
POLICY_TABLE_FACTS_VIEW = "policy_table_facts"
POLICY_METRICS_VIEW = "policy_metric_definitions"
POLICY_COLUMN_SEMANTICS_VIEW = "policy_column_semantics"
MAX_POLICY_SENSITIVE = 1_000
MAX_POLICY_TABLE_FACTS = 1_500
MAX_POLICY_METRICS = 500
MAX_POLICY_COLUMN_SEMANTICS = 2_000
MAX_FACT_FIELD_CHARS = 300  # these rows are kept small: they are read on every question
MAX_POLICY_GLOSSARY_TERMS = 200
MAX_GLOSSARY_TERM_CHARS = 60
MAX_POLICY_COMPOSITE_JOINS = 200
MAX_COMPOSITE_COLUMNS = 4
MAX_POLICY_ROWS = 500
# A static policy can legitimately describe more than 500 catalog-valid single-column
# relationships (QTS currently has 504).  Keep the limit bounded, but do not silently
# omit the final approved edges from a valid contract.
MAX_POLICY_JOINS = 1_000
MAX_FIELD_CHARS = 1_200
_VALUES_START = re.compile(r"\bFROM\s*\(\s*VALUES\b", re.IGNORECASE)
_POLICY_NAME = re.compile(r"[^a-z0-9]+")
_CONFIDENCE = frozenset({"CONFIRMED", "INFERRED", "UNRESOLVED"})
_GO_LINE = re.compile(r"[ \t]*GO[ \t]*(?:\n|$)", re.IGNORECASE)
_SELECT_ITEM = re.compile(r"(?:N)?'((?:''|[^'])*)'(?:\s+AS\s+[\w`\"\[\]]+)?", re.IGNORECASE | re.DOTALL)


def _view_header_re(view_name: str) -> re.Pattern[str]:
    return re.compile(
        r"\bCREATE\s+(?:OR\s+(?:REPLACE|ALTER)\s+)?(?:ALGORITHM\s*=\s*\w+\s+)?(?:DEFINER\s*=\s*\S+\s+)?(?:SQL\s+SECURITY\s+\w+\s+)?"
        r"VIEW\s+(?:IF\s+NOT\s+EXISTS\s+)?[\[\]\w\"`.$#@]*?" + re.escape(view_name) + r"[\]\"`]*\b",
        re.IGNORECASE,
    )


_VIEW_HEADER = _view_header_re(POLICY_VIEW)
_JOIN_VIEW_HEADER = _view_header_re(POLICY_JOIN_VIEW)
_VALUE_ENCODING_VIEW_HEADER = _view_header_re(POLICY_VALUE_ENCODING_VIEW)
_COMPOSITE_JOIN_VIEW_HEADER = _view_header_re(POLICY_COMPOSITE_JOIN_VIEW)
_GLOSSARY_VIEW_HEADER = _view_header_re(POLICY_GLOSSARY_VIEW)
_SENSITIVE_VIEW_HEADER = _view_header_re(POLICY_SENSITIVE_VIEW)
_TABLE_FACTS_VIEW_HEADER = _view_header_re(POLICY_TABLE_FACTS_VIEW)
_METRICS_VIEW_HEADER = _view_header_re(POLICY_METRICS_VIEW)
_COLUMN_SEMANTICS_VIEW_HEADER = _view_header_re(POLICY_COLUMN_SEMANTICS_VIEW)
# An empty cell: the word NULL, or CAST(NULL AS <type>) (a typed NULL, which is how SQL Server names an empty first column).
_NULL_CELL = re.compile(r"(?:NULL|CAST\s*\(\s*NULL\s+AS\s+[^()]*(?:\([^()]*\))?\s*\))", re.IGNORECASE)
_AMBIGUOUS_WORD = re.compile(r"\bambiguous\b", re.IGNORECASE)
# "... Ask which one is meant when a question mixes country with quantity."  ->  ("country", "quantity")
_ASK_WHEN_MIXES = re.compile(
    r"\bask\b[^.;]*?\bwhen\s+(?:a\s+)?questions?\s+mix(?:es)?\s+([a-z_ ]{2,30}?)\s+with\s+([a-z_ ]{2,30}?)\s*(?:[.;,]|$)",
    re.IGNORECASE,
)
_STORAGE_FORMATS = frozenset({
    "ISO_3166_1_ALPHA_3", "ISO_3166_1_ALPHA_2", "FREE_TEXT", "LOOKUP_TABLE",
    "APPLICATION_ENUM", "BOOLEAN_FLAG", "MIXED", "UNKNOWN",
})
_MATCH_STRATEGIES = frozenset({"EXACT", "UPPER_TRIM_EXACT", "NORMALIZED_TEXT", "LOOKUP_JOIN", "NO_AUTOMATIC_FILTER"})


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


def _row_fields(row: str, expected_fields: int = 7, allow_empty: bool = False) -> list[str] | None:
    """Parse a fixed number of simple string literals from one policy row.

    ``allow_empty`` (off for every view read before) also accepts ``''``, ``NULL`` and ``CAST(NULL AS type)`` as an empty cell.
    """
    fields: list[str] = []
    for raw_token in _split_top_level(row, ","):
        token = raw_token.strip()
        if allow_empty and _NULL_CELL.fullmatch(token):
            fields.append("")
            continue
        match = re.fullmatch(r"(?:N)?'((?:''|[^'])*)'", token, flags=re.IGNORECASE | re.DOTALL)
        if not match:
            return None
        value = match.group(1).replace("''", "'")
        if (not value and not allow_empty) or len(value) > MAX_FIELD_CHARS:
            return None
        fields.append(value)
    return fields if len(fields) == expected_fields else None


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


def _select_row_fields(select_text: str, expected_fields: int = 7, allow_empty: bool = False) -> list[str] | None:
    """Fixed literals of one ``SELECT 'a' AS x, 'b', ... [FROM dual]`` row, or None (``allow_empty``: see ``_row_fields``)."""
    body = re.sub(r"^\s*SELECT\s+", "", select_text, count=1, flags=re.IGNORECASE)
    body = re.sub(r"\s+FROM\s+dual\s*$", "", body.strip(), flags=re.IGNORECASE)
    fields: list[str] = []
    for item in _split_top_level(body, ","):
        if allow_empty:
            null_item = re.sub(r"\s+AS\s+[\w`\"\[\]]+\s*$", "", item.strip(), flags=re.IGNORECASE)
            if _NULL_CELL.fullmatch(null_item):
                fields.append("")
                continue
        match = _SELECT_ITEM.fullmatch(item.strip())
        if not match:
            return None
        value = match.group(1).replace("''", "'")
        if (not value and not allow_empty) or len(value) > MAX_FIELD_CHARS:
            return None
        fields.append(value)
    return fields if len(fields) == expected_fields else None


def _view_row_fields(
    definition: str,
    header_re: re.Pattern[str] = _VIEW_HEADER,
    expected_fields: int = 7,
    allow_empty: bool = False,
) -> Iterable[list[str]]:
    """Fixed-width literal rows of the named policy view, whichever literal form it uses (``allow_empty``: see ``_row_fields``)."""
    for header in header_re.finditer(definition):
        end = _statement_end(definition, header.end())
        statement = definition[header.end():end]
        as_match = re.search(r"\bAS\b", statement, re.IGNORECASE)
        if not as_match:
            continue
        query = statement[as_match.end():]
        if _VALUES_START.search(query):
            for body in _values_bodies(query):
                for raw_row in _top_level_rows(body):
                    fields = _row_fields(raw_row, expected_fields, allow_empty)
                    if fields is not None:
                        yield fields
        else:
            for piece in _split_top_level(query, "UNION ALL"):
                fields = _select_row_fields(piece, expected_fields, allow_empty)
                if fields is not None:
                    yield fields


def is_policy_view_script(routine: Routine) -> bool:
    """A folder script that defines only ``policy_*`` views: literal rows, nothing for the procedure miner to read."""
    if routine.source != "folder" or not routine.members:
        return False
    return all(member.lower().strip("[]\"`").rsplit(".", 1)[-1].startswith("policy_") for member in routine.members)


def _defines_policy_target(routine: Routine, *target_names: str) -> bool:
    if routine.source != "folder" or not routine.definition:
        return False
    members = tuple(_normalized_name(member) for member in routine.members)
    targets = tuple(_normalized_name(name) for name in target_names)
    if any(target in member for member in members for target in targets):
        return True
    normalized = _normalized_name(routine.definition)
    return any(target in normalized for target in targets)


def _is_mapping_policy(routine: Routine) -> bool:
    return _defines_policy_target(routine, POLICY_PROCEDURE, POLICY_VIEW)


def extract_policy_mappings(routines: Iterable[Routine], catalog: CatalogIndex | None) -> list[dict[str, str]]:
    """Extract catalog-backed records from the static local policy mapping procedure or view.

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
            all_rows.extend(_view_row_fields(routine.definition, _VIEW_HEADER))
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


def extract_policy_value_encodings(routines: Iterable[Routine], catalog: CatalogIndex | None) -> list[dict[str, str]]:
    """Read catalog-valid static storage-format rules from ``policy_value_encodings``.

    An encoding is the owner-approved answer to *how is this semantic value stored?*
    It is intentionally separate from value mappings: a public ISO resolver may use
    a confirmed standard without copying database values into the policy file.
    """
    if catalog is None:
        return []
    rows: list[dict[str, str]] = []
    seen: set[tuple[str, str]] = set()
    for routine in routines:
        if not _defines_policy_target(routine, POLICY_VALUE_ENCODING_VIEW) or not routine.definition:
            continue
        if not _VALUE_ENCODING_VIEW_HEADER.search(routine.definition):
            continue
        for fields in _view_row_fields(routine.definition, _VALUE_ENCODING_VIEW_HEADER, expected_fields=9):
            table_name, column, semantic_type, storage_format, match_strategy, external_standard, confidence, evidence, query_hint = fields
            confidence = confidence.upper()
            storage_format = storage_format.upper()
            match_strategy = match_strategy.upper()
            table = catalog.resolve_table(table_name)
            if (
                confidence not in _CONFIDENCE
                or storage_format not in _STORAGE_FORMATS
                or match_strategy not in _MATCH_STRATEGIES
                or table is None
                or not catalog.has_column(table, column)
            ):
                continue
            # Unknown/mixed storage is valuable metadata, but must never silently
            # become a permissive filter rule.
            if storage_format in {"MIXED", "UNKNOWN"} and (
                match_strategy != "NO_AUTOMATIC_FILTER" or confidence != "UNRESOLVED"
            ):
                continue
            key = (table.lower(), column.lower())
            if key in seen:
                continue
            seen.add(key)
            rows.append({
                "table": table,
                "column": column.lower(),
                "semantic_type": semantic_type.upper(),
                "storage_format": storage_format,
                "match_strategy": match_strategy,
                "external_standard": external_standard,
                "confidence": confidence,
                "evidence": evidence,
                "query_hint": query_hint,
                "source": routine.name,
            })
            if len(rows) >= MAX_POLICY_ROWS:
                return rows
    return rows


def extract_policy_joins(routines: Iterable[Routine], catalog: CatalogIndex | None) -> list[dict[str, str]]:
    """Extract explicitly ``CONFIRMED``, catalog-valid joins from ``policy_confirmed_join_paths``.

    Only static literal rows of ``policy_confirmed_join_paths`` are read. ``policy_join_paths``
    is deliberately ignored; inferred, unresolved, self-referential, duplicate, or unknown
    table/column rows are discarded.
    """
    if catalog is None:
        return []
    joins: list[dict[str, str]] = []
    seen: set[tuple[tuple[str, str], tuple[str, str]]] = set()
    for routine in routines:
        if not _defines_policy_target(routine, POLICY_JOIN_VIEW) or not routine.definition:
            continue
        if not _JOIN_VIEW_HEADER.search(routine.definition):
            continue
        for fields in _view_row_fields(routine.definition, _JOIN_VIEW_HEADER):
            from_table_raw, from_col_raw, to_table_raw, to_col_raw, confidence, evidence, query_hint = fields
            if confidence.upper() != "CONFIRMED":
                continue
            from_table = catalog.resolve_table(from_table_raw)
            to_table = catalog.resolve_table(to_table_raw)
            if from_table is None or to_table is None or from_table == to_table:
                continue
            from_col = from_col_raw.strip().lower()
            to_col = to_col_raw.strip().lower()
            if not catalog.has_column(from_table, from_col) or not catalog.has_column(to_table, to_col):
                continue
            left = (from_table.lower(), from_col)
            right = (to_table.lower(), to_col)
            pair_key = (left, right) if left <= right else (right, left)
            if pair_key in seen:
                continue
            seen.add(pair_key)
            joins.append({
                "from_table": from_table,
                "from_column": from_col,
                "to_table": to_table,
                "to_column": to_col,
                "confidence": "CONFIRMED",
                "evidence": evidence,
                "query_hint": query_hint,
                "source": routine.name,
            })
            if len(joins) >= MAX_POLICY_JOINS:
                return joins
    return joins



def _glossary_tables(maps_to: str, catalog: CatalogIndex) -> list[str]:
    """Bare, lower-case names of the catalog tables that ``maps_to`` names.

    ``maps_to`` is free text (``"pr_main; pr_main_ltl"``, ``"gen_plant_master.PRINBR"``, ``"columns named wc"``,
    ``"qc_* tables"``). Only a piece that is exactly a catalog table, or ``table.column`` with a real column, counts;
    everything else (wildcards, procedures, prose) is dropped.
    """
    found: list[str] = []
    for piece in maps_to.split(";"):
        token = piece.strip().strip("[]`\"")
        if not token or " " in token or "*" in token:
            continue
        resolved = catalog.resolve_table(token)
        if resolved is None and "." in token:  # table.column: the table must exist and really have that column
            table_part, _, column = token.rpartition(".")
            resolved = catalog.resolve_table(table_part)
            if resolved is not None and not catalog.has_column(resolved, column):
                resolved = None
        if resolved is None:
            continue
        bare = resolved.rsplit(".", 1)[-1].lower()
        if bare not in found:
            found.append(bare)
    return found


def extract_policy_glossary(routines: Iterable[Routine], catalog: CatalogIndex | None) -> list[dict[str, Any]]:
    """Read ``policy_glossary``: the CONFIRMED terms that name real catalog tables.

    Each kept row is ``{"terms": [...], "tables": [...], "meaning", "evidence", "source"}``. A row is dropped unless its
    confidence is exactly ``CONFIRMED``, the policy does not call the word ambiguous (such a word must be asked about, not
    guessed), and at least one table in ``maps_to`` exists in the catalog. ``terms`` is the term cell split on commas, each part
    2 to 60 characters. Literal rows only; nothing is executed and no database is opened.
    """
    if catalog is None:
        return []
    rows: list[dict[str, Any]] = []
    seen: set[tuple[str, ...]] = set()
    for routine in routines:
        if not _defines_policy_target(routine, POLICY_GLOSSARY_VIEW) or not routine.definition:
            continue
        if not _GLOSSARY_VIEW_HEADER.search(routine.definition):
            continue
        for fields in _view_row_fields(routine.definition, _GLOSSARY_VIEW_HEADER, expected_fields=5):
            term_raw, meaning, maps_to, confidence, evidence = fields
            if confidence.strip().upper() != "CONFIRMED" or _AMBIGUOUS_WORD.search(meaning):
                continue
            terms = [t.strip() for t in term_raw.split(",")]
            terms = [t for t in terms if 2 <= len(t) <= MAX_GLOSSARY_TERM_CHARS and not t.isdigit()]
            tables = _glossary_tables(maps_to, catalog)
            if not terms or not tables:
                continue
            key = tuple(sorted(t.lower() for t in terms))
            if key in seen:
                continue
            seen.add(key)
            rows.append({
                "terms": terms,
                "tables": tables,
                "meaning": meaning,
                "evidence": evidence,
                "source": routine.name,
            })
            if len(rows) >= MAX_POLICY_GLOSSARY_TERMS:
                return rows
    return rows


def extract_policy_ambiguous_terms(routines: Iterable[Routine], catalog: CatalogIndex | None) -> list[dict[str, Any]]:
    """Read the glossary words the policy owner calls ambiguous AND says when to ask about.

    A row is kept only when it is ``CONFIRMED``, its meaning says the word is ambiguous, and it states the condition in the
    form ``Ask ... when a question mixes X with Y`` (X and Y are kept as ``mixes``). Anything else is not acted on: without a stated
    condition there is no safe way to know when to ask. Each kept row is ``{"terms", "tables", "meaning", "mixes", "source"}``;
    ``tables`` are the catalog tables ``maps_to`` names. Literal rows only; nothing is executed.
    """
    if catalog is None:
        return []
    rows: list[dict[str, Any]] = []
    for routine in routines:
        if not _defines_policy_target(routine, POLICY_GLOSSARY_VIEW) or not routine.definition:
            continue
        if not _GLOSSARY_VIEW_HEADER.search(routine.definition):
            continue
        for fields in _view_row_fields(routine.definition, _GLOSSARY_VIEW_HEADER, expected_fields=5):
            term_raw, meaning, maps_to, confidence, _evidence = fields
            if confidence.strip().upper() != "CONFIRMED" or not _AMBIGUOUS_WORD.search(meaning):
                continue
            mixes = _ASK_WHEN_MIXES.search(meaning)
            terms = [t.strip() for t in term_raw.split(",")]
            terms = [t for t in terms if 2 <= len(t) <= MAX_GLOSSARY_TERM_CHARS and not t.isdigit()]
            tables = _glossary_tables(maps_to, catalog)
            if not mixes or not terms or len(tables) < 2:
                continue
            rows.append({
                "terms": terms,
                "tables": tables,
                "meaning": meaning,
                "mixes": [mixes.group(1).strip().lower(), mixes.group(2).strip().lower()],
                "source": routine.name,
            })
            if len(rows) >= MAX_POLICY_GLOSSARY_TERMS:
                return rows
    return rows


def _composite_columns(raw: str) -> list[str] | None:
    """``"fob_id, fob_seq"`` -> ``["fob_id", "fob_seq"]``; None unless it is 2 to 4 distinct, non-empty names."""
    parts = [part.strip().strip("[]`\"").lower() for part in raw.split(",")]
    if not 2 <= len(parts) <= MAX_COMPOSITE_COLUMNS or not all(parts) or len(set(parts)) != len(parts):
        return None
    return parts


def extract_policy_composite_joins(routines: Iterable[Routine], catalog: CatalogIndex | None) -> list[dict[str, Any]]:
    """Extract explicitly ``CONFIRMED``, catalog-valid composite joins from ``policy_confirmed_composite_join_paths``.

    Contract 1.0 keeps ``policy_confirmed_join_paths`` to one column per side, because either part of a composite key alone
    matches the wrong rows. This optional extra view carries the keys that only mean something as a whole: the columns are a
    comma-separated list of the same length (2 to 4) on both sides, matched by position. Only static literal rows are read;
    inferred, unresolved, self-referential, duplicate, length-mismatched or unknown table/column rows are discarded. Nothing is
    read when the view is absent, so a database without it behaves exactly as before.
    """
    if catalog is None:
        return []
    joins: list[dict[str, Any]] = []
    seen: set[frozenset[tuple[tuple[str, str], tuple[str, str]]]] = set()
    for routine in routines:
        if not _defines_policy_target(routine, POLICY_COMPOSITE_JOIN_VIEW) or not routine.definition:
            continue
        if not _COMPOSITE_JOIN_VIEW_HEADER.search(routine.definition):
            continue
        for fields in _view_row_fields(routine.definition, _COMPOSITE_JOIN_VIEW_HEADER):
            from_table_raw, from_cols_raw, to_table_raw, to_cols_raw, confidence, evidence, query_hint = fields
            if confidence.upper() != "CONFIRMED":
                continue
            from_table = catalog.resolve_table(from_table_raw)
            to_table = catalog.resolve_table(to_table_raw)
            if from_table is None or to_table is None or from_table == to_table:
                continue
            from_cols = _composite_columns(from_cols_raw)
            to_cols = _composite_columns(to_cols_raw)
            if from_cols is None or to_cols is None or len(from_cols) != len(to_cols):
                continue
            if not all(catalog.has_column(from_table, c) for c in from_cols) or not all(catalog.has_column(to_table, c) for c in to_cols):
                continue
            pairs = frozenset(
                tuple(sorted(((from_table.lower(), a), (to_table.lower(), b))))  # type: ignore[arg-type]
                for a, b in zip(from_cols, to_cols, strict=True)
            )
            if pairs in seen:
                continue
            seen.add(pairs)
            joins.append({
                "from_table": from_table,
                "from_columns": from_cols,
                "to_table": to_table,
                "to_columns": to_cols,
                "confidence": "CONFIRMED",
                "evidence": evidence,
                "query_hint": query_hint,
                "source": routine.name,
            })
            if len(joins) >= MAX_POLICY_COMPOSITE_JOINS:
                return joins
    return joins


_TABLE_KINDS = frozenset({"BUSINESS", "LOOKUP", "TRANSLATION", "BACKUP", "TEMP", "SYSTEM", "REPORT_SNAPSHOT"})
_AGGREGATIONS = frozenset({"SUM", "COUNT", "AVG", "MIN", "MAX", "NONE"})
_COLUMN_ROLES = frozenset({
    "FILTER_DIMENSION", "GROUP_DIMENSION", "OUTPUT_LABEL", "FOREIGN_KEY", "MEASURE", "LIFECYCLE", "STATUS_CONTROL",
})
_TYPE_TOKEN = re.compile(r"[A-Z][A-Z0-9_]{0,39}")


def _fact_text(value: str) -> str:
    """One line of policy prose, bounded: these rows are read on every question."""
    return " ".join(str(value or "").split())[:MAX_FACT_FIELD_CHARS]


def _policy_view_rows(
    routines: Iterable[Routine], view_name: str, header_re: re.Pattern[str], expected_fields: int
) -> Iterable[tuple[str, list[str]]]:
    """``(script name, fields)`` of every literal row of one named policy view. Empty cells are allowed."""
    for routine in routines:
        if not _defines_policy_target(routine, view_name) or not routine.definition:
            continue
        if not header_re.search(routine.definition):
            continue
        for fields in _view_row_fields(routine.definition, header_re, expected_fields=expected_fields, allow_empty=True):
            yield routine.name, fields


def extract_policy_sensitive_columns(routines: Iterable[Routine], catalog: CatalogIndex | None) -> list[dict[str, str]]:
    """Read ``policy_sensitive_columns``: the columns the owner calls personal, financial, credential or confidential.

    A row is ``{"table", "column", "category", "source"}``. A table or column the catalog does not have is dropped, and so is a
    duplicate. Only the column's identity is kept: no value of any column is read here or anywhere else.
    """
    if catalog is None:
        return []
    rows: list[dict[str, str]] = []
    seen: set[tuple[str, str]] = set()
    for source, fields in _policy_view_rows(routines, POLICY_SENSITIVE_VIEW, _SENSITIVE_VIEW_HEADER, 3):
        table_name, column, category = fields
        table = catalog.resolve_table(table_name)
        if table is None or not column or not catalog.has_column(table, column):
            continue
        key = (table.lower(), column.lower())
        if key in seen:
            continue
        seen.add(key)
        rows.append({
            "table": table,
            "column": column.lower(),
            "category": re.sub(r"[^A-Z0-9_ ]", "", category.upper())[:40].strip() or "SENSITIVE",
            "source": source,
        })
        if len(rows) >= MAX_POLICY_SENSITIVE:
            break
    return rows


def extract_policy_table_facts(routines: Iterable[Routine], catalog: CatalogIndex | None) -> list[dict[str, str]]:
    """Read ``policy_table_facts``: what kind of table each one is (business, lookup, backup, temporary, system ...).

    A row is ``{"table", "table_kind", "primary_key", "usage_class", "note", "source"}``. ``table_kind`` must be one of the contract's
    values, otherwise the row is dropped (never guessed). Unknown tables and duplicates are dropped.
    """
    if catalog is None:
        return []
    rows: list[dict[str, str]] = []
    seen: set[str] = set()
    for source, fields in _policy_view_rows(routines, POLICY_TABLE_FACTS_VIEW, _TABLE_FACTS_VIEW_HEADER, 9):
        table_name, table_kind, primary_key, _flags, _text_cols, _translation, _language, usage_class, note = fields
        table = catalog.resolve_table(table_name)
        kind = table_kind.strip().upper()
        if table is None or kind not in _TABLE_KINDS or table.lower() in seen:
            continue
        seen.add(table.lower())
        rows.append({
            "table": table,
            "table_kind": kind,
            "primary_key": _fact_text(primary_key),
            "usage_class": _fact_text(usage_class),
            "note": _fact_text(note),
            "source": source,
        })
        if len(rows) >= MAX_POLICY_TABLE_FACTS:
            break
    return rows


def extract_policy_metric_definitions(routines: Iterable[Routine], catalog: CatalogIndex | None) -> list[dict[str, str]]:
    """Read ``policy_metric_definitions``: how a column that may be totalled, ranked or averaged is to be measured.

    A row is ``{"table", "column", "metric_name", "default_aggregation", "unit_column", "grain", "confidence", "evidence",
    "query_hint", "source"}``. It is dropped when the table or column is not in the catalog, the aggregation or confidence is not a
    contract value, or the metric has no name.
    """
    if catalog is None:
        return []
    rows: list[dict[str, str]] = []
    seen: set[tuple[str, str, str]] = set()
    for source, fields in _policy_view_rows(routines, POLICY_METRICS_VIEW, _METRICS_VIEW_HEADER, 9):
        table_name, column, metric_name, aggregation, unit_column, grain, confidence, evidence, query_hint = fields
        table = catalog.resolve_table(table_name)
        aggregation = aggregation.strip().upper()
        confidence = confidence.strip().upper()
        if (
            table is None
            or not metric_name.strip()
            or not column
            or not catalog.has_column(table, column)
            or aggregation not in _AGGREGATIONS
            or confidence not in _CONFIDENCE
        ):
            continue
        key = (table.lower(), column.lower(), metric_name.strip().lower())
        if key in seen:
            continue
        seen.add(key)
        rows.append({
            "table": table,
            "column": column.lower(),
            "metric_name": _fact_text(metric_name),
            "default_aggregation": aggregation,
            "unit_column": _fact_text(unit_column),
            "grain": _fact_text(grain),
            "confidence": confidence,
            "evidence": _fact_text(evidence),
            "query_hint": _fact_text(query_hint),
            "source": source,
        })
        if len(rows) >= MAX_POLICY_METRICS:
            break
    return rows


def extract_policy_column_semantics(routines: Iterable[Routine], catalog: CatalogIndex | None) -> list[dict[str, str]]:
    """Read ``policy_column_semantics``: what a column means, as the owner wrote it (for example "Plant country field").

    A row is ``{"table", "column", "semantic_type", "role", "confidence", "evidence", "note", "source"}``. It is dropped when the
    table or column is not in the catalog, the confidence is not a contract value, the role (when given) is not a contract value, or
    the semantic type is not a plain upper-case token.
    """
    if catalog is None:
        return []
    rows: list[dict[str, str]] = []
    seen: set[tuple[str, str]] = set()
    for source, fields in _policy_view_rows(routines, POLICY_COLUMN_SEMANTICS_VIEW, _COLUMN_SEMANTICS_VIEW_HEADER, 7):
        table_name, column, semantic_type, role, confidence, evidence, note = fields
        table = catalog.resolve_table(table_name)
        semantic_type = semantic_type.strip().upper()
        role = role.strip().upper()
        confidence = confidence.strip().upper()
        if (
            table is None
            or not column
            or not catalog.has_column(table, column)
            or confidence not in _CONFIDENCE
            or (role and role not in _COLUMN_ROLES)
            or (semantic_type and not _TYPE_TOKEN.fullmatch(semantic_type))
        ):
            continue
        key = (table.lower(), column.lower())
        if key in seen:
            continue
        seen.add(key)
        rows.append({
            "table": table,
            "column": column.lower(),
            "semantic_type": semantic_type,
            "role": role,
            "confidence": confidence,
            "evidence": _fact_text(evidence),
            "note": _fact_text(note),
            "source": source,
        })
        if len(rows) >= MAX_POLICY_COLUMN_SEMANTICS:
            break
    return rows


__all__ = [
    "MAX_COMPOSITE_COLUMNS",
    "MAX_POLICY_COLUMN_SEMANTICS",
    "MAX_POLICY_COMPOSITE_JOINS",
    "MAX_POLICY_JOINS",
    "MAX_POLICY_METRICS",
    "MAX_POLICY_ROWS",
    "MAX_POLICY_SENSITIVE",
    "MAX_POLICY_TABLE_FACTS",
    "POLICY_AMBIGUOUS_TERMS_KEY",
    "POLICY_COLUMN_SEMANTICS_KEY",
    "POLICY_COMPOSITE_JOINS_KEY",
    "POLICY_COMPOSITE_JOIN_VIEW",
    "POLICY_GLOSSARY_KEY",
    "POLICY_GLOSSARY_VIEW",
    "POLICY_JOINS_KEY",
    "POLICY_JOIN_VIEW",
    "POLICY_MAPPINGS_KEY",
    "POLICY_METRICS_KEY",
    "POLICY_PROCEDURE",
    "POLICY_SENSITIVE_KEY",
    "POLICY_TABLE_FACTS_KEY",
    "POLICY_VALUE_ENCODINGS_KEY",
    "POLICY_VALUE_ENCODING_VIEW",
    "POLICY_VIEW",
    "extract_policy_ambiguous_terms",
    "extract_policy_column_semantics",
    "extract_policy_composite_joins",
    "extract_policy_glossary",
    "extract_policy_joins",
    "extract_policy_mappings",
    "extract_policy_metric_definitions",
    "extract_policy_sensitive_columns",
    "extract_policy_table_facts",
    "extract_policy_value_encodings",
    "is_policy_view_script",
]
