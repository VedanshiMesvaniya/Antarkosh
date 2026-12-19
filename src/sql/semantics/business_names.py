"""Plain business names for tables and columns, built from metadata the system already has (no file to write, no data to read).

A note shown to a user ("``supplier`` was read as supplier codes") must use words the user knows, not table names. The name comes from
the first of these that has one:

Tables
  1. a policy glossary term the owner CONFIRMED for exactly that one table (``policy_glossary`` in ``column_hints.json``),
  2. the catalog's own comment on the table (``schema/schema.json``), when it reads like a name and not like a sentence,
  3. otherwise the table name turned into words, marked as a guess.
Columns
  1. the owner's description of the column (``policy_column_semantics``; CONFIRMED or INFERRED rows),
  2. the generated meaning card (``semantics/column_dictionary.json``; confidence high or medium),
  3. the catalog's own comment on the column, when it reads like a name,
  4. otherwise the column name turned into words, marked as a guess.

A hand-written ``semantics/business_names.json`` is only an override and is handled by ``assume.table_label`` / ``column_label``
before this module is asked. Every source is optional: a missing or unreadable one falls through to the next. Nothing here opens a
database, calls a model, or reads a row: only local metadata files, cached until they change.

Gated by ``auto_business_names_apply`` (starts off): off, ``assume`` keeps naming things exactly as before.

Origin: new (no previous file)
"""

from __future__ import annotations

import json
import logging
import re
import threading
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from src.sql.semantics.policy_facts import bare_name, load_column_semantics

logger = logging.getLogger(__name__)

FLAG = "auto_business_names_apply"
MAX_LABEL_WORDS = 6
MAX_LABEL_CHARS = 48

_LOCK = threading.Lock()
_CACHE: dict[tuple[str, str], tuple[tuple[Any, ...], Any]] = {}
_SENTENCE_MARKS = re.compile(r"[.;:!?=<>/\\]")


def business_names_mode(db_id: str) -> str:
    """``"apply"`` when ``auto_business_names_apply`` is on for the database, else ``"off"``. Never raises."""
    try:
        from src.utils.feature_flags import is_db_feature_enabled

        return "apply" if is_db_feature_enabled(FLAG, db_id) else "off"
    except Exception as exc:  # noqa: BLE001 - on any doubt names come from the name alone
        logger.debug("Business-names mode unreadable for %s: %s", db_id, exc)
        return "off"


def humanize(name: str) -> str:
    """``gen_supplier_codes`` -> ``supplier codes``: a short leading module prefix is dropped, underscores become spaces."""
    tokens = [t for t in str(name).lower().split("_") if t]
    if len(tokens) >= 3 and len(tokens[0]) <= 4:
        tokens = tokens[1:]
    return " ".join(tokens) or str(name)


@dataclass(frozen=True)
class Label:
    """A name and where it came from. ``guess`` is true only for a name made from the raw name alone."""

    text: str
    source: str
    guess: bool = False

    def display(self, raw: str) -> str:
        """The text for a note; a guess carries the raw name beside it so the reader can check it."""
        return f"{self.text} ({raw})" if self.guess else self.text


def _label_like(text: Any, raw_name: str = "") -> str | None:
    """The text as a lower-case name, or None when it reads like a sentence, a formula or the raw name itself."""
    clean = " ".join(str(text or "").split())
    if not 2 <= len(clean) <= MAX_LABEL_CHARS or len(clean.split()) > MAX_LABEL_WORDS or _SENTENCE_MARKS.search(clean):
        return None
    low = clean.lower()
    if "_" in low or low == raw_name.lower() or not re.search(r"[a-z]", low):
        return None
    return low


def _cached(db_id: str, rel: str, build: Callable[[Any], Any], empty: Any) -> Any:
    """``build(parsed json)`` of ``databases/<db>/<rel>``, re-done only when the file changes; ``empty`` on any problem."""
    try:
        from src.sql.knowledge.loaders import get_database_knowledge_path

        path = get_database_knowledge_path(db_id, rel)
        stat = path.stat()
        stamp = (str(path), stat.st_mtime_ns, stat.st_size)
        with _LOCK:
            cached = _CACHE.get((db_id, rel))
        if cached is not None and cached[0] == stamp:
            return cached[1]
        built = build(json.loads(path.read_text(encoding="utf-8")))
        with _LOCK:
            _CACHE[(db_id, rel)] = (stamp, built)
        return built
    except Exception as exc:  # noqa: BLE001 - optional source: it only falls through to the next one
        logger.debug("Name source %s not read for %s: %s", rel, db_id, exc)
        return empty


