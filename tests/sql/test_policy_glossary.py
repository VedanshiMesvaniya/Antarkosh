"""A term the policy glossary confirms brings the table it names into schema retrieval.

General rules only: the tables and terms below are invented. The glossary is optional and additive: without the saved file, or with the
flag off, nothing in retrieval changes.
"""

from __future__ import annotations

import json
import logging
import re
from pathlib import Path
from typing import Any

import pytest

import src.sql.semantics.policy_glossary as pg
from src.sql.knowledge import loaders
from src.sql.mining.catalog_index import CatalogIndex
from src.sql.sa.routines import Routine
from src.sql.schema_retrieval import build_scoped_schema_fallback
from src.sql.semantics.hints import HintsCollector
from src.sql.semantics.policy_mappings import extract_policy_glossary

DB = "glossary_db"
CATALOG_DOC = {
    "default_schema": "dbo",
    "tables": [
        {"name": n, "qualified_name": f"dbo.{n}", "columns": [{"name": c} for c in cols]}
        for n, cols in {
            "notices": ["notice_no", "flag"],
            "notice_costs": ["notice_no", "amount"],
            "notice_parts": ["notice_no", "part"],
            "jobs": ["job_no"],
            "jobs_extra": ["job_no"],
            "jobs_late": ["job_no"],
            "jobs_open": ["job_no"],
            "sites": ["site_no", "site_title"],
            "vendors": ["vendor_id"],
            "vendor_codes": ["vendor_code"],
        }.items()
    ],
}

ROWS = [
    "(N'Notice', N'Record kept in notices, keyed by notice_no.', N'notices', N'CONFIRMED', N'primary key')",
    "(N'cost recovery', N'Costs recorded against a notice.', N'notice_costs; notice_parts; notices.flag', N'CONFIRMED', N'procedures')",
    "(N'JOB', N'Record kept in the jobs tables.', N'jobs; jobs_extra; jobs_late; jobs_open', N'CONFIRMED', N'tables')",  # too broad
    "(N'vendor', N'Ambiguous word. vendors holds vendors; vendor_codes holds codes. Ask which one is meant.', N'vendors; vendor_codes', N'CONFIRMED', N'tables')",
    "(N'site title', N'Plant display name.', N'sites.site_title', N'CONFIRMED', N'report')",
    "(N'guess', N'Not sure.', N'notices', N'INFERRED', N'none')",
    "(N'wc', N'Count of written concerns.', N'columns named wc', N'CONFIRMED', N'report')",  # no table named
    "(N'Quality Concern', N'Used in emails.', N'qc_* tables', N'CONFIRMED', N'procedures')",  # wildcard only
    "(N'ghost', N'Names a table that is not in the catalog.', N'no_such_table', N'CONFIRMED', N'none')",
    "(N'Alpha, Beta', N'Two words for one thing.', N'vendor_codes', N'CONFIRMED', N'tables')",
    "(N'x', N'one letter term', N'jobs', N'CONFIRMED', N'tables')",
]


def _script(*rows: str) -> str:
    body = ",\n    ".join(rows)
    return (
        "CREATE VIEW dbo.policy_glossary AS\nSELECT m.term, m.meaning, m.maps_to, m.confidence, m.evidence\n"
        f"FROM (VALUES\n    {body}\n) AS m (term, meaning, maps_to, confidence, evidence)\nGO\n"
    )


def _parse(*rows: str) -> list[dict[str, Any]]:
    text = _script(*rows)
    routine = Routine("dbo", "Policy_SP", "SCRIPT", "folder", text, members=("policy_glossary",))
    return extract_policy_glossary([routine], CatalogIndex.from_document(CATALOG_DOC))


# ------------------------------------------------------------------------------------------------ sync: what is kept


