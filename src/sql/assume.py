"""Assume and say so: choose a safe reading instead of asking, and tell the user what was chosen.

Asking the user is the last resort, because most users do not know the database's tables and columns. This module decides before the SQL
is written, and tells the user afterwards, in business words:

1. A word the policy calls ambiguous (``supplier``) is not asked about. The SQL writer is told what the policy says and to use only approved
   joins; once the SQL exists, the answer says which meaning it used ("supplier was read as supplier codes").
2. A date, period or year the question leaves open ("a selected date range") is not asked about. The SQL writer is told to include every
   value and keep it in the output; the answer says so ("No date range was given, so every date is included"). If the SQL filters on a date
   column anyway, the answer says that instead of claiming otherwise.
3. When the question mixes two things the policy says cannot be linked ("country" with "quantity") and the SQL ended up using a country from a
   different table than the one the policy describes, the answer says so, as the closest supported answer.

Only values that have no safe default (a country, a record number, a data source) are still asked about, and only if ``auto_clarify_apply``
is on. Nothing here invents a value. The notes come from the final SQL itself, so they describe what the query really did.

Gated by ``auto_assume_apply`` (starts off). Off, ``decide`` behaves exactly like ``clarify.clarification_for``. ``erp_main`` is never affected.
A missing file, no match or any error means no plan and no note.

Business names: ``databases/<db>/semantics/business_names.json`` (optional) maps tables and columns to plain words, for example
``{"tables": {"gen_supplier_master": "supplier master (company records)"}, "columns": {"gen_plant_master.country_name": "plant country"}}``.
Without it, a table name is turned into words (``gen_supplier_codes`` -> ``supplier codes``). With ``auto_business_names_apply`` on, a name
is first looked for in metadata the system already has (the policy glossary and column descriptions, the meaning cards, the catalog
comments; see ``semantics/business_names.py``), and a name made from the raw name alone is shown with that raw name beside it.

Origin: new (no previous file)
"""

from __future__ import annotations

import hashlib
import json
import logging
import re
import threading
from contextvars import ContextVar
from dataclasses import dataclass
from typing import Any

import sqlglot
from sqlglot import exp

from src.sql.clarify import (
    ambiguous_matches,
    build_message,
    clarification_for,
    clarify_mode,
    is_range_value,
    missing_value_prompts,
    policy_body,
)
from src.sql.semantics import business_names
from src.sql.semantics.business_names import humanize
from src.sql.semantics.policy_glossary import load_policy_ambiguous_terms, load_policy_glossary

logger = logging.getLogger(__name__)

FLAG = "auto_assume_apply"
_DATEISH_TOKEN = re.compile(
    r"^(?:date|dates|datetime|timestamp|year|years|month|months|period|periods|time|day|days|week|weeks|quarter|quarters)$",
    re.IGNORECASE,
)


def _is_dateish_column(column: str) -> bool:
    """True when a column name contains a whole date/time word token (not a substring like ``updated_at`` or ``validated``)."""
    tokens = re.sub(r"([a-z0-9])([A-Z])", r"\1_\2", column).lower().split("_")
    return any(_DATEISH_TOKEN.match(t) for t in tokens if t)
_COMPARES = (exp.EQ, exp.In, exp.Like, exp.ILike)


@dataclass(frozen=True)
class AssumptionPlan:
    """What was decided before the SQL was written for one question."""

    question: str
    hints: tuple[str, ...] = ()
    open_values: tuple[str, ...] = ()
    ambiguous: tuple[tuple[dict[str, Any], str], ...] = ()


@dataclass(frozen=True)
class Decision:
    """``ask`` is a message to send instead of running the question; ``plan`` is what to assume while running it."""

    ask: str | None = None
    plan: AssumptionPlan | None = None


ACTIVE_PLAN: ContextVar[AssumptionPlan | None] = ContextVar("antarkosh_assumption_plan", default=None)


def activate(plan: AssumptionPlan | None) -> None:
    """Make ``plan`` the plan of the question now running in this request (``None`` clears an earlier one)."""
    ACTIVE_PLAN.set(plan)


