"""Score Antarkosh's answers to a saved question set (no database, no model needed).

A case says what a correct answer to a question must use: tables, join columns, filters, or (when the question leaves a value open) a
question back. ``score_response`` compares one answer with the case and returns what is wrong, so a run over the whole set gives an
accuracy figure that can be compared from one version to the next.

Facts are read from the SQL with sqlglot (tables, equality joins, columns that are filtered). A SELECT's own aliases are resolved
inside that SELECT; a column that cannot be tied to one real table (a CTE column, an unqualified column among several tables) is left
out rather than guessed.

Origin: new (no previous file)
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import sqlglot
from sqlglot import exp

DEFAULT_SET = Path(__file__).resolve().parent / "qts_ais_question_set.json"
_FILTER_NODES = (exp.EQ, exp.NEQ, exp.GT, exp.GTE, exp.LT, exp.LTE, exp.In, exp.Like, exp.ILike, exp.Between, exp.Is)


def load_set(path: Path = DEFAULT_SET) -> dict[str, Any]:
    return json.loads(Path(path).read_text(encoding="utf-8"))


def _own_tables(select: exp.Select, cte_names: set[str]) -> dict[str, str]:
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


def _owner(col: exp.Column, names: dict[str, str]) -> str | None:
    if col.table:
        return names.get(col.table.lower())
    only = set(names.values())
    return next(iter(only)) if len(only) == 1 else None


def sql_facts(sql: str, dialect: str = "tsql") -> dict[str, Any]:
    """``{"tables": set, "joins": set of frozenset({"t.c", "t.c"}), "filters": set of (table, column), "columns": set of (table, column)}``."""
    tree = sqlglot.parse_one(sql, read=dialect)
    cte_names = {cte.alias.lower() for cte in tree.find_all(exp.CTE) if cte.alias}
    facts: dict[str, Any] = {"tables": set(), "joins": set(), "filters": set(), "columns": set()}
    for tbl in tree.find_all(exp.Table):
        if tbl.name.lower() not in cte_names:
            facts["tables"].add(tbl.name.lower())
    for select in tree.find_all(exp.Select):
        names = _own_tables(select, cte_names)
        for col in select.find_all(exp.Column):
            if col.find_ancestor(exp.Select) is select:
                owner = _owner(col, names)
                if owner:
                    facts["columns"].add((owner, col.name.lower()))
        roots = [select.args["where"].this] if select.args.get("where") is not None else []
        roots += [j.args["on"] for j in select.args.get("joins") or [] if j.args.get("on") is not None]
        for root in roots:
            for node in root.find_all(*_FILTER_NODES):
                if node.find_ancestor(exp.Select) is not select:
                    continue
                if isinstance(node, exp.EQ) and isinstance(node.this, exp.Column) and isinstance(node.expression, exp.Column):
                    lt, rt = _owner(node.this, names), _owner(node.expression, names)
                    if lt and rt and lt != rt:
                        facts["joins"].add(frozenset({f"{lt}.{node.this.name.lower()}", f"{rt}.{node.expression.name.lower()}"}))
                        continue
                for col in node.find_all(exp.Column):
                    owner = _owner(col, names)
                    if owner:
                        facts["filters"].add((owner, col.name.lower()))
    return facts


def _pair(pair: list[str]) -> frozenset[str]:
    return frozenset(p.lower() for p in pair)


def score_sql(checks: dict[str, Any], sql: str, dialect: str = "tsql") -> list[str]:
    """What is wrong with ``sql`` for these checks (an empty list means it passes)."""
    alternatives = checks.get("alternatives")
    if alternatives:  # the shared checks must pass, and so must at least one of the accepted routes
        shared = score_sql({k: v for k, v in checks.items() if k != "alternatives"}, sql, dialect)
        if shared:
            return shared
        tried = [score_sql(alt, sql, dialect) for alt in alternatives]
        if any(not problems for problems in tried):
            return []
        return ["uses none of the accepted routes: " + " | ".join("; ".join(problems) for problems in tried)]
    try:
        facts = sql_facts(sql, dialect)
    except Exception as exc:  # noqa: BLE001 - unreadable SQL is a failure, not a crash
        return [f"the SQL cannot be read ({type(exc).__name__})"]
    bad: list[str] = []
    for table in checks.get("tables", []):
        if table.lower() not in facts["tables"]:
            bad.append(f"does not use table {table}")
    for table in checks.get("not_tables", []):
        if table.lower() in facts["tables"]:
            bad.append(f"uses table {table}, which is the wrong one for this question")
    for pair in checks.get("joins", []):
        if _pair(pair) not in facts["joins"]:
            bad.append(f"missing join {pair[0]} = {pair[1]}")
    for pair in checks.get("not_joins", []):
        if _pair(pair) in facts["joins"]:
            bad.append(f"uses the unapproved join {pair[0]} = {pair[1]}")
    for table, column in checks.get("filters", []):
        if (table.lower(), column.lower()) not in facts["filters"]:
            bad.append(f"does not filter {table}.{column}")
    any_of = checks.get("filters_any", [])
    if any_of and not any((t.lower(), c.lower()) in facts["filters"] for t, c in any_of):
        bad.append("does not filter on any of " + ", ".join(f"{t}.{c}" for t, c in any_of))
    for table, column in checks.get("not_filters", []):
        if (table.lower(), column.lower()) in facts["filters"]:
            bad.append(f"filters {table}.{column}, which the question did not ask for")
    return bad


def score_response(case: dict[str, Any], response: dict[str, Any]) -> list[str]:
    """Score one answer: ``{"kind": "sql", "sql": ...}`` or ``{"kind": "ask", "text": ...}``."""
    kind = response.get("kind")
    if case.get("expect", "sql") == "ask":
        if kind != "ask":
            return ["should have asked for " + " and ".join(case.get("ask_for", ["the missing detail"])) + " instead of running SQL"]
        text = str(response.get("text", "")).lower()
        return [f"the question back does not mention {term!r}" for term in case.get("ask_for", []) if term.lower() not in text]
    if kind != "sql":
        return ["expected SQL for this question"]
    return score_sql(case.get("checks", {}), str(response.get("sql", "")))


def validate_against_schema(sql: str, schema: dict[str, Any], dialect: str = "tsql") -> list[str]:
    """Check that ``sql`` uses only tables and columns in the saved schema and joins only on approved pairs."""
    tables: dict[str, list[str]] = schema["tables"]
    approved = {frozenset(p) for p in schema["approved_joins"]}
    facts = sql_facts(sql, dialect)
    bad = [f"unknown table {t}" for t in sorted(facts["tables"] - set(tables))]
    bad += [f"unknown column {t}.{c}" for t, c in sorted(facts["columns"]) if t in tables and c not in tables[t]]
    bad += [f"join {' = '.join(sorted(j))} is not an approved join" for j in sorted(facts["joins"], key=sorted) if j not in approved]
    return bad


def summarize(verdicts: dict[str, str]) -> dict[str, Any]:
    """Accuracy from ``{case id: correct | partial | wrong}``: strict (correct only) and with half credit for partial."""
    total = len(verdicts)
    correct = sum(v == "correct" for v in verdicts.values())
    partial = sum(v == "partial" for v in verdicts.values())
    return {
        "total": total,
        "correct": correct,
        "partial": partial,
        "wrong": total - correct - partial,
        "strict_accuracy": round(100 * correct / total, 1) if total else 0.0,
        "half_credit_accuracy": round(100 * (correct + 0.5 * partial) / total, 1) if total else 0.0,
    }
