"""A total a join can multiply is logged (never blocked). Keys are invented; nothing here is tied to one question."""

from __future__ import annotations

import json
import logging
from pathlib import Path

import pytest

from src.sql.safety import fanout

KEYS = {
    "customers": [("customer_id",)],
    "orders": [("order_id",)],
    "order_items": [("item_id",)],
    "totals": [("total_id",)],
    "notes": [("note_id",)],
    "events": [("event_id",)],
}


def risks(sql: str, keys=KEYS) -> list[str]:
    return fanout.multiplied_total_risks(sql, "tsql", keys)


def test_a_total_repeated_by_a_join_to_a_many_side_is_reported() -> None:
    found = risks("SELECT o.region, SUM(o.amount) FROM orders o JOIN order_items i ON i.order_id = o.order_id GROUP BY o.region")
    assert found == ["SUM(orders.amount) can be counted more than once: a row of orders can match several rows of order_items (the join columns are not a unique key of order_items)."]


def test_the_multiplication_carries_through_a_one_to_one_hop() -> None:
    sql = (
        "SELECT c.name, SUM(t.shipped) FROM totals t JOIN customers c ON c.customer_id = t.customer_id "
        "LEFT JOIN notes n ON n.customer_id = c.customer_id GROUP BY c.name"
    )
    found = risks(sql)
    assert len(found) == 1 and "SUM(totals.shipped)" in found[0] and "several rows of notes" in found[0]


def test_a_join_to_a_whole_unique_key_never_multiplies() -> None:
    assert risks("SELECT SUM(o.amount) FROM orders o JOIN customers c ON c.customer_id = o.customer_id") == []
    # the other direction: counting the many side while joining up to its parent is fine
    assert risks("SELECT c.name, COUNT(o.order_id) FROM orders o JOIN customers c ON c.customer_id = o.customer_id GROUP BY c.name") == []


def test_a_composite_key_is_only_unique_when_every_column_is_joined() -> None:
    keys = {**KEYS, "lines": [("order_id", "line_no")]}
    partial = "SELECT SUM(o.amount) FROM orders o JOIN lines l ON l.order_id = o.order_id"
    whole = "SELECT SUM(o.amount) FROM orders o JOIN lines l ON l.order_id = o.order_id AND l.line_no = o.line_no"
    assert len(risks(partial, keys)) == 1 and risks(whole, keys) == []


@pytest.mark.parametrize(
    "sql",
    [
        "SELECT COUNT(DISTINCT o.order_id) FROM orders o JOIN order_items i ON i.order_id = o.order_id",  # distinct
        "SELECT MAX(o.amount) FROM orders o JOIN order_items i ON i.order_id = o.order_id",  # not a total
        "SELECT COUNT(*) FROM orders o JOIN order_items i ON i.order_id = o.order_id",  # counts rows of the join, as asked
        "SELECT SUM(o.amount) FROM orders o",  # no join
        "SELECT SUM(o.amount) FROM orders o JOIN unknown_table u ON u.order_id = o.order_id",  # keys of u unknown
        (
            "WITH i AS (SELECT order_id, SUM(qty) q FROM order_items GROUP BY order_id) "
            "SELECT SUM(i.q) FROM i JOIN orders o ON o.order_id = i.order_id"
        ),  # a derived table is never judged
        "SELECT SUM(o.amount) FROM orders o JOIN order_items i ON i.order_id > o.order_id",  # not an equality
        "this is not sql ((",
        "",
    ],
)
def test_shapes_that_are_not_a_repeated_total_are_never_reported(sql: str) -> None:
    assert risks(sql) == []


def test_no_key_information_means_no_report() -> None:
    assert risks("SELECT SUM(o.amount) FROM orders o JOIN order_items i ON i.order_id = o.order_id", {}) == []


def test_an_own_select_is_judged_separately_from_its_subquery() -> None:
    sql = (
        "SELECT SUM(o.amount) FROM orders o JOIN customers c ON c.customer_id = o.customer_id "
        "WHERE o.order_id IN (SELECT i.order_id FROM order_items i JOIN orders o2 ON o2.order_id = i.order_id)"
    )
    assert risks(sql) == []


def test_keys_are_read_from_schema_json_and_logging_changes_nothing(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture) -> None:
    from src.sql.knowledge import loaders

    path = tmp_path / "schema.json"
    path.write_text(json.dumps({"tables": [
        {"name": "Orders", "primary_key": ["order_id"], "unique_keys": [], "columns": []},
        {"name": "Order_Items", "primary_key": ["item_id"], "unique_keys": [["sku", "lot"]], "columns": []},
        {"name": "no_keys", "primary_key": [], "unique_keys": [], "columns": []},
    ]}), encoding="utf-8")
    real = loaders.get_knowledge_path
    monkeypatch.setattr(loaders, "get_knowledge_path", lambda kind, db_id=loaders.DEFAULT_DB_ID: path if kind == "schema" else real(kind, db_id))
    fanout._CACHE.clear()
    assert fanout.load_table_keys("fan_db") == {"orders": [("order_id",)], "order_items": [("item_id",), ("sku", "lot")]}
    sql = "SELECT SUM(o.amount) FROM orders o JOIN order_items i ON i.order_id = o.order_id"
    with caplog.at_level(logging.INFO, logger=fanout.logger.name):
        fanout.log_multiplied_totals(sql, "tsql", "fan_db")
    assert "multiplied_totals_shadow" in caplog.text and "SUM(orders.amount)" in caplog.text
    path.unlink()
    fanout._CACHE.clear()
    assert fanout.load_table_keys("fan_db") == {}  # unreadable: nothing to report, nothing raised
    fanout.log_multiplied_totals(sql, "tsql", "fan_db")


@pytest.mark.asyncio
async def test_a_query_runs_exactly_as_before_whatever_the_log_says(monkeypatch: pytest.MonkeyPatch) -> None:
    """The hook in the executor only writes a log line: a failing check must not change the result."""
    from src.sql import generation

    def boom(*a, **k):
        raise RuntimeError("check failed")

    monkeypatch.setattr(fanout, "multiplied_total_risks", boom)
    generation.log_multiplied_totals("SELECT 1", "tsql", "any_db")  # swallows the error
