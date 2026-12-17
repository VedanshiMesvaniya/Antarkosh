"""A policy script written as read-only ``policy_*`` views of literal rows is read by a sync (it used to be skipped whole).

The file is text: it is never deployed or executed, only the ``policy_column_value_mappings`` view is read, and the other policy
views of the same file (which have other column counts) are never mistaken for mappings.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from src.sql import procedure_files as pf
from src.sql import prompt_builder as pb
from src.sql.mining.catalog_index import CatalogIndex
from src.sql.sa import mining_phase as mp
from src.sql.sa import paths_phase as pp
from src.sql.sa.routines import Routine
from src.sql.semantics.hints import HintsCollector
from src.sql.semantics.policy_mappings import (
    POLICY_JOINS_KEY,
    POLICY_VALUE_ENCODINGS_KEY,
    _view_row_fields,
    extract_policy_joins,
    extract_policy_mappings,
    extract_policy_value_encodings,
    is_policy_view_script,
)
from tests.sql.relationships_fixtures import documents, table

TSQL_VIEWS = """/* header: the views are deployed by hand; GO; CREATE VIEW is only mentioned here */
USE [DB]
GO
IF OBJECT_ID(N'dbo.policy_global_rules', N'V') IS NOT NULL
    DROP VIEW dbo.policy_global_rules
GO
CREATE VIEW dbo.policy_global_rules AS
SELECT m.category, m.rule_text, m.confidence, m.evidence
FROM (VALUES
    (N'general', N'No row data here.', N'CONFIRMED', N'whole policy')
) AS m (category, rule_text, confidence, evidence)
GO
CREATE VIEW dbo.policy_column_value_mappings AS
SELECT m.table_name, m.column_name, m.stored_value, m.meaning, m.confidence, m.evidence, m.query_hint
FROM (VALUES
    (N'gen_supplier_master', N'country', N'(3-char code or free text)', N'Copied from the feed; no cleanup (see GO; here)', N'CONFIRMED', N'SP_02', N'No normalization (here; there)'),
    (N'gen_plant_master', N'country_name', N'(free text)', N'Stored as supplied', N'UNRESOLVED', N'x', N'Do not guess'),
    (N'not_in_catalog', N'country', N'XX', N'dropped', N'CONFIRMED', N'x', N'y')
) AS m (table_name, column_name, stored_value, meaning, confidence, evidence, query_hint)
GO
CREATE VIEW dbo.policy_lookup_map AS
SELECT m.a, m.b, m.c, m.d, m.e, m.f, m.g
FROM (VALUES (N'one', N'two', N'three', N'four', N'five', N'six', N'seven')) AS m (a, b, c, d, e, f, g)
GO
"""

VALUE_ENCODINGS_TSQL = """
CREATE VIEW dbo.policy_value_encodings AS
SELECT m.table_name, m.column_name, m.semantic_type, m.storage_format, m.match_strategy, m.external_standard, m.confidence, m.evidence, m.query_hint
FROM (VALUES
    (N'gen_supplier_master', N'country', N'COUNTRY', N'ISO_3166_1_ALPHA_3', N'UPPER_TRIM_EXACT', N'ISO 3166-1 alpha-3', N'CONFIRMED', N'owner contract', N'Use the ISO alpha-3 code.'),
    (N'gen_plant_master', N'country_name', N'COUNTRY', N'FREE_TEXT', N'NORMALIZED_TEXT', N'none', N'CONFIRMED', N'feed contract', N'Normalize the supplied text.'),
    (N'unknown_table', N'country', N'COUNTRY', N'ISO_3166_1_ALPHA_3', N'UPPER_TRIM_EXACT', N'ISO 3166-1 alpha-3', N'CONFIRMED', N'bad', N'drop')
) AS m (table_name, column_name, semantic_type, storage_format, match_strategy, external_standard, confidence, evidence, query_hint)
GO
"""

MYSQL_VIEWS = """DROP VIEW IF EXISTS policy_column_value_mappings;
CREATE VIEW policy_column_value_mappings AS
    SELECT 'gen_supplier_master' AS table_name, 'country' AS column_name, '(free text)' AS stored_value,
           'a; b' AS meaning, 'CONFIRMED' AS confidence, 'ev' AS evidence, 'hint' AS query_hint
    UNION ALL
    SELECT 'gen_plant_master', 'country_name', '(free)', 'm', 'INFERRED', 'e', 'it''s fine';
