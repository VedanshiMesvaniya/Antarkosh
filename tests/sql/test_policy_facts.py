"""Policy descriptions read at sync (sensitive columns, table kinds, metrics, column meanings) and what uses them.

General rules only: the tables, columns and words below are invented. With the flags off nothing changes, and nothing here ever
holds or needs a value of any column.
"""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

import src.sql.assume as am
import src.sql.policy_guard as pg
import src.sql.prompt_builder as pb
from src.sql.knowledge import loaders
from src.sql.mining.catalog_index import CatalogIndex
from src.sql.sa import mining_phase as mp
from src.sql.sa.routines import Routine
from src.sql.semantics import business_names as bn
from src.sql.semantics import policy_facts as pf
from src.sql.semantics import policy_mappings as pm

DB = "facts_db"


def _table(name: str, *columns: str) -> dict[str, Any]:
    return {"name": name, "qualified_name": f"dbo.{name}", "columns": [{"name": c} for c in ("id", *columns)]}


CATALOG_DOC = {
    "default_schema": "dbo",
    "tables": [
        _table("staff", "email", "phone", "salary", "plant_id"),
        _table("plants", "country_name", "city"),
        _table("staff_2013", "email"),
        _table("batches", "weight", "cost"),
    ],
}

# Every view in both literal forms, with empty cells written as '' and as NULL / CAST(NULL AS ...).
SCRIPT = """
CREATE VIEW dbo.policy_sensitive_columns AS
SELECT m.table_name, m.column_name, m.category
FROM (VALUES
    (N'staff', N'email', N'personal'),
    (N'staff', N'phone', N'PERSONAL'),
    (N'staff', N'salary', N'financial'),
    (N'staff', N'no_such_column', N'personal'),
    (N'no_such_table', N'email', N'personal'),
    (N'staff', N'email', N'personal')
) AS m (table_name, column_name, category)
GO
CREATE VIEW dbo.policy_table_facts AS
SELECT 'staff' AS table_name, 'BUSINESS' AS table_kind, 'id' AS primary_key, '' AS flag_columns, '' AS text_typed_columns,
       NULL AS translation_table, CAST(NULL AS varchar(10)) AS language_column, 'main' AS usage_class, 'Employees.' AS note
UNION ALL
SELECT 'staff_2013', 'backup', '', '', '', '', '', '', 'Old copy.'
UNION ALL
SELECT 'plants', 'MYSTERY', '', '', '', '', '', '', ''
UNION ALL
SELECT 'no_such_table', 'BUSINESS', '', '', '', '', '', '', ''
GO
CREATE VIEW dbo.policy_metric_definitions AS
SELECT m.table_name FROM (VALUES
    (N'batches', N'weight', N'Produced weight', N'SUM', N'', N'one row per batch', N'CONFIRMED', N'rule 1', N'Total with SUM.'),
    (N'batches', N'cost', N'Unit cost', N'NONE', N'', N'', N'CONFIRMED', N'rule 2', N''),
    (N'batches', N'cost', N'Unit cost', N'NONE', N'', N'', N'CONFIRMED', N'rule 2', N''),
    (N'batches', N'weight', N'Bad aggregation', N'MEDIAN', N'', N'', N'CONFIRMED', N'', N''),
    (N'batches', N'weight', N'', N'SUM', N'', N'', N'CONFIRMED', N'', N''),
    (N'batches', N'weight', N'Bad confidence', N'SUM', N'', N'', N'MAYBE', N'', N'')
) AS m (table_name, column_name, metric_name, default_aggregation, unit_column, grain, confidence, evidence, query_hint)
GO
CREATE VIEW dbo.policy_column_semantics AS
SELECT m.table_name FROM (VALUES
    (N'plants', N'country_name', N'COUNTRY', N'FILTER_DIMENSION', N'CONFIRMED', N'doc', N'Plant country field'),
    (N'plants', N'city', N'', N'', N'INFERRED', N'', N'Plant city'),
    (N'staff', N'plant_id', N'IDENTIFIER', N'NOT_A_ROLE', N'CONFIRMED', N'', N'Bad role'),
    (N'staff', N'email', N'free text', N'', N'CONFIRMED', N'', N'Bad type token'),
    (N'staff', N'phone', N'CUSTOM_1', N'', N'CONFIRMED', N'', N'')
) AS m (table_name, column_name, semantic_type, role, confidence, evidence, note)
GO
"""
VIEWS = ("policy_sensitive_columns", "policy_table_facts", "policy_metric_definitions", "policy_column_semantics")


