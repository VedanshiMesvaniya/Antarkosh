"""A country named in the question must be matched against a column that can hold a country AND follow an approved route.

Why this exists. When a question names a country ("suppliers from India ranked by quantity") and the database has no approved route
from the country column to the figures asked for, a model improvises: either it compares the country with whatever column it can
reach (a plant number, a sales region), or it invents an unapproved join from a real country table to the quantity table. The SQL
runs, and the answer is empty or wrong with no sign why.

This module checks generated SQL (metadata and AST only, never live data):

1. Column check (``misplaced_country_filters``): every column compared with the question's country must be able to hold a country.
   Broad free-text columns (name, description, address, city, location) remain "unknown/no-verdict" so lookups like
   "customers named India Foods" are not blocked, but they never count as proof that a column holds a country and never validate
   an unsupported country-to-metric route.
2. Storage-format check (``policy_storage_mismatches``): public ISO 3166-1 data (``config/iso_country_codes.json``) recognizes
   country spellings in questions and SQL, but never claims a column stores ISO codes unless an approved static policy mapping
   documents that column's exact representation.
3. Route check (``unapproved_country_routes``): when a query filters a country literal, every SQL JOIN / correlation linking the
   country table to metric/target tables must correspond to an approved relationship (declared schema FK, ``relationships.json``,
   or ``CONFIRMED`` ``policy_joins`` from ``policy_confirmed_join_paths``), with a complete approved path and no ``CROSS JOIN``
   bypass.

Everything is gated by ``auto_country_guard_apply`` (starts off; with it off the guard only logs ``country_guard_shadow``).
``erp_main`` is never affected (its flags are pinned off).
"""

from __future__ import annotations

import json
import logging
import re
import threading
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import sqlglot
from sqlglot import exp

logger = logging.getLogger(__name__)

FLAG = "auto_country_guard_apply"
CODES_REL = "config/iso_country_codes.json"
TERMS_REL = "config/iso_country_terms.json"
MAX_HINT_COLUMNS = 3
MAX_FEEDBACK_COLUMNS = 5

_COUNTRY_NAME_RE = re.compile(r"countr|cntry|ctry|nation")
_FREE_TEXT_RE = re.compile(r"name|desc|title|text|comment|note|remark|address|addr|city|location")
_COUNTRY_WORDS = frozenset({"country", "nation"})
_AUDIT_COLUMNS = frozenset({"created_id", "updated_id", "deleted_id"})
_FREE_TEXT_HINT_RE = re.compile(r"\bfree[- ]text\b|\bunresolved\b|\bnot\s+normalized\b", re.IGNORECASE)
_DDL_FK_RE = re.compile(
    r"FOREIGN\s+KEY\s*\(\s*[\[\"`]?(\w+)[\]\"`]?\s*\)\s*REFERENCES\s+[\[\"`]?(?:\w+[\]\"`]?\.[\[\"`]?)?(\w+)[\]\"`]?\s*\(\s*[\[\"`]?(\w+)[\]\"`]?\s*\)",
    re.IGNORECASE,
)
_LOCK = threading.Lock()
_REF_CACHE: dict[str, tuple[tuple[Any, ...], dict[str, tuple[str, ...]]]] = {}


# ---------------------------------------------------------------------------------------------------- when it runs


def country_guard_mode(db_id: str) -> str:
    """``"apply"`` when ``auto_country_guard_apply`` is on for the database, else ``"shadow"`` (log only). Never raises."""
    try:
        from src.utils.feature_flags import is_db_feature_enabled

        return "apply" if is_db_feature_enabled(FLAG, db_id) else "shadow"
    except Exception as exc:  # noqa: BLE001 - on any doubt the guard only logs
        logger.debug("Country guard mode unreadable for %s: %s", db_id, exc)
        return "shadow"


# ---------------------------------------------------------------------------------------------------- the global reference


def _root() -> Path:
    from src.sql import retrieval_terms

    return Path(retrieval_terms.PROJECT_ROOT)


def _reference() -> dict[str, tuple[str, ...]]:
    """``{country name lower: (spellings lower...)}``: the name, its aliases and its ISO codes. Empty when the files are unreadable."""
    root = _root()
    paths = (root / TERMS_REL, root / CODES_REL)
    stamp: list[Any] = [str(root)]
    for p in paths:
        try:
            st = p.stat()
            stamp.append((st.st_mtime_ns, st.st_size))
        except OSError:
            stamp.append(None)
    key = str(root)
    with _LOCK:
        cached = _REF_CACHE.get(key)
    if cached is not None and cached[0] == tuple(stamp):
        return cached[1]
    names: dict[str, list[str]] = {}
    codes_of: dict[str, list[str]] = {}
    aliases_of: dict[str, list[str]] = {}
    try:
        if stamp[1] is not None:
            for entry in json.loads(paths[0].read_text(encoding="utf-8")).get("countries") or []:
                if isinstance(entry, dict) and isinstance(entry.get("name"), str):
                    key_name = entry["name"].lower()
                    names[key_name] = [key_name]
                    aliases_of[key_name] = [a.lower() for a in entry.get("aliases") or [] if isinstance(a, str)]
        if stamp[2] is not None:
            for name, values in (json.loads(paths[1].read_text(encoding="utf-8")).get("codes") or {}).items():
                if isinstance(name, str) and isinstance(values, list):
                    codes_of[name.lower()] = [str(v).lower() for v in values if isinstance(v, str)]
    except (OSError, ValueError, AttributeError) as exc:
        logger.warning("Country reference unreadable: %s", exc)
        names, codes_of, aliases_of = {}, {}, {}
    # order matters: the name, then its ISO codes, then aliases
    found = {n: [*vals, *codes_of.get(n, []), *aliases_of.get(n, [])] for n, vals in names.items()}
    result = {name: tuple(dict.fromkeys(vals)) for name, vals in found.items()}
    with _LOCK:
        _REF_CACHE[key] = (tuple(stamp), result)
    return result


def clear_country_guard_cache() -> None:
    with _LOCK:
        _REF_CACHE.clear()


