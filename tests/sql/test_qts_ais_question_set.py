"""The 17 questions Antarkosh was tested with on 14 Dec 2026, kept as a regression set (no database or model needed).

The set records, for each question, the SQL generated that day with a reviewed verdict, a reference SQL, and what a correct answer must
use. These tests keep the set itself trustworthy (the reference SQL is checked against the saved schema and approved joins), pin the
14 Dec accuracy (4 of 17), and tie the "ask instead of guessing" step to the questions it was written for.
"""

from __future__ import annotations

import json
from types import SimpleNamespace
from typing import Any

import pytest

import src.sql.clarify as cl
from tests.golden import question_set_scorer as qs
from tests.golden import run_question_set as runner

DATA = qs.load_set()
CASES = DATA["cases"]
BY_ID = {c["id"]: c for c in CASES}
# The two policy rows the "ask" questions depend on, as they stand in the QTS policy script.
SUPPLIER_ROW = {
    "terms": ["supplier"],
    "tables": ["gen_supplier_master", "gen_supplier_codes"],
    "mixes": ["country", "quantity"],
    "meaning": (
        "Ambiguous word. gen_supplier_master holds suppliers (corp_id, name, country); gen_supplier_codes holds supplier codes used by "
        "quantity data. Ask which one is meant when a question mixes country with quantity."
    ),
}
GLOSSARY = [
    {"terms": ["QN"], "tables": ["sqts_main_lear"]},
    {"terms": ["supplier code"], "tables": ["gen_supplier_codes"]},
]


# ------------------------------------------------------------------------------------------------ the set itself


def test_the_set_holds_the_17_questions_in_order() -> None:
    assert [c["id"] for c in CASES] == [f"Q{i}" for i in range(1, 18)]
    for c in CASES:
        assert c["question"].strip() and c["baseline_sql"].strip() and c["reference_sql"].strip()
        assert c["verdict"] in {"correct", "partial", "wrong"} and c["expect"] in {"sql", "ask"}
        if c["expect"] == "ask":
            assert c["ask_for"] and c["filled_question"]


@pytest.mark.parametrize("case", CASES, ids=lambda c: c["id"])
def test_every_reference_sql_meets_its_own_checks_and_the_schema(case: dict[str, Any]) -> None:
    assert qs.score_sql(case["checks"], case["reference_sql"]) == []
    # Only real tables and columns, and every join is one the policy or a foreign key approves.
    assert qs.validate_against_schema(case["reference_sql"], DATA["schema_subset"]) == []


def test_the_unapproved_joins_in_the_14_dec_sql_are_caught() -> None:
    unapproved = {
        c["id"] for c in CASES
        if any("not an approved join" in p for p in qs.validate_against_schema(c["baseline_sql"], DATA["schema_subset"]))
    }
    assert {"Q6", "Q11", "Q13", "Q14"} <= unapproved
    assert not unapproved & {"Q1", "Q3", "Q4", "Q8"}  # the answers that were right use only approved joins


# ------------------------------------------------------------------------------------------------ the 14 Dec accuracy


def test_the_14_dec_answers_score_4_of_17() -> None:
    answers = {c["id"]: {"kind": "sql", "sql": c["baseline_sql"]} for c in CASES}
    problems = runner.run_offline(DATA, answers)
    assert sorted(cid for cid, bad in problems.items() if not bad) == ["Q1", "Q3", "Q4", "Q8"]
    # The scorer agrees with the reviewed verdicts: a case passes exactly when it was judged correct.
    assert {cid for cid, bad in problems.items() if not bad} == {c["id"] for c in CASES if c["verdict"] == "correct"}


def test_the_accuracy_figures() -> None:
    summary = qs.summarize({c["id"]: c["verdict"] for c in CASES})
    assert (summary["correct"], summary["partial"], summary["wrong"]) == (4, 3, 10)
    assert summary["strict_accuracy"] == 23.5 and summary["half_credit_accuracy"] == 32.4


def test_the_reference_answers_pass_when_the_values_are_given() -> None:
    answers = {c["id"]: {"kind": "sql", "sql": c["reference_sql"]} for c in CASES}
    assert all(not bad for bad in runner.run_offline(DATA, answers, filled=True).values())
    # ...and an answer that skips the open value is told to ask, not scored as SQL.
    assert runner.run_offline(DATA, {"Q12": {"kind": "sql", "sql": BY_ID["Q12"]["reference_sql"]}})["Q12"] == [
        "should have asked for date range instead of running SQL"
    ]


def test_a_missing_answer_is_a_problem_and_plain_text_means_sql() -> None:
    out = runner.run_offline(DATA, {"Q1": BY_ID["Q1"]["baseline_sql"]})
    assert out["Q1"] == [] and out["Q2"] == ["no answer was given"]


# ------------------------------------------------------------------------------------------------ asking instead of guessing


@pytest.mark.parametrize("cid", [c["id"] for c in CASES if c["expect"] == "ask"])
def test_a_reply_that_asks_for_the_open_value_passes_and_one_that_does_not_fails(cid: str) -> None:
    case = BY_ID[cid]
    good = {"kind": "ask", "text": "I need " + " and ".join(case["ask_for"]) + ". Which one do you mean?"}
    assert qs.score_response(case, good) == []
    assert qs.score_response(case, {"kind": "ask", "text": "Could you say more?"})  # does not name what is missing
    assert qs.score_response(case, {"kind": "sql", "sql": case["reference_sql"]})  # guessing the value is wrong