def test_only_confirmed_unambiguous_terms_that_name_real_tables_are_kept() -> None:
    kept = {tuple(r["terms"]): r["tables"] for r in _parse(*ROWS)}
    assert kept[("Notice",)] == ["notices"]
    assert kept[("cost recovery",)] == ["notice_costs", "notice_parts", "notices"]  # table.column counts as its table
    assert kept[("site title",)] == ["sites"]
    assert kept[("Alpha", "Beta")] == ["vendor_codes"]  # one row, two words
    assert kept[("JOB",)] == ["jobs", "jobs_extra", "jobs_late", "jobs_open"]  # kept; too broad to use is decided at question time
    for dropped in ("vendor", "guess", "wc", "Quality Concern", "ghost", "x"):
        assert not any(dropped in terms for terms in kept), dropped


def test_a_table_dot_column_needs_a_real_column_and_nothing_is_read_without_a_catalog() -> None:
    assert _parse("(N'flagged', N'm', N'notices.no_such_column', N'CONFIRMED', N'e')") == []
    routine = Routine("dbo", "Policy_SP", "SCRIPT", "folder", _script(ROWS[0]), members=("policy_glossary",))
    assert extract_policy_glossary([routine], None) == []


def test_the_rows_are_saved_beside_the_other_policy_data_and_the_old_contract_is_unchanged() -> None:
    rows = _parse(ROWS[0])
    doc = HintsCollector().document(DB, policy_glossary=rows)
    assert doc["policy_glossary"] == rows and doc["stats"]["policy_glossary"] == 1 and doc["version"] == 2
    plain = HintsCollector().document(DB)
    assert "policy_glossary" not in plain and plain["version"] == 1


# ------------------------------------------------------------------------------------------------ question time: matching


@pytest.fixture(autouse=True)
def _clear_cache() -> None:
    pg._CACHE.clear()


def _rows() -> list[dict[str, Any]]:
    return _parse(*ROWS)


@pytest.mark.parametrize(
    ("question", "expected"),
    [
        ("show all live Notices", ["notices"]),  # plural s
        ("list notice numbers", ["notices"]),  # the word stands alone; case does not matter
        ("NOTICE details", ["notices"]),
        ("show the cost recovery entries", ["notice_costs", "notice_parts", "notices"]),
        ("site   title of each plant", ["sites"]),  # any spacing between words
        ("their cost-recovery entries", ["notice_costs", "notice_parts", "notices"]),  # a hyphen between the words
        ("alpha and beta", ["vendor_codes"]),
        ("noticeboard messages", []),  # inside another word
        ("notice_costs rows", []),  # inside an identifier
        ("show JOBs", []),  # names four tables: too broad
        ("show vendors", []),  # ambiguous word was dropped at sync
        ("", []),
    ],
)
def test_a_term_matches_only_as_a_whole_word(question: str, expected: list[str]) -> None:
    assert pg.matching_tables(question, _rows())[0] == expected


def test_at_most_three_tables_and_the_longest_term_comes_first() -> None:
    rows = _parse(
        "(N'cost recovery', N'm', N'notice_costs; notice_parts; notices', N'CONFIRMED', N'e')",
        "(N'site title', N'm', N'sites', N'CONFIRMED', N'e')",
    )
    tables, terms = pg.matching_tables("cost recovery for each site title", rows)
    assert tables == ["notice_costs", "notice_parts", "notices"] and terms == ["cost recovery", "site title"]
    assert len(tables) <= pg.MAX_ANCHORS


# ------------------------------------------------------------------------------------------------ question time: the switch


def _saved(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *, flag: bool) -> Path:
    path = tmp_path / "column_hints.json"
    path.write_text(json.dumps({"policy_glossary": _rows()}), encoding="utf-8")
    real = loaders.get_knowledge_path
    monkeypatch.setattr(loaders, "get_knowledge_path", lambda kind, db_id=loaders.DEFAULT_DB_ID: path if kind == "column_hints" else real(kind, db_id))
    monkeypatch.setattr("src.utils.feature_flags.is_db_feature_enabled", lambda name, db_id: flag and name == pg.FLAG)
    return path


def test_the_flag_is_registered_and_starts_off() -> None:
    from src.utils.feature_flags import DB_FEATURE_FLAGS, OFF_BY_DEFAULT_FLAGS

    assert pg.FLAG in DB_FEATURE_FLAGS and pg.FLAG in OFF_BY_DEFAULT_FLAGS