def country_spellings(query: str) -> dict[str, tuple[str, ...]]:
    """``{country named in the question: spellings to recognise in SQL}``: name, aliases, ISO alpha-3 and alpha-2 (lower case)."""
    try:
        from src.sql.retrieval_terms import detect_countries

        ref = _reference()
        out: dict[str, tuple[str, ...]] = {}
        for name in detect_countries(query):
            out[name] = ref.get(name.lower(), (name.lower(),))
        return out
    except Exception as exc:  # noqa: BLE001
        logger.debug("Country spellings unavailable: %s", exc)
        return {}


# ---------------------------------------------------------------------------------------------------- which columns may hold a country


def _norm(name: str) -> str:
    return re.sub(r"[^a-z0-9]", "", str(name).lower())


def _bare_table(name: str) -> str:
    return str(name).strip().strip("[]`\"").lower().rsplit(".", 1)[-1].strip("[]`\"")


@dataclass(frozen=True)
class _PolicyStorageRule:
    table: str
    column: str
    confidence: str
    allows_free_text: bool
    exact_by_country: dict[str, tuple[str, ...]]  # country_lower -> allowed lower-case literals
    summary: str


def _load_policy_mapping_rows(db_id: str) -> list[dict[str, Any]]:
    try:
        from src.sql.knowledge.loaders import get_knowledge_path

        doc = json.loads(get_knowledge_path("column_hints", db_id=db_id).read_text(encoding="utf-8"))
        rows = doc.get("policy_mappings") or []
        return [r for r in rows if isinstance(r, dict)]
    except Exception:  # noqa: BLE001 - optional evidence
        return []


def _load_policy_value_encoding_rows(db_id: str) -> list[dict[str, Any]]:
    """Validated static storage rules written by sync; never reads policy SQL or database rows at query time."""
    try:
        from src.sql.knowledge.loaders import get_knowledge_path

        doc = json.loads(get_knowledge_path("column_hints", db_id=db_id).read_text(encoding="utf-8"))
        rows = doc.get("policy_value_encodings") or []
        return [r for r in rows if isinstance(r, dict)]
    except Exception:  # noqa: BLE001 - optional evidence
        return []


def _policy_country_rows(db_id: str) -> tuple[set[tuple[str, str]], set[tuple[str, str]]]:
    """``(usable, unresolved)``: ``(bare table, column)`` of policy rows that talk about a country.

    ``usable`` are CONFIRMED / INFERRED rows. ``unresolved`` are columns that have only UNRESOLVED rows: the policy says the
    stored spelling is not known and must not be guessed, so such a column is never chosen for a country filter on its own.
    """
    usable: set[tuple[str, str]] = set()
    unresolved: set[tuple[str, str]] = set()
    for row in _load_policy_mapping_rows(db_id):
        text = " ".join(str(row.get(k) or "") for k in ("column", "meaning", "query_hint")).lower()
        if not (re.search(r"\bcountr(?:y|ies)\b", text) or _COUNTRY_NAME_RE.search(str(row.get("column", "")).lower())):
            continue
        key = (_bare_table(row.get("table", "")), str(row.get("column", "")).lower())
        confidence = str(row.get("confidence", "")).upper()
        if confidence in {"CONFIRMED", "INFERRED"}:
            usable.add(key)
        elif confidence == "UNRESOLVED":
            unresolved.add(key)
    # Structured encodings are authoritative for storage safety.  In particular,
    # an old general mapping that calls a column "country" must not overrule a
    # later `MIXED`/`UNKNOWN` + `NO_AUTOMATIC_FILTER` encoding.
    for row in _load_policy_value_encoding_rows(db_id):
        if str(row.get("semantic_type", "")).upper() != "COUNTRY":
            continue
        key = (_bare_table(row.get("table", "")), str(row.get("column", "")).lower())
        confidence = str(row.get("confidence", "")).upper()
        storage = str(row.get("storage_format", "")).upper()
        strategy = str(row.get("match_strategy", "")).upper()
        if not all(key) or confidence == "UNRESOLVED" or storage in {"MIXED", "UNKNOWN"} or strategy == "NO_AUTOMATIC_FILTER":
            usable.discard(key)
            unresolved.add(key)
        elif confidence in {"CONFIRMED", "INFERRED"}:
            unresolved.discard(key)
            usable.add(key)
    return usable, unresolved


def _policy_country_columns(db_id: str) -> set[tuple[str, str]]:
    """``(bare table, column)`` of policy rows that say the column holds a country (UNRESOLVED rows are not used)."""
    return _policy_country_rows(db_id)[0]


def _extract_exact_country_rules(row: dict[str, Any], ref: dict[str, tuple[str, ...]]) -> dict[str, list[str]]:
    """Find explicit ``Country = CODE`` / ``'CODE' for Country`` rules in static policy prose."""
    meaning = str(row.get("meaning") or "")
    hint = str(row.get("query_hint") or "")
    stored = str(row.get("stored_value") or "")
    combined = f"{stored}\n{meaning}\n{hint}"
    out: dict[str, list[str]] = {}
    for country_lower, spellings in ref.items():
        if not re.search(rf"\b{re.escape(country_lower)}\b", combined, re.IGNORECASE):
            continue
        matched: list[str] = []
        for sp in spellings:
            if sp == country_lower:
                continue
            p1 = rf"\b{re.escape(country_lower)}\s*(?:=|->|:)\s*'?{re.escape(sp)}'?\b"
            p2 = rf"['`]{re.escape(sp)}['`]\s+for\s+{re.escape(country_lower)}\b"
            if re.search(p1, combined, re.IGNORECASE) or re.search(p2, combined, re.IGNORECASE):
                matched.append(sp)
        if matched:
            out[country_lower] = matched
    return out