def _routine(script: str = SCRIPT, members: tuple[str, ...] = VIEWS) -> Routine:
    return Routine("dbo", "Policy_SP", "SCRIPT", "folder", script, members=members)


def _catalog() -> CatalogIndex:
    catalog = CatalogIndex.from_document(CATALOG_DOC)
    assert catalog is not None
    return catalog


# ------------------------------------------------------------------------------------------------ reading the views at sync


def test_sensitive_columns_keep_only_real_columns_once() -> None:
    rows = pm.extract_policy_sensitive_columns([_routine()], _catalog())
    assert [(r["table"], r["column"], r["category"]) for r in rows] == [
        ("dbo.staff", "email", "PERSONAL"),
        ("dbo.staff", "phone", "PERSONAL"),
        ("dbo.staff", "salary", "FINANCIAL"),
    ]


def test_table_facts_accept_empty_cells_and_drop_unknown_kinds_and_tables() -> None:
    rows = pm.extract_policy_table_facts([_routine()], _catalog())
    assert {(r["table"], r["table_kind"]) for r in rows} == {("dbo.staff", "BUSINESS"), ("dbo.staff_2013", "BACKUP")}
    staff = next(r for r in rows if r["table"] == "dbo.staff")
    assert staff["usage_class"] == "main" and staff["note"] == "Employees."


def test_metric_definitions_validate_aggregation_confidence_and_name() -> None:
    rows = pm.extract_policy_metric_definitions([_routine()], _catalog())
    assert [(r["column"], r["metric_name"], r["default_aggregation"]) for r in rows] == [
        ("weight", "Produced weight", "SUM"),
        ("cost", "Unit cost", "NONE"),
    ]
    assert rows[0]["grain"] == "one row per batch" and rows[0]["query_hint"] == "Total with SUM."


def test_column_semantics_validate_role_and_type() -> None:
    rows = pm.extract_policy_column_semantics([_routine()], _catalog())
    assert {(r["table"], r["column"]): r["note"] for r in rows} == {
        ("dbo.plants", "country_name"): "Plant country field",
        ("dbo.plants", "city"): "Plant city",
        ("dbo.staff", "phone"): "",
    }  # an unknown role and a type that is not a plain token are dropped, never guessed


@pytest.mark.parametrize("extract", [
    pm.extract_policy_sensitive_columns, pm.extract_policy_table_facts,
    pm.extract_policy_metric_definitions, pm.extract_policy_column_semantics,
])
def test_nothing_is_read_without_a_catalog_or_the_view(extract: Any) -> None:
    assert extract([_routine()], None) == []
    assert extract([_routine("CREATE VIEW dbo.policy_glossary AS SELECT 'a','b','c','d','e'", ("policy_glossary",))], _catalog()) == []


def test_empty_cells_are_still_refused_for_every_view_read_before() -> None:
    assert pm._row_fields("'a', '', 'c'", 3) is None  # unchanged default: an empty cell is a malformed row
    assert pm._row_fields("'a', '', NULL", 3, allow_empty=True) == ["a", "", ""]
    assert pm._row_fields("'a', CAST(NULL AS DECIMAL(10, 2)), 'c'", 3, allow_empty=True) == ["a", "", "c"]
    assert pm._select_row_fields("SELECT 'a', ''", 2) is None
    assert pm._select_row_fields("SELECT 'a' AS x, CAST(NULL AS varchar(5)) AS y", 2, allow_empty=True) == ["a", ""]