def test_off_it_only_logs_what_it_would_add(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture) -> None:
    _saved(tmp_path, monkeypatch, flag=False)
    with caplog.at_level(logging.INFO, logger=pg.logger.name):
        assert pg.policy_glossary_anchor_tables("show Notices", DB) == set()
    assert "policy_glossary_shadow" in caplog.text and "notices" in caplog.text


def test_on_it_returns_the_tables(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _saved(tmp_path, monkeypatch, flag=True)
    assert pg.policy_glossary_anchor_tables("show Notices", DB) == {"notices"}
    assert pg.policy_glossary_anchor_tables("something unrelated", DB) == set()


def test_no_file_or_a_broken_file_changes_nothing(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    path = _saved(tmp_path, monkeypatch, flag=True)
    path.write_text("not json", encoding="utf-8")
    assert pg.policy_glossary_anchor_tables("show Notices", DB) == set()
    path.write_text(json.dumps({"policy_glossary": [{"terms": "Notices", "tables": 5}, "junk", {"terms": [], "tables": ["a"]}]}), encoding="utf-8")
    assert pg.policy_glossary_anchor_tables("show Notices", DB) == set()
    path.unlink()
    assert pg.policy_glossary_anchor_tables("show Notices", DB) == set()


# ------------------------------------------------------------------------------------------------ schema retrieval


def _full_schema() -> str:
    names = [f"filler_{i}" for i in range(9)] + ["notices"]
    return "\n\n".join(f"CREATE TABLE {n} (\n  id INT,\n  note VARCHAR(20)\n);" for n in names)


def test_a_confirmed_term_brings_its_table_into_the_scoped_schema(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _saved(tmp_path, monkeypatch, flag=True)
    on = build_scoped_schema_fallback(_full_schema(), "show all Notices", db_id=DB)
    assert re.search(r"\bnotices\b", on)  # the compacted schema writes "notices: id(int), ..."

    off_path = _saved(tmp_path, monkeypatch, flag=False)
    assert off_path.exists()
    off = build_scoped_schema_fallback(_full_schema(), "show all Notices", db_id=DB)
    assert not re.search(r"\bnotices\b", off)  # same question, flag off: the old choice of the first tables


# ------------------------------------------------------------------------------------------------ the whole sync


@pytest.mark.asyncio
async def test_a_sync_saves_the_glossary_and_a_script_without_one_saves_nothing_new(tmp_path: Path) -> None:
    from src.sql.sa import mining_phase as mp

    schema_dir = tmp_path / "glossary_sync_db" / "schema"
    schema_dir.mkdir(parents=True)
    schema_dir.joinpath("schema.json").write_text(json.dumps(CATALOG_DOC), encoding="utf-8")
    routine = Routine("dbo", "Policy_SP", "SCRIPT", "folder", _script(*ROWS), members=("policy_glossary",))
    report = await mp.run_mining_phase(
        db_id="glossary_sync_db", engine_key="mssql", routines=[routine], databases_dir=tmp_path, collect_hints=False,
    )
    hints = json.loads((schema_dir / "column_hints.json").read_text(encoding="utf-8"))
    assert report["column_hints"]["policy_glossary"] == len(hints["policy_glossary"]) == hints["stats"]["policy_glossary"] == 5
    assert {tuple(r["terms"]) for r in hints["policy_glossary"]} == {
        ("Notice",), ("cost recovery",), ("JOB",), ("site title",), ("Alpha", "Beta"),
    }
    # The same loader the question-time code uses reads what the sync wrote.
    pg._CACHE.clear()
    assert pg.matching_tables("show Notices", [r for r in hints["policy_glossary"] if pg._valid(r)])[0] == ["notices"]

    other = Routine("dbo", "Other_SP", "SCRIPT", "folder", "CREATE VIEW dbo.policy_lookup_map AS SELECT 1 AS a", members=("policy_lookup_map",))
    again = await mp.run_mining_phase(
        db_id="glossary_sync_db", engine_key="mssql", routines=[other], databases_dir=tmp_path, collect_hints=False,
    )
    assert "policy_glossary" not in (again.get("column_hints") or {})
