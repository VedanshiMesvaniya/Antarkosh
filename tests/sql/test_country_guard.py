"""A country named in the question must be matched with a column that can hold a country (``country_guard``).

General rules only: every table below is invented and no rule depends on one database. The guard names a column only when nothing
says it holds a country; every doubt means "nothing to say".
"""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

import src.sql.country_guard as cg
import src.sql.generation as gen
import src.sql.prompt_builder as pb
import src.sql.retrieval_terms as rt
import src.sql.schema_contract as sc
import src.utils.feature_flags as ff
from src.core import config, db_client
from src.core.provider_client import ProviderRouter
from src.sql.dialects.sqlite import SQLITE_PROFILE
from src.sql.pipeline import SQLRetriever
from src.utils.stream_token_counter import TokenBudgetExceededError

DB = "country_guard_db"
_REAL_POLICY_COLUMNS = cg._policy_country_columns
_REAL_LOAD_POLICY_ROWS = cg._load_policy_mapping_rows
INDIA = "suppliers from India ranked by supplied quantity"
SCHEMA = (
    "CREATE TABLE supplier_codes (supplier_code_id INT, prinbr TEXT);\n"
    "CREATE TABLE received_qty (supplier_code_id INT, produced INT);\n"
    "CREATE TABLE bid_list (supplier_code_id INT, lead_region TEXT);\n"
    "CREATE TABLE plants (prinbr TEXT, country_name TEXT);\n"
    "CREATE TABLE suppliers (supplier_master_id INT, corp_id INT, supplier_name TEXT, country TEXT);"
)


@pytest.fixture(autouse=True)
def _no_files(monkeypatch: pytest.MonkeyPatch) -> None:
    """No generated metadata for the invented database: the guard works from names, and tests add evidence where they need it."""
    cg.clear_country_guard_cache()
    monkeypatch.setattr(rt, "load_column_index", lambda db_id: None)
    monkeypatch.setattr(cg, "_policy_country_columns", lambda db_id: set())
    monkeypatch.setattr(cg, "_load_policy_mapping_rows", lambda db_id: [])
    monkeypatch.setattr(cg, "_load_policy_value_encoding_rows", lambda db_id: [])
    monkeypatch.setattr(pb, "get_raw_relationships", lambda db_id=DB: [])
    monkeypatch.setattr(pb, "get_raw_column_hints", lambda db_id=DB: {})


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
    from src.sql.knowledge import loaders

    monkeypatch.setattr(cg, "_load_policy_mapping_rows", _REAL_LOAD_POLICY_ROWS)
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
    assert "approved join path" in text and "NO_SQL" in text
    assert "'IND'" not in text  # unresolved storage must never claim IND is confirmed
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

    msg = q._sql_unavailable_message(gen.COUNTRY_FILTER_ERROR)
    assert msg == "I can't answer this reliably because this database has no verified join from the country field to the quantity data. I won't guess a different column or join."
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


# ------------------------------------------------------------------------------------------------ route validation & approved graph


INVENTED_JOIN = (
    "SELECT s.supplier_name, SUM(q.produced) AS total_produced "
    "FROM suppliers s JOIN received_qty q ON s.corp_id = q.supplier_code_id "
    "WHERE s.country = 'IND' GROUP BY s.supplier_name"
)
DIRECT_LISTING = "SELECT s.supplier_name, s.country FROM suppliers s WHERE s.country = 'IND'"
BRIDGED_QUERY = (
    "SELECT s.supplier_name, SUM(q.produced) AS total_produced "
    "FROM suppliers s "
    "JOIN supplier_codes sc ON s.corp_id = sc.supplier_code_id "
    "JOIN received_qty q ON sc.supplier_code_id = q.supplier_code_id "
    "WHERE s.country = 'IND' GROUP BY s.supplier_name"
)