def _policy_storage_rules(db_id: str) -> dict[tuple[str, str], _PolicyStorageRule]:
    """Trusted storage-format rules per ``(bare table, column)`` from validated static policy metadata."""
    ref = _reference()
    rules: dict[tuple[str, str], _PolicyStorageRule] = {}

    # Structured encodings take precedence over prose mappings.  A confirmed public
    # standard is enough to resolve public names to their public code; it does not
    # import or inspect a single database value.
    for row in _load_policy_value_encoding_rows(db_id):
        confidence = str(row.get("confidence", "")).upper()
        if confidence not in {"CONFIRMED", "INFERRED"} or str(row.get("semantic_type", "")).upper() != "COUNTRY":
            continue
        table = _bare_table(row.get("table", ""))
        column = str(row.get("column", "")).strip().lower()
        storage = str(row.get("storage_format", "")).upper()
        strategy = str(row.get("match_strategy", "")).upper()
        if not table or not column:
            continue
        if storage == "ISO_3166_1_ALPHA_3" and strategy in {"EXACT", "UPPER_TRIM_EXACT"}:
            exact = {country: (spellings[1],) for country, spellings in ref.items() if len(spellings) >= 2}
            allows_free_text = False
        elif storage == "ISO_3166_1_ALPHA_2" and strategy in {"EXACT", "UPPER_TRIM_EXACT"}:
            exact = {country: (spellings[2],) for country, spellings in ref.items() if len(spellings) >= 3}
            allows_free_text = False
        elif storage == "FREE_TEXT" and strategy == "NORMALIZED_TEXT":
            exact = {}
            allows_free_text = True
        else:
            continue
        rules[(table, column)] = _PolicyStorageRule(
            table=table,
            column=column,
            confidence=confidence,
            allows_free_text=allows_free_text,
            exact_by_country=exact,
            summary=str(row.get("query_hint") or row.get("storage_format") or ""),
        )

    for row in _load_policy_mapping_rows(db_id):
        confidence = str(row.get("confidence", "")).upper()
        if confidence not in {"CONFIRMED", "INFERRED"}:
            continue
        table = _bare_table(row.get("table", ""))
        column = str(row.get("column", "")).strip().lower()
        if not table or not column:
            continue
        text = " ".join(str(row.get(k) or "") for k in ("column", "stored_value", "meaning", "query_hint"))
        if not (re.search(r"\bcountr(?:y|ies)\b", text, re.IGNORECASE) or _COUNTRY_NAME_RE.search(column)):
            continue
        allows_free_text = bool(_FREE_TEXT_HINT_RE.search(text))
        exact = {} if allows_free_text else _extract_exact_country_rules(row, ref)
        existing = rules.get((table, column))
        # A structured encoding is authoritative.  Its exact format must not be
        # weakened by general prose such as "code or free text" in a mapping row.
        if existing is not None:
            continue
        # Prefer CONFIRMED over INFERRED, and preserve any explicit free-text allowance
        rules[(table, column)] = _PolicyStorageRule(
            table=table,
            column=column,
            confidence=confidence,
            allows_free_text=allows_free_text,
            exact_by_country={k: tuple(dict.fromkeys(v)) for k, v in exact.items()},
            summary=str(row.get("query_hint") or row.get("meaning") or row.get("stored_value") or ""),
        )
    return rules


class _Evidence:
    """What the generated metadata knows about columns, loaded once per check."""

    def __init__(self, db_id: str) -> None:
        self.words: dict[tuple[str, str], frozenset[str]] = {}
        self.country_tables: set[str] = set()
        try:
            from src.sql.retrieval_terms import COUNTRY_WORDS, load_column_index

            idx = load_column_index(db_id)
            if idx is not None:
                for table, column, words in idx.columns:
                    self.words[(table, column.lower())] = words
                self.country_tables = {t for t, w in idx.table_words.items() if w & COUNTRY_WORDS}
        except Exception as exc:  # noqa: BLE001
            logger.debug("Column index unavailable for the country guard: %s", exc)
        self.policy = _policy_country_columns(db_id)
        self.unresolved = _policy_country_rows(db_id)[1]

    def is_country_column(self, table: str, column: str) -> bool:
        """True only when metadata or naming explicitly identifies this column as holding a country."""
        low = column.lower()
        norm = _norm(low)
        if _COUNTRY_NAME_RE.search(norm):
            return True
        if table in self.country_tables or (table, low) in self.policy:
            return True
        return bool(self.words.get((table, low), frozenset()) & _COUNTRY_WORDS)

    def is_free_text_unknown(self, column: str) -> bool:
        """Broad free-text columns stay no-verdict on single-table lookups, but never prove country ownership."""
        return bool(_FREE_TEXT_RE.search(_norm(column)))

    def may_hold_country(self, table: str, column: str) -> bool:
        return self.is_country_column(table, column) or self.is_free_text_unknown(column)

    def country_columns(self, tables: Iterable[str]) -> list[str]:
        """Columns of ``tables`` to offer for a country filter: true country columns not left UNRESOLVED by policy."""
        shown = {_bare_table(t) for t in tables}
        found = {
            f"{t}.{c}" for (t, c), w in self.words.items()
            if t in shown and (t, c) not in self.unresolved and (w & _COUNTRY_WORDS or _COUNTRY_NAME_RE.search(_norm(c)))
        } | {f"{t}.{c}" for t, c in self.policy if t in shown}
        return sorted(found)

    def only_unresolved(self, table: str) -> bool:
        """True when every country column the table has is one the policy leaves UNRESOLVED (and it has at least one)."""
        cols = {c for (t, c), w in self.words.items() if t == table and (w & _COUNTRY_WORDS or _COUNTRY_NAME_RE.search(_norm(c)))}
        return bool(cols) and all((table, c) in self.unresolved for c in cols)


# ---------------------------------------------------------------------------------------------------- reading the SQL


def _literal_value(node: exp.Expression) -> str | None:
    if isinstance(node, exp.Literal) and node.is_string:
        return str(node.this).strip().strip("%").strip().lower()
    return None


def _column_of(node: exp.Expression) -> exp.Column | None:
    """The one column a predicate side is about: the column itself, or the only column inside ``UPPER(col)`` / ``TRIM(col)``."""
    if isinstance(node, exp.Column):
        return node
    if isinstance(node, exp.Func):
        cols = list(node.find_all(exp.Column))
        if len(cols) == 1:
            return cols[0]
    return None


