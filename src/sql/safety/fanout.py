"""Spot a total that a join can multiply (log only).

``SUM`` or ``COUNT`` over a column of table A, with A joined to a table B where one row of A can match several rows of B, counts
every A row once per match: the total comes out too high and nothing looks wrong. This module finds that shape in generated SQL
from keys alone (metadata and AST, never live data):

* A hop from table X to table Y is "many" when the columns of Y used in the join are not a whole unique key of Y (its primary key
  or a unique key from ``schema/schema.json``). A hop to a table whose keys are not known is never called "many".
* The risk is reported when, starting at the table that owns the aggregated column and following the SELECT's own joins, any hop
  is "many". The multiplication carries through a one-to-one hop, which is how a total in one table is repeated by a join two
  tables away.

It only reports. ``multiplied_totals_shadow`` lines go to the log; no query is changed, retried or refused. ``COUNT(DISTINCT ...)``,
``MIN``/``MAX``, ``COUNT(*)``, columns of CTEs and derived tables, and tables without key information are never reported, so a
quiet log is not proof of a correct total.

Origin: new (no previous file)
"""

from __future__ import annotations

import json
import logging
import threading
from collections import defaultdict, deque
from collections.abc import Mapping
from typing import Any

import sqlglot
from sqlglot import exp

logger = logging.getLogger(__name__)

TableKeys = Mapping[str, list[tuple[str, ...]]]

_LOCK = threading.Lock()
_CACHE: dict[str, tuple[tuple[Any, ...], dict[str, list[tuple[str, ...]]]]] = {}


def load_table_keys(db_id: str) -> dict[str, list[tuple[str, ...]]]:
    """``{bare lower-case table: [unique key columns, ...]}`` from the database's ``schema.json`` (``{}`` when unreadable)."""
    try:
        from src.sql.knowledge.loaders import get_knowledge_path

        path = get_knowledge_path("schema", db_id=db_id)
        stat = path.stat()
        stamp = (str(path), stat.st_mtime_ns, stat.st_size)
        with _LOCK:
            cached = _CACHE.get(db_id)
        if cached is not None and cached[0] == stamp:
            return cached[1]
        doc = json.loads(path.read_text(encoding="utf-8"))
        keys: dict[str, list[tuple[str, ...]]] = {}
        for table in doc.get("tables") or []:
            name = str(table.get("name") or "").lower()
            groups = [list(table.get("primary_key") or [])] + [list(u) for u in table.get("unique_keys") or []]
            found = [tuple(str(c).lower() for c in g) for g in groups if g]
            if name and found:
                keys[name] = found
        with _LOCK:
            _CACHE[db_id] = (stamp, keys)
        return keys
    except Exception as exc:  # noqa: BLE001 - optional evidence: without keys nothing is reported
        logger.debug("Table keys not read for %s: %s", db_id, exc)
        return {}


def _tables_of(select: exp.Select, cte_names: set[str]) -> dict[str, str]:
    """``{alias or name: bare table}`` for the real tables this SELECT reads itself."""
    names: dict[str, str] = {}
    for tbl in select.find_all(exp.Table):
        if tbl.find_ancestor(exp.Select) is not select:
            continue
        bare = tbl.name.lower()
        if bare in cte_names:
            continue
        names[bare] = bare
        if tbl.alias:
            names[tbl.alias.lower()] = bare
    return names


def _column_table(col: exp.Column, names: dict[str, str]) -> str | None:
    if col.table:
        return names.get(col.table.lower())
    distinct = set(names.values())
    return next(iter(distinct)) if len(distinct) == 1 else None


def _is_many(target: str, columns: set[str], keys: TableKeys) -> bool:
    """One row on the other side can match several rows of ``target`` (its keys are known and ``columns`` is no whole key)."""
    known = keys.get(target)
    if not known:
        return False
    return not any(set(key) <= columns for key in known)


def multiplied_total_risks(sql: str, dialect: str, keys: TableKeys) -> list[str]:
    """One sentence per ``(aggregated table, joined table)`` whose join can repeat the aggregated rows. Never raises."""
    try:
        if not sql or not keys:
            return []
        tree = sqlglot.parse_one(sql, read=dialect)
        cte_names = {cte.alias.lower() for cte in tree.find_all(exp.CTE) if cte.alias}
        risks: list[str] = []
        for select in tree.find_all(exp.Select):
            names = _tables_of(select, cte_names)
            if len(set(names.values())) < 2:
                continue
            aggregated: dict[str, str] = {}
            for agg in select.find_all(exp.Sum, exp.Avg, exp.Count):
                if agg.find_ancestor(exp.Select) is not select or agg.args.get("distinct") or isinstance(agg.this, exp.Distinct):
                    continue
                for col in agg.find_all(exp.Column):
                    table = _column_table(col, names)
                    if table is not None:
                        aggregated.setdefault(table, f"{agg.key.upper()}({table}.{col.name.lower()})")
            if not aggregated:
                continue
            pairs: dict[frozenset[str], dict[str, set[str]]] = defaultdict(lambda: defaultdict(set))
            roots = [select.args["where"].this] if select.args.get("where") is not None else []
            roots += [j.args["on"] for j in select.args.get("joins") or [] if j.args.get("on") is not None]
            for root in roots:
                for eq in root.find_all(exp.EQ):
                    if eq.find_ancestor(exp.Select) is not select:
                        continue
                    left, right = eq.this, eq.expression
                    if not isinstance(left, exp.Column) or not isinstance(right, exp.Column):
                        continue
                    lt, rt = _column_table(left, names), _column_table(right, names)
                    if lt is None or rt is None or lt == rt:
                        continue
                    pairs[frozenset({lt, rt})][lt].add(left.name.lower())
                    pairs[frozenset({lt, rt})][rt].add(right.name.lower())
            adjacency: dict[str, list[str]] = defaultdict(list)
            for pair in pairs:
                a, b = sorted(pair)
                adjacency[a].append(b)
                adjacency[b].append(a)
            for start, label in aggregated.items():
                seen = {start}
                queue: deque[str] = deque([start])
                while queue:
                    here = queue.popleft()
                    for there in adjacency[here]:
                        if there in seen:  # never walk back over a join already crossed
                            continue
                        seen.add(there)
                        if _is_many(there, pairs[frozenset({here, there})][there], keys):
                            risks.append(
                                f"{label} can be counted more than once: a row of {start} can match several rows of {there} "
                                f"(the join columns are not a unique key of {there})."
                            )
                            continue
                        queue.append(there)
        return list(dict.fromkeys(risks))
    except Exception as exc:  # noqa: BLE001 - a log-only check that cannot read the SQL says nothing
        logger.debug("Multiplied-totals check skipped: %s", exc)
        return []


def log_multiplied_totals(sql: str, dialect: str, db_id: str) -> None:
    """Write ``multiplied_totals_shadow`` when ``sql`` has the shape above. Changes nothing; never raises."""
    try:
        risks = multiplied_total_risks(sql, dialect, load_table_keys(db_id))
        if risks:
            logger.info("multiplied_totals_shadow: %s (logged only for %s).", " | ".join(risks), db_id)
    except Exception as exc:  # noqa: BLE001
        logger.debug("Multiplied-totals log skipped: %s", exc)


__all__ = ["load_table_keys", "log_multiplied_totals", "multiplied_total_risks"]
