"""A composite key is approved only as a whole (``policy_confirmed_composite_join_paths``).

General rules only: every table below is invented. The view is optional and additive: without it nothing in the pipeline changes.
Either column of a composite key alone matches the wrong rows, so the parser keeps the key as one item, the prompt shows it as one
join, and the country guard refuses a join that equates only part of it.
"""

from __future__ import annotations

from typing import Any

import pytest

import src.sql.country_guard as cg
import src.sql.prompt_builder as pb
import src.sql.retrieval_terms as rt
from src.sql.mining.catalog_index import CatalogIndex
from src.sql.sa.routines import Routine
from src.sql.schema_retrieval import format_scoped_relationships
from src.sql.semantics.hints import HintsCollector
from src.sql.semantics.policy_mappings import extract_policy_composite_joins

DB = "composite_db"
QUERY = "carriers from India ranked by shipped weight"
CATALOG_DOC = {
    "default_schema": "dbo",
    "tables": [
        {"name": "depots", "qualified_name": "dbo.depots", "columns": [{"name": "depot_row_id"}, {"name": "depot_id"}, {"name": "depot_seq"}, {"name": "country"}]},
        {"name": "carrier_depots", "qualified_name": "dbo.carrier_depots", "columns": [{"name": "carrier_id"}, {"name": "depot_id"}, {"name": "depot_seq"}]},
        {"name": "carriers", "qualified_name": "dbo.carriers", "columns": [{"name": "carrier_id"}, {"name": "country"}]},
        {"name": "shipments", "qualified_name": "dbo.shipments", "columns": [{"name": "depot_row_id"}, {"name": "weight"}]},
    ],
}
GOOD_ROW = "(N'carrier_depots', N'depot_id, depot_seq', N'depots', N'depot_id, depot_seq', N'CONFIRMED', N'unique key of depots', N'Join on both columns')"


def _script(*rows: str, view: str = "policy_confirmed_composite_join_paths") -> str:
    body = ",\n    ".join(rows)
    return (
        f"CREATE VIEW dbo.{view} AS\nSELECT m.from_table, m.from_columns, m.to_table, m.to_columns, m.confidence, m.evidence, m.query_hint\n"
        f"FROM (VALUES\n    {body}\n) AS m (from_table, from_columns, to_table, to_columns, confidence, evidence, query_hint)\nGO\n"
    )


def _routine(text: str) -> Routine:
    return Routine("dbo", "Policy_SP", "SCRIPT", "folder", text, members=(text.split("VIEW dbo.")[1].split(" ")[0],))


def _parse(*rows: str, view: str = "policy_confirmed_composite_join_paths") -> list[dict[str, Any]]:
    return extract_policy_composite_joins([_routine(_script(*rows, view=view))], CatalogIndex.from_document(CATALOG_DOC))


def test_only_confirmed_catalog_valid_equal_length_literal_rows_are_read() -> None:
    parsed = _parse(GOOD_ROW)
    assert len(parsed) == 1
    assert parsed[0]["from_columns"] == ["depot_id", "depot_seq"] and parsed[0]["to_columns"] == ["depot_id", "depot_seq"]
    assert parsed[0]["from_table"].endswith("carrier_depots") and parsed[0]["to_table"].endswith("depots")
    for bad in (
        GOOD_ROW.replace("CONFIRMED", "INFERRED"),
        GOOD_ROW.replace("CONFIRMED", "UNRESOLVED"),
        GOOD_ROW.replace("N'depot_id, depot_seq', N'depots', N'depot_id, depot_seq'", "N'depot_id, depot_seq', N'depots', N'depot_id'"),
        GOOD_ROW.replace("N'depot_id, depot_seq', N'depots'", "N'depot_id', N'depots'").replace("N'depots', N'depot_id, depot_seq'", "N'depots', N'depot_id'"),
        GOOD_ROW.replace("N'depots', N'depot_id, depot_seq'", "N'depots', N'depot_id, no_such_column'"),
        GOOD_ROW.replace("N'depots', N'depot_id, depot_seq'", "N'unknown_table', N'depot_id, depot_seq'"),
        GOOD_ROW.replace("N'carrier_depots', N'depot_id, depot_seq'", "N'carrier_depots', N'depot_id, depot_id'"),
        GOOD_ROW.replace("N'carrier_depots'", "N'depots'"),
    ):
        assert _parse(bad) == [], bad
    # Duplicate keys (even written in another column order) count once.
    assert len(_parse(GOOD_ROW, GOOD_ROW.replace("N'depot_id, depot_seq'", "N'depot_seq, depot_id'", 2))) == 1


def test_without_the_view_nothing_is_read_and_the_single_column_view_is_not_confused_with_it() -> None:
    assert extract_policy_composite_joins([_routine(_script(GOOD_ROW, view="policy_confirmed_join_paths"))], CatalogIndex.from_document(CATALOG_DOC)) == []
    assert extract_policy_composite_joins([], CatalogIndex.from_document(CATALOG_DOC)) == []
    assert extract_policy_composite_joins([_routine(_script(GOOD_ROW))], None) == []