def _country_compares(select: exp.Select, spellings: set[str]):
    """``(column, literal, is_like)`` for country comparisons directly owned by this SELECT."""
    roots: list[exp.Expression] = []
    where = select.args.get("where")
    if where is not None:
        roots.append(where.this)
    for join in select.args.get("joins") or []:
        if join.args.get("on") is not None:
            roots.append(join.args["on"])
    for root in roots:
        for cond in root.find_all(exp.EQ, exp.NEQ, exp.In, exp.Like, exp.ILike):
            if cond.find_ancestor(exp.Select) is not select:
                continue  # a nested SELECT is read in its own turn, with its own aliases
            if isinstance(cond, exp.In):
                if cond.args.get("query"):
                    continue
                col, values = _column_of(cond.this), list(cond.expressions)
            elif isinstance(cond, (exp.Like, exp.ILike)):
                col, values = _column_of(cond.this), [cond.expression]
            else:
                col, values = (_column_of(cond.this), [cond.expression]) if _column_of(cond.this) is not None else (
                    _column_of(cond.expression), [cond.this]
                )
            if col is None:
                continue
            for value in values:
                text = _literal_value(value)
                if text and text in spellings:
                    yield col, text, isinstance(cond, (exp.Like, exp.ILike))
                    break


def misplaced_country_filters(sql: str, query: str, dialect: str, db_id: str) -> list[str]:
    """``table.column`` of every column ``sql`` compares with the question's country although nothing says it holds a country.

    Empty when the question names no country, the SQL cannot be read, or every such column may hold one. Never raises.
    """
    try:
        named = country_spellings(query)
        if not sql or not named:
            return []
        spellings = {s for vals in named.values() for s in vals}
        evidence: _Evidence | None = None
        found: list[str] = []
        for select in sqlglot.parse_one(sql, read=dialect).find_all(exp.Select):
            names: dict[str, str] = {}
            for tbl in select.find_all(exp.Table):
                if tbl.find_ancestor(exp.Select) is select:
                    bare = tbl.name.lower()
                    names[bare] = bare
                    if tbl.alias:
                        names[tbl.alias.lower()] = bare
            tables = set(names.values())
            for col, _text, _is_like in _country_compares(select, spellings):
                qualifier = col.table.lower()
                table = names.get(qualifier) if qualifier else (next(iter(tables)) if len(tables) == 1 else None)
                if table is None:
                    continue  # cannot tell which table owns the column: no verdict
                evidence = evidence or _Evidence(db_id)
                if not evidence.may_hold_country(table, col.name):
                    found.append(f"{table}.{col.name.lower()}")
        return list(dict.fromkeys(found))
    except Exception as exc:  # noqa: BLE001 - a safeguard that cannot read the SQL says nothing rather than blocking it
        logger.debug("Country-filter check skipped: %s", exc)
        return []


def policy_storage_mismatches(sql: str, query: str, dialect: str, db_id: str) -> list[str]:
    """Return unsafe country filters: a wrong documented code or a policy-unresolved representation."""
    try:
        named = country_spellings(query)
        if not sql or not named:
            return []
        rules = _policy_storage_rules(db_id)
        unresolved = _policy_country_rows(db_id)[1]
        if not rules and not unresolved:
            return []
        spellings = {s for vals in named.values() for s in vals}
        by_spelling = {sp: name.lower() for name, vals in named.items() for sp in vals}
        found: list[str] = []
        for select in sqlglot.parse_one(sql, read=dialect).find_all(exp.Select):
            names: dict[str, str] = {}
            for tbl in select.find_all(exp.Table):
                if tbl.find_ancestor(exp.Select) is select:
                    bare = tbl.name.lower()
                    names[bare] = bare
                    if tbl.alias:
                        names[tbl.alias.lower()] = bare
            tables = set(names.values())
            for col, text, is_like in _country_compares(select, spellings):
                qualifier = col.table.lower()
                table = names.get(qualifier) if qualifier else (next(iter(tables)) if len(tables) == 1 else None)
                if table is None:
                    continue
                key = (table, col.name.lower())
                if key in unresolved:
                    found.append(
                        f"{table}.{col.name.lower()} (policy leaves its stored country representation unresolved; automatic filtering is not allowed)"
                    )
                    continue
                rule = rules.get(key)
                if rule is None or rule.allows_free_text or not rule.exact_by_country:
                    continue
                country_key = by_spelling.get(text)
                expected = rule.exact_by_country.get(country_key or "")
                if expected and (text not in expected or is_like):
                    shown_expected = ", ".join(f"'{v.upper()}'" for v in expected)
                    condition = "an exact comparison" if is_like else f"'{text}'"
                    found.append(
                        f"{table}.{col.name.lower()} ({rule.confidence} policy requires {condition} to use {shown_expected} for {country_key})"
                    )
        return list(dict.fromkeys(found))
    except Exception as exc:  # noqa: BLE001
        logger.debug("Policy storage check skipped: %s", exc)
        return []


# ---------------------------------------------------------------------------------------------------- approved join graph & route validation


def _approved_join_edges(db_id: str, extra_schema: str = "") -> tuple[set[frozenset[tuple[str, str]]], dict[str, set[str]]]:
    """Build the approved join graph from ONLY:

    1. declared schema relationships (``schema/schema.json`` + any ``FOREIGN KEY`` in ``extra_schema``)
    2. existing approved relationships (``relationships.json`` via ``get_approved_relationships``)
    3. explicitly ``CONFIRMED`` ``policy_joins`` (via ``get_approved_relationships``)

    Never reads ``inferred_relationships.json`` and never infers joins from matching column names.
    """
    col_edges: set[frozenset[tuple[str, str]]] = set()
    table_adj: dict[str, set[str]] = {}

    def add_edge(ft: str, fc: str, tt: str, tc: str) -> None:
        t1, c1 = _bare_table(ft), str(fc or "").strip().lower()
        t2, c2 = _bare_table(tt), str(tc or "").strip().lower()
        if not (t1 and c1 and t2 and c2) or t1 == t2:
            return
        col_edges.add(frozenset({(t1, c1), (t2, c2)}))
        # Audit columns pointing to users must not serve as transitive bridges between unrelated domain tables.
        if (t2 == "users" and c1 in _AUDIT_COLUMNS) or (t1 == "users" and c2 in _AUDIT_COLUMNS):
            return
        table_adj.setdefault(t1, set()).add(t2)
        table_adj.setdefault(t2, set()).add(t1)

    try:
        from src.sql.prompt_builder import get_approved_relationships

        for r in get_approved_relationships(db_id) or ():
            if not isinstance(r, dict):
                continue
            add_edge(
                str(r.get("from_table") or ""),
                str(r.get("from_column") or ""),
                str(r.get("to_table") or ""),
                str(r.get("to_column") or ""),
            )
    except Exception as exc:  # noqa: BLE001
        logger.debug("Approved relationships unreadable for %s: %s", db_id, exc)

    try:
        from src.sql.relationships.model import load_graph

        graph = load_graph(db_id)
        if graph is not None:
            for fk in graph.declared_fks:
                add_edge(fk.from_table, fk.from_column, fk.to_table, fk.to_column)
    except Exception as exc:  # noqa: BLE001
        logger.debug("Declared schema FKs unreadable for %s: %s", db_id, exc)

    if extra_schema:
        for block in extra_schema.split("\n\n"):
            m_tbl = re.search(r"(?mi)^\s*(?:CREATE\s+)?TABLE\s+[\[\"`]?(?:\w+[\]\"`]?\.[\[\"`]?)?(\w+)", block)
            if not m_tbl:
                continue
            from_tbl = m_tbl.group(1)
            for fk in _DDL_FK_RE.finditer(block):
                add_edge(from_tbl, fk.group(1), fk.group(2), fk.group(3))

    return col_edges, table_adj


