# ruff: noqa: F811
"""Result tables: a value cannot break the table, and a result cut off at the row cap says so instead of reporting the cap as the total."""

from __future__ import annotations

import sqlite3

import pytest

from src.rag.retrieval import _database_result_sentence
from src.sql import generation
from src.sql.generation import format_rows_as_markdown, rows_hit_row_cap
from src.sql.pipeline import SQLRetriever
from tests.sql.test_sql_retrieval import _router_returning, live_db  # noqa: F401  (shared fixtures)

# ------------------------------------------------------------------ one value, one cell


def test_a_line_break_or_pipe_in_a_value_stays_inside_its_own_cell():
    out = format_rows_as_markdown([{"id": 1, "note": "line one\r\nline two\nthree | four"}], "select 1")
    table = [line for line in out.splitlines() if line.startswith("|")]
    assert table == ["| id | note |", "| --- | --- |", "| 1 | line one line two three \\| four |"]


def test_plain_values_and_null_are_written_exactly_as_before():
    out = format_rows_as_markdown([{"id": 1, "name": "Acme", "note": None}], "select 1")
    assert "| 1 | Acme | NULL |" in out
    assert "Showing" not in out  # fewer rows than the display cap: no note


def test_the_display_cap_note_is_unchanged_when_the_rows_are_complete():
    out = format_rows_as_markdown([{"n": i} for i in range(25)], "select n")
    assert "_Showing 10 of 25 rows (result too large to display in full)." in out
    assert "at least" not in out


# ------------------------------------------------------------------ the row cap


def test_a_result_cut_off_at_the_row_cap_is_reported_as_at_least_that_many():
    out = format_rows_as_markdown([{"n": i} for i in range(500)], "select n", truncated=True)
    assert "_Showing 10 of at least 500 rows" in out and "500-row limit" in out


@pytest.mark.parametrize(
    ("sql", "dialect", "expected"),
    [
        ("SELECT a FROM t", "tsql", True),  # the executor's own limit applied
        ("SELECT TOP 1000 a FROM t", "tsql", True),  # asked for more than the cap
        ("SELECT a FROM t LIMIT 5000", "sqlite", True),
        ("SELECT TOP 500 a FROM t", "tsql", False),  # asked for exactly the cap: nothing was cut off
        ("SELECT a FROM t LIMIT 500", "sqlite", False),
        ("SELECT a FROM t ORDER BY a OFFSET 0 ROWS FETCH NEXT 500 ROWS ONLY", "tsql", False),
        ("this is not sql ((", "tsql", True),  # a full-size result is still treated as cut off
    ],
)
def test_cap_detection_looks_at_the_statements_own_limit(sql, dialect, expected):
    assert rows_hit_row_cap(sql, [{"a": i} for i in range(500)], dialect) is expected


def test_a_result_below_the_cap_is_never_reported_as_cut_off():
    assert rows_hit_row_cap("SELECT a FROM t", [{"a": i} for i in range(499)], "tsql") is False
    assert rows_hit_row_cap("SELECT a FROM t", [], "tsql") is False


def test_the_one_line_answer_says_at_least_only_for_a_capped_result():
    assert _database_result_sentence({"row_count": 500}) == "Found 500 matching live records."
    assert _database_result_sentence({"row_count": 500, "row_count_capped": True}).startswith("Found at least 500 matching live records")
    assert _database_result_sentence({"row_count": 1, "rows": [{}]}) == "Found 1 matching live record."


# ------------------------------------------------------------------ end to end on a real SQLite database


def _add_customers(db_path, count: int) -> None:
    con = sqlite3.connect(db_path)
    con.executemany(
        "INSERT INTO customers (id, name, city) VALUES (?, ?, ?)",
        [(100 + i, f"Name {i}\nsecond line | x" if i == 0 else f"Name {i}", "NYC") for i in range(count)],
    )
    con.commit()
    con.close()


@pytest.mark.asyncio
async def test_a_capped_result_is_flagged_in_the_table_the_payload_and_the_answer(live_db, monkeypatch):
    from src.core import db_client

    _add_customers(live_db, 8)
    monkeypatch.setattr(db_client, "MAX_ROWS", 5)  # a small cap, so a small table reaches it
    retriever = SQLRetriever(_router_returning("SELECT id, name FROM customers ORDER BY id"))

    chunks = await retriever.retrieve("customers")

    content = chunks[0].chunk.content
    payload = chunks[0].chunk.metadata["sql_payload"]
    assert payload["row_count"] == 5 and payload["row_count_capped"] is True
    assert "of at least 5 rows" in content
    assert not any(line.count("|") > 3 for line in content.splitlines() if line.startswith("| 1"))  # no row grew an extra cell
    # The stored rows keep the raw value; only the displayed table was made single-line.
    assert any("\n" in str(row["name"]) for row in payload["rows"])


@pytest.mark.asyncio
async def test_a_complete_result_has_no_flag_and_the_same_payload_keys_as_before(live_db):
    _add_customers(live_db, 3)
    retriever = SQLRetriever(_router_returning("SELECT id, name FROM customers ORDER BY id"))

    chunks = await retriever.retrieve("customers")

    payload = chunks[0].chunk.metadata["sql_payload"]
    assert set(payload) == {"query", "columns", "rows", "row_count"} and payload["row_count"] == 5
    assert "at least" not in chunks[0].chunk.content


@pytest.mark.asyncio
async def test_the_repair_path_flags_a_capped_result_too(live_db, monkeypatch):
    from src.core import db_client

    _add_customers(live_db, 8)
    monkeypatch.setattr(db_client, "MAX_ROWS", 5)
    seen = {}
    real = generation.execute_with_delta_repair

    async def spy(retriever, query, schema, ctx=None):
        chunks = await real(retriever, query, schema, ctx)
        seen["payload"] = chunks[0].chunk.metadata["sql_payload"] if chunks else None
        return chunks

    monkeypatch.setattr("src.sql.pipeline.execute_with_delta_repair", spy)
    monkeypatch.setattr(generation, "_check_feature_enabled", lambda flag: flag == "delta_repair_enabled", raising=False)
    retriever = SQLRetriever(_router_returning("SELECT id, name FROM customers ORDER BY id"))
    await retriever.retrieve("customers")
    assert seen["payload"] is not None and seen["payload"]["row_count_capped"] is True
