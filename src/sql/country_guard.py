"""A country named in the question must be matched against a column that can hold a country.

Why this exists. When a question names a country ("suppliers from India ranked by quantity") and the database has no approved route
from the country column to the figures asked for, a model improvises: it compares the country with whatever column it can reach
(a plant number, a sales region). The SQL runs, the joins are approved, and the answer is empty or wrong with no sign why. This
module looks at the generated SQL (metadata and text only, never data) and names every column that was compared with the
question's country although nothing says that column holds a country.

What counts as a column that may hold a country, any one of:

* its name says so (``country``, ``cntry``, ``ctry``, ``nation``), or its generated meaning, comment or glossary words do
  (the column index of ``retrieval_terms``);
* it sits in a table named for countries;
* a local static policy row (``policy_column_value_mappings``) says the column holds a country and is not marked UNRESOLVED;
* it is free text that may mention a country in passing: a name, description, title, comment, note, remark, address, city or
  location column (so "customers named India Foods" is never refused).

Everything else is reported. Every doubt (SQL that cannot be parsed, a column whose table cannot be told, no country in the
question) means "nothing to say": the guard only refuses what it can prove, so it can never block a query on a guess.

Three small, pure parts, each gated by ``auto_country_guard_apply`` (starts off; with it off the guard only logs):

* ``misplaced_country_filters``: the check above, run on generated SQL.
* ``country_filter_hint``: one prompt line naming the country columns shown and how to match the country (the name and its ISO
  codes, from ``config/iso_country_codes.json``: public reference data, no client data).
* ``prefer_country_places``: a country question is routed only to tables that hold a country, never to a table that merely holds a
  "region" (which is how a sales region ended up as the country filter).

Nothing here reads data, calls a model or changes the database. ``erp_main`` is never affected (its flags are pinned off).

Origin: new (no previous file)
"""

from __future__ import annotations

import json
import logging
import re
import threading
from collections.abc import Iterable, Mapping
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
    # order matters: the name, then its ISO codes, then aliases (the prompt hint shows only the first few)
    found = {n: [*vals, *codes_of.get(n, []), *aliases_of.get(n, [])] for n, vals in names.items()}
    result = {name: tuple(dict.fromkeys(vals)) for name, vals in found.items()}
    with _LOCK:
        _REF_CACHE[key] = (tuple(stamp), result)
    return result


def clear_country_guard_cache() -> None:
    with _LOCK:
        _REF_CACHE.clear()


def country_spellings(query: str) -> dict[str, tuple[str, ...]]:
    """``{country named in the question: every spelling the data may use}``: name, aliases, ISO alpha-3 and alpha-2 (lower case)."""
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


def _policy_country_rows(db_id: str) -> tuple[set[tuple[str, str]], set[tuple[str, str]]]:
    """``(usable, unresolved)``: ``(bare table, column)`` of policy rows that talk about a country.

    ``usable`` are CONFIRMED / INFERRED rows. ``unresolved`` are columns that have only UNRESOLVED rows: the policy says the
    stored spelling is not known and must not be guessed, so such a column is never chosen for a country filter on its own.
    """
    try:
        from src.sql.knowledge.loaders import get_knowledge_path

        doc = json.loads(get_knowledge_path("column_hints", db_id=db_id).read_text(encoding="utf-8"))
        usable: set[tuple[str, str]] = set()
        unresolved: set[tuple[str, str]] = set()
        for row in doc.get("policy_mappings") or []:
            if not isinstance(row, dict):
                continue
            text = " ".join(str(row.get(k) or "") for k in ("column", "meaning", "query_hint")).lower()
            if not (re.search(r"\bcountr(?:y|ies)\b", text) or _COUNTRY_NAME_RE.search(str(row.get("column", "")).lower())):
                continue
            key = (str(row.get("table", "")).lower().rsplit(".", 1)[-1], str(row.get("column", "")).lower())
            confidence = str(row.get("confidence", "")).upper()
            if confidence in {"CONFIRMED", "INFERRED"}:
                usable.add(key)
            elif confidence == "UNRESOLVED":
                unresolved.add(key)
        return usable, unresolved - usable
    except Exception:  # noqa: BLE001 - optional evidence
        return set(), set()


def _policy_country_columns(db_id: str) -> set[tuple[str, str]]:
    """``(bare table, column)`` of policy rows that say the column holds a country (UNRESOLVED rows are not used)."""
    return _policy_country_rows(db_id)[0]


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

    def may_hold_country(self, table: str, column: str) -> bool:
        low = column.lower()
        norm = _norm(low)
        if _COUNTRY_NAME_RE.search(norm) or _FREE_TEXT_RE.search(norm):
            return True
        if table in self.country_tables or (table, low) in self.policy:
            return True
        return bool(self.words.get((table, low), frozenset()) & _COUNTRY_WORDS)

    def country_columns(self, tables: Iterable[str]) -> list[str]:
        """Columns of ``tables`` to offer for a country filter: those that hold a country and that the policy has not left UNRESOLVED."""
        shown = {t.lower() for t in tables}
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
    """``(column, literal)`` for every predicate of this SELECT that compares a column with one of the country's spellings."""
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
                    yield col, text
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
                    names[tbl.name.lower()] = tbl.name.lower()
                    if tbl.alias:
                        names[tbl.alias.lower()] = tbl.name.lower()
            tables = set(names.values())
            for col, _text in _country_compares(select, spellings):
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


def feedback(found: list[str], query: str, db_id: str, schema: str) -> str:
    """The one-time rewrite request for a country compared with the wrong column."""
    named = ", ".join(country_spellings(query)) or "the country"
    cols = ", ".join(f"`{c}`" for c in found)
    options = country_columns_in_schema(db_id, schema)
    if options:
        use = (
            f"A column that may hold a country is {', '.join(f'`{c}`' for c in options)}; use it only if the tables you join are connected "
            "by the approved joins shown. "
        )
    else:
        use = "No table shown has a column that holds a country. "
    return (
        f"The SQL compared {named} with {cols}, which does not hold a country. {use}"
        "Never match a country against another column. If no approved route connects a country column to the data the question asks for, "
        "reply with exactly NO_SQL."
    )


def country_filter_hint(db_id: str, query: str, shown_tables: Iterable[str]) -> str:
    """One prompt line: the country columns shown and how to match the country. ``""`` when the question names no country,
    no shown table has a country column, or the guard is not applied for this database."""
    try:
        if country_guard_mode(db_id) != "apply":
            return ""
        named = country_spellings(query)
        if not named:
            return ""
        columns = _Evidence(db_id).country_columns(shown_tables)[:MAX_HINT_COLUMNS]
        if not columns:
            return ""
        parts = []
        for name, vals in named.items():
            parts.append(f"{name}: " + ", ".join(f"'{v.upper()}'" for v in vals[:4]))
        return (
            "\n\nCountry filter: columns that may hold a country: " + ", ".join(f"`{c}`" for c in columns) + ". "
            "A country column may store the name or an ISO code, so match every spelling, upper-case and trimmed "
            f"(for example UPPER(TRIM(col)) IN (...)). Spellings: {'; '.join(parts)}. "
            "Compare a country only with a column that holds a country; if none of the tables you need is joined to one by an "
            "approved join, reply NO_SQL."
        )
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
    "clear_country_guard_cache",
    "country_columns_in_schema",
    "country_filter_hint",
    "country_guard_mode",
    "country_spellings",
    "feedback",
    "misplaced_country_filters",
    "prefer_country_places",
]