def _composite_key_groups(db_id: str) -> list[frozenset[frozenset[tuple[str, str]]]]:
    """Composite keys the policy confirmed: each is the set of its column pairs, a pair being ``{(table, column), (table, column)}``.

    Empty when the policy has none (every database without ``policy_confirmed_composite_join_paths``), so nothing changes there.
    """
    groups: list[frozenset[frozenset[tuple[str, str]]]] = []
    try:
        from src.sql.prompt_builder import get_confirmed_policy_composite_joins

        for g in get_confirmed_policy_composite_joins(db_id) or ():
            pairs = frozenset(
                frozenset({(_bare_table(g["from_table"]), fc), (_bare_table(g["to_table"]), tc)}) for fc, tc in g["pairs"]
            )
            if len(pairs) >= 2:
                groups.append(pairs)
    except Exception as exc:  # noqa: BLE001
        logger.debug("Composite policy joins unreadable for %s: %s", db_id, exc)
    return groups


def _partial_composite_keys(
    used: set[frozenset[tuple[str, str]]],
    groups: list[frozenset[frozenset[tuple[str, str]]]],
) -> list[str]:
    """A SELECT that equates some, but not all, columns of a confirmed composite key matches the wrong rows."""
    issues: list[str] = []
    for group in groups:
        present = {pair for pair in group if pair in used}
        if present and len(present) < len(group):
            tables = sorted({t for pair in group for t, _ in pair})
            columns = ", ".join(sorted({c for pair in group for _, c in pair}))
            issues.append(f"join between {' and '.join(tables)} uses only part of a composite key ({columns}); join on all of its columns")
    return issues


def _select_own_tables(select: exp.Select, cte_names: set[str]) -> tuple[dict[str, str], set[str], list[tuple[str, str]]]:
    """Return ``(alias_or_name -> real_table, real_tables, cte_references)`` for ``select``'s own FROM/JOIN level."""
    names: dict[str, str] = {}
    cte_refs: list[tuple[str, str]] = []
    for tbl in select.find_all(exp.Table):
        if tbl.find_ancestor(exp.Select) is not select:
            continue
        bare = tbl.name.lower()
        if not bare:
            continue
        if bare in cte_names and not tbl.db:
            alias = (tbl.alias or bare).lower()
            cte_refs.append((alias, bare))
            continue
        names[bare] = bare
        if tbl.alias:
            names[tbl.alias.lower()] = bare
    return names, set(names.values()), cte_refs


def _resolve_col_ref(
    col: exp.Column,
    names: dict[str, str],
    real_tables: set[str],
    cte_outputs: dict[str, tuple[set[str], dict[str, tuple[str, str]]]],
    cte_refs: list[tuple[str, str]],
) -> tuple[str, str] | None:
    """Resolve ``col`` to ``(bare_table, column_name)``, following single-table CTE projections when needed."""
    col_name = col.name.lower()
    qualifier = col.table.lower()
    if qualifier:
        if qualifier in names:
            return names[qualifier], col_name
        for alias, cte_name in cte_refs:
            if qualifier == alias and cte_name in cte_outputs:
                projected = cte_outputs[cte_name][1].get(col_name)
                if projected is not None:
                    return projected
        return None
    if len(real_tables) == 1 and not cte_refs:
        return next(iter(real_tables)), col_name
    return None


def _cte_provenance(ast: exp.Expression) -> tuple[set[str], dict[str, tuple[set[str], dict[str, tuple[str, str]]]]]:
    """Map CTE name -> ``(country_tables_inside_cte, {projected_col: (real_table, real_col)})``."""
    cte_names: set[str] = set()
    outputs: dict[str, tuple[set[str], dict[str, tuple[str, str]]]] = {}
    for cte in ast.find_all(exp.CTE):
        name = (cte.alias_or_name or "").lower()
        if name:
            cte_names.add(name)
    return cte_names, outputs


def _populate_cte_outputs(
    ast: exp.Expression,
    spellings: set[str],
    cte_names: set[str],
    cte_outputs: dict[str, tuple[set[str], dict[str, tuple[str, str]]]],
) -> None:
    for cte in ast.find_all(exp.CTE):
        cte_name = (cte.alias_or_name or "").lower()
        if not cte_name or not isinstance(cte.this, exp.Select):
            continue
        sel = cte.this
        names, real_tables, cte_refs = _select_own_tables(sel, cte_names)
        country_tables: set[str] = set()
        for col, _, _is_like in _country_compares(sel, spellings):
            resolved = _resolve_col_ref(col, names, real_tables, cte_outputs, cte_refs)
            if resolved is not None:
                country_tables.add(resolved[0])
        for _alias, ref_name in cte_refs:
            if ref_name in cte_outputs:
                country_tables.update(cte_outputs[ref_name][0])
        proj: dict[str, tuple[str, str]] = {}
        for item in sel.expressions:
            if isinstance(item, exp.Alias) and isinstance(item.this, exp.Column):
                resolved = _resolve_col_ref(item.this, names, real_tables, cte_outputs, cte_refs)
                if resolved is not None:
                    proj[item.alias.lower()] = resolved
            elif isinstance(item, exp.Column):
                resolved = _resolve_col_ref(item, names, real_tables, cte_outputs, cte_refs)
                if resolved is not None:
                    proj[item.name.lower()] = resolved
        cte_outputs[cte_name] = (country_tables, proj)


