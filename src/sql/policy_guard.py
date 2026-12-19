"""Use the policy's descriptions of sensitive columns, table kinds and metrics, from names only (no row, no value, no model call).

Sync saves four descriptions from the policy script (see ``semantics/policy_mappings.py``). This module uses three of them for the SQL
writer, and checks what it wrote:

* **Sensitive columns** (``policy_sensitive_columns``): personal, financial or confidential columns. A question that does not name one
  should not return it, and ``SELECT *`` on a table that has one returns it.
* **Table kinds** (``policy_table_facts``): a backup, temporary or system table holds copies or working data, not the live records.
* **Metrics** (``policy_metric_definitions``): how a column that may be totalled or ranked is measured; a metric whose aggregation is
  ``NONE`` is not to be summed or averaged.

Two things happen, and neither can stop a question:

1. ``observe`` looks at the SQL that is about to answer, always, and logs (``policy_facts_shadow``) what the policy says it should not
   have done. It changes nothing and never raises. This is the measurement to read before any enforcement is built.
2. ``policy_facts_hint`` adds a short block to the SQL writer's prompt, only when ``auto_policy_facts_apply`` is on for the database
   (starts off). The block names columns and tables of the tables shown to the writer, at most a few lines, and holds no data.

With no policy rows saved (a database without these views), both are empty and everything behaves exactly as before.

Origin: new (no previous file)
"""

from __future__ import annotations

import logging
import re

import sqlglot
from sqlglot import exp

from src.sql.relationships.names import singular, split_identifier
from src.sql.semantics.policy_facts import (
    bare_name,
    load_metric_definitions,
    load_sensitive_columns,
    sensitive_index,
    table_kinds,
)

logger = logging.getLogger(__name__)

FLAG = "auto_policy_facts_apply"
MAX_HINT_SENSITIVE = 12
MAX_HINT_TABLES = 6
MAX_HINT_METRICS = 5
_NOT_LIVE_KINDS = frozenset({"BACKUP", "TEMP", "SYSTEM"})
_GENERIC_TOKENS = frozenset({
    "id", "no", "num", "number", "code", "key", "flag", "name", "type", "date", "desc", "description", "value", "text", "info",
})
_STOP = frozenset({"the", "and", "for", "with", "all", "show", "list", "get", "give", "from", "that", "this", "each", "per", "by"})


def policy_facts_mode(db_id: str) -> str:
    """``"apply"`` when ``auto_policy_facts_apply`` is on for the database, else ``"shadow"`` (log only). Never raises."""
    try:
        from src.utils.feature_flags import is_db_feature_enabled

        return "apply" if is_db_feature_enabled(FLAG, db_id) else "shadow"
    except Exception as exc:  # noqa: BLE001 - on any doubt the policy facts only log
        logger.debug("Policy facts mode unreadable for %s: %s", db_id, exc)
        return "shadow"


def _stems(text: str) -> set[str]:
    return {singular(w) for w in re.findall(r"[a-z0-9]+", (text or "").lower()) if len(w) > 2 and w not in _STOP}


def _named_in(question_stems: set[str], *names: str) -> bool:
    """True when the question names the column: any non-generic word of its name (or business name), else all of its words."""
    for name in names:
        tokens = [singular(t) for t in split_identifier(name) if len(t) > 1]
        if not tokens:
            continue
        distinctive = [t for t in tokens if t not in _GENERIC_TOKENS]
        if (any(t in question_stems for t in distinctive)) if distinctive else all(t in question_stems for t in tokens):
            return True
    return False


# ------------------------------------------------------------------------------------------------ before the SQL is written