@pytest.mark.asyncio
async def test_prinbr_and_lead_region_are_refused_in_apply_mode(monkeypatch: pytest.MonkeyPatch) -> None:
    _mode(monkeypatch, True)
    bad_prinbr = "SELECT s.prinbr, SUM(q.produced) FROM supplier_codes s JOIN received_qty q ON q.supplier_code_id = s.supplier_code_id WHERE s.prinbr LIKE '%India%' GROUP BY s.prinbr"
    bad_region = "SELECT b.supplier_code_id, SUM(q.produced) FROM bid_list b JOIN received_qty q ON q.supplier_code_id = b.supplier_code_id WHERE b.lead_region = 'IND' GROUP BY b.supplier_code_id"
    for bad in (bad_prinbr, bad_region):
        sql, _cot, err = await _generate(_router(bad, bad))
        assert (sql, err) == ("", gen.COUNTRY_FILTER_ERROR)


@pytest.mark.asyncio
async def test_direct_supplier_master_country_listing_is_allowed(monkeypatch: pytest.MonkeyPatch) -> None:
    _mode(monkeypatch, True)
    router = _router(DIRECT_LISTING)
    sql, _cot, err = await _generate(router, "list suppliers from India")
    assert err is None and "suppliers" in sql and router.chat.await_count == 1


@pytest.mark.asyncio
async def test_valid_country_column_with_unsupported_join_to_quantity_is_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    _mode(monkeypatch, True)
    # Even with an approved relationship between supplier_codes and received_qty, suppliers -> received_qty has no approved join
    monkeypatch.setattr(pb, "get_raw_relationships", lambda db_id=DB: [
        {"from_table": "received_qty", "from_column": "supplier_code_id", "to_table": "supplier_codes", "to_column": "supplier_code_id"},
    ])
    for bad in (
        INVENTED_JOIN,
        "SELECT s.supplier_name, SUM(q.produced) FROM suppliers s CROSS JOIN received_qty q WHERE s.country = 'IND' GROUP BY s.supplier_name",
        "SELECT s.supplier_name, SUM(q.produced) FROM suppliers s, received_qty q WHERE s.country = 'IND' AND s.corp_id = q.supplier_code_id GROUP BY s.supplier_name",
        "WITH ind AS (SELECT corp_id FROM suppliers WHERE country = 'IND') SELECT q.supplier_code_id, SUM(q.produced) FROM received_qty q JOIN ind i ON i.corp_id = q.supplier_code_id GROUP BY q.supplier_code_id",
        "SELECT SUM(q.produced) FROM received_qty q WHERE q.supplier_code_id IN (SELECT s.corp_id FROM suppliers s WHERE s.country = 'IND')",
    ):
        sql, _cot, err = await _generate(_router(bad, bad))
        assert (sql, err) == ("", gen.COUNTRY_FILTER_ERROR)


@pytest.mark.asyncio
async def test_confirmed_policy_bridge_allows_exact_approved_join_and_refuses_invented_join(monkeypatch: pytest.MonkeyPatch) -> None:
    _mode(monkeypatch, True)
    monkeypatch.setattr(pb, "get_raw_relationships", lambda db_id=DB: [
        {"from_table": "received_qty", "from_column": "supplier_code_id", "to_table": "supplier_codes", "to_column": "supplier_code_id"},
    ])
    monkeypatch.setattr(pb, "get_raw_column_hints", lambda db_id=DB: {
        "policy_joins": [{
            "from_table": "dbo.suppliers",
            "from_column": "corp_id",
            "to_table": "dbo.supplier_codes",
            "to_column": "supplier_code_id",
            "confidence": "CONFIRMED",
            "evidence": "owner-confirmed bridge",
            "query_hint": "Join suppliers.corp_id = supplier_codes.supplier_code_id.",
            "source": "Policy_SP.sql",
        }],
    })
    # Exact approved join path is allowed
    router = _router(BRIDGED_QUERY)
    sql, _cot, err = await _generate(router)
    assert err is None and "supplier_codes" in sql and router.chat.await_count == 1

    # Bypassing the bridge with an invented join is still refused
    sql2, _cot2, err2 = await _generate(_router(INVENTED_JOIN, INVENTED_JOIN))
    assert (sql2, err2) == ("", gen.COUNTRY_FILTER_ERROR)


