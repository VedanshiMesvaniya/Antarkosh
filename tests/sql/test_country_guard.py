"""A country named in the question must be matched with a column that can hold a country (``country_guard``).

General rules only: every table below is invented and no rule depends on one database. The guard names a column only when nothing
says it holds a country; every doubt means "nothing to say".
"""

from __future__ import annotations

from typing import Any
from unittest.mock import AsyncMock

import pytest

import src.sql.country_guard as cg
import src.sql.generation as gen
import src.sql.retrieval_terms as rt
import src.utils.feature_flags as ff
from src.sql.dialects.sqlite import SQLITE_PROFILE

DB = "country_guard_db"
_REAL_POLICY_COLUMNS = cg._policy_country_columns
INDIA = "suppliers from India ranked by supplied quantity"
SCHEMA = (
    "CREATE TABLE supplier_codes (supplier_code_id INT, prinbr TEXT);\n"
    "CREATE TABLE received_qty (supplier_code_id INT, produced INT);\n"
    "CREATE TABLE bid_list (supplier_code_id INT, lead_region TEXT);\n"
    "CREATE TABLE plants (prinbr TEXT, country_name TEXT);"
)


@pytest.fixture(autouse=True)
def _no_files(monkeypatch: pytest.MonkeyPatch) -> None:
    """No generated metadata for the invented database: the guard works from names, and tests add evidence where they need it."""
    cg.clear_country_guard_cache()
    monkeypatch.setattr(rt, "load_column_index", lambda db_id: None)
    monkeypatch.setattr(cg, "_policy_country_columns", lambda db_id: set())


def _mode(monkeypatch: pytest.MonkeyPatch, on: bool) -> None:
    monkeypatch.setattr(ff, "is_db_feature_enabled", lambda flag, db_id=None: on if flag == cg.FLAG else False)


def _found(sql: str, query: str = INDIA) -> list[str]:
    return cg.misplaced_country_filters(sql, query, "sqlite", DB)


# ------------------------------------------------------------------------------------------------ the reference


def test_a_named_country_gets_its_name_codes_and_aliases_and_an_unnamed_one_gets_nothing() -> None:
    spellings = cg.country_spellings("suppliers from India")
    assert spellings["India"][:3] == ("india", "ind", "in")
    assert "gbr" in cg.country_spellings("orders from the UK")["United Kingdom"]
    assert cg.country_spellings("how many orders are there") == {}


def test_an_unreadable_reference_means_no_verdict(monkeypatch: pytest.MonkeyPatch, tmp_path: Any) -> None:
    monkeypatch.setattr(rt, "PROJECT_ROOT", tmp_path)
    cg.clear_country_guard_cache()
    rt.clear_retrieval_terms_cache()
    assert _found("SELECT 1 FROM supplier_codes WHERE prinbr LIKE '%India%'") == []


# ------------------------------------------------------------------------------------------------ the check


@pytest.mark.parametrize(
    "sql, expected",
    [
        ("SELECT s.prinbr FROM supplier_codes s WHERE s.prinbr LIKE '%India%'", ["supplier_codes.prinbr"]),
        ("SELECT b.supplier_code_id FROM bid_list b WHERE b.lead_region LIKE '%IND%'", ["bid_list.lead_region"]),
        ("SELECT 1 FROM supplier_codes WHERE UPPER(prinbr) IN ('INDIA', 'IND')", ["supplier_codes.prinbr"]),
        ("SELECT 1 FROM supplier_codes s JOIN received_qty q ON q.supplier_code_id = s.supplier_code_id WHERE s.prinbr = 'in'", ["supplier_codes.prinbr"]),
        ("SELECT 1 FROM (SELECT * FROM bid_list WHERE lead_region = 'India') x", ["bid_list.lead_region"]),
    ],
)
def test_a_country_compared_with_a_column_that_holds_none_is_named(sql: str, expected: list[str]) -> None:
    assert _found(sql) == expected


@pytest.mark.parametrize(
    "sql",
    [
        "SELECT 1 FROM plants WHERE country_name = 'India'",
        "SELECT 1 FROM plants p WHERE UPPER(TRIM(p.country_name)) IN ('INDIA', 'IND', 'IN')",
        "SELECT 1 FROM plants WHERE country_name LIKE '%india%'",
        "SELECT 1 FROM suppliers WHERE cntry_cd = 'IND'",
        "SELECT 1 FROM suppliers WHERE nation = 'IND'",
        "SELECT 1 FROM suppliers WHERE supplier_name LIKE '%India%'",  # a company called "India Foods"
        "SELECT 1 FROM suppliers WHERE address_3 LIKE '%India%'",
        "SELECT 1 FROM suppliers WHERE description LIKE '%India%'",
        "SELECT 1 FROM supplier_codes WHERE supplier_code_id = 7",  # no country literal at all
        "SELECT 1 FROM supplier_codes WHERE prinbr = 'P100'",  # a literal that is not the country
    ],
)
def test_a_column_that_may_hold_a_country_is_never_named(sql: str) -> None:
    assert _found(sql) == []