CREATE VIEW policy_other AS SELECT 'a' AS x, 'b' AS y, 'c' AS z, 'd', 'e', 'f', 'g';
"""

ORACLE_VIEW = """CREATE OR REPLACE VIEW policy_column_value_mappings AS
SELECT 'gen_supplier_master' AS table_name, 'country' AS column_name, 'x' AS stored_value, 'm' AS meaning, 'CONFIRMED' AS confidence, 'e' AS evidence, 'h' AS query_hint FROM dual
UNION ALL
SELECT 'gen_plant_master', 'country_name', 'y', 'm', 'CONFIRMED', 'e', 'h' FROM dual;
"""


def _catalog() -> CatalogIndex:
    catalog = CatalogIndex.from_document({
        "default_schema": "dbo",
        "tables": [
            {"name": "gen_supplier_master", "qualified_name": "dbo.gen_supplier_master", "columns": [{"name": "country"}, {"name": "corp_id"}]},
            {"name": "gen_supplier_codes", "qualified_name": "dbo.gen_supplier_codes", "columns": [{"name": "supplier_code_id"}, {"name": "corp_id"}]},
            {"name": "gen_plant_master", "qualified_name": "dbo.gen_plant_master", "columns": [{"name": "country_name"}]},
        ],
    })
    assert catalog is not None
    return catalog


def _script(text: str, name: str = "Policy_SP.sql") -> Routine:
    return Routine("", name, "SCRIPT", "folder", text, None, False, (*pf.routine_names(text), *pf.policy_view_names(text)))


# ------------------------------------------------------------------------------------------------ the folder check


def test_a_file_of_policy_views_is_a_usable_script_and_names_its_views() -> None:
    assert pf.script_problem(TSQL_VIEWS) is None
    assert pf.policy_view_names(TSQL_VIEWS) == ["policy_global_rules", "policy_column_value_mappings", "policy_lookup_map"]
    assert pf.policy_view_names("CREATE VIEW [dbo].[Policy_Table_Facts] AS SELECT 1") == ["policy_table_facts"]
    assert pf.script_problem(MYSQL_VIEWS) is None and pf.script_problem(ORACLE_VIEW) is None


def test_ordinary_views_and_junk_are_still_not_routine_files() -> None:
    assert pf.script_problem("CREATE VIEW dbo.sales_vw AS SELECT 1") == "no CREATE PROCEDURE, FUNCTION or PACKAGE BODY definition found"
    assert pf.script_problem("-- CREATE VIEW policy_x AS SELECT 1\nSELECT 1") == "no CREATE PROCEDURE, FUNCTION or PACKAGE BODY definition found"
    assert pf.script_problem("") == "the file is empty"
    assert pf.routine_names(TSQL_VIEWS) == []  # views are not routines: the old detection is unchanged


def test_the_folder_loader_returns_the_view_script_instead_of_skipping_it(tmp_path: Path) -> None:
    folder = tmp_path / "pg_live" / "procedures"
    folder.mkdir(parents=True)
    (folder / "Policy_SP.sql").write_text(TSQL_VIEWS, encoding="utf-8")
    (folder / "junk.sql").write_text("SELECT 1", encoding="utf-8")
    routines, skipped = pf.load_folder_routines("pg_live", tmp_path)
    assert [r.name for r in routines] == ["Policy_SP.sql"]
    assert routines[0].members == ("policy_global_rules", "policy_column_value_mappings", "policy_lookup_map")
    assert [s["file"] for s in skipped] == ["junk.sql"]


# ------------------------------------------------------------------------------------------------ the rows


def test_only_the_mapping_view_is_read_and_rows_are_catalog_validated() -> None:
    rows = extract_policy_mappings([_script(TSQL_VIEWS)], _catalog())
    assert [(r["table"], r["column"], r["confidence"]) for r in rows] == [
        ("dbo.gen_supplier_master", "country", "CONFIRMED"),
        ("dbo.gen_plant_master", "country_name", "UNRESOLVED"),
    ]  # the 7-field policy_lookup_map and the unknown table are never mappings
    assert rows[0]["meaning"] == "Copied from the feed; no cleanup (see GO; here)"  # ';' and GO inside a sentence are not statement ends
    assert rows[0]["query_hint"] == "No normalization (here; there)"


@pytest.mark.parametrize("text", [MYSQL_VIEWS, ORACLE_VIEW])
def test_the_union_all_form_of_the_other_databases_is_read_too(text: str) -> None:
    rows = extract_policy_mappings([_script(text)], _catalog())
    assert [(r["table"], r["column"]) for r in rows] == [("dbo.gen_supplier_master", "country"), ("dbo.gen_plant_master", "country_name")]
    if text is MYSQL_VIEWS:
        assert rows[1]["query_hint"] == "it's fine" and rows[0]["meaning"] == "a; b"


def test_a_database_routine_or_a_script_without_the_mapping_view_gives_nothing() -> None:
    database = Routine("", "x", "SCRIPT", "database", TSQL_VIEWS, None, False, ())
    assert extract_policy_mappings([database], _catalog()) == []
    other = _script("CREATE VIEW policy_lookup_map AS SELECT 'a','b','c','d','e','f','g';")
    assert extract_policy_mappings([other], _catalog()) == []


def test_the_old_procedure_form_still_works_exactly_as_before() -> None:
    proc = """CREATE PROCEDURE [dbo].[Policy_GetColumnValueMappings] AS