@pytest.mark.asyncio
async def test_valid_declared_or_approved_route_with_quantity_table_is_allowed(monkeypatch: pytest.MonkeyPatch) -> None:
    _mode(monkeypatch, True)
    monkeypatch.setattr(pb, "get_raw_relationships", lambda db_id=DB: [
        {"from_table": "suppliers", "from_column": "corp_id", "to_table": "supplier_codes", "to_column": "supplier_code_id"},
        {"from_table": "received_qty", "from_column": "supplier_code_id", "to_table": "supplier_codes", "to_column": "supplier_code_id"},
    ])
    router = _router(BRIDGED_QUERY)
    sql, _cot, err = await _generate(router)
    assert err is None and "received_qty" in sql


@pytest.mark.asyncio
async def test_shadow_mode_never_blocks_unsupported_joins_or_misplaced_columns(monkeypatch: pytest.MonkeyPatch) -> None:
    _mode(monkeypatch, False)
    for query_sql in (BAD, INVENTED_JOIN):
        router = _router(query_sql)
        sql, _cot, err = await _generate(router)
        assert _same(sql, query_sql) and err is None and router.chat.await_count == 1


def test_unrelated_scalar_subquery_is_allowed_while_correlated_unapproved_subquery_is_refused() -> None:
    ok = "SELECT s.supplier_name, (SELECT MAX(x.dt) FROM audit_log x) AS latest FROM suppliers s WHERE s.country = 'IND'"
    bad = "SELECT s.supplier_name, (SELECT SUM(q.produced) FROM received_qty q WHERE q.supplier_code_id = s.corp_id) FROM suppliers s WHERE s.country = 'IND'"
    assert cg.unapproved_country_routes(ok, INDIA, "sqlite", DB) == []
    assert cg.unapproved_country_routes(bad, INDIA, "sqlite", DB) != []


def test_free_text_column_does_not_make_unsupported_route_valid() -> None:
    # Single-table name lookup stays no-verdict
    assert _found("SELECT 1 FROM suppliers WHERE supplier_name LIKE '%India%'") == []
    # Joining via an unsupported link from a free-text country filter is still blocked by route validation
    bad_ft = (
        "SELECT s.supplier_name, SUM(q.produced) FROM suppliers s "
        "JOIN received_qty q ON s.corp_id = q.supplier_code_id "
        "WHERE s.supplier_name LIKE '%India%' GROUP BY s.supplier_name"
    )
    assert cg.unapproved_country_routes(bad_ft, INDIA, "sqlite", DB) != []


