"""Run or score a saved question set and print an accuracy figure.

Three ways to use it (the set is ``qts_ais_question_set.json`` unless ``--set`` says otherwise):

    python -m tests.golden.run_question_set --baseline
        score the answers recorded in the set (the 14 Dec 2026 test run): strict accuracy 23.5%.

    python -m tests.golden.run_question_set --answers answers.json [--filled]
        score answers you saved. ``answers.json`` maps a case id to the SQL as text, or to
        {"kind": "sql", "sql": "..."} / {"kind": "ask", "text": "..."}. ``--filled`` scores the version of each
        question that already gives its values, against the reference checks.

    python -m tests.golden.run_question_set --live --db qts_ais [--filled]
        ask the running pipeline each question (needs the database and model keys) and score what comes back.

A case passes when its answer has nothing wrong; the figure printed is passes over cases. Nothing here is part of CI.

Origin: new (no previous file)
"""

from __future__ import annotations

import argparse
import asyncio
import json
import re
import sys
from pathlib import Path
from typing import Any

from tests.golden.question_set_scorer import (
    DEFAULT_SET,
    load_set,
    score_response,
    score_sql,
    summarize,
)

_SQL_IN_ANSWER = re.compile(r"SQL Query Executed: `(.+?)`", re.DOTALL)


def response_from_result(result: Any) -> dict[str, Any]:
    """Turn a pipeline result into ``{"kind": "sql" | "ask" | "none", ...}``."""
    answer = str(getattr(result, "answer", "") or "")
    if getattr(result, "model_used", None) == "clarification":
        return {"kind": "ask", "text": answer}
    match = _SQL_IN_ANSWER.search(answer)
    return {"kind": "sql", "sql": match.group(1)} if match else {"kind": "none", "text": answer}


def _as_response(raw: Any) -> dict[str, Any]:
    if isinstance(raw, str):
        return {"kind": "sql", "sql": raw}
    return dict(raw)


def score_filled(case: dict[str, Any], response: dict[str, Any]) -> list[str]:
    """Score an answer to the question with its values given: it must be SQL that meets the case's checks."""
    if response.get("kind") != "sql":
        return ["expected SQL for the question with its values given"]
    return score_sql(case.get("checks", {}), str(response.get("sql", "")))


def run_offline(data: dict[str, Any], answers: dict[str, Any], *, filled: bool = False) -> dict[str, list[str]]:
    """``{case id: problems}`` for every case that has an answer (a missing answer is a problem)."""
    results: dict[str, list[str]] = {}
    for case in data["cases"]:
        raw = answers.get(case["id"])
        if raw is None:
            results[case["id"]] = ["no answer was given"]
            continue
        response = _as_response(raw)
        results[case["id"]] = score_filled(case, response) if filled else score_response(case, response)
    return results


async def run_live(data: dict[str, Any], db_id: str, pipeline: Any, *, filled: bool = False) -> dict[str, dict[str, Any]]:
    """Ask the pipeline every question; ``{case id: response}``."""
    answers: dict[str, dict[str, Any]] = {}
    for case in data["cases"]:
        question = case["filled_question"] if filled and case.get("filled_question") else case["question"]
        result = await pipeline.query(question, mode="sql", db_id=db_id)
        answers[case["id"]] = response_from_result(result)
    return answers


def report(data: dict[str, Any], problems: dict[str, list[str]]) -> dict[str, Any]:
    verdicts = {cid: ("wrong" if bad else "correct") for cid, bad in problems.items()}
    for case in data["cases"]:
        bad = problems.get(case["id"], [])
        print(f"{case['id']:>4}  {'PASS' if not bad else 'FAIL'}  {case['question'][:70]}")
        for line in bad:
            print(f"        - {line}")
    summary = summarize(verdicts)
    print(f"\n{summary['correct']} of {summary['total']} passed: {summary['strict_accuracy']}%")
    return summary


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--set", type=Path, default=DEFAULT_SET, help="the question set JSON")
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument("--baseline", action="store_true", help="score the answers recorded in the set")
    group.add_argument("--answers", type=Path, help="JSON file of saved answers")
    group.add_argument("--live", action="store_true", help="ask the running pipeline")
    parser.add_argument("--db", default=None, help="database id for --live (default: the set's database)")
    parser.add_argument("--filled", action="store_true", help="use the version of each question that gives its values")
    args = parser.parse_args(argv)
    data = load_set(args.set)

    if args.baseline:
        answers = {c["id"]: {"kind": "sql", "sql": c["baseline_sql"]} for c in data["cases"]}
    elif args.answers:
        answers = json.loads(args.answers.read_text(encoding="utf-8"))
    else:
        from src.pipeline.query import QueryPipeline

        db_id = args.db or data.get("database", "")
        answers = asyncio.run(run_live(data, db_id, QueryPipeline(db_id=db_id), filled=args.filled))
    report(data, run_offline(data, answers, filled=args.filled))
    return 0


if __name__ == "__main__":
    sys.exit(main())