def policy_facts_hint(db_id: str, query: str, shown_tables: set[str]) -> str:
    """The prompt block for the tables shown to the SQL writer (``""`` unless the flag is on and the policy has something to say)."""
    if policy_facts_mode(db_id) != "apply" or not shown_tables:
        return ""
    try:
        shown = {bare_name(t) for t in shown_tables}
        lines: list[str] = []

        sensitive = [
            f"`{bare_name(r['table'])}.{r['column']}` ({r.get('category') or 'SENSITIVE'})"
            for r in load_sensitive_columns(db_id)
            if bare_name(r["table"]) in shown
        ]
        if sensitive:
            lines.append(
                "- Personal, financial or confidential columns: " + ", ".join(sensitive[:MAX_HINT_SENSITIVE])
                + ". Select one only when the question names it. Never use SELECT * on a table that has one; list the columns needed."
            )

        kinds = table_kinds(db_id)
        not_live = sorted(t for t in shown if kinds.get(t) in _NOT_LIVE_KINDS)
        if not_live:
            lines.append(
                "- Backup, temporary or system tables: " + ", ".join(f"`{t}`" for t in not_live[:MAX_HINT_TABLES])
                + ". Prefer the application's own tables when the same data exists there."
            )

        stems = _stems(query)
        metrics: list[str] = []
        for row in load_metric_definitions(db_id):
            if bare_name(row["table"]) not in shown or str(row.get("confidence", "")).upper() != "CONFIRMED":
                continue
            if not stems & (_stems(row["metric_name"]) | _stems(row["column"].replace("_", " "))):
                continue
            agg = str(row["default_aggregation"]).upper()
            how = "do not total, average or rank it automatically" if agg == "NONE" else f"measured with {agg}"
            extra = "".join(
                f" {label} {row[key]}." for key, label in (("grain", "Grain:"), ("unit_column", "Unit column:"), ("query_hint", "Note:")) if row.get(key)
            )
            metrics.append(f"- `{bare_name(row['table'])}.{row['column']}` is \"{row['metric_name']}\": {how}.{extra}")
        lines.extend(metrics[:MAX_HINT_METRICS])

        if not lines:
            return ""
        return "\n\nPolicy notes (local authored metadata, not live query results):\n" + "\n".join(lines) + "\n"
    except Exception as exc:  # noqa: BLE001 - optional prompt context must never break a request
        logger.debug("Policy facts hint skipped: %s", exc)
        return ""


# ------------------------------------------------------------------------------------------------ after the SQL exists


def _scope(select: exp.Select, cte_names: set[str]) -> dict[str, str]:
    """qualifier (alias or table name) -> table name, for the tables this SELECT itself reads."""
    names: dict[str, str] = {}
    for tbl in select.find_all(exp.Table):
        if tbl.find_ancestor(exp.Select) is select and tbl.name.lower() not in cte_names:
            names[tbl.name.lower()] = tbl.name.lower()
            if tbl.alias:
                names[tbl.alias.lower()] = tbl.name.lower()
    return names


def _in_aggregate(node: exp.Expression, select: exp.Select) -> bool:
    parent = node.parent
    while parent is not None and parent is not select:
        if isinstance(parent, exp.AggFunc):
            return True
        parent = parent.parent
    return False


def _exposed_sensitive(tree: exp.Expression, index: dict[str, dict[str, str]], cte_names: set[str]) -> list[tuple[str, str]]:
    """``(table, column)`` of every sensitive column the SQL puts in its output (not one that is only filtered, joined or counted)."""
    found: list[tuple[str, str]] = []
    for select in tree.find_all(exp.Select):
        scope = _scope(select, cte_names)
        tables = set(scope.values())
        for proj in select.expressions:
            inner = proj.this if isinstance(proj, exp.Alias) else proj
            if isinstance(inner, exp.Star) or (isinstance(inner, exp.Column) and isinstance(inner.this, exp.Star)):
                qualifier = inner.table.lower() if isinstance(inner, exp.Column) and inner.table else ""
                targets = {scope[qualifier]} if qualifier in scope else (tables if not qualifier else set())
                found.extend((t, c) for t in sorted(targets) for c in index.get(t, {}))
                continue
            for col in inner.find_all(exp.Column):
                if col.find_ancestor(exp.Select) is not select or _in_aggregate(col, select):
                    continue
                name = col.name.lower()
                if col.table:
                    table = scope.get(col.table.lower())
                else:
                    owners = [t for t in sorted(tables) if name in index.get(t, {})]
                    table = owners[0] if len(owners) == 1 else None
                if table and name in index.get(table, {}):
                    found.append((table, name))
    return list(dict.fromkeys(found))