# ------------------------------------------------------------------------------------------------ the whole sync


@pytest.mark.asyncio
async def test_a_sync_saves_the_four_descriptions_and_nothing_extra_without_them(tmp_path: Path) -> None:
    schema_dir = tmp_path / "facts_sync_db" / "schema"
    schema_dir.mkdir(parents=True)
    schema_dir.joinpath("schema.json").write_text(json.dumps(CATALOG_DOC), encoding="utf-8")
    report = await mp.run_mining_phase(
        db_id="facts_sync_db", engine_key="mssql", routines=[_routine()], databases_dir=tmp_path, collect_hints=False,
    )
    hints = json.loads((schema_dir / "column_hints.json").read_text(encoding="utf-8"))
    for view, count in zip(VIEWS, (3, 2, 2, 3), strict=True):
        assert report["column_hints"][view] == count == hints["stats"][view] == len(hints[view])
    assert hints["version"] == 2

    only_glossary = _routine(
        "CREATE VIEW dbo.policy_glossary AS SELECT 'staff', 'm', 'staff', 'CONFIRMED', 'e'", ("policy_glossary",)
    )
    await mp.run_mining_phase(
        db_id="facts_sync_db", engine_key="mssql", routines=[only_glossary], databases_dir=tmp_path, collect_hints=False,
    )
    hints = json.loads((schema_dir / "column_hints.json").read_text(encoding="utf-8"))
    assert not any(view in hints for view in VIEWS)  # a policy without these views produces the file it always did