BEGIN SELECT m.a FROM (VALUES (N'gen_supplier_master', N'country', N'IND', N'India = IND', N'INFERRED', N'e', N'h')) AS m(a,b,c,d,e,f,g); END"""
    routine = Routine("", "p.sql", "SCRIPT", "folder", proc, None, False, tuple(pf.routine_names(proc)))
    assert [r["stored_value"] for r in extract_policy_mappings([routine], _catalog())] == ["IND"]


def test_value_encodings_are_catalog_validated_and_reject_unsafe_mixed_rules() -> None:
    rows = extract_policy_value_encodings([_script(VALUE_ENCODINGS_TSQL)], _catalog())
    assert [(r["table"], r["column"], r["storage_format"]) for r in rows] == [
        ("dbo.gen_supplier_master", "country", "ISO_3166_1_ALPHA_3"),
        ("dbo.gen_plant_master", "country_name", "FREE_TEXT"),
    ]
    unsafe = VALUE_ENCODINGS_TSQL.replace("N'ISO_3166_1_ALPHA_3', N'UPPER_TRIM_EXACT'", "N'MIXED', N'EXACT'", 1)
    assert len(extract_policy_value_encodings([_script(unsafe)], _catalog())) == 1


# ------------------------------------------------------------------------------------------------ the sync


def test_a_pure_policy_view_script_is_not_given_to_the_procedure_miner() -> None:
    assert is_policy_view_script(_script(TSQL_VIEWS))
    mixed = _script("CREATE PROCEDURE dbo.p AS SELECT 1;\nGO\n" + TSQL_VIEWS)
    assert not is_policy_view_script(mixed)
    evidence = mp.mine_routines([_script(TSQL_VIEWS)], "mssql", _catalog())
    assert evidence.stats["routines_total"] == 0
    assert mp.mine_routines([mixed], "mssql", _catalog()).stats["routines_total"] == 1


@pytest.mark.asyncio
async def test_a_sync_writes_the_policy_mappings_of_a_view_script(tmp_path: Path) -> None:
    schema_dir = tmp_path / "policy_db" / "schema"
    schema_dir.mkdir(parents=True)
    schema_dir.joinpath("schema.json").write_text(json.dumps({
        "default_schema": "dbo",
        "tables": [
            {"name": "gen_supplier_master", "qualified_name": "dbo.gen_supplier_master", "columns": [{"name": "country"}]},
            {"name": "gen_plant_master", "qualified_name": "dbo.gen_plant_master", "columns": [{"name": "country_name"}]},
        ],
    }), encoding="utf-8")
    report = await mp.run_mining_phase(
        db_id="policy_db", engine_key="mssql", routines=[_script(TSQL_VIEWS)], databases_dir=tmp_path, collect_hints=False,
    )
    hints = json.loads((schema_dir / "column_hints.json").read_text(encoding="utf-8"))
    assert report["column_hints"]["policy_mappings"] == 2 == hints["stats"]["policy_mappings"]
    assert {r["column"] for r in hints["policy_mappings"]} == {"country", "country_name"}


@pytest.mark.asyncio
async def test_a_sync_writes_validated_policy_value_encodings(tmp_path: Path) -> None:
    schema_dir = tmp_path / "policy_encoding_db" / "schema"
    schema_dir.mkdir(parents=True)
    schema_dir.joinpath("schema.json").write_text(json.dumps({
        "default_schema": "dbo",
        "tables": [
            {"name": "gen_supplier_master", "qualified_name": "dbo.gen_supplier_master", "columns": [{"name": "country"}]},
            {"name": "gen_plant_master", "qualified_name": "dbo.gen_plant_master", "columns": [{"name": "country_name"}]},
        ],
    }), encoding="utf-8")
    report = await mp.run_mining_phase(
        db_id="policy_encoding_db", engine_key="mssql", routines=[_script(VALUE_ENCODINGS_TSQL)], databases_dir=tmp_path,
        collect_hints=False,
    )
    hints = json.loads((schema_dir / "column_hints.json").read_text(encoding="utf-8"))
    assert report["column_hints"]["policy_value_encodings"] == 2
    assert hints["stats"]["policy_value_encodings"] == 2
    assert hints[POLICY_VALUE_ENCODINGS_KEY][0]["storage_format"] == "ISO_3166_1_ALPHA_3"


def test_a_realistic_sized_policy_file_is_read_quickly() -> None:
    import time

    rows = ",\n".join(
        f"    (N'gen_supplier_master', N'country', N'v{i}', N'meaning {i}', N'CONFIRMED', N'ev', N'hint')" for i in range(400)
    )
    filler = ",\n".join(f"    (N'a{i}', N'b', N'c', N'd', N'e', N'f')" for i in range(700))
    text = (
        f"CREATE VIEW dbo.policy_join_paths AS\nSELECT m.a FROM (VALUES\n{filler}\n) AS m (a, b, c, d, e, f)\nGO\n"
        f"CREATE VIEW dbo.policy_column_value_mappings AS\nSELECT m.a FROM (VALUES\n{rows}\n) AS m (a, b, c, d, e, f, g)\nGO\n"
    )
    start = time.monotonic()
    assert len(extract_policy_mappings([_script(text)], _catalog())) == 400
    assert time.monotonic() - start < 3


# ------------------------------------------------------------------------------------------------ parser & confirmed joins


def test_view_row_fields_yields_each_row_exactly_once() -> None:
    rows = list(_view_row_fields(TSQL_VIEWS))
    assert len(rows) == 3  # 2 catalog-valid + 1 unknown table; none yielded twice
    union_rows = list(_view_row_fields(MYSQL_VIEWS))
    assert len(union_rows) == 2


CONFIRMED_JOINS_TSQL = """
CREATE VIEW dbo.policy_join_paths AS
SELECT m.a, m.b, m.c, m.d, m.e, m.f, m.g
FROM (VALUES
    (N'gen_supplier_master', N'corp_id', N'gen_plant_master', N'country_name', N'CONFIRMED', N'ignored view', N'must not be read')
) AS m (a, b, c, d, e, f, g)
GO
CREATE VIEW dbo.policy_confirmed_join_paths AS
SELECT m.from_table, m.from_column, m.to_table, m.to_column, m.confidence, m.evidence, m.query_hint
FROM (VALUES
    (N'gen_supplier_master', N'corp_id', N'gen_supplier_codes', N'supplier_code_id', N'CONFIRMED', N'owner-confirmed link', N'Join gen_supplier_master.corp_id = gen_supplier_codes.supplier_code_id.'),
    (N'gen_supplier_master', N'corp_id', N'gen_supplier_codes', N'supplier_code_id', N'CONFIRMED', N'duplicate', N'duplicate row'),
    (N'gen_supplier_codes', N'supplier_code_id', N'gen_supplier_master', N'corp_id', N'CONFIRMED', N'reverse duplicate', N'reverse duplicate'),
    (N'gen_supplier_master', N'country', N'gen_plant_master', N'country_name', N'INFERRED', N'same name only', N'must be rejected'),
    (N'gen_supplier_master', N'country', N'gen_plant_master', N'country_name', N'UNRESOLVED', N'unverified', N'must be rejected'),
    (N'unknown_table', N'id', N'gen_supplier_codes', N'supplier_code_id', N'CONFIRMED', N'bad table', N'must be rejected'),
    (N'gen_supplier_master', N'no_such_col', N'gen_supplier_codes', N'supplier_code_id', N'CONFIRMED', N'bad col', N'must be rejected'),
    (N'gen_supplier_master', N'corp_id', N'gen_supplier_master', N'corp_id', N'CONFIRMED', N'self join', N'must be rejected')
) AS m (from_table, from_column, to_table, to_column, confidence, evidence, query_hint)
GO
"""

CONFIRMED_JOINS_UNION = """
CREATE VIEW policy_confirmed_join_paths AS
    SELECT 'gen_supplier_master' AS from_table, 'corp_id' AS from_column, 'gen_supplier_codes' AS to_table,
           'supplier_code_id' AS to_column, 'CONFIRMED' AS confidence, 'owner-confirmed' AS evidence, 'Join them.' AS query_hint
    UNION ALL
    SELECT 'gen_supplier_master', 'country', 'gen_plant_master', 'country_name', 'INFERRED', 'guessed', 'drop me';
