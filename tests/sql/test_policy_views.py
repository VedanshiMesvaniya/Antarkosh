"""A policy script written as read-only ``policy_*`` views of literal rows is read by a sync (it used to be skipped whole).

The file is text: it is never deployed or executed, only the ``policy_column_value_mappings`` view is read, and the other policy
views of the same file (which have other column counts) are never mistaken for mappings.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from src.sql import procedure_files as pf
from src.sql.mining.catalog_index import CatalogIndex
from src.sql.sa import mining_phase as mp
from src.sql.sa.routines import Routine
from src.sql.semantics.policy_mappings import extract_policy_mappings, is_policy_view_script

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
            {"name": "gen_supplier_master", "qualified_name": "dbo.gen_supplier_master", "columns": [{"name": "country"}]},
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