@pytest.mark.asyncio
async def test_a_failing_extractor_never_fails_the_sync(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    schema_dir = tmp_path / "facts_boom_db" / "schema"
    schema_dir.mkdir(parents=True)
    schema_dir.joinpath("schema.json").write_text(json.dumps(CATALOG_DOC), encoding="utf-8")

    def boom(*_a: Any, **_k: Any) -> list[dict[str, str]]:
        raise RuntimeError("unexpected")

    monkeypatch.setattr(mp, "extract_policy_table_facts", boom)
    report = await mp.run_mining_phase(
        db_id="facts_boom_db", engine_key="mssql", routines=[_routine()], databases_dir=tmp_path, collect_hints=False,
    )
    assert report["ok"] is True and "policy_table_facts" not in report["column_hints"]
    assert report["column_hints"]["policy_sensitive_columns"] == 3  # the others are unaffected


# ------------------------------------------------------------------------------------------------ question time


@pytest.fixture()
def knowledge(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A database folder the readers find, and clean caches."""
    root = tmp_path / "db"
    (root / "schema").mkdir(parents=True)
    (root / "semantics").mkdir()

    def path_for(db_id: str = DB, relative_path: str | None = None) -> Path:
        target = root / str(relative_path)
        if not target.exists():
            raise loaders.KnowledgeFileNotFound(str(target))
        return target

    monkeypatch.setattr(loaders, "get_database_knowledge_path", path_for)
    pf._CACHE.clear()
    bn._CACHE.clear()
    am._LABEL_CACHE.clear()
    from src.sql.semantics import policy_glossary as pg_glossary

    pg_glossary._CACHE.clear()
    return root


def _save_hints(root: Path, **sections: list[dict[str, Any]]) -> None:
    root.joinpath("schema", "column_hints.json").write_text(json.dumps({"version": 2, "columns": [], **sections}), encoding="utf-8")


def _flags(monkeypatch: pytest.MonkeyPatch, *names: str) -> None:
    monkeypatch.setattr("src.utils.feature_flags.is_db_feature_enabled", lambda name, db_id: name in names)


SENSITIVE = [
    {"table": "dbo.staff", "column": "email", "category": "PERSONAL"},
    {"table": "dbo.staff", "column": "salary", "category": "FINANCIAL"},
]
KINDS = [
    {"table": "dbo.staff", "table_kind": "BUSINESS"},
    {"table": "dbo.staff_2013", "table_kind": "BACKUP"},
]
METRICS = [
    {"table": "dbo.batches", "column": "weight", "metric_name": "Produced weight", "default_aggregation": "SUM",
     "grain": "one row per batch", "confidence": "CONFIRMED", "unit_column": "", "query_hint": ""},
    {"table": "dbo.batches", "column": "cost", "metric_name": "Unit cost", "default_aggregation": "NONE",
     "confidence": "CONFIRMED", "unit_column": "", "grain": "", "query_hint": ""},
]


def test_loaders_read_what_sync_saved_and_follow_the_file(knowledge: Path) -> None:
    assert pf.load_sensitive_columns(DB) == [] and pf.sensitive_index(DB) == {} and pf.table_kinds(DB) == {}  # no file
    _save_hints(knowledge, policy_sensitive_columns=[*SENSITIVE, {"table": "x"}, "junk"], policy_table_facts=KINDS)
    assert pf.sensitive_index(DB) == {"staff": {"email": "PERSONAL", "salary": "FINANCIAL"}}  # a malformed row is ignored
    assert pf.table_kinds(DB) == {"staff": "BUSINESS", "staff_2013": "BACKUP"}
    knowledge.joinpath("schema", "column_hints.json").write_text("not json", encoding="utf-8")
    pf._CACHE.clear()
    assert pf.load_sensitive_columns(DB) == []  # an unreadable file is the same as none


# ------------------------------------------------------------------------------------------------ business names


def _card(confidence: str, full_name: str) -> dict[str, Any]:
    return {"generated_by": "auto_column_meaning", "tables": {"plants": {"columns": {"city": {"full_name": full_name, "confidence": confidence}}}}}


def test_a_table_name_comes_from_the_glossary_then_the_comment_then_the_name(knowledge: Path) -> None:
    schema = {"tables": [
        {"name": "sqts_main_lear", "comment": "Quality notices", "columns": []},
        {"name": "plants", "comment": "Holds the plants. See wiki.", "columns": []},  # a sentence is not a name
    ]}
    knowledge.joinpath("schema", "schema.json").write_text(json.dumps(schema), encoding="utf-8")
    glossary = [
        {"terms": ["QN", "quality notification"], "tables": ["sqts_main_lear"], "meaning": "m"},
        {"terms": ["site"], "tables": ["plants", "sqts_main_lear"], "meaning": "m"},  # names two tables: names neither
    ]
    _save_hints(knowledge, policy_glossary=glossary)
    assert bn.table_label(DB, "dbo.SQTS_Main_Lear") == bn.Label("quality notification", "glossary")  # a multi-word term first
    _save_hints(knowledge)
    assert bn.table_label(DB, "sqts_main_lear") == bn.Label("quality notices", "catalog_comment")
    plants = bn.table_label(DB, "gen_plant_master")
    assert plants == bn.Label("plant master", "name", guess=True) and plants.display("gen_plant_master") == "plant master (gen_plant_master)"
    assert bn.table_label(DB, "plants").guess  # the sentence comment was refused


def test_a_column_name_comes_from_the_policy_then_the_card_then_the_comment_then_the_name(knowledge: Path) -> None:
    _save_hints(knowledge, policy_column_semantics=[
        {"table": "dbo.plants", "column": "country_name", "confidence": "CONFIRMED", "note": "Plant country field"},
        {"table": "dbo.plants", "column": "city", "confidence": "UNRESOLVED", "note": "Unsure"},
    ])
    knowledge.joinpath("semantics", "column_dictionary.json").write_text(json.dumps(_card("high", "city name")), encoding="utf-8")
    assert bn.column_label(DB, "plants", "country_name") == bn.Label("plant country field", "policy_column_semantics")
    assert bn.column_label(DB, "plants", "city") == bn.Label("city name", "meaning_card")  # UNRESOLVED policy rows are not used
    knowledge.joinpath("semantics", "column_dictionary.json").write_text(json.dumps(_card("low", "city name")), encoding="utf-8")
    bn._CACHE.clear()
    knowledge.joinpath("schema", "schema.json").write_text(
        json.dumps({"tables": [{"name": "plants", "columns": [{"name": "city", "comment": "Town"}, {"name": "zip", "comment": "a = b"}]}]}),
        encoding="utf-8",
    )
    assert bn.column_label(DB, "plants", "city") == bn.Label("town", "catalog_comment")  # a low-confidence card is not used
    zip_label = bn.column_label(DB, "plants", "zip")
    assert zip_label.guess and zip_label.display("plants.zip") == "zip (plants.zip)"


def test_the_flag_decides_whether_notes_use_the_new_names_and_a_names_file_always_wins(knowledge: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _save_hints(knowledge, policy_glossary=[{"terms": ["notice"], "tables": ["sqts_main_lear"], "meaning": "m"}])
    _flags(monkeypatch)
    assert am.table_label(DB, "sqts_main_lear") == "main lear"  # off: exactly as before
    assert am.column_label(DB, "plants", "country_name") == "country name"
    _flags(monkeypatch, bn.FLAG)
    assert am.table_label(DB, "sqts_main_lear") == "notice"
    assert am.column_label(DB, "plants", "country_name") == "country name (plants.country_name)"  # a guess shows the raw name
    knowledge.joinpath("semantics", "business_names.json").write_text(json.dumps({"tables": {"sqts_main_lear": "quality notice"}}), encoding="utf-8")
    am._LABEL_CACHE.clear()
    assert am.table_label(DB, "sqts_main_lear") == "quality notice"  # the hand-written file is only ever an override


def test_the_flags_are_registered_and_start_off() -> None:
    from src.utils.feature_flags import DB_FEATURE_FLAGS, OFF_BY_DEFAULT_FLAGS

    for flag in (bn.FLAG, pg.FLAG):
        assert flag in DB_FEATURE_FLAGS and flag in OFF_BY_DEFAULT_FLAGS


# ------------------------------------------------------------------------------------------------ the prompt block


def _full_policy(knowledge: Path) -> None:
    _save_hints(
        knowledge, policy_sensitive_columns=SENSITIVE, policy_table_facts=KINDS, policy_metric_definitions=METRICS,
    )


def test_the_prompt_block_is_empty_unless_the_flag_is_on(knowledge: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _full_policy(knowledge)
    _flags(monkeypatch)
    assert pg.policy_facts_hint(DB, "list staff", {"staff"}) == ""


def test_the_prompt_block_names_only_what_the_shown_tables_have(knowledge: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _full_policy(knowledge)
    _flags(monkeypatch, pg.FLAG)
    block = pg.policy_facts_hint(DB, "total produced weight per batch", {"dbo.staff", "staff_2013", "batches"})
    assert "`staff.email` (PERSONAL)" in block and "`staff.salary` (FINANCIAL)" in block and "Never use SELECT *" in block
    assert "`staff_2013`" in block and "`staff`," not in block.split("Backup")[1]  # only the backup table is listed as backup
    assert '`batches.weight` is "Produced weight": measured with SUM. Grain: one row per batch.' in block
    assert "cost" not in block  # the question does not name that metric
    assert "batches.cost" in pg.policy_facts_hint(DB, "average unit cost", {"batches"})
    assert "do not total, average or rank it automatically" in pg.policy_facts_hint(DB, "average unit cost", {"batches"})
    assert pg.policy_facts_hint(DB, "anything", {"plants"}) == ""  # nothing known about the tables shown
    assert pg.policy_facts_hint(DB, "anything", set()) == ""


def test_the_prompt_builder_adds_the_block_and_without_it_the_prompt_is_unchanged(knowledge: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _full_policy(knowledge)
    monkeypatch.setattr(pb, "get_raw_relationships", lambda db_id=DB: [])
    monkeypatch.setattr(pb, "build_column_glossary_for_query", lambda q, db_id=DB: "")
    dialect = SimpleNamespace(name="T-SQL", date_functions="", sqlglot_dialect="tsql")
    schema = "staff: id(int, PK), email(varchar), salary(decimal)\n\nplants: id(int, PK), city(varchar)"
    _flags(monkeypatch)
    off = pb.build_sql_prompt("list staff", schema, dialect, db_id=DB)
    _flags(monkeypatch, pg.FLAG)
    on = pb.build_sql_prompt("list staff", schema, dialect, db_id=DB)
    assert "Policy notes" not in off and "Policy notes" in on and "`staff.email` (PERSONAL)" in on
    assert on.replace(on[on.index("\n\nPolicy notes"):on.index("\n\nPolicy notes") + len(pg.policy_facts_hint(DB, "list staff", {"staff", "plants"}))], "") == off


# ------------------------------------------------------------------------------------------------ checking the final SQL


@pytest.mark.parametrize(
    ("sql", "question", "expected"),
    [
        ("SELECT s.id, s.email FROM staff s", "list all staff", {"sensitive": ["staff.email"]}),
        ("SELECT s.email FROM staff s", "list staff email addresses", {}),  # named in the question
        ("SELECT * FROM staff", "list all staff", {"sensitive": ["staff.email", "staff.salary"]}),  # SELECT * exposes them
        ("SELECT p.* FROM staff s JOIN plants p ON p.id = s.plant_id", "list plants of staff", {}),  # a star on a table with none
        ("SELECT s.id FROM staff s WHERE s.email = 'x'", "staff with a given contact", {}),  # filtered, not returned
        ("SELECT COUNT(s.email), AVG(s.salary) FROM staff s", "how many staff", {}),  # counted, not returned
        ("SELECT id FROM staff", "list staff", {}),
        ("SELECT s.id, s.salary AS pay FROM staff s", "show staff pay", {"sensitive": ["staff.salary"]}),  # 'pay' is not the column's word
        ("SELECT id FROM staff_2013", "list staff", {"not_live_tables": ["staff_2013"]}),
        ("SELECT id FROM staff_2013", "list the staff 2013 table", {}),  # the question names it
        ("SELECT SUM(b.cost), SUM(b.weight) FROM batches b", "totals", {"unsummable": ["batches.cost"]}),
        ("SELECT MAX(b.cost) FROM batches b", "highest cost", {}),  # only adding up and averaging are refused
        ("SELECT sub.email FROM (SELECT s.email FROM staff s) sub", "list staff", {"sensitive": ["staff.email"]}),
    ],
)
def test_observe_reports_what_the_policy_objects_to(
    knowledge: Path, monkeypatch: pytest.MonkeyPatch, sql: str, question: str, expected: dict[str, list[str]]
) -> None:
    _full_policy(knowledge)
    _flags(monkeypatch)
    assert pg.observe(sql, question, "tsql", DB) == expected


def test_observe_is_silent_without_a_policy_and_never_raises(knowledge: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _flags(monkeypatch)
    assert pg.observe("SELECT email FROM staff", "list", "tsql", DB) == {}  # no policy rows saved
    _full_policy(knowledge)
    for bad in ("", "this is not sql ((", "SELECT 1"):
        assert pg.observe(bad, "list", "tsql", DB) == {}


def test_observe_logs_in_shadow_mode_and_changes_nothing(knowledge: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture) -> None:
    _full_policy(knowledge)
    _flags(monkeypatch)
    sql = "SELECT s.email FROM staff s"
    with caplog.at_level("INFO", logger=pg.logger.name):
        findings = pg.observe(sql, "list staff", "tsql", DB)
    assert findings == {"sensitive": ["staff.email"]}
    assert any("policy_facts_shadow" in r.message and "staff.email" in r.message and "mode=shadow" in r.message for r in caplog.records)
    assert sql == "SELECT s.email FROM staff s"  # the SQL is never rewritten or blocked