def test_hints_document_stores_composite_joins_only_when_the_policy_has_them() -> None:
    collector = HintsCollector()
    plain = collector.document(DB)
    assert "policy_composite_joins" not in plain and plain["version"] == 1
    doc = collector.document(DB, policy_composite_joins=_parse(GOOD_ROW))
    assert doc["version"] == 2 and len(doc["policy_composite_joins"]) == 1 and doc["stats"]["policy_composite_joins"] == 1


@pytest.fixture
def _hints(monkeypatch: pytest.MonkeyPatch):
    def install(*, composite: list[dict[str, Any]], base: list[dict[str, str]]) -> None:
        cg.clear_country_guard_cache()
        monkeypatch.setattr(pb, "get_raw_relationships", lambda db_id=DB: base)
        monkeypatch.setattr(pb, "get_raw_column_hints", lambda db_id=DB: {"policy_composite_joins": composite} if composite else {})
        monkeypatch.setattr(rt, "load_column_index", lambda db_id: None)
        monkeypatch.setattr(cg, "_policy_country_columns", lambda db_id: set())
        monkeypatch.setattr(cg, "_load_policy_mapping_rows", lambda db_id: [])
        monkeypatch.setattr(cg, "_load_policy_value_encoding_rows", lambda db_id: [])
        monkeypatch.setattr(cg, "_load_policy_value_encoding_rows", lambda db_id: [])

    return install


BASE = [
    {"from_table": "carrier_depots", "from_column": "carrier_id", "to_table": "carriers", "to_column": "carrier_id"},
    {"from_table": "shipments", "from_column": "depot_row_id", "to_table": "depots", "to_column": "depot_row_id"},
]


def test_merge_adds_one_marked_edge_per_column_pair_and_leaves_cached_rows_untouched(_hints) -> None:
    _hints(composite=_parse(GOOD_ROW), base=BASE)
    merged = pb.merge_approved_relationships(BASE, DB)
    added = [r for r in merged if r.get("composite_pairs")]
    assert sorted((r["from_column"], r["to_column"]) for r in added) == [("depot_id", "depot_id"), ("depot_seq", "depot_seq")]
    assert all(r["composite_pairs"] == [["depot_id", "depot_id"], ["depot_seq", "depot_seq"]] and r["confidence"] == "CONFIRMED" for r in added)
    assert all("composite_pairs" not in r for r in BASE)


def test_an_already_approved_column_pair_is_kept_and_marked_without_mutating_the_cached_row(_hints) -> None:
    half = {"from_table": "carrier_depots", "from_column": "depot_id", "to_table": "depots", "to_column": "depot_id"}
    _hints(composite=_parse(GOOD_ROW), base=[half])
    merged = pb.merge_approved_relationships([half], DB)
    assert sum(1 for r in merged if r["from_column"] == "depot_id") == 1
    assert next(r for r in merged if r["from_column"] == "depot_id")["composite_pairs"]
    assert "composite_pairs" not in half


def test_without_composite_policy_the_merge_is_exactly_what_it_was(_hints) -> None:
    _hints(composite=[], base=BASE)
    assert pb.merge_approved_relationships(BASE, DB) == BASE


def test_prompt_shows_a_composite_key_as_one_join(_hints) -> None:
    _hints(composite=_parse(GOOD_ROW), base=BASE)
    text = format_scoped_relationships({"carrier_depots", "depots", "carriers"}, "q", rels=pb.merge_approved_relationships(BASE, DB))
    assert "depot_id+depot_seq->depots.depot_id+depot_seq" in text
    assert text.count("depots.depot_id") == 1


FULL = (
    "SELECT c.carrier_id, SUM(s.weight) FROM carriers c "
    "JOIN carrier_depots cd ON cd.carrier_id = c.carrier_id "
    "JOIN depots d ON d.depot_id = cd.depot_id AND d.depot_seq = cd.depot_seq "
    "JOIN shipments s ON s.depot_row_id = d.depot_row_id WHERE c.country = 'IND' GROUP BY c.carrier_id"
)
PARTIAL = FULL.replace(" AND d.depot_seq = cd.depot_seq", "")


def test_guard_accepts_the_whole_composite_key_and_refuses_a_part_of_it(_hints) -> None:
    _hints(composite=_parse(GOOD_ROW), base=BASE)
    assert cg.unapproved_country_routes(FULL, QUERY, "tsql", DB) == []
    assert cg.unapproved_country_routes(FULL.replace("d.depot_id = cd.depot_id AND d.depot_seq = cd.depot_seq", "cd.depot_seq = d.depot_seq AND cd.depot_id = d.depot_id"), QUERY, "tsql", DB) == []
    partial = cg.unapproved_country_routes(PARTIAL, QUERY, "tsql", DB)
    assert partial and any("part of a composite key" in issue for issue in partial)
    using = cg.unapproved_country_routes(FULL.replace("ON d.depot_id = cd.depot_id AND d.depot_seq = cd.depot_seq", "USING (depot_id, depot_seq)"), QUERY, "tsql", DB)
    assert not any("part of a composite key" in issue for issue in using)


def test_guard_is_unchanged_for_a_database_without_composite_policy(_hints) -> None:
    _hints(composite=[], base=BASE)
    issues = cg.unapproved_country_routes(PARTIAL, QUERY, "tsql", DB)
    assert not any("composite" in issue for issue in issues)
    # With no approved route to the country holder the join is still refused, exactly as before.
    assert issues