def assume_mode(db_id: str) -> str:
    """``"apply"`` when ``auto_assume_apply`` is on for the database, else ``"off"``. Never raises."""
    try:
        from src.utils.feature_flags import is_db_feature_enabled

        return "apply" if is_db_feature_enabled(FLAG, db_id) else "off"
    except Exception as exc:  # noqa: BLE001 - on any doubt nothing is assumed
        logger.debug("Assume mode unreadable for %s: %s", db_id, exc)
        return "off"


# ------------------------------------------------------------------------------------------------ business names

_LABEL_LOCK = threading.Lock()
_LABEL_CACHE: dict[str, tuple[tuple[Any, ...], dict[str, dict[str, str]]]] = {}


def _labels(db_id: str) -> dict[str, dict[str, str]]:
    empty: dict[str, dict[str, str]] = {"tables": {}, "columns": {}}
    try:
        from src.sql.knowledge.loaders import get_database_knowledge_path

        path = get_database_knowledge_path(db_id, "semantics/business_names.json")
        stat = path.stat()
        stamp = (str(path), stat.st_mtime_ns, stat.st_size)
        with _LABEL_LOCK:
            cached = _LABEL_CACHE.get(db_id)
        if cached is not None and cached[0] == stamp:
            return cached[1]
        doc = json.loads(path.read_text(encoding="utf-8"))
        loaded = {
            kind: {str(k).lower(): str(v).strip() for k, v in (doc.get(kind) or {}).items() if str(v).strip()}
            for kind in ("tables", "columns")
        } if isinstance(doc, dict) else empty
        with _LABEL_LOCK:
            _LABEL_CACHE[db_id] = (stamp, loaded)
        return loaded
    except Exception as exc:  # noqa: BLE001 - optional file: names then come from the table name
        logger.debug("Business names not read for %s: %s", db_id, exc)
        return empty


def table_label(db_id: str, table: str) -> str:
    """A table in business words. A name in ``business_names.json`` always wins; then (flag on) the metadata the system has."""
    named = _labels(db_id)["tables"].get(table.lower())
    if named:
        return named
    if business_names.business_names_mode(db_id) == "apply":
        return business_names.table_display(db_id, table)
    return humanize(table)


def column_label(db_id: str, table: str, column: str) -> str:
    """A column in business words, in the same order as ``table_label``."""
    named = _labels(db_id)["columns"].get(f"{table}.{column}".lower())
    if named:
        return named
    if business_names.business_names_mode(db_id) == "apply":
        return business_names.column_display(db_id, table, column)
    return humanize(column).replace("  ", " ")


# ------------------------------------------------------------------------------------------------ before the SQL is written


_UNITS = ("year", "month", "quarter", "week", "day")


def _unit_of(param: str) -> str | None:
    """``year`` for "year" or "selected years"; ``None`` for a range or a period ("date range", "period")."""
    low = param.lower()
    if re.search(r"range|date|period", low):
        return None
    return next((u for u in _UNITS if u in low), None)


def _everything(param: str) -> str:
    unit = _unit_of(param)
    return f"all {unit}s" if unit else "all dates"


def _hints(question: str, matches: list[tuple[dict[str, Any], str]], open_values: list[str]) -> tuple[str, ...]:
    hints: list[str] = []
    for row, term in matches:
        x, y = row.get("mixes", ["", ""])
        hints.append(
            f'The word "{term}" is ambiguous in this database. {policy_body(row)} Choose the meaning the rest of the question needs, '
            f"using only approved joins. If the question mixes {x} with {y} and no approved join links them, use the closest approved "
            "route instead of inventing a join."
        )
    for param in open_values:
        unit = _unit_of(param)
        if unit:
            rest = f"include {_everything(param)} and keep the {unit} in the output and the grouping so rows stay separate."
        else:
            rest = "include all dates and aggregate across them."
        hints.append(f"The question leaves the {param} open. Do not invent a value or add a filter for it: {rest}")
    return tuple(hints)


