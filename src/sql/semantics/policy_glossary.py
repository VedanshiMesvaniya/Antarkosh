"""Anchor tables from the policy glossary: a term the owner confirmed names the table to read.

A local policy script can define ``policy_glossary`` (``term``, ``meaning``, ``maps_to``, ``confidence``): for example that a
"QN" is a row of one named table. Sync (``extract_policy_glossary``) keeps only the CONFIRMED terms that name real catalog tables
and saves them in ``column_hints.json`` as ``policy_glossary``. This module reads that saved file at question time (never the
policy script, never the database) and returns the tables a question's own words point to, so schema retrieval offers them first
instead of leaving the choice to similarity search alone.

Safety rules, each tested:

* Whole words only: a term matches when it stands alone in the question (an optional plural ``s`` is allowed). ``pr`` does not
  match ``pr_main`` or ``price``; a term inside another word or identifier is never a match.
* A term that names more than ``MAX_TABLES_PER_TERM`` tables is too broad to anchor and is skipped. A word the policy calls
  ambiguous is dropped at sync, because it has to be asked about, not guessed.
* One question gains at most ``MAX_ANCHORS`` tables, longest matching term first, so it never crowds out the other tables.
* Gated by ``auto_policy_glossary_apply`` (starts off). With it off the tables are only logged (``policy_glossary_shadow``) and
  nothing changes. ``erp_main`` is never affected (its flags are pinned off, and it has no such file).
* A missing, unreadable or differently shaped file gives an empty result, so retrieval then behaves exactly as before.
* Pure reading: no database access, no writes.

Origin: new (no previous file)
"""

from __future__ import annotations

import json
import logging
import re
import threading
from typing import Any

logger = logging.getLogger(__name__)

FLAG = "auto_policy_glossary_apply"
MAX_ANCHORS = 3  # most tables one question may gain from the glossary
MAX_TABLES_PER_TERM = 3  # a term that names more tables than this is too broad to anchor

_LOCK = threading.Lock()
_CACHE: dict[tuple[str, str], tuple[tuple[Any, ...], list[dict[str, Any]]]] = {}


def policy_glossary_mode(db_id: str) -> str:
    """``"apply"`` when ``auto_policy_glossary_apply`` is on for the database, else ``"shadow"`` (log only). Never raises."""
    try:
        from src.utils.feature_flags import is_db_feature_enabled

        return "apply" if is_db_feature_enabled(FLAG, db_id) else "shadow"
    except Exception as exc:  # noqa: BLE001 - on any doubt the glossary only logs
        logger.debug("Policy glossary mode unreadable for %s: %s", db_id, exc)
        return "shadow"


def _valid(row: Any) -> bool:
    return (
        isinstance(row, dict)
        and isinstance(row.get("terms"), list)
        and isinstance(row.get("tables"), list)
        and all(isinstance(t, str) and t.strip() for t in row["terms"])
        and all(isinstance(t, str) and t.strip() for t in row["tables"])
    )


def _load_saved_rows(db_id: str, key: str) -> list[dict[str, Any]]:
    """The rows saved under ``key`` in this database's ``column_hints.json`` (``[]`` when missing or unreadable)."""
    try:
        from src.sql.knowledge.loaders import get_knowledge_path

        path = get_knowledge_path("column_hints", db_id=db_id)
        stat = path.stat()
        stamp = (str(path), stat.st_mtime_ns, stat.st_size)
        with _LOCK:
            cached = _CACHE.get((db_id, key))
        if cached is not None and cached[0] == stamp:
            return cached[1]
        doc = json.loads(path.read_text(encoding="utf-8"))
        rows = [r for r in (doc.get(key) or []) if _valid(r)] if isinstance(doc, dict) else []
        with _LOCK:
            _CACHE[(db_id, key)] = (stamp, rows)
        return rows
    except Exception as exc:  # noqa: BLE001 - optional evidence: no file, no change
        logger.debug("Policy rows %s not read for %s: %s", key, db_id, exc)
        return []


def load_policy_glossary(db_id: str) -> list[dict[str, Any]]:
    """The saved glossary rows of this database (``[]`` when there are none or the file cannot be read)."""
    return _load_saved_rows(db_id, "policy_glossary")


def load_policy_ambiguous_terms(db_id: str) -> list[dict[str, Any]]:
    """The saved ambiguous-word rows (policy owner says when to ask) of this database (``[]`` when there are none)."""
    return _load_saved_rows(db_id, "policy_ambiguous_terms")


def _phrase_pattern(term: str) -> re.Pattern[str]:
    body = r"(?:\s+|-)".join(re.escape(word) for word in term.split())  # "cost recovery" also matches "cost-recovery"
    return re.compile(rf"(?<![A-Za-z0-9_]){body}(?:s)?(?![A-Za-z0-9_])", re.IGNORECASE)


def matching_tables(query: str, rows: list[dict[str, Any]]) -> tuple[list[str], list[str]]:
    """``(tables, terms)`` the question points to: at most ``MAX_ANCHORS`` tables, the longest matching term first."""
    hits: list[tuple[int, int, str, list[str]]] = []
    for index, row in enumerate(rows):
        tables = [t.strip().lower() for t in row["tables"]]
        if not tables or len(tables) > MAX_TABLES_PER_TERM:
            continue
        for term in row["terms"]:
            if _phrase_pattern(term.strip()).search(query):
                hits.append((-len(term.strip()), index, term.strip(), tables))
                break
    hits.sort(key=lambda hit: (hit[0], hit[1]))
    chosen: list[str] = []
    terms: list[str] = []
    for _, _, term, tables in hits:
        terms.append(term)
        for table in tables:
            if table not in chosen:
                chosen.append(table)
    return chosen[:MAX_ANCHORS], terms


def policy_glossary_anchor_tables(query: str, db_id: str) -> set[str]:
    """Tables to offer first for this question: empty unless the flag is on for the database. Never raises."""
    try:
        if not query:
            return set()
        rows = load_policy_glossary(db_id)
        if not rows:
            return set()
        tables, terms = matching_tables(query, rows)
        if not tables:
            return set()
        mode = policy_glossary_mode(db_id)
        if mode != "apply":
            logger.info(
                "policy_glossary_shadow: terms %s would anchor %s for %s (not applied).", terms, tables, db_id
            )
            return set()
        logger.info("policy_glossary_applied: terms %s anchor %s for %s.", terms, tables, db_id)
        return set(tables)
    except Exception as exc:  # noqa: BLE001 - an extra: retrieval carries on without it
        logger.debug("Policy glossary anchors skipped: %s", exc)
        return set()


__all__ = [
    "FLAG",
    "MAX_ANCHORS",
    "MAX_TABLES_PER_TERM",
    "load_policy_ambiguous_terms",
    "load_policy_glossary",
    "matching_tables",
    "policy_glossary_anchor_tables",
    "policy_glossary_mode",
]