def _catalog_comments(doc: Any) -> dict[str, dict[Any, str]]:
    tables: dict[str, str] = {}
    columns: dict[tuple[str, str], str] = {}
    for table in (doc.get("tables") or []) if isinstance(doc, dict) else []:
        name = bare_name(table.get("name") or table.get("qualified_name") or "")
        if not name:
            continue
        label = _label_like(table.get("comment"), name)
        if label:
            tables[name] = label
        for column in table.get("columns") or []:
            col = str(column.get("name") or "").lower()
            label = _label_like(column.get("comment"), col)
            if col and label:
                columns[(name, col)] = label
    return {"tables": tables, "columns": columns}


def _meaning_cards(doc: Any) -> dict[tuple[str, str], str]:
    cards: dict[tuple[str, str], str] = {}
    tables = doc.get("tables") if isinstance(doc, dict) else None
    for table, entry in (tables or {}).items():
        for column, card in ((entry or {}).get("columns") or {}).items():
            if isinstance(card, dict) and str(card.get("confidence", "")).lower() in ("high", "medium"):
                label = _label_like(card.get("full_name"), str(column))
                if label:
                    cards[(bare_name(table), str(column).lower())] = label
    return cards


def _glossary_name(db_id: str, table: str) -> str | None:
    """The owner's confirmed term for exactly this table: a multi-word term first, then the longest."""
    try:
        from src.sql.semantics.policy_glossary import load_policy_glossary

        best: tuple[int, int, str] | None = None
        for row in load_policy_glossary(db_id):
            if [bare_name(t) for t in row.get("tables", [])] != [table]:
                continue  # a term that names several tables does not name this one
            for term in row.get("terms", []):
                label = _label_like(term, table)
                if label:
                    rank = (len(label.split()), len(label), label)
                    if best is None or rank > best:
                        best = rank
        return best[2] if best else None
    except Exception as exc:  # noqa: BLE001
        logger.debug("Glossary name not read for %s: %s", db_id, exc)
        return None


def table_label(db_id: str, table: str) -> Label:
    bare = bare_name(table)
    named = _glossary_name(db_id, bare)
    if named:
        return Label(named, "glossary")
    comment = _cached(db_id, "schema/schema.json", _catalog_comments, {"tables": {}, "columns": {}})["tables"].get(bare)
    if comment:
        return Label(comment, "catalog_comment")
    return Label(humanize(bare), "name", guess=True)


def column_label(db_id: str, table: str, column: str) -> Label:
    key = (bare_name(table), str(column).lower())
    for row in load_column_semantics(db_id):
        if (bare_name(row["table"]), str(row["column"]).lower()) == key and str(row.get("confidence", "")).upper() in ("CONFIRMED", "INFERRED"):
            label = _label_like(row.get("note"), key[1])
            if label:
                return Label(label, "policy_column_semantics")
    card = _cached(db_id, "semantics/column_dictionary.json", _meaning_cards, {}).get(key)
    if card:
        return Label(card, "meaning_card")
    comment = _cached(db_id, "schema/schema.json", _catalog_comments, {"tables": {}, "columns": {}})["columns"].get(key)
    if comment:
        return Label(comment, "catalog_comment")
    return Label(" ".join(humanize(key[1]).split()), "name", guess=True)


def table_display(db_id: str, table: str) -> str:
    return table_label(db_id, table).display(bare_name(table))


def column_display(db_id: str, table: str, column: str) -> str:
    return column_label(db_id, table, column).display(f"{bare_name(table)}.{str(column).lower()}")


__all__ = [
    "FLAG",
    "Label",
    "business_names_mode",
    "column_display",
    "column_label",
    "humanize",
    "table_display",
    "table_label",
]