def decide(question: str, db_id: str) -> Decision:
    """What to do with this question before writing SQL. Off, it is exactly ``clarification_for``. Never raises."""
    if assume_mode(db_id) != "apply":
        return Decision(ask=clarification_for(question, db_id))
    try:
        if not question:
            return Decision()
        glossary = load_policy_glossary(db_id)
        missing = missing_value_prompts(question, glossary)
        matches = ambiguous_matches(question, load_policy_ambiguous_terms(db_id), glossary)
        if not missing and not matches:
            return Decision()
        open_values = [m for m in missing if is_range_value(m)]
        must_ask = [m for m in missing if m not in open_values]
        if must_ask and clarify_mode(db_id) == "apply":
            logger.info("assume_ask: no safe default for %s in %s; asking.", must_ask, db_id)
            return Decision(ask=build_message([], must_ask))
        plan = AssumptionPlan(
            question=question,
            hints=_hints(question, matches, open_values),
            open_values=tuple(open_values),
            ambiguous=tuple(matches),
        )
        logger.info(
            "assume_applied: open=%s ambiguous=%s for %s.", list(plan.open_values), [t for _, t in matches], db_id
        )
        return Decision(plan=plan if (plan.hints or plan.open_values) else None)
    except Exception as exc:  # noqa: BLE001 - an extra step: the question carries on without it
        logger.debug("Assumptions skipped: %s", exc)
        return Decision()


def plan_signature() -> str:
    """``""`` while nothing was decided, else a short code for what was: part of the result-cache key, so an answer written on an
    assumption is never served for the same words without it (or the other way round)."""
    plan = ACTIVE_PLAN.get()
    if plan is None or not plan.hints:
        return ""
    return "\x1f" + hashlib.sha1("|".join(plan.hints).encode("utf-8")).hexdigest()[:10]  # a cache label, not security


def hint_block() -> str:
    """The prompt section for the question now running (``""`` when nothing was decided)."""
    plan = ACTIVE_PLAN.get()
    if plan is None or not plan.hints:
        return ""
    return "\n\nDecisions made before writing the query (follow them):\n" + "\n".join(f"- {h}" for h in plan.hints) + "\n"


# ------------------------------------------------------------------------------------------------ after the SQL exists


def _has_direct_literal(node: exp.Expression) -> bool:
    """A comparison with a literal written straight into it (``x = 'a'``, ``x IN (1, 2)``, ``x BETWEEN 'a' AND 'b'``)."""
    operands = [node.args.get("this"), node.args.get("expression"), node.args.get("low"), node.args.get("high")]
    operands += list(node.args.get("expressions") or [])
    return any(isinstance(op, exp.Literal) for op in operands)


def _sql_facts(sql: str, dialect: str) -> tuple[set[str], set[tuple[str, str]], list[tuple[str, str, str]]]:
    """``(tables, filtered (table, column), text comparisons (table, column, literal))`` of the final SQL."""
    tree = sqlglot.parse_one(sql, read=dialect)
    cte_names = {cte.alias.lower() for cte in tree.find_all(exp.CTE) if cte.alias}
    tables = {t.name.lower() for t in tree.find_all(exp.Table) if t.name.lower() not in cte_names}
    filtered: set[tuple[str, str]] = set()
    literals: list[tuple[str, str, str]] = []
    for select in tree.find_all(exp.Select):
        names: dict[str, str] = {}
        for tbl in select.find_all(exp.Table):
            if tbl.find_ancestor(exp.Select) is select and tbl.name.lower() not in cte_names:
                names[tbl.name.lower()] = tbl.name.lower()
                if tbl.alias:
                    names[tbl.alias.lower()] = tbl.name.lower()

        def owner(col: exp.Column, scope: dict[str, str] = names) -> str | None:
            if col.table:
                return scope.get(col.table.lower())
            only = set(scope.values())
            return next(iter(only)) if len(only) == 1 else None

        roots: list[tuple[exp.Expression, bool]] = []  # (condition, is it in WHERE)
        if select.args.get("where") is not None:
            roots.append((select.args["where"].this, True))
        roots += [(j.args["on"], False) for j in select.args.get("joins") or [] if j.args.get("on") is not None]
        for root, in_where in roots:
            for node in root.find_all(exp.EQ, exp.NEQ, exp.GT, exp.GTE, exp.LT, exp.LTE, exp.In, exp.Like, exp.ILike, exp.Between, exp.Is):
                if node.find_ancestor(exp.Select) is not select:
                    continue
                if isinstance(node, exp.EQ) and isinstance(node.this, exp.Column) and isinstance(node.expression, exp.Column):
                    continue  # a join, not a filter
                if not in_where and not _has_direct_literal(node):
                    continue  # a join condition between columns is not a filter
                columns = list(node.find_all(exp.Column))
                for col in columns:
                    table = owner(col)
                    if table:
                        filtered.add((table, re.sub(r"([a-z0-9])([A-Z])", r"\1_\2", col.name).lower()))
                if isinstance(node, _COMPARES):
                    for lit in node.find_all(exp.Literal):
                        if lit.is_string:
                            for col in columns:
                                table = owner(col)
                                if table:
                                    literals.append((table, col.name.lower(), str(lit.this)))
    return tables, filtered, literals