def test_a_question_without_a_country_is_not_judged() -> None:
    assert _found("SELECT 1 FROM supplier_codes WHERE prinbr LIKE '%India%'", "list supplier codes") == []


def test_every_doubt_means_no_verdict() -> None:
    assert _found("") == []
    assert _found("SELECT FROM WHERE (") == []
    # two tables and an unqualified column: which table owns it is not known
    assert _found("SELECT 1 FROM supplier_codes, bid_list WHERE lead_region = 'India'") == []


def test_a_table_named_for_countries_and_a_policy_row_make_a_column_acceptable(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(rt, "load_column_index", lambda db_id: rt.ColumnIndex(
        columns=(("countries", "label", frozenset({"label"})),), owners={}, table_words={"countries": frozenset({"country"})},
    ))
    assert _found("SELECT 1 FROM countries WHERE label = 'India'") == []
    monkeypatch.setattr(cg, "_policy_country_columns", lambda db_id: {("bid_list", "lead_region")})
    assert _found("SELECT 1 FROM bid_list WHERE lead_region = 'IND'") == []


def test_a_generated_meaning_that_says_country_makes_a_column_acceptable(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(rt, "load_column_index", lambda db_id: rt.ColumnIndex(
        columns=(("bid_list", "lead_region", frozenset({"lead", "region", "country"})),), owners={},
    ))
    assert _found("SELECT 1 FROM bid_list WHERE lead_region = 'IND'") == []


def test_unresolved_policy_rows_do_not_count_as_country_evidence(tmp_path: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    import json

    from src.sql.knowledge import loaders

    path = tmp_path / "column_hints.json"
    path.write_text(json.dumps({"policy_mappings": [
        {"table": "dbo.t", "column": "loc", "meaning": "the country", "confidence": "UNRESOLVED", "query_hint": ""},
        {"table": "dbo.t", "column": "site", "meaning": "the country of the site", "confidence": "CONFIRMED", "query_hint": ""},
    ]}), encoding="utf-8")
    monkeypatch.setattr(loaders, "get_knowledge_path", lambda *_a, **_k: path)
    assert _REAL_POLICY_COLUMNS(DB) == {("t", "site")}


# ------------------------------------------------------------------------------------------------ prompt line and routing


def test_the_prompt_line_is_off_unless_applied_and_names_the_country_columns_shown(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(rt, "load_column_index", lambda db_id: rt.ColumnIndex(
        columns=(("plants", "country_name", frozenset({"country", "name"})), ("bid_list", "lead_region", frozenset({"lead", "region"}))),
        owners={},
    ))
    _mode(monkeypatch, False)
    assert cg.country_filter_hint(DB, INDIA, {"plants", "bid_list"}) == ""
    _mode(monkeypatch, True)
    text = cg.country_filter_hint(DB, INDIA, {"plants", "bid_list"})
    assert "`plants.country_name`" in text and "lead_region" not in text
    assert "'INDIA', 'IND', 'IN'" in text and "NO_SQL" in text
    assert cg.country_filter_hint(DB, "list plants", {"plants"}) == ""  # no country named
    assert cg.country_filter_hint(DB, INDIA, {"bid_list"}) == ""  # no country column shown: nothing to say


def test_a_country_question_is_routed_only_to_tables_that_hold_a_country_when_any_exist() -> None:
    assert cg.prefer_country_places({"plants": 0, "bid_list": 1}) == {"plants": 0}
    assert cg.prefer_country_places({"bid_list": 1, "sites": 1}) == {"bid_list": 1, "sites": 1}
    assert cg.prefer_country_places({}) == {}


# ------------------------------------------------------------------------------------------------ the generate_sql paths

BAD = "SELECT s.prinbr, SUM(q.produced) FROM supplier_codes s JOIN received_qty q ON q.supplier_code_id = s.supplier_code_id WHERE s.prinbr LIKE '%India%' GROUP BY s.prinbr"
GOOD = "SELECT p.prinbr FROM plants p WHERE p.country_name = 'India'"


def _same(a: str, b: str) -> bool:
    """The pipeline normalises SQL (``FROM plants p`` becomes ``FROM plants AS p``); compare without that."""
    return a.replace(" AS ", " ") == b.replace(" AS ", " ")


def _router(*replies: str) -> AsyncMock:
    router = AsyncMock()
    router.chat.side_effect = [r if r.startswith("NO_SQL") else f"```sql\n{r}\n```" for r in replies]
    return router


async def _generate(router: AsyncMock, query: str = INDIA) -> tuple[str, str | None, str | None]:
    return await gen.generate_sql(router=router, query=query, schema=SCHEMA, dialect=SQLITE_PROFILE, db_id=DB)


@pytest.mark.asyncio
async def test_off_the_misplaced_filter_is_only_logged_and_the_query_is_unchanged(monkeypatch: pytest.MonkeyPatch) -> None:
    _mode(monkeypatch, False)
    router = _router(BAD)
    sql, _cot, err = await _generate(router)
    assert _same(sql, BAD) and err is None and router.chat.await_count == 1


@pytest.mark.asyncio
async def test_applied_a_misplaced_filter_is_rewritten_once_with_the_reason(monkeypatch: pytest.MonkeyPatch) -> None:
    _mode(monkeypatch, True)
    router = _router(BAD, GOOD)
    sql, _cot, err = await _generate(router)
    assert _same(sql, GOOD) and err is None and router.chat.await_count == 2
    second_prompt = router.chat.await_args_list[1].kwargs["messages"][0]["content"]
    assert "does not hold a country" in second_prompt and "supplier_codes.prinbr" in second_prompt


@pytest.mark.asyncio
async def test_applied_a_rewrite_that_is_still_misplaced_or_gives_nothing_is_not_executed(monkeypatch: pytest.MonkeyPatch) -> None:
    _mode(monkeypatch, True)
    sql, _cot, err = await _generate(_router(BAD, BAD))
    assert (sql, err) == ("", gen.COUNTRY_FILTER_ERROR)
    sql, _cot, err = await _generate(_router(BAD, "NO_SQL: no route"))
    assert (sql, err) == ("", gen.COUNTRY_FILTER_ERROR)


@pytest.mark.asyncio
async def test_applied_a_correct_query_and_a_question_without_a_country_cost_no_extra_call(monkeypatch: pytest.MonkeyPatch) -> None:
    _mode(monkeypatch, True)
    router = _router(GOOD)
    assert _same((await _generate(router))[0], GOOD) and router.chat.await_count == 1
    router = _router(BAD)
    assert _same((await _generate(router, "list supplier codes"))[0], BAD) and router.chat.await_count == 1


def test_the_refusal_has_its_own_plain_message_and_task() -> None:
    from src.pipeline import query as q

    assert "verified join" in q._sql_unavailable_message(gen.COUNTRY_FILTER_ERROR)
    assert q._sql_unavailable_task(gen.COUNTRY_FILTER_ERROR) == "sql_country_filter"
    assert q._sql_unavailable_message(None) == q._SQL_UNAVAILABLE_MSG  # everything else is unchanged


def test_the_flag_is_known_starts_off_and_is_pinned_off_for_erp_main() -> None:
    assert cg.FLAG in ff.DB_FEATURE_FLAGS and cg.FLAG in ff.OFF_BY_DEFAULT_FLAGS
    assert ff.is_db_feature_enabled(cg.FLAG, "erp_main") is False


# ------------------------------------------------------------------------------------------------ UNRESOLVED policy rows


def _index_with_two_country_tables(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(rt, "load_column_index", lambda db_id: rt.ColumnIndex(
        columns=(
            ("plants", "country_name", frozenset({"country", "name"})),
            ("suppliers", "country", frozenset({"country"})),
        ),
        owners={},
    ))


def test_a_country_column_the_policy_leaves_unresolved_is_not_offered_or_routed_to(monkeypatch: pytest.MonkeyPatch) -> None:
    _index_with_two_country_tables(monkeypatch)
    monkeypatch.setattr(cg, "_policy_country_columns", lambda db_id: {("suppliers", "country")})
    monkeypatch.setattr(cg, "_policy_country_rows", lambda db_id: ({("suppliers", "country")}, {("plants", "country_name")}))
    _mode(monkeypatch, True)
    hint = cg.country_filter_hint(DB, INDIA, {"plants", "suppliers"})
    assert "`suppliers.country`" in hint and "plants.country_name" not in hint
    assert cg.prefer_country_places({"plants": 0, "suppliers": 0, "bid_list": 1}, DB) == {"suppliers": 0}
    # still a legitimate column for a plain filter: the guard only refuses columns that hold no country at all
    assert _found("SELECT 1 FROM plants WHERE country_name LIKE '%India%'") == []


def test_unresolved_columns_are_kept_when_nothing_else_holds_a_country(monkeypatch: pytest.MonkeyPatch) -> None:
    _index_with_two_country_tables(monkeypatch)
    monkeypatch.setattr(cg, "_policy_country_rows", lambda db_id: (set(), {("plants", "country_name")}))
    assert cg.prefer_country_places({"plants": 0, "bid_list": 1}, DB) == {"plants": 0}


def test_a_region_table_is_not_routed_to_for_a_country_when_a_country_table_exists_but_is_unreachable() -> None:
    """The failing shape: the only approved join from the supplier-code entity leads to a table holding a sales region, while the table that
    holds the country has no approved join to it. Before, the region table became the country filter; now nothing is routed."""
    import src.sql.schema_contract as sc

    rels = [{"from_table": "bid_list", "from_column": "supplier_code_id", "to_table": "supplier_codes", "to_column": "supplier_code_id"},
            {"from_table": "received_qty", "from_column": "supplier_code_id", "to_table": "supplier_codes", "to_column": "supplier_code_id"}]
    places = {"suppliers": 0, "bid_list": 1}
    exist = {"suppliers", "supplier_codes", "received_qty", "bid_list"}
    before = sc.plan_filter_route(["supplier_codes"], places, rels, available=exist, present={"supplier_codes"})
    assert before is not None and "bid_list" in before.tables  # the old behaviour, kept when the guard is off
    after = sc.plan_filter_route(["supplier_codes"], cg.prefer_country_places(places), rels, available=exist, present={"supplier_codes"})
    assert after is None