def test_unresolved_country_storage_never_claims_ind_while_explicit_policy_mapping_is_shown_and_validated(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _index_with_two_country_tables(monkeypatch)
    _mode(monkeypatch, True)
    # 1. Free-text / 3-char code policy: storage is unresolved for guaranteed IND; prompt must not assert IND
    monkeypatch.setattr(cg, "_load_policy_mapping_rows", lambda db_id: [{
        "table": "dbo.suppliers", "column": "country", "stored_value": "(3-char code or free text)",
        "meaning": "Copied from feed", "confidence": "CONFIRMED", "query_hint": "May be code or free text.",
    }])
    hint_unresolved = cg.country_filter_hint(DB, INDIA, {"suppliers"})
    assert "`suppliers.country`" in hint_unresolved and "'IND'" not in hint_unresolved
    assert cg.policy_storage_mismatches("SELECT 1 FROM suppliers WHERE country = 'India'", INDIA, "sqlite", DB) == []

    # 2. Explicit static policy mapping (INFERRED): shown with its INFERRED label, and validates literal mismatch
    monkeypatch.setattr(cg, "_load_policy_mapping_rows", lambda db_id: [{
        "table": "dbo.suppliers", "column": "country", "stored_value": "IND, CAN, DEU",
        "meaning": "India = IND, Canada = CAN, Germany = DEU", "confidence": "INFERRED",
        "query_hint": "Filter with country = 'IND' for India.",
    }])
    hint_mapped = cg.country_filter_hint(DB, INDIA, {"suppliers"})
    assert "[INFERRED policy]" in hint_mapped and "'IND'" in hint_mapped
    assert cg.policy_storage_mismatches("SELECT 1 FROM suppliers WHERE country = 'India'", INDIA, "sqlite", DB) != []
    assert cg.policy_storage_mismatches("SELECT 1 FROM suppliers WHERE country = 'IND'", INDIA, "sqlite", DB) == []


def test_confirmed_iso_alpha3_encoding_applies_to_every_public_country_and_requires_exact_match(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _index_with_two_country_tables(monkeypatch)
    _mode(monkeypatch, True)
    monkeypatch.setattr(cg, "_load_policy_mapping_rows", lambda db_id: [])
    monkeypatch.setattr(cg, "_load_policy_value_encoding_rows", lambda db_id: [{
        "table": "dbo.suppliers", "column": "country", "semantic_type": "COUNTRY",
        "storage_format": "ISO_3166_1_ALPHA_3", "match_strategy": "UPPER_TRIM_EXACT",
        "external_standard": "ISO 3166-1 alpha-3", "confidence": "CONFIRMED",
        "evidence": "owner contract", "query_hint": "Use the alpha-3 code.",
    }])
    hint = cg.country_filter_hint(DB, INDIA, {"suppliers"})
    assert "[CONFIRMED policy]" in hint and "'IND'" in hint
    assert cg.policy_storage_mismatches("SELECT 1 FROM suppliers WHERE country = 'India'", INDIA, "sqlite", DB) != []
    assert cg.policy_storage_mismatches("SELECT 1 FROM suppliers WHERE country LIKE '%IND%'", INDIA, "sqlite", DB) != []
    assert cg.policy_storage_mismatches("SELECT 1 FROM suppliers WHERE UPPER(TRIM(country)) = 'IND'", INDIA, "sqlite", DB) == []
    mexico = "suppliers from Mexico"
    assert cg.policy_storage_mismatches("SELECT 1 FROM suppliers WHERE country = 'Mexico'", mexico, "sqlite", DB) != []
    assert cg.policy_storage_mismatches("SELECT 1 FROM suppliers WHERE country = 'MEX'", mexico, "sqlite", DB) == []


def test_confirmed_free_text_country_encoding_keeps_user_text_and_does_not_claim_iso(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _index_with_two_country_tables(monkeypatch)
    _mode(monkeypatch, True)
    monkeypatch.setattr(cg, "_load_policy_mapping_rows", lambda db_id: [])
    monkeypatch.setattr(cg, "_load_policy_value_encoding_rows", lambda db_id: [{
        "table": "dbo.plants", "column": "country_name", "semantic_type": "COUNTRY",
        "storage_format": "FREE_TEXT", "match_strategy": "NORMALIZED_TEXT",
        "external_standard": "none", "confidence": "CONFIRMED",
        "evidence": "plant input contract", "query_hint": "Use normalized exact user-provided text.",
    }])
    hint = cg.country_filter_hint(DB, INDIA, {"plants"})
    assert "normalized exact user-provided text" in hint
    assert "'IND'" not in hint
    assert cg.policy_storage_mismatches(
        "SELECT 1 FROM plants WHERE country_name = 'India'", INDIA, "sqlite", DB
    ) == []


def test_unresolved_policy_country_encoding_refuses_an_automatic_filter(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _index_with_two_country_tables(monkeypatch)
    _mode(monkeypatch, True)
    monkeypatch.setattr(cg, "_load_policy_mapping_rows", lambda db_id: [])
    monkeypatch.setattr(cg, "_load_policy_value_encoding_rows", lambda db_id: [{
        "table": "dbo.plants", "column": "country_name", "semantic_type": "COUNTRY",
        "storage_format": "MIXED", "match_strategy": "NO_AUTOMATIC_FILTER",
        "external_standard": "none", "confidence": "UNRESOLVED",
        "evidence": "format is not defined", "query_hint": "Do not create an automatic filter.",
    }])
    issues = cg.policy_storage_mismatches(
        "SELECT 1 FROM plants WHERE country_name LIKE '%India%'", INDIA, "sqlite", DB
    )
    assert issues == [
        "plants.country_name (policy leaves its stored country representation unresolved; automatic filtering is not allowed)"
    ]


@pytest.mark.asyncio
async def test_token_budget_fallback_and_delta_repair_reject_unapproved_country_routes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _mode(monkeypatch, True)
    # Token-budget fallback rejects unsupported join immediately
    router = _router(INVENTED_JOIN)
    router.chat.side_effect = [TokenBudgetExceededError("budget", 9000, 8000), *router.chat.side_effect]
    sql, _cot, err = await _generate(router)
    assert (sql, err) == ("", gen.COUNTRY_FILTER_ERROR)

    # Delta repair rejects an invented join returned on repair
    db_path = tmp_path / "country_repair.db"
    con = sqlite3.connect(db_path)
    con.executescript(
        "CREATE TABLE suppliers (supplier_master_id INTEGER PRIMARY KEY, corp_id INT, supplier_name TEXT, country TEXT);"
        "CREATE TABLE received_qty (supplier_code_id INT, produced INT);"
        "INSERT INTO suppliers VALUES (1, 10, 'Acme', 'IND');"
        "INSERT INTO received_qty VALUES (10, 50);"
    )
    con.commit()
    con.close()
    monkeypatch.setattr(config.settings, "db_engine", "sqlite", raising=False)
    monkeypatch.setattr(db_client, "DB_PATH", db_path, raising=False)
    SQLRetriever.clear_schema_cache()
    SQLRetriever.clear_result_cache()

    repair_router = MagicMock(spec=ProviderRouter)
    repair_router.chat = AsyncMock(side_effect=["SELECT missing_col FROM suppliers", f"```sql\n{INVENTED_JOIN}\n```"])
    executed: list[str] = []
    real_run = gen.run_readonly_query

    async def spy(sql_text: str, **kwargs: Any) -> Any:
        executed.append(sql_text)
        return await real_run(sql_text, **kwargs)

    with patch("src.sql.generation.is_feature_enabled", side_effect=lambda flag: flag == "delta_repair_enabled"), \
            patch("src.sql.generation.run_readonly_query", spy):
        retriever = SQLRetriever(router=repair_router)
        chunks = await retriever.retrieve(INDIA)
    assert chunks == [] and retriever.last_infra_error == gen.COUNTRY_FILTER_ERROR
    assert not any("JOIN" in q for q in executed)


def test_confirmed_policy_bridge_enables_plan_filter_route_without_join_paths_file() -> None:
    rels = [
        {"from_table": "received_qty", "from_column": "supplier_code_id", "to_table": "supplier_codes", "to_column": "supplier_code_id"},
        {
            "from_table": "suppliers", "from_column": "corp_id",
            "to_table": "supplier_codes", "to_column": "supplier_code_id",
            "confidence": "CONFIRMED", "source": "policy_confirmed_join_paths",
        },
    ]
    route = sc.plan_filter_route(
        ["received_qty"], {"suppliers": 0}, rels,
        available={"suppliers", "supplier_codes", "received_qty"},
        present={"received_qty"},
    )
    assert route is not None
    assert route.tables == ("received_qty", "supplier_codes", "suppliers")
    assert route.add == ("supplier_codes", "suppliers")
