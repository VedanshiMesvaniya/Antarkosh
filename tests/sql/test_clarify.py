"""Ask instead of guessing: a value the question leaves open, or a word the policy owner says to ask about.

General rules only: the tables and words below are invented. The step is optional and additive: with the flag off, or with nothing to
ask, the question goes on exactly as before.
"""

from __future__ import annotations

import json
import logging
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock

import pytest

import src.sql.clarify as cl
import src.sql.semantics.policy_glossary as pg
from src.models.schemas import QueryResult, TokenUsage
from src.pipeline.query import QueryPipeline
from src.sql.mining.catalog_index import CatalogIndex
from src.sql.sa.routines import Routine
from src.sql.semantics.policy_mappings import extract_policy_ambiguous_terms

DB = "clarify_db"
CATALOG_DOC = {
    "default_schema": "dbo",
    "tables": [
        {"name": n, "qualified_name": f"dbo.{n}", "columns": [{"name": "id"}]}
        for n in ("vendors", "vendor_codes", "notices", "sites")
    ],
}
AMBIGUOUS_MEANING = (
    "Ambiguous word. vendors holds vendors (id, name, country); vendor_codes holds vendor codes used by quantity data. "
    "Ask which one is meant when a question mixes country with quantity."
)
VENDOR_ROW = {"terms": ["vendor"], "tables": ["vendors", "vendor_codes"], "meaning": AMBIGUOUS_MEANING, "mixes": ["country", "quantity"]}
CONFIRMED_ROWS = [
    {"terms": ["vendor code"], "tables": ["vendor_codes"], "meaning": "m", "evidence": "e", "source": "s"},
    {"terms": ["Notice"], "tables": ["notices"], "meaning": "m", "evidence": "e", "source": "s"},
]


@pytest.fixture(autouse=True)
def _clear_cache() -> None:
    pg._CACHE.clear()


# ------------------------------------------------------------------------------------------------ missing values


@pytest.mark.parametrize(
    ("question", "expected"),
    [
        ("show shipped weight for a selected date range", ["date range"]),
        ("top vendors from a selected country by number of notices", ["country"]),
        ("monthly totals for a selected year and data source", ["year", "data source"]),
        ("totals for a selected year and data source.", ["year", "data source"]),
        ("show the entries for a Notice, with costs", ["Notice"]),  # a glossary entity named without an identifier
        ("For a Notice show its entries", ["Notice"]),
        # A value is given: nothing to ask.
        ("top vendors from a selected country India by volume", []),  # a named country
        ("show weights for a selected date range in 2018", []),  # a date
        ("show weights for a selected date range from 2018-01-01 to 2018-03-31", []),
        ("totals for a selected data source = 'C'", []),  # a value written next to the placeholder
        ("totals for a selected data source: C", []),
        ("show the entries for Notice 12345", []),  # an identifier, not "a Notice"
        ("show the entries for any Notice", []),  # "any" means all of them
        ("top 10 vendors from India by volume", []),  # no placeholder at all
        ("show the selected_items column", []),  # an identifier, not a placeholder
        ("", []),
    ],
)
def test_only_an_explicit_placeholder_without_a_value_is_asked_about(question: str, expected: list[str]) -> None:
    assert cl.missing_value_prompts(question, CONFIRMED_ROWS) == expected


# ------------------------------------------------------------------------------------------------ ambiguous words


def _script(*rows: str) -> str:
    body = ",\n    ".join(rows)
    return (
        "CREATE VIEW dbo.policy_glossary AS\nSELECT m.term, m.meaning, m.maps_to, m.confidence, m.evidence\n"
        f"FROM (VALUES\n    {body}\n) AS m (term, meaning, maps_to, confidence, evidence)\nGO\n"
    )


def _parse(*rows: str) -> list[dict[str, Any]]:
    routine = Routine("dbo", "Policy_SP", "SCRIPT", "folder", _script(*rows), members=("policy_glossary",))
    return extract_policy_ambiguous_terms([routine], CatalogIndex.from_document(CATALOG_DOC))


GOOD = f"(N'vendor', N'{AMBIGUOUS_MEANING}', N'vendors; vendor_codes', N'CONFIRMED', N'tables')"


def test_only_an_ambiguous_word_with_a_stated_condition_is_kept() -> None:
    kept = _parse(GOOD)
    assert len(kept) == 1 and kept[0]["mixes"] == ["country", "quantity"] and kept[0]["tables"] == ["vendors", "vendor_codes"]
    for bad in (
        GOOD.replace("CONFIRMED", "INFERRED"),
        GOOD.replace("Ambiguous word. ", ""),  # not called ambiguous
        GOOD.replace("when a question mixes country with quantity", "sometimes"),  # no stated condition
        GOOD.replace("Ask which", "Decide which"),  # the owner does not say to ask
        GOOD.replace("N'vendors; vendor_codes'", "N'vendors'"),  # one table is not ambiguous
        GOOD.replace("N'vendors; vendor_codes'", "N'no_such_a; no_such_b'"),
    ):
        assert _parse(bad) == [], bad


@pytest.mark.parametrize(
    ("question", "asks"),
    [
        ("top 10 vendors from India by total volume quantity", True),  # the word, a country and a quantity
        ("top vendors from a selected country by defective quantities", True),
        ("list all vendors details from India", False),  # no quantity: the policy only says to ask when both are mixed
        ("total quantity by vendor", False),  # no country
        ("quantity by vendor code and country", False),  # "vendor code" is its own confirmed term
        ("show the notice quantity for India", False),  # the word is not used
    ],
)
def test_the_word_is_asked_about_only_when_the_policy_condition_holds(question: str, asks: bool) -> None:
    prompts = cl.ambiguous_term_prompts(question, [VENDOR_ROW], CONFIRMED_ROWS)
    assert bool(prompts) is asks
    if asks:
        assert 'can mean more than one thing' in prompts[0] and "vendor codes used by quantity data" in prompts[0]
        assert "Ask which one" not in prompts[0] and "Ambiguous word" not in prompts[0] and prompts[0].endswith("Which one do you mean?")