def _metric_tables_in_select(
    select: exp.Select,
    names: dict[str, str],
    real_tables: set[str],
    cte_outputs: dict[str, tuple[set[str], dict[str, tuple[str, str]]]],
    cte_refs: list[tuple[str, str]],
) -> set[str]:
    """Real tables supplying aggregate/metric expressions directly owned by ``select``."""
    targets: set[str] = set()
    for agg in select.find_all(exp.AggFunc):
        if agg.find_ancestor(exp.Select) is not select:
            continue
        cols = list(agg.find_all(exp.Column))
        if not cols:
            targets.update(real_tables)  # e.g. COUNT(*) covers the SELECT's tables
        for col in cols:
            resolved = _resolve_col_ref(col, names, real_tables, cte_outputs, cte_refs)
            if resolved is not None:
                targets.add(resolved[0])
            else:
                targets.update(real_tables)
    # In a multi-table country query, all other joined real tables participate in the query result too.
    targets.update(real_tables)
    return targets


def _connected_via(start_tables: set[str], edge_pairs: set[frozenset[str]]) -> set[str]:
    visited = set(start_tables)
    frontier = list(start_tables)
    while frontier:
        curr = frontier.pop(0)
        for pair in edge_pairs:
            if curr in pair:
                other = next((t for t in pair if t != curr), curr)
                if other not in visited:
                    visited.add(other)
                    frontier.append(other)
    return visited