def _country_holders(db_id: str, tables: list[str]) -> list[str]:
    """Which of ``tables`` have a column that holds a country (from the generated metadata)."""
    try:
        from src.sql.country_guard import _Evidence

        return sorted({c.split(".")[0] for c in _Evidence(db_id).country_columns(tables)})
    except Exception as exc:  # noqa: BLE001 - no evidence, no claim
        logger.debug("Country holders unavailable: %s", exc)
        return []


def _named_country_variants(question: str) -> set[str]:
    try:
        from src.sql.country_guard import country_spellings

        return {v.lower() for spellings in country_spellings(question).values() for v in spellings}
    except Exception:  # noqa: BLE001
        return set()


def assumption_notes(sql: str, dialect: str, db_id: str) -> list[str]:
    """What the final SQL assumed, in business words (``[]`` when nothing was decided). Never raises."""
    plan = ACTIVE_PLAN.get()
    if plan is None:
        return []
    try:
        tables, filtered, literals = _sql_facts(sql, dialect)
        notes: list[str] = []
        for param in plan.open_values:
            dated = sorted((c, t) for t, c in filtered if _is_dateish_column(c))
            if dated:
                notes.append(
                    f"No {param} was given, but the query filters on {column_label(db_id, dated[0][1], dated[0][0])}. "
                    f"Say which {param} you want if that is not right."
                )
            else:
                notes.append(f"No {param} was given, so {_everything(param)} are included.")
        variants = _named_country_variants(plan.question)
        for row, term in plan.ambiguous:
            candidates = [t.lower() for t in row.get("tables", [])]
            used = [t for t in candidates if t in tables]
            if len(used) == 1:
                notes.append(f"\u201c{term}\u201d was read as {table_label(db_id, used[0])}.")
            if "country" not in [m.lower() for m in row.get("mixes", [])] or not variants:
                continue
            country_tables = sorted({t for t, _, lit in literals if lit.strip().strip("%").lower() in variants})
            holders = [t for t in _country_holders(db_id, candidates) if t not in country_tables]
            if country_tables and holders and not set(country_tables) & set(candidates):
                notes.append(
                    f"The country on {table_label(db_id, holders[0])} is not linked to this data, so the country used is the one on "
                    f"{table_label(db_id, country_tables[0])}."
                )
        return list(dict.fromkeys(notes))
    except Exception as exc:  # noqa: BLE001 - a missing note is better than a wrong one
        logger.debug("Assumption notes skipped: %s", exc)
        return []


__all__ = [
    "ACTIVE_PLAN",
    "FLAG",
    "AssumptionPlan",
    "Decision",
    "activate",
    "assume_mode",
    "assumption_notes",
    "column_label",
    "decide",
    "hint_block",
    "humanize",
    "plan_signature",
    "table_label",
]