"""


def test_policy_confirmed_join_paths_accepts_only_confirmed_catalog_valid_rows() -> None:
    joins = extract_policy_joins([_script(CONFIRMED_JOINS_TSQL)], _catalog())
    assert len(joins) == 1
    assert joins[0]["from_table"] == "dbo.gen_supplier_master"
    assert joins[0]["from_column"] == "corp_id"
    assert joins[0]["to_table"] == "dbo.gen_supplier_codes"
    assert joins[0]["to_column"] == "supplier_code_id"
    assert joins[0]["confidence"] == "CONFIRMED"

    union_joins = extract_policy_joins([_script(CONFIRMED_JOINS_UNION)], _catalog())
    assert len(union_joins) == 1 and union_joins[0]["to_column"] == "supplier_code_id"


def test_hints_document_preserves_v1_without_policy_data_and_bumps_only_when_present() -> None:
    v1 = HintsCollector().document("db_x")
    assert v1["version"] == 1
    assert "policy_mappings" not in v1 and POLICY_JOINS_KEY not in v1
    assert "policy_joins" not in v1["stats"]

    v2 = HintsCollector().document("db_x", policy_joins=[{"from_table": "a", "from_column": "id", "to_table": "b", "to_column": "a_id", "confidence": "CONFIRMED", "evidence": "e", "query_hint": "h", "source": "Policy_SP.sql"}])
    assert v2["version"] == 2
    assert v2["stats"]["policy_joins"] == 1 and len(v2[POLICY_JOINS_KEY]) == 1

    v3 = HintsCollector().document("db_x", policy_value_encodings=[{
        "table": "dbo.gen_supplier_master", "column": "country", "semantic_type": "COUNTRY",
        "storage_format": "ISO_3166_1_ALPHA_3", "match_strategy": "UPPER_TRIM_EXACT",
        "external_standard": "ISO 3166-1 alpha-3", "confidence": "CONFIRMED",
        "evidence": "owner contract", "query_hint": "Use alpha-3", "source": "Policy_SP.sql",
    }])
    assert v3["version"] == 2
    assert v3["stats"]["policy_value_encodings"] == 1
    assert v3[POLICY_VALUE_ENCODINGS_KEY][0]["storage_format"] == "ISO_3166_1_ALPHA_3"


@pytest.mark.asyncio
async def test_sync_writes_confirmed_policy_joins_and_merges_into_approved_graph_without_touching_relationships_json(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    schema_dir = tmp_path / "policy_join_db" / "schema"
    schema_dir.mkdir(parents=True)
    schema_dir.joinpath("schema.json").write_text(json.dumps({
        "default_schema": "dbo",
        "tables": [
            {"name": "gen_supplier_master", "qualified_name": "dbo.gen_supplier_master", "columns": [{"name": "country"}, {"name": "corp_id"}]},
            {"name": "gen_supplier_codes", "qualified_name": "dbo.gen_supplier_codes", "columns": [{"name": "supplier_code_id"}, {"name": "corp_id"}]},
            {"name": "gen_plant_master", "qualified_name": "dbo.gen_plant_master", "columns": [{"name": "country_name"}]},
        ],
    }), encoding="utf-8")
    rel_file = schema_dir / "relationships.json"
    rel_file.write_text('{"relationships": []}', encoding="utf-8")

    report = await mp.run_mining_phase(
        db_id="policy_join_db", engine_key="mssql", routines=[_script(TSQL_VIEWS + "\n" + CONFIRMED_JOINS_TSQL)],
        databases_dir=tmp_path, collect_hints=False,
    )
    hints = json.loads((schema_dir / "column_hints.json").read_text(encoding="utf-8"))
    assert report["column_hints"]["policy_joins"] == 1 == hints["stats"]["policy_joins"]
    assert len(hints[POLICY_JOINS_KEY]) == 1
    assert json.loads(rel_file.read_text(encoding="utf-8")) == {"relationships": []}  # relationships.json never overwritten

    monkeypatch.setattr(pb, "get_raw_relationships", lambda db_id="policy_join_db": [])
    monkeypatch.setattr(pb, "get_raw_column_hints", lambda db_id="policy_join_db": hints)
    approved = pb.get_approved_relationships("policy_join_db")
    assert len(approved) == 1
    assert approved[0]["from_table"] == "gen_supplier_master"
    assert approved[0]["to_table"] == "gen_supplier_codes"
    assert approved[0]["source"] == "policy_confirmed_join_paths"
    assert approved[0]["confidence"] == "CONFIRMED"


ROUTE_POLICY_TSQL = """
CREATE VIEW dbo.policy_confirmed_join_paths AS
SELECT m.from_table, m.from_column, m.to_table, m.to_column, m.confidence, m.evidence, m.query_hint
FROM (VALUES
    (N'depot', N'region_id', N'region', N'id', N'CONFIRMED', N'owner-confirmed', N'Join depot.region_id = region.id.'),
    (N'region', N'zone_id', N'zone', N'id', N'CONFIRMED', N'owner-confirmed', N'Join region.zone_id = zone.id.'),
    (N'depot', N'zone_id', N'zone', N'id', N'INFERRED', N'same name only', N'must not become a route'),
    (N'depot', N'region_id', N'ghost', N'id', N'CONFIRMED', N'unknown table', N'must not become a route')
) AS m (from_table, from_column, to_table, to_column, confidence, evidence, query_hint)
GO
CREATE VIEW dbo.policy_confirmed_composite_join_paths AS
SELECT m.from_table, m.from_columns, m.to_table, m.to_columns, m.confidence, m.evidence, m.query_hint
FROM (VALUES
    (N'depot', N'region_id, zone_id', N'region', N'id, zone_id', N'CONFIRMED', N'owner-confirmed', N'both columns together')
) AS m (from_table, from_columns, to_table, to_columns, confidence, evidence, query_hint)
GO
"""


@pytest.mark.asyncio
async def test_confirmed_policy_joins_reach_the_route_graph_without_touching_relationships_json_or_using_composite_keys(tmp_path: Path) -> None:
    tables = (
        table("depot", {"id": "INTEGER", "region_id": "INTEGER", "zone_id": "INTEGER"}, pk=("id",)),
        table("region", {"id": "INTEGER", "zone_id": "INTEGER"}, pk=("id",)),
        table("zone", {"id": "INTEGER"}, pk=("id",)),
    )
    schema_dir = tmp_path / "policy_route_db" / "schema"
    schema_dir.mkdir(parents=True)
    schema_doc, inventory, _ = documents(*tables)
    (schema_dir / "schema.json").write_text(json.dumps(schema_doc), encoding="utf-8")
    (schema_dir / "table_inventory.json").write_text(json.dumps(inventory), encoding="utf-8")
    rel_file = schema_dir / "relationships.json"
    rel_file.write_text('{"relationships": []}', encoding="utf-8")

    mined = await mp.run_mining_phase(
        db_id="policy_route_db", engine_key="mssql", routines=[_script(ROUTE_POLICY_TSQL)], databases_dir=tmp_path, collect_hints=False,
    )
    assert mined["column_hints"]["policy_joins"] == 2 and mined["column_hints"]["policy_composite_joins"] == 1

    report = await pp.run_paths_phase(db_id="policy_route_db", databases_dir=tmp_path)
    assert report["ok"] and report["policy_joins_used"] == 2 and report["policy_joins_rejected"] == 0
    doc = json.loads((schema_dir / "join_paths.json").read_text(encoding="utf-8"))
    assert [(p["a"], p["b"]) for p in doc["pairs"]] == [("depot", "zone")]
    route = doc["pairs"][0]["routes"][0]
    assert route["tables"] == ["depot", "region", "zone"] and [j["evidence"] for j in route["joins"]] == [["policy_confirmed"], ["policy_confirmed"]]
    assert doc["pairs"][0]["hops"] == 2  # the composite key and the INFERRED row did not create a shorter route
    assert json.loads(rel_file.read_text(encoding="utf-8")) == {"relationships": []}  # never overwritten by policy data