def unapproved_country_routes(
    sql: str,
    query: str,
    dialect: str,
    db_id: str,
    *,
    extra_schema: str = "",
) -> list[str]:
    """Validate that country-filtered SQL follows approved joins and reaches every queried table via an approved path.

    Returns human-readable violation reasons, or ``[]`` when the query has no country, has only valid single-table
    country lookups, or connects all country and metric tables through approved relationship edges. Never raises.
    """
    try:
        named = country_spellings(query)
        if not sql or not named:
            return []
        spellings = {s for vals in named.values() for s in vals}
        ast = sqlglot.parse_one(sql, read=dialect)
        cte_names, cte_outputs = _cte_provenance(ast)
        _populate_cte_outputs(ast, spellings, cte_names, cte_outputs)

        col_edges, _table_adj = _approved_join_edges(db_id, extra_schema)
        composite_groups = _composite_key_groups(db_id)
        issues: list[str] = []

        selects = list(ast.find_all(exp.Select))
        # Pre-compute which SELECTs own a direct country literal comparison
        select_country_tables: dict[int, set[str]] = {}
        select_ambiguous_country: dict[int, bool] = {}
        for sel in selects:
            names, real_tables, cte_refs = _select_own_tables(sel, cte_names)
            c_tables: set[str] = set()
            ambiguous = False
            for col, _, _is_like in _country_compares(sel, spellings):
                resolved = _resolve_col_ref(col, names, real_tables, cte_outputs, cte_refs)
                if resolved is not None:
                    c_tables.add(resolved[0])
                else:
                    ambiguous = True
            for _alias, cte_name in cte_refs:
                if cte_name in cte_outputs:
                    c_tables.update(cte_outputs[cte_name][0])
            select_country_tables[id(sel)] = c_tables
            select_ambiguous_country[id(sel)] = ambiguous

        for sel in selects:
            names, real_tables, cte_refs = _select_own_tables(sel, cte_names)
            country_tables = set(select_country_tables[id(sel)])
            ambiguous = select_ambiguous_country[id(sel)]

            # Check subqueries nested directly under this SELECT's WHERE / SELECT list:
            # - An unrelated scalar subquery (no country filter and no outer correlation) is ignored.
            # - A subquery with a country filter (e.g. WHERE q.id IN (SELECT sm.corp_id ... WHERE sm.country = 'IND'))
            #   or a correlated subquery referencing this SELECT's tables participates in the country-filtered result.
            correlated_edges: list[tuple[tuple[str, str], tuple[str, str]]] = []
            for sub in sel.find_all(exp.Select):
                if sub is sel or sub.find_ancestor(exp.Select) is not sel:
                    continue
                sub_names, sub_real, sub_cte_refs = _select_own_tables(sub, cte_names)
                sub_has_country = bool(select_country_tables.get(id(sub))) or select_ambiguous_country.get(id(sub), False)
                sub_correlates: list[tuple[tuple[str, str], tuple[str, str]]] = []
                for eq in sub.find_all(exp.EQ):
                    if eq.find_ancestor(exp.Select) is not sub:
                        continue
                    lc, rc = _column_of(eq.this), _column_of(eq.expression)
                    if lc is None or rc is None:
                        continue
                    l_in = _resolve_col_ref(lc, sub_names, sub_real, cte_outputs, sub_cte_refs)
                    r_in = _resolve_col_ref(rc, sub_names, sub_real, cte_outputs, sub_cte_refs)
                    l_out = _resolve_col_ref(lc, names, real_tables, cte_outputs, cte_refs) if l_in is None else None
                    r_out = _resolve_col_ref(rc, names, real_tables, cte_outputs, cte_refs) if r_in is None else None
                    if l_in is not None and r_out is not None:
                        sub_correlates.append((l_in, r_out))
                    elif r_in is not None and l_out is not None:
                        sub_correlates.append((r_in, l_out))
                # Also detect `outer_col IN (SELECT inner_col FROM ... WHERE country = ...)`
                parent_in = sub.find_ancestor(exp.In)
                if parent_in is not None and parent_in.find_ancestor(exp.Select) is sel and sub_has_country:
                    outer_col = _column_of(parent_in.this)
                    outer_resolved = _resolve_col_ref(outer_col, names, real_tables, cte_outputs, cte_refs) if outer_col else None
                    inner_expr = sub.expressions[0] if len(sub.expressions) == 1 else None
                    inner_col = _column_of(inner_expr.this if isinstance(inner_expr, exp.Alias) else inner_expr) if inner_expr else None
                    inner_resolved = _resolve_col_ref(inner_col, sub_names, sub_real, cte_outputs, sub_cte_refs) if inner_col else None
                    if outer_resolved is not None and inner_resolved is not None:
                        sub_correlates.append((outer_resolved, inner_resolved))
                    elif sub_has_country:
                        issues.append("subquery connects country filter to outer table without a verified join")

                if sub_has_country or (country_tables and sub_correlates):
                    country_tables.update(select_country_tables.get(id(sub), set()))
                    correlated_edges.extend(sub_correlates)
                    real_tables = real_tables | sub_real

            if not country_tables and not ambiguous:
                continue

            # Ambiguous country column ownership in a multi-table query must never create a false approved result.
            if ambiguous and len(real_tables) > 1:
                issues.append("ambiguous country column ownership across joined tables")

            joins = list(sel.args.get("joins") or [])
            from_node = sel.args.get("from")
            from_tables = list(from_node.find_all(exp.Table)) if from_node is not None else []
            multi_table = len(real_tables) > 1 or bool(joins) or len(from_tables) > 1

            if not multi_table and not correlated_edges:
                continue

            used_approved_pairs: set[frozenset[str]] = set()
            equated_columns: set[frozenset[tuple[str, str]]] = set()  # every column-to-column equality joining two tables here

            # Check explicit JOINs
            for join in joins:
                kind = str(join.args.get("kind") or "").upper()
                on_expr = join.args.get("on")
                using_expr = join.args.get("using")
                if kind == "CROSS" or (on_expr is None and not using_expr):
                    issues.append("CROSS JOIN or join without ON cannot connect country filter to query tables")
                    continue
                if using_expr:
                    matched_using = False
                    joined_tbl = next((t.name.lower() for t in join.find_all(exp.Table)), None)
                    for ucol in using_expr if isinstance(using_expr, list) else [using_expr]:
                        cname = ucol.name.lower() if hasattr(ucol, "name") else str(ucol).lower()
                        for other_t in real_tables:
                            if joined_tbl and other_t != joined_tbl and frozenset({(joined_tbl, cname), (other_t, cname)}) in col_edges:
                                used_approved_pairs.add(frozenset((joined_tbl, other_t)))
                                equated_columns.add(frozenset({(joined_tbl, cname), (other_t, cname)}))
                                matched_using = True
                    if not matched_using:
                        issues.append("JOIN USING predicate is not an approved relationship")
                    continue

                # Analyze ON predicate column-pair equalities
                eq_pairs: list[tuple[tuple[str, str], tuple[str, str]]] = []
                bad_join_eq = False
                for eq in on_expr.find_all(exp.EQ):
                    if eq.find_ancestor(exp.Join) is not join:
                        continue
                    lc, rc = _column_of(eq.this), _column_of(eq.expression)
                    if lc is None or rc is None:
                        continue  # e.g. soft-delete or constant filter in ON
                    l_res = _resolve_col_ref(lc, names, real_tables, cte_outputs, cte_refs)
                    r_res = _resolve_col_ref(rc, names, real_tables, cte_outputs, cte_refs)
                    if l_res is None or r_res is None:
                        bad_join_eq = True
                        issues.append("join predicate has unresolved table ownership")
                        continue
                    if l_res[0] == r_res[0]:
                        continue
                    eq_pairs.append((l_res, r_res))
                    equated_columns.add(frozenset({l_res, r_res}))
                    if frozenset({l_res, r_res}) in col_edges:
                        used_approved_pairs.add(frozenset((l_res[0], r_res[0])))
                    else:
                        bad_join_eq = True
                        issues.append(f"join {l_res[0]}.{l_res[1]} = {r_res[0]}.{r_res[1]} is not an approved relationship")
                if not eq_pairs and not bad_join_eq:
                    issues.append("join ON clause has no column-to-column relationship predicate")

            # Check implicit comma joins in FROM (when len(from_tables) > 1)
            if len(from_tables) > 1:
                where = sel.args.get("where")
                if where is not None:
                    for eq in where.find_all(exp.EQ):
                        if eq.find_ancestor(exp.Select) is not sel:
                            continue
                        lc, rc = _column_of(eq.this), _column_of(eq.expression)
                        if lc is None or rc is None:
                            continue
                        l_res = _resolve_col_ref(lc, names, real_tables, cte_outputs, cte_refs)
                        r_res = _resolve_col_ref(rc, names, real_tables, cte_outputs, cte_refs)
                        if l_res and r_res and l_res[0] != r_res[0]:
                            equated_columns.add(frozenset({l_res, r_res}))
                            if frozenset({l_res, r_res}) in col_edges:
                                used_approved_pairs.add(frozenset((l_res[0], r_res[0])))
                            else:
                                issues.append(f"join {l_res[0]}.{l_res[1]} = {r_res[0]}.{r_res[1]} is not an approved relationship")

            # Check correlated subquery / IN (SELECT ...) edges
            for l_res, r_res in correlated_edges:
                if l_res[0] == r_res[0]:
                    continue
                equated_columns.add(frozenset({l_res, r_res}))
                if frozenset({l_res, r_res}) in col_edges:
                    used_approved_pairs.add(frozenset((l_res[0], r_res[0])))
                else:
                    issues.append(f"join {l_res[0]}.{l_res[1]} = {r_res[0]}.{r_res[1]} is not an approved relationship")

            # A confirmed composite key must be joined on all of its columns, or it matches the wrong rows.
            if composite_groups:
                issues.extend(_partial_composite_keys(equated_columns, composite_groups))

            # Check complete approved path from country-filter table(s) to every metric/target table in this query
            target_tables = _metric_tables_in_select(sel, names, real_tables, cte_outputs, cte_refs)
            if country_tables and target_tables - country_tables:
                reachable = _connected_via(country_tables, used_approved_pairs)
                missing = sorted(target_tables - reachable)
                if missing:
                    src = ", ".join(sorted(country_tables))
                    dst = ", ".join(missing)
                    issues.append(f"no verified join path from {src} to {dst}")

        return list(dict.fromkeys(issues))
    except Exception as exc:  # noqa: BLE001 - conservative: do not crash query pipeline
        logger.debug("Country route check skipped: %s", exc)
        return []