def _summed_unsummable(tree: exp.Expression, none_metrics: set[tuple[str, str]], cte_names: set[str]) -> list[str]:
    """``table.column`` of every column added up or averaged although the policy says its metric has no aggregation."""
    found: list[str] = []
    for select in tree.find_all(exp.Select):
        scope = _scope(select, cte_names)
        for agg in select.find_all(exp.Sum, exp.Avg):
            if agg.find_ancestor(exp.Select) is not select:
                continue
            for col in agg.find_all(exp.Column):
                table = scope.get(col.table.lower()) if col.table else (next(iter(set(scope.values()))) if len(set(scope.values())) == 1 else None)
                if table and (table, col.name.lower()) in none_metrics:
                    found.append(f"{table}.{col.name.lower()}")
    return list(dict.fromkeys(found))


def observe(sql: str, query: str, dialect: str, db_id: str) -> dict[str, list[str]]:
    """Log what the policy says the SQL should not have done; return the findings. Never raises, never changes the SQL.

    ``{"sensitive": [...], "not_live_tables": [...], "unsummable": [...]}`` (only the keys that have something). Empty at once for a
    database whose policy has none of these descriptions.
    """
    try:
        if not sql:
            return {}
        index = sensitive_index(db_id)
        kinds = table_kinds(db_id)
        none_metrics = {
            (bare_name(r["table"]), str(r["column"]).lower())
            for r in load_metric_definitions(db_id)
            if str(r.get("default_aggregation", "")).upper() == "NONE" and str(r.get("confidence", "")).upper() == "CONFIRMED"
        }
        if not (index or kinds or none_metrics):
            return {}
        tree = sqlglot.parse_one(sql, read=dialect)
        cte_names = {cte.alias.lower() for cte in tree.find_all(exp.CTE) if cte.alias}
        findings: dict[str, list[str]] = {}

        if index:
            stems = _stems(query)
            asked_for: list[str] = []
            for table, column in _exposed_sensitive(tree, index, cte_names):
                label = ""
                try:
                    from src.sql.semantics.business_names import column_label

                    label = column_label(db_id, table, column).text
                except Exception:  # noqa: BLE001 - the business name is only an extra way to recognise a request
                    label = ""
                if not _named_in(stems, column, label):
                    asked_for.append(f"{table}.{column}")
            if asked_for:
                findings["sensitive"] = asked_for
        if kinds:
            used = {t.name.lower() for t in tree.find_all(exp.Table) if t.name.lower() not in cte_names}
            stems = _stems(query)
            # a table is "named" only when the question carries every word of its name ("staff" does not name staff_2013)
            not_live = sorted(
                t for t in used
                if kinds.get(t) in _NOT_LIVE_KINDS and not (_stems(t.replace("_", " ")) and _stems(t.replace("_", " ")) <= stems)
            )
            if not_live:
                findings["not_live_tables"] = not_live
        if none_metrics:
            unsummable = _summed_unsummable(tree, none_metrics, cte_names)
            if unsummable:
                findings["unsummable"] = unsummable
        if findings:
            logger.info(
                "policy_facts_shadow: %s for %s (mode=%s; nothing is blocked).",
                {k: v[:8] for k, v in findings.items()}, db_id, policy_facts_mode(db_id),
            )
        return findings
    except Exception as exc:  # noqa: BLE001 - a measurement that cannot read the SQL says nothing
        logger.debug("Policy facts check skipped: %s", exc)
        return {}


__all__ = ["FLAG", "observe", "policy_facts_hint", "policy_facts_mode"]
