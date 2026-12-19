"""Question-time reader of the policy descriptions that sync saved in ``schema/column_hints.json``.

Sync (``extract_policy_sensitive_columns``, ``extract_policy_table_facts``, ``extract_policy_metric_definitions``,
``extract_policy_column_semantics``) keeps the validated rows of four policy views. This module only *reads* what sync saved:

* it never opens the policy script and never opens a database connection,
* it holds names and descriptions of tables and columns, never a value of any column,
* a missing, unreadable or differently shaped file gives an empty result, so everything that uses it then behaves exactly as before.

Rows are cached per database and re-read only when the file changes.

Origin: new (no previous file)
"""

from __future__ import annotations

import json
import logging
import threading
from typing import Any

logger = logging.getLogger(__name__)

SENSITIVE_KEY = "policy_sensitive_columns"
TABLE_FACTS_KEY = "policy_table_facts"
METRICS_KEY = "policy_metric_definitions"
COLUMN_SEMANTICS_KEY = "policy_column_semantics"

# the fields a saved row must carry as text; a row without them is ignored
_REQUIRED: dict[str, tuple[str, ...]] = {
    SENSITIVE_KEY: ("table", "column"),
    TABLE_FACTS_KEY: ("table", "table_kind"),
    METRICS_KEY: ("table", "column", "metric_name", "default_aggregation"),
    COLUMN_SEMANTICS_KEY: ("table", "column"),
}

_LOCK = threading.Lock()
_CACHE: dict[tuple[str, str], tuple[tuple[Any, ...], list[dict[str, Any]]]] = {}


def bare_name(name: str) -> str:
    """``[dbo].[Gen_Plant]`` -> ``gen_plant``."""
    return str(name).strip().strip("[]`\"").lower().rsplit(".", 1)[-1].strip("[]`\"")


def _valid(row: Any, key: str) -> bool:
    return isinstance(row, dict) and all(isinstance(row.get(f), str) and row[f].strip() for f in _REQUIRED[key])


def _load(db_id: str, key: str) -> list[dict[str, Any]]:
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
        rows = [r for r in (doc.get(key) or []) if _valid(r, key)] if isinstance(doc, dict) else []
        with _LOCK:
            _CACHE[(db_id, key)] = (stamp, rows)
        return rows
    except Exception as exc:  # noqa: BLE001 - optional evidence: no file, no change
        logger.debug("Policy rows %s not read for %s: %s", key, db_id, exc)
        return []


def load_sensitive_columns(db_id: str) -> list[dict[str, Any]]:
    """Saved ``{"table", "column", "category"}`` rows: columns the owner calls personal, financial or confidential."""
    return _load(db_id, SENSITIVE_KEY)


def load_table_facts(db_id: str) -> list[dict[str, Any]]:
    """Saved ``{"table", "table_kind", ...}`` rows: business, lookup, backup, temporary or system table."""
    return _load(db_id, TABLE_FACTS_KEY)


def load_metric_definitions(db_id: str) -> list[dict[str, Any]]:
    """Saved metric rows: how a column that may be totalled, ranked or averaged is measured."""
    return _load(db_id, METRICS_KEY)


def load_column_semantics(db_id: str) -> list[dict[str, Any]]:
    """Saved ``{"table", "column", "note", ...}`` rows: what a column means, in the owner's words."""
    return _load(db_id, COLUMN_SEMANTICS_KEY)


def sensitive_index(db_id: str) -> dict[str, dict[str, str]]:
    """``{bare table: {column: category}}`` of the sensitive columns (empty when the policy has none)."""
    index: dict[str, dict[str, str]] = {}
    for row in load_sensitive_columns(db_id):
        index.setdefault(bare_name(row["table"]), {})[str(row["column"]).lower()] = str(row.get("category") or "SENSITIVE")
    return index


def table_kinds(db_id: str) -> dict[str, str]:
    """``{bare table: table_kind}`` (``BUSINESS``, ``BACKUP`` ...); empty when the policy has no table facts."""
    return {bare_name(r["table"]): str(r["table_kind"]).upper() for r in load_table_facts(db_id)}


__all__ = [
    "COLUMN_SEMANTICS_KEY",
    "METRICS_KEY",
    "SENSITIVE_KEY",
    "TABLE_FACTS_KEY",
    "bare_name",
    "load_column_semantics",
    "load_metric_definitions",
    "load_sensitive_columns",
    "load_table_facts",
    "sensitive_index",
    "table_kinds",
]