def test_the_clarify_step_asks_about_exactly_the_questions_the_set_expects_it_to() -> None:
    for case in CASES:
        missing = cl.missing_value_prompts(case["question"], GLOSSARY)
        ambiguous = cl.ambiguous_term_prompts(case["question"], [SUPPLIER_ROW], GLOSSARY)
        asked = bool(missing or ambiguous)
        assert asked is (case["expect"] == "ask"), (case["id"], missing, ambiguous)
        if asked:
            message = cl.build_message(ambiguous, missing).lower()
            assert all(term.lower() in message for term in case["ask_for"]), (case["id"], message)
        # With the values given, nothing is left to ask about.
        if case["expect"] == "ask":
            filled = case["filled_question"]
            assert cl.missing_value_prompts(filled, GLOSSARY) == [], filled


# ------------------------------------------------------------------------------------------------ running the pipeline


class _FakePipeline:
    def __init__(self, results: dict[str, Any]) -> None:
        self.results = results
        self.calls: list[tuple[str, str, str]] = []

    async def query(self, question: str, mode: str = "auto", db_id: str | None = None, **_: Any) -> Any:
        self.calls.append((question, mode, str(db_id)))
        return self.results.get(question, SimpleNamespace(answer="", model_used="x"))


@pytest.mark.asyncio
async def test_the_live_runner_asks_every_question_and_reads_sql_or_a_question_back() -> None:
    results = {
        BY_ID["Q1"]["question"]: SimpleNamespace(answer=f"Here are the records.\n\nSQL Query Executed: `{BY_ID['Q1']['baseline_sql']}`\n\n| a |", model_used="m"),
        BY_ID["Q12"]["question"]: SimpleNamespace(answer="To answer this I need date range.", model_used="clarification"),
    }
    pipeline = _FakePipeline(results)
    answers = await runner.run_live(DATA, "qts_ais", pipeline)
    assert len(pipeline.calls) == 17 and all(call[1:] == ("sql", "qts_ais") for call in pipeline.calls)
    assert answers["Q1"] == {"kind": "sql", "sql": BY_ID["Q1"]["baseline_sql"]}
    assert answers["Q12"]["kind"] == "ask" and answers["Q2"]["kind"] == "none"
    problems = runner.run_offline(DATA, answers)
    assert problems["Q1"] == [] and problems["Q12"] == [] and problems["Q2"]


def test_the_command_line_scores_the_recorded_run(capsys: pytest.CaptureFixture[str]) -> None:
    assert runner.main(["--baseline"]) == 0
    out = capsys.readouterr().out
    assert "4 of 17 passed: 23.5%" in out and "  Q1  PASS" in out and "  Q2  FAIL" in out


def test_the_command_line_scores_saved_answers(tmp_path, capsys: pytest.CaptureFixture[str]) -> None:
    saved = tmp_path / "answers.json"
    saved.write_text(json.dumps({c["id"]: c["reference_sql"] for c in CASES if c["expect"] == "sql"}), encoding="utf-8")
    assert runner.main(["--answers", str(saved)]) == 0
    assert "11 of 17 passed" in capsys.readouterr().out  # the 11 SQL questions pass; the 6 "ask" ones have no answer


# ------------------------------------------------------------------------------------------------ more than one accepted route


def test_q7_accepts_the_pr_plants_link_table_and_the_supplier_code_route_but_not_a_guess() -> None:
    checks = BY_ID["Q7"]["checks"]
    via_link_table = (
        "SELECT pm.pr_number, gpm.PRNAME FROM dbo.pr_main AS pm LEFT JOIN dbo.pr_main_plants AS pmp ON pmp.pr_number = pm.pr_number "
        "LEFT JOIN dbo.gen_plant_master AS gpm ON gpm.PRINBR = pmp.prinbr WHERE pm.record_deleted = 'N'"
    )
    via_supplier_codes = (
        "SELECT pm.pr_number, p.PRNAME FROM pr_main pm LEFT JOIN qm_logic_records lr ON lr.logic_record_id = pm.logic_record_id "
        "LEFT JOIN gen_supplier_codes sc ON sc.supplier_code_id = lr.supplier_code_id LEFT JOIN gen_plant_master p ON p.PRINBR = sc.prinbr"
    )
    guessed = "SELECT pm.pr_number, p.PRNAME FROM pr_main pm JOIN gen_plant_master p ON p.PRINBR = pm.prinbr"
    assert qs.score_sql(checks, via_link_table) == [] and qs.score_sql(checks, via_supplier_codes) == []
    assert qs.score_sql(checks, guessed)[0].startswith("uses none of the accepted routes")
    # The shared checks still apply to every route.
    invented_status = via_link_table.replace("WHERE pm.record_deleted = 'N'", "WHERE gpm.active = 'A'")
    assert qs.score_sql(checks, invented_status) == ["filters gen_plant_master.active, which the question did not ask for"]