def check_country_sql(
    sql: str,
    query: str,
    dialect: str,
    db_id: str,
    *,
    extra_schema: str = "",
) -> tuple[list[str], list[str], list[str]]:
    """Run all deterministic country checks: ``(misplaced_columns, route_issues, storage_issues)``."""
    return (
        misplaced_country_filters(sql, query, dialect, db_id),
        unapproved_country_routes(sql, query, dialect, db_id, extra_schema=extra_schema),
        policy_storage_mismatches(sql, query, dialect, db_id),
    )


# ---------------------------------------------------------------------------------------------------- feedback and prompt text


def _shown_tables(schema: str) -> set[str]:
    names = {m.group(1).lower() for m in re.finditer(r"(?mi)^\s*CREATE\s+TABLE\s+[\[\"`]?(?:\w+[\]\"`]?\.[\[\"`]?)?(\w+)", schema or "")}
    names.update(m.group(1).lower() for m in re.finditer(r"(?mi)^\s*TABLE\s+[\[\"`]?(?:\w+[\]\"`]?\.[\[\"`]?)?(\w+)", schema or ""))
    names.update(m.group(1).lower() for m in re.finditer(r"(?m)^(\w+):\s", schema or ""))
    return names


def country_columns_in_schema(db_id: str, schema: str) -> list[str]:
    """``table.column`` of the columns the shown schema has that may hold a country (at most a handful). Never raises."""
    try:
        return _Evidence(db_id).country_columns(_shown_tables(schema))[:MAX_FEEDBACK_COLUMNS]
    except Exception:  # noqa: BLE001
        return []


def feedback(
    found: list[str],
    query: str,
    db_id: str,
    schema: str,
    *,
    route_issues: list[str] | None = None,
    storage_issues: list[str] | None = None,
) -> str:
    """The one-time rewrite request for misplaced country filters, unapproved routes, or policy storage mismatches."""
    named = ", ".join(country_spellings(query)) or "the country"
    options = country_columns_in_schema(db_id, schema)
    parts: list[str] = []
    if found:
        cols = ", ".join(f"`{c}`" for c in found)
        parts.append(f"The SQL compared {named} with {cols}, which does not hold a country.")
    if route_issues:
        parts.append(f"The SQL has no verified route for the country filter ({'; '.join(route_issues)}).")
    if storage_issues:
        parts.append(f"The SQL country filter violates static policy ({'; '.join(storage_issues)}).")
    if options:
        parts.append(
            f"A column that holds a country is {', '.join(f'`{c}`' for c in options)}; "
            "use it only if the tables you join are connected by the approved joins shown."
        )
    elif not storage_issues:
        parts.append("No table shown has a verified country column route.")
    parts.append(
        "Never match a country against a non-country column or invent a join. "
        "If no approved route connects a country column to the data the question asks for, reply with exactly NO_SQL."
    )
    return " ".join(parts)


def country_filter_hint(db_id: str, query: str, shown_tables: Iterable[str]) -> str:
    """Short factual prompt guidance naming candidate country columns and requiring a verified route.

    Returns ``""`` when the question names no country, no shown table has a country column, or the guard is off.
    Never claims that all country columns accept ISO codes when no exact static policy mapping proves it.
    """
    try:
        if country_guard_mode(db_id) != "apply":
            return ""
        named = country_spellings(query)
        if not named:
            return ""
        columns = _Evidence(db_id).country_columns(shown_tables)[:MAX_HINT_COLUMNS]
        if not columns:
            return ""
        rules = _policy_storage_rules(db_id)
        policy_notes: list[str] = []
        has_unresolved_storage = False
        for col_ref in columns:
            tbl, cname = col_ref.split(".", 1)
            rule = rules.get((tbl, cname))
            if rule is not None and not rule.allows_free_text and rule.exact_by_country:
                for cname_lower in named:
                    vals = rule.exact_by_country.get(cname_lower.lower())
                    if vals:
                        shown = ", ".join(f"'{v.upper()}'" for v in vals)
                        policy_notes.append(f"`{col_ref}` [{rule.confidence} policy]: use {shown} for {cname_lower}")
            elif rule is not None and rule.allows_free_text:
                policy_notes.append(
                    f"`{col_ref}` [{rule.confidence} policy]: {rule.summary or 'use normalized exact user-provided text'}"
                )
            else:
                has_unresolved_storage = True
        lines = [
            "Country filter: candidate country column(s): " + ", ".join(f"`{c}`" for c in columns) + ".",
            "Filter a country only on a country column reachable through an approved join path; if no approved path reaches the requested data or metric, reply NO_SQL.",
        ]
        if policy_notes:
            lines.append("Documented column storage: " + "; ".join(policy_notes) + ".")
        if has_unresolved_storage:
            lines.append("Stored country spelling is unresolved unless a column policy explicitly specifies it; do not assume every column stores ISO codes.")
        return "\n\n" + " ".join(lines)
    except Exception as exc:  # noqa: BLE001 - optional prompt help must never break a request
        logger.debug("Country hint skipped: %s", exc)
        return ""


def prefer_country_places(places: Mapping[str, int], db_id: str | None = None) -> dict[str, int]:
    """Keep only the tables that hold a country (tier 0) when the database has any; otherwise the places unchanged.

    With ``db_id``, a table whose only country columns are ones the policy leaves UNRESOLVED (spelling unknown, do not guess) is also
    left out, as long as another table holding a country remains. Nothing is ever stranded: if that would leave none, they stay.
    """
    if not any(int(v) == 0 for v in places.values()):
        return dict(places)
    kept = {t: v for t, v in places.items() if int(v) == 0}
    if db_id:
        try:
            evidence = _Evidence(db_id)
            usable = {t: v for t, v in kept.items() if not evidence.only_unresolved(t)}
            if usable:
                kept = usable
        except Exception as exc:  # noqa: BLE001
            logger.debug("Policy-aware country places skipped: %s", exc)
    return kept


__all__ = [
    "FLAG",
    "check_country_sql",
    "clear_country_guard_cache",
    "country_columns_in_schema",
    "country_filter_hint",
    "country_guard_mode",
    "country_spellings",
    "feedback",
    "misplaced_country_filters",
    "policy_storage_mismatches",
    "prefer_country_places",
    "unapproved_country_routes",
]
