"""Assume and say so: a safe reading instead of a question back, and a plain statement of what was assumed.

General rules only: the tables and words below are invented. With the flag off, nothing changes.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock

import pytest

import src.sql.assume as am
import src.sql.clarify as cl
from src.models.schemas import QueryResult, TokenUsage
from src.pipeline.query import QueryPipeline, _last_turn_was_clarification
from src.rag.retrieval import _database_result_sentence
from src.sql.pipeline import SQLRetriever
from tests.sql.test_sql_retrieval import _router_returning, live_db  # noqa: F401  (shared fixtures)

DB = "assume_db"
MEANING = (
    "Ambiguous word. vendors holds vendors (id, name, country); vendor_codes holds vendor codes used by quantity data. "
    "Ask which one is meant when a question mixes country with quantity."
)
VENDOR_ROW = {"terms": ["vendor"], "tables": ["vendors", "vendor_codes"], "meaning": MEANING, "mixes": ["country", "quantity"]}
CODE_ROW = {"terms": ["vendor code"], "tables": ["vendor_codes"], "meaning": "m", "evidence": "e", "source": "s"}
MIXED = "top 10 vendors from India by total quantity"


@pytest.fixture(autouse=True)
def _clean() -> None:
    am.activate(None)
    am._LABEL_CACHE.clear()


def _flags(monkeypatch: pytest.MonkeyPatch, *, assume: bool, clarify: bool = False) -> None:
    on = {am.FLAG: assume, cl.FLAG: clarify}
    monkeypatch.setattr("src.utils.feature_flags.is_db_feature_enabled", lambda name, db_id: on.get(name, False))
    monkeypatch.setattr(cl, "load_policy_glossary", lambda db: [CODE_ROW])
    monkeypatch.setattr(cl, "load_policy_ambiguous_terms", lambda db: [VENDOR_ROW])
    monkeypatch.setattr(am, "load_policy_glossary", lambda db: [CODE_ROW])
    monkeypatch.setattr(am, "load_policy_ambiguous_terms", lambda db: [VENDOR_ROW])


def test_the_flag_is_registered_and_starts_off() -> None:
    from src.utils.feature_flags import DB_FEATURE_FLAGS, OFF_BY_DEFAULT_FLAGS

    assert am.FLAG in DB_FEATURE_FLAGS and am.FLAG in OFF_BY_DEFAULT_FLAGS


# ------------------------------------------------------------------------------------------------ the decision


def test_off_it_is_exactly_the_old_clarification(monkeypatch: pytest.MonkeyPatch) -> None:
    _flags(monkeypatch, assume=False, clarify=True)
    decision = am.decide("top vendors from a selected country by quantity", DB)
    assert decision.plan is None and decision.ask == cl.clarification_for("top vendors from a selected country by quantity", DB)
    assert decision.ask and "Which one do you mean?" in decision.ask
    _flags(monkeypatch, assume=False, clarify=False)
    assert am.decide(MIXED, DB) == am.Decision()


def test_an_ambiguous_word_is_assumed_not_asked(monkeypatch: pytest.MonkeyPatch) -> None:
    _flags(monkeypatch, assume=True, clarify=True)
    decision = am.decide(MIXED, DB)
    assert decision.ask is None and decision.plan is not None
    assert len(decision.plan.hints) == 1 and 'The word "vendor"' in decision.plan.hints[0]
    assert "vendor codes used by quantity data" in decision.plan.hints[0] and "approved joins" in decision.plan.hints[0]
    assert "Ask which" not in decision.plan.hints[0] and "closest approved route" in decision.plan.hints[0]


def test_an_open_date_is_included_not_asked(monkeypatch: pytest.MonkeyPatch) -> None:
    _flags(monkeypatch, assume=True, clarify=True)
    decision = am.decide("total quantity by vendor code for a selected date range", DB)
    assert decision.ask is None and decision.plan.open_values == ("date range",)
    assert "include all dates and aggregate across them" in decision.plan.hints[0] and "Do not invent a value" in decision.plan.hints[0]


def test_a_value_with_no_safe_default_is_still_asked_in_plain_words(monkeypatch: pytest.MonkeyPatch) -> None:
    _flags(monkeypatch, assume=True, clarify=True)
    decision = am.decide("quantity by vendor code for a selected country and a selected date range", DB)
    assert decision.plan is None
    assert decision.ask == "To answer this I need country. Please send it and I will run the question."  # the date is assumed, not asked
    assert "vendors" not in decision.ask and "vendor_codes" not in decision.ask  # no table names reach the user


def test_without_the_ask_flag_an_undefaultable_value_is_not_asked(monkeypatch: pytest.MonkeyPatch) -> None:
    _flags(monkeypatch, assume=True, clarify=False)
    assert am.decide("quantity by vendor code for a selected country", DB).ask is None


def test_nothing_to_decide_gives_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    _flags(monkeypatch, assume=True, clarify=True)
    assert am.decide("list all notices", DB) == am.Decision()
    assert am.decide("", DB) == am.Decision()


def test_any_error_means_the_question_goes_on(monkeypatch: pytest.MonkeyPatch) -> None:
    _flags(monkeypatch, assume=True, clarify=True)

    def boom(db: str) -> list[dict[str, Any]]:
        raise RuntimeError("unreadable")

    monkeypatch.setattr(am, "load_policy_glossary", boom)
    assert am.decide(MIXED, DB) == am.Decision()


def test_the_prompt_section_exists_only_while_a_plan_is_active(monkeypatch: pytest.MonkeyPatch) -> None:
    assert am.hint_block() == ""
    _flags(monkeypatch, assume=True)
    am.activate(am.decide(MIXED, DB).plan)
    assert am.hint_block().startswith("\n\nDecisions made before writing the query")
    am.activate(None)
    assert am.hint_block() == ""


# ------------------------------------------------------------------------------------------------ what the SQL really did


def _plan(*, open_values: tuple[str, ...] = (), ambiguous: bool = False, question: str = MIXED) -> am.AssumptionPlan:
    return am.AssumptionPlan(question=question, hints=("x",), open_values=open_values, ambiguous=((VENDOR_ROW, "vendor"),) if ambiguous else ())


def notes(sql: str) -> list[str]:
    return am.assumption_notes(sql, "tsql", DB)


def test_the_note_says_which_meaning_the_sql_used(monkeypatch: pytest.MonkeyPatch) -> None:
    am.activate(_plan(ambiguous=True))
    monkeypatch.setattr(am, "_country_holders", lambda db, tables: [])
    assert notes("SELECT v.id FROM vendors v WHERE v.country = 'IND'") == ["\u201cvendor\u201d was read as vendors."]
    assert notes("SELECT c.code FROM vendor_codes c") == ["\u201cvendor\u201d was read as vendor codes."]
    assert notes("SELECT n.id FROM notices n") == []  # neither meaning used: nothing is claimed
    assert notes("SELECT v.id FROM vendors v JOIN vendor_codes c ON c.id = v.id") == []  # both used: nothing is claimed


def test_the_closest_supported_answer_is_labelled(monkeypatch: pytest.MonkeyPatch) -> None:
    am.activate(_plan(ambiguous=True))
    monkeypatch.setattr(am, "_country_holders", lambda db, tables: ["vendors"])
    got = notes("SELECT c.code, SUM(q.n) FROM vendor_codes c JOIN sites s ON s.id = c.site WHERE s.country_name = 'IND' GROUP BY c.code")
    assert got == [
        "\u201cvendor\u201d was read as vendor codes.",
        "The country on vendors is not linked to this data, so the country used is the one on sites.",
    ]
    # The country is on the meaning the policy describes: nothing to flag.
    assert notes("SELECT v.id FROM vendors v WHERE v.country = 'IND'") == ["\u201cvendor\u201d was read as vendors."]
    # No country named in the question: nothing to flag.
    am.activate(_plan(ambiguous=True, question="vendor codes by quantity"))
    assert all("country" not in n for n in notes("SELECT c.code FROM vendor_codes c JOIN sites s ON s.id = c.site WHERE s.country_name = 'IND'"))


def test_a_single_period_is_kept_in_the_output_and_a_range_is_totalled(monkeypatch: pytest.MonkeyPatch) -> None:
    _flags(monkeypatch, assume=True, clarify=True)
    year = am.decide("monthly totals by vendor code for a selected year", DB).plan
    assert year.open_values == ("year",) and "include all years and keep the year in the output and the grouping" in year.hints[0]
    am.activate(year)
    assert notes("SELECT c.code, c.report_year, SUM(c.n) FROM vendor_codes c GROUP BY c.code, c.report_year") == ["No year was given, so all years are included."]


def test_an_open_value_is_said_to_be_included_unless_the_sql_filters_it() -> None:
    am.activate(_plan(open_values=("date range",)))
    assert notes("SELECT c.code, SUM(q.n) FROM vendor_codes c JOIN q ON q.id = c.id GROUP BY c.code") == [
        "No date range was given, so all dates are included."
    ]
    # A join between date columns is not a filter.
    assert notes("SELECT a.x FROM a JOIN b ON a.report_date = b.report_date") == ["No date range was given, so all dates are included."]
    # The SQL limited the date anyway: the note says so instead of claiming otherwise.
    assert notes("SELECT a.x FROM a WHERE a.report_date >= '2025-01-01'") == [
        "No date range was given, but the query filters on report date. Say which date range you want if that is not right."
    ]
    assert "filters on report date" in notes("SELECT a.x FROM a JOIN b ON b.id = a.id AND b.report_date >= '2025-01-01'")[0]


def test_no_plan_unreadable_sql_or_an_error_gives_no_note(monkeypatch: pytest.MonkeyPatch) -> None:
    assert notes("SELECT 1 FROM vendors") == []  # no plan
    am.activate(_plan(open_values=("date range",)))
    assert notes("this is not sql ((") == []


# ------------------------------------------------------------------------------------------------ plain names


def test_a_table_name_becomes_words_and_a_names_file_can_override_it(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    assert am.humanize("gen_supplier_codes") == "supplier codes"
    assert am.humanize("vendors") == "vendors" and am.humanize("qm_official_received_qty") == "official received qty"
    assert am.humanize("sqts_main_lear") == "main lear"
    path = tmp_path / "business_names.json"
    path.write_text(json.dumps({"tables": {"Gen_Supplier_Master": "supplier (company records)"}, "columns": {"gen_plant_master.country_name": "plant country"}}))
    from src.sql.knowledge import loaders

    real = loaders.get_database_knowledge_path
    monkeypatch.setattr(loaders, "get_database_knowledge_path", lambda db_id, rel=None: path if rel == "semantics/business_names.json" else real(db_id, rel))
    assert am.table_label(DB, "gen_supplier_master") == "supplier (company records)"
    assert am.table_label(DB, "gen_supplier_codes") == "supplier codes"  # not listed: from the name
    assert am.column_label(DB, "gen_plant_master", "country_name") == "plant country"
    path.write_text("not json")
    am._LABEL_CACHE.clear()
    assert am.table_label(DB, "gen_supplier_master") == "supplier master"  # unreadable file: names from the table name


# ------------------------------------------------------------------------------------------------ what the user reads


def test_the_answer_starts_with_the_assumptions_only_when_there_are_some() -> None:
    plain = {"row_count": 3, "rows": [{}] * 3}
    assert _database_result_sentence(plain) == "Found 3 matching live records."
    said = {**plain, "assumptions": ["No date range was given, so all dates are included.", "\u201cvendor\u201d was read as vendors."]}
    assert _database_result_sentence(said) == (
        "Assumptions: No date range was given, so all dates are included. \u201cvendor\u201d was read as vendors.\n\nFound 3 matching live records."
    )
    assert _database_result_sentence({"row_count": 0, "assumptions": ["x."]}) == "Assumptions: x.\n\nNo matching live records were found."
    assert _database_result_sentence({**plain, "assumptions": []}) == "Found 3 matching live records."


@pytest.mark.asyncio
async def test_the_payload_carries_the_notes_only_for_a_question_answered_on_an_assumption(live_db) -> None:  # noqa: F811
    retriever = SQLRetriever(_router_returning("SELECT id, name FROM customers ORDER BY id"))
    plain = (await retriever.retrieve("customers"))[0].chunk.metadata["sql_payload"]
    assert "assumptions" not in plain

    am.activate(am.AssumptionPlan(question="customers for a selected date range", hints=("x",), open_values=("date range",)))
    said = (await SQLRetriever(_router_returning("SELECT id, name FROM customers ORDER BY id")).retrieve("customers"))[0].chunk.metadata["sql_payload"]
    assert said["assumptions"] == ["No date range was given, so all dates are included."]  # not served from the earlier cached answer
    assert {k: v for k, v in said.items() if k != "assumptions"} == plain  # everything else is unchanged
    # ...and the answer written without the assumption is not served in its place either.
    am.activate(None)
    again = (await SQLRetriever(_router_returning("SELECT id, name FROM customers ORDER BY id")).retrieve("customers"))[0].chunk.metadata["sql_payload"]
    assert "assumptions" not in again


def test_the_cache_label_is_empty_without_a_plan_and_differs_between_plans() -> None:
    assert am.plan_signature() == ""
    am.activate(am.AssumptionPlan(question="q", hints=("a",)))
    first = am.plan_signature()
    am.activate(am.AssumptionPlan(question="q", hints=("b",)))
    assert first and am.plan_signature() and first != am.plan_signature()
    am.activate(am.AssumptionPlan(question="q"))  # no hints: nothing decided
    assert am.plan_signature() == ""


def test_the_prompt_builder_adds_the_decisions_only_while_a_plan_is_active() -> None:
    from src.sql.prompt_builder import build_sql_prompt

    class _D:
        name = "SQLite"
        date_functions = ""

    schema = "CREATE TABLE customers (id INT, name TEXT);"
    base = build_sql_prompt("list customers", schema, _D(), db_id="assume_db_none")
    assert "Decisions made before writing the query" not in base
    am.activate(am.AssumptionPlan(question="q", hints=("Include every date range.",), open_values=("date range",)))
    withplan = build_sql_prompt("list customers", schema, _D(), db_id="assume_db_none")
    assert "Decisions made before writing the query (follow them):\n- Include every date range." in withplan
    assert withplan.replace(am.hint_block(), "") == base


# ------------------------------------------------------------------------------------------------ the pipeline


@pytest.fixture
def pipeline() -> QueryPipeline:
    router = AsyncMock()
    router.last_used = "mock/model"
    router.usage = TokenUsage(input_tokens=1, output_tokens=1, calls=1, provider="mock", model="model")
    embeddings = AsyncMock()
    embeddings.embed_query = AsyncMock(return_value=([0.1] * 384, None))
    store = AsyncMock()
    store.search_hybrid = AsyncMock(return_value=[])
    p = QueryPipeline(router=router, vector_store=store, embedding_service=embeddings)
    p._sql_retriever.retrieve = AsyncMock(return_value=[])
    return p


def _turn(role: str, content: str, model: str | None = None) -> dict[str, Any]:
    return {"role": role, "content": content, **({"modelUsed": model} if model else {})}


def test_the_latest_assistant_turn_decides_whether_a_reply_answers_a_question_back() -> None:
    ask = [_turn("user", "q"), _turn("assistant", "I need country", "clarification"), _turn("user", "Germany")]
    assert _last_turn_was_clarification(ask) is True
    assert _last_turn_was_clarification([_turn("user", "q"), _turn("assistant", "answer", "sql/direct"), _turn("user", "next")]) is False
    assert _last_turn_was_clarification([{"role": "assistant", "kind": "ingestion", "modelUsed": "clarification"}]) is False
    assert _last_turn_was_clarification([]) is False and _last_turn_was_clarification(None) is False


@pytest.mark.asyncio
async def test_a_long_reply_to_a_question_back_is_joined_to_the_question(pipeline: QueryPipeline, monkeypatch: pytest.MonkeyPatch) -> None:
    _flags(monkeypatch, assume=False, clarify=False)
    seen: list[str] = []

    async def merged(question: str, history: Any, router: Any) -> str:
        seen.append(question)
        return "Show produced quantity by vendor code from 1 January 2025 to 31 December 2025"

    monkeypatch.setattr("src.pipeline.query._contextualize_query", merged)
    history = [
        _turn("user", "Show produced quantity by vendor code for a selected date range."),
        _turn("assistant", "To answer this I need date range.", "clarification"),
    ]
    await pipeline.query("1 January 2025 to 31 December 2025", history=history, mode="sql")
    assert seen == ["1 January 2025 to 31 December 2025"]  # seven words, no follow-up wording: joined because it answers a question back
    pipeline._sql_retriever.retrieve.assert_called_once()
    assert pipeline._sql_retriever.retrieve.call_args.args[0].startswith("Show produced quantity by vendor code from 1 January 2025")

    seen.clear()
    pipeline._sql_retriever.retrieve.reset_mock()
    other = [_turn("user", "Show produced quantity"), _turn("assistant", "Found 3 matching live records.", "sql/direct")]
    await pipeline.query("1 January 2025 to 31 December 2025", history=other, mode="sql")
    assert seen == []  # not a question back and no follow-up wording: left alone, exactly as before


@pytest.mark.asyncio
async def test_an_open_value_is_judged_on_the_users_words_not_on_a_rewrite(pipeline: QueryPipeline, monkeypatch: pytest.MonkeyPatch) -> None:
    _flags(monkeypatch, assume=True, clarify=True)

    async def filled_from_history(question: str, history: Any, router: Any) -> str:
        return "top vendors from India by quantity"  # an earlier turn about India filled the gap

    monkeypatch.setattr("src.pipeline.query._contextualize_query", filled_from_history)
    history = [_turn("user", "list vendors from india"), _turn("assistant", "Found 5 matching live records.", "sql/direct")]
    result = await pipeline.query("top vendors from a selected country by quantity and show their size that is live", history=history, mode="sql")
    assert isinstance(result, QueryResult) and result.model_used == "clarification" and "I need country" in result.answer
    pipeline._sql_retriever.retrieve.assert_not_called()


@pytest.mark.asyncio
async def test_the_plan_is_active_while_the_sql_is_written_and_both_paths_agree(pipeline: QueryPipeline, monkeypatch: pytest.MonkeyPatch) -> None:
    _flags(monkeypatch, assume=True, clarify=True)
    plans: list[Any] = []

    async def retrieve(*a: Any, **k: Any) -> list[Any]:
        plans.append(am.ACTIVE_PLAN.get())
        return []

    pipeline._sql_retriever.retrieve = AsyncMock(side_effect=retrieve)
    result = await pipeline.query("total quantity by vendor code for a selected date range", mode="sql")
    assert result.model_used != "clarification"
    chunks = [c async for c in pipeline.query_stream("total quantity by vendor code for a selected date range", mode="sql")]
    assert chunks and len(plans) == 2
    assert all(p is not None and p.open_values == ("date range",) for p in plans)
    # A question with nothing to decide clears the plan of the one before it.
    await pipeline.query("list all notices", mode="sql")
    assert plans[-1] is None


def test_non_date_columns_with_date_substrings_do_not_trigger_a_filter_note() -> None:
    am.activate(_plan(open_values=("date range",)))
    for col in ("updated_at", "updated_id", "validated", "candidate_id"):
        assert notes(f"SELECT a.x FROM a WHERE a.{col} = 'Y'") == ["No date range was given, so all dates are included."]
    assert "filters on start date" in notes("SELECT a.x FROM a WHERE a.StartDate >= '2025-01-01'")[0]


@pytest.mark.asyncio
async def test_sql_mode_and_streaming_still_show_the_assumptions_in_the_answer(pipeline: QueryPipeline) -> None:
    from src.models.schemas import Chunk, ChunkType, DocumentType, RetrievedChunk

    note = "No date range was given, so all dates are included."
    chunk = Chunk(
        chunk_id="live_sql_001",
        document_id="live_db",
        chunk_type=ChunkType.SQL_RESULT,
        content="SQL Query Executed: `SELECT id FROM vendors`\n\n| id |\n| --- |\n| 1 |",
        document_type=DocumentType.GENERAL,
        source_file="live_database",
        metadata={"sql_payload": {"query": "SELECT id FROM vendors", "columns": ["id"], "rows": [{"id": 1}], "row_count": 1, "assumptions": [note]}},
    )
    pipeline._sql_retriever.retrieve = AsyncMock(return_value=[RetrievedChunk(chunk=chunk, score=1.0, retrieval_method="text-to-sql")])

    res = await pipeline.query("list vendors", mode="sql")
    assert res.answer.startswith(f"Assumptions: {note}\n\n")
    assert "SQL Query Executed:" in res.answer

    streamed = [c async for c in pipeline.query_stream("list vendors", mode="sql")]
    final = [c for c in streamed if isinstance(c, QueryResult)][0]
    text = "".join(c for c in streamed if isinstance(c, str))
    assert final.answer.startswith(f"Assumptions: {note}\n\n")
    assert text == final.answer