def test_the_reply_asks_about_words_first_then_lists_what_is_missing() -> None:
    assert cl.build_message([], ["country"]) == "To answer this I need country. Please send it and I will run the question."
    both = cl.build_message(["Which one do you mean?"], ["year", "data source", "notice"])
    assert both.startswith("Which one do you mean?") and "year, data source and notice" in both and "send them" in both


# ------------------------------------------------------------------------------------------------ the switch


def _saved(monkeypatch: pytest.MonkeyPatch, *, flag: bool) -> None:
    monkeypatch.setattr(cl, "load_policy_glossary", lambda db: CONFIRMED_ROWS)
    monkeypatch.setattr(cl, "load_policy_ambiguous_terms", lambda db: [VENDOR_ROW])
    monkeypatch.setattr("src.utils.feature_flags.is_db_feature_enabled", lambda name, db_id: flag and name == cl.FLAG)


def test_the_flag_is_registered_and_starts_off() -> None:
    from src.utils.feature_flags import DB_FEATURE_FLAGS, OFF_BY_DEFAULT_FLAGS

    assert cl.FLAG in DB_FEATURE_FLAGS and cl.FLAG in OFF_BY_DEFAULT_FLAGS


def test_off_it_only_logs_what_it_would_ask(monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture) -> None:
    _saved(monkeypatch, flag=False)
    with caplog.at_level(logging.INFO, logger=cl.logger.name):
        assert cl.clarification_for("top vendors from a selected country by quantity", DB) is None
    assert "clarify_shadow" in caplog.text


def test_on_it_returns_the_reply_and_otherwise_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    _saved(monkeypatch, flag=True)
    reply = cl.clarification_for("top vendors from a selected country by quantity", DB)
    assert reply and "Which one do you mean?" in reply and "I need country" in reply
    assert cl.clarification_for("top 10 vendors from India by size", DB) is None
    assert cl.clarification_for("", DB) is None


def test_any_error_means_the_question_goes_on(monkeypatch: pytest.MonkeyPatch) -> None:
    _saved(monkeypatch, flag=True)

    def boom(db: str) -> list[dict[str, Any]]:
        raise RuntimeError("unreadable")

    monkeypatch.setattr(cl, "load_policy_glossary", boom)
    assert cl.clarification_for("totals for a selected year", DB) is None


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


@pytest.mark.asyncio
async def test_a_question_that_needs_a_value_is_asked_not_run(pipeline: QueryPipeline, monkeypatch: pytest.MonkeyPatch) -> None:
    _saved(monkeypatch, flag=True)
    result = await pipeline.query("top vendors from a selected country by quantity", mode="sql")
    assert isinstance(result, QueryResult) and result.model_used == "clarification"
    assert "I need country" in result.answer
    pipeline._sql_retriever.retrieve.assert_not_called()  # no SQL was written or run


@pytest.mark.asyncio
async def test_the_streaming_path_asks_the_same_question(pipeline: QueryPipeline, monkeypatch: pytest.MonkeyPatch) -> None:
    _saved(monkeypatch, flag=True)
    chunks = [c async for c in pipeline.query_stream("top vendors from a selected country by quantity", mode="sql")]
    assert isinstance(chunks[-1], QueryResult) and chunks[-1].model_used == "clarification"
    assert any(isinstance(c, str) and "I need country" in c for c in chunks)
    pipeline._sql_retriever.retrieve.assert_not_called()


@pytest.mark.asyncio
async def test_with_the_flag_off_or_another_mode_the_question_runs_as_before(pipeline: QueryPipeline, monkeypatch: pytest.MonkeyPatch) -> None:
    _saved(monkeypatch, flag=False)
    off = await pipeline.query("top vendors from a selected country by quantity", mode="sql")
    assert off.model_used != "clarification"
    pipeline._sql_retriever.retrieve.assert_called_once()

    _saved(monkeypatch, flag=True)
    pipeline._sql_retriever.retrieve.reset_mock()
    docs = await pipeline.query("top vendors from a selected country by quantity", mode="rag")
    assert docs.model_used != "clarification"  # only questions answered from the database are asked about
    pipeline._sql_retriever.retrieve.assert_not_called()


# ------------------------------------------------------------------------------------------------ the whole sync


@pytest.mark.asyncio
async def test_a_sync_saves_the_ambiguous_rows_beside_the_glossary(tmp_path: Path) -> None:
    from src.sql.sa import mining_phase as mp

    schema_dir = tmp_path / "clarify_sync_db" / "schema"
    schema_dir.mkdir(parents=True)
    schema_dir.joinpath("schema.json").write_text(json.dumps(CATALOG_DOC), encoding="utf-8")
    routine = Routine("dbo", "Policy_SP", "SCRIPT", "folder", _script(GOOD), members=("policy_glossary",))
    report = await mp.run_mining_phase(
        db_id="clarify_sync_db", engine_key="mssql", routines=[routine], databases_dir=tmp_path, collect_hints=False,
    )
    hints = json.loads((schema_dir / "column_hints.json").read_text(encoding="utf-8"))
    assert report["column_hints"]["policy_ambiguous_terms"] == 1 == hints["stats"]["policy_ambiguous_terms"]
    assert hints["policy_ambiguous_terms"][0]["mixes"] == ["country", "quantity"]
    assert "policy_glossary" not in hints  # an ambiguous word is never a glossary anchor
