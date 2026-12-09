"""Route-aware bridge tables (auto-schema Phase 12, part 1): the route index, the planner and the retrieval wiring.

Nothing here names a real table or question: the schemas are synthetic chains with shared hub tables.
"""

from __future__ import annotations

import asyncio
import itertools
import json
import re
from pathlib import Path
from typing import Any

import pytest

import src.sql.prompt_builder as pb
import src.sql.schema_retrieval as sr
from src.sql import registry
from src.sql.paths import route_index as ri
from src.sql.paths.search import Params
from src.sql.schema_budget import select_schema_within_budget

DB = "route_db"


# ----------------------------------------------------------------------------------------------- file helpers


def _join(x: str, y: str) -> dict[str, Any]:
    return {"from": f"{x}.{y}_id", "to": f"{y}.{y}_id", "confidence": 0.9, "evidence": ["declared"], "direction": "many_to_one"}


def _pair(tables: list[str], score: float = 0.8, shape: str = "chain", tier: str = "near") -> dict[str, Any]:
    joins = [_join(x, y) for x, y in itertools.pairwise(tables)]
    return {"a": tables[0], "b": tables[-1], "hops": len(tables) - 1, "score": score, "tier": tier,
            "routes": [{"score": score, "shape": shape, "tables": tables, "joins": joins}]}


def _qualified_pair(tables: list[str], score: float = 0.8, shape: str = "chain", tier: str = "near") -> dict[str, Any]:
    joins = [
        {"from": f"{left}.{right.rsplit('.', 1)[-1]}_id", "to": f"{right}.{right.rsplit('.', 1)[-1]}_id", "confidence": 0.9,
         "evidence": ["declared"], "direction": "many_to_one"}
        for left, right in itertools.pairwise(tables)
    ]
    return {"a": tables[0], "b": tables[-1], "hops": len(tables) - 1, "score": score, "tier": tier,
            "routes": [{"score": score, "shape": shape, "tables": tables, "joins": joins}]}


def _write(root: Path, pairs: list[dict[str, Any]], db: str = DB) -> Path:
    folder = root / db / "schema"
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / "join_paths.json"
    path.write_text(json.dumps({"generated_by": "auto_join_paths", "pairs": pairs}), encoding="utf-8")
    return path


@pytest.fixture()
def dbs(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setattr(registry, "DATABASES_DIR", tmp_path)
    ri.clear_route_index_cache()
    yield tmp_path
    ri.clear_route_index_cache()


# ----------------------------------------------------------------------------------------------- the index


def test_index_finds_a_route_in_either_direction_and_reverses_it_whole(dbs: Path) -> None:
    _write(dbs, [_pair(["hdr", "b1", "b2", "kind"])])
    idx = ri.load_route_index(DB)
    assert idx is not None and len(idx) == 1
    fwd, rev = idx.best("hdr", "kind"), idx.best("KIND", "Hdr")
    assert fwd is not None and rev is not None
    assert rev.tables == tuple(reversed(fwd.tables))
    assert fwd.steps == (("hdr.b1_id", "b1.b1_id"), ("b1.b2_id", "b2.b2_id"), ("b2.kind_id", "kind.kind_id"))
    assert rev.steps == (("kind.kind_id", "b2.kind_id"), ("b2.b2_id", "b1.b2_id"), ("b1.b1_id", "hdr.b1_id"))
    assert idx.best("hdr", "nothing") is None


def test_missing_empty_malformed_and_pinned_all_mean_no_index(dbs: Path) -> None:
    assert ri.load_route_index(DB) is None  # no file
    folder = dbs / DB / "schema"
    folder.mkdir(parents=True)
    (folder / "join_paths.json").write_text("{not json", encoding="utf-8")
    assert ri.load_route_index(DB) is None  # unreadable
    (folder / "join_paths.json").write_text(json.dumps({"pairs": []}), encoding="utf-8")
    assert ri.load_route_index(DB) is None  # empty
    (folder / "join_paths.json").write_text(json.dumps({"pairs": [{"a": "x"}, "junk", {"routes": [{"tables": ["a", "b"]}]}]}), encoding="utf-8")
    assert ri.load_route_index(DB) is None  # nothing usable (a 2-table route is a direct join, not a route)
    _write(dbs, [_pair(["a", "m", "z"])], db="erp_main")
    assert ri.load_route_index("erp_main") is None  # pinned database is never read
    assert ri.load_route_index("Bad-Id") is None  # invalid id never raises


def test_index_reloads_when_the_file_changes(dbs: Path) -> None:
    path = _write(dbs, [_pair(["a", "m", "z"])])
    first = ri.load_route_index(DB)
    assert first is ri.load_route_index(DB)  # cached
    _write(dbs, [_pair(["a", "m", "z"]), _pair(["p", "q", "r", "s"])])
    path.touch()
    second = ri.load_route_index(DB)
    assert second is not first and len(second) == 2


def test_index_reads_qts_style_schema_qualified_routes_with_bare_retrieval_names(dbs: Path) -> None:
    _write(dbs, [_qualified_pair(["dbo.quantity", "dbo.supplier_codes", "dbo.plant_master"])])
    idx = ri.load_route_index(DB)
    assert idx is not None
    route = idx.best("quantity", "dbo.plant_master")
    assert route is not None
    assert route.tables == ("quantity", "supplier_codes", "plant_master")
    assert route.steps == (("quantity.supplier_codes_id", "supplier_codes.supplier_codes_id"), ("supplier_codes.plant_master_id", "plant_master.plant_master_id"))


def test_index_rejects_a_schema_qualified_route_when_its_bare_name_is_ambiguous(dbs: Path) -> None:
    _write(dbs, [
        _qualified_pair(["dbo.orders", "dbo.a", "dbo.customers"]),
        _qualified_pair(["audit.orders", "audit.b", "audit.events"]),
    ])
    assert ri.load_route_index(DB) is None


def test_index_uses_the_catalog_to_reject_an_omitted_schema_name_collision(dbs: Path) -> None:
    _write(dbs, [_qualified_pair(["dbo.orders", "dbo.a", "dbo.customers"])])
    schema = dbs / DB / "schema" / "schema.json"
    schema.write_text(json.dumps({"tables": [
        {"name": "orders", "schema": "dbo", "qualified_name": "dbo.orders"},
        {"name": "orders", "schema": "audit", "qualified_name": "audit.orders"},
    ]}), encoding="utf-8")
    assert ri.load_route_index(DB) is None


# ----------------------------------------------------------------------------------------------- the planner


def _idx(*pairs: dict[str, Any]) -> ri.RouteIndex:
    return ri.RouteIndex({k: v for p in pairs for k, v in [ri._parse_pair(p)]})  # type: ignore[misc]


def test_planner_adds_every_middle_table_of_a_long_route() -> None:
    idx = _idx(_pair(["hdr", "b1", "b2", "b3", "kind"]))
    plan = ri.plan_route_bridges(["hdr", "kind", "d1"], DB, index=idx, available={"hdr", "b1", "b2", "b3", "kind", "d1"})
    assert plan is not None and plan.bridges == ("b1", "b2", "b3")
    assert plan.routes[0].hint_lines == ("- hdr.b1_id -> b1.b1_id", "- b1.b2_id -> b2.b2_id", "- b2.b3_id -> b3.b3_id", "- b3.kind_id -> kind.kind_id")
    assert plan.pairs_checked == 3 and plan.pairs_routed == 1


def test_planner_is_deterministic_and_direction_free() -> None:
    idx = _idx(_pair(["hdr", "b1", "b2", "kind"]))
    avail = {"hdr", "b1", "b2", "kind"}
    one = ri.plan_route_bridges(["hdr", "kind"], DB, index=idx, available=avail)
    two = ri.plan_route_bridges(["kind", "hdr"], DB, index=idx, available=avail)
    assert one.bridges == ("b1", "b2") and two.bridges == ("b2", "b1")  # the route is read from the first seed
    assert set(one.bridges) == set(two.bridges)


def test_planner_never_adds_a_partial_route_or_more_than_the_cap() -> None:
    idx = _idx(_pair(["a", "b1", "b2", "b3", "b4", "z"]))  # needs 4 bridges
    avail = {"a", "b1", "b2", "b3", "b4", "z"}
    assert ri.plan_route_bridges(["a", "z"], DB, index=idx, available=avail, max_add=3).bridges == ()
    assert ri.plan_route_bridges(["a", "z"], DB, index=idx, available=avail, max_add=4).bridges == ("b1", "b2", "b3", "b4")


def test_planner_skips_weak_sibling_missing_and_already_present_routes() -> None:
    avail = {"a", "m", "z", "x", "y"}
    weak = _idx(_pair(["a", "m", "z"], score=0.30))
    assert ri.plan_route_bridges(["a", "z"], DB, index=weak, available=avail).bridges == ()
    sib = _idx(_pair(["a", "m", "z"], shape="siblings"))
    assert ri.plan_route_bridges(["a", "z"], DB, index=sib, available=avail).bridges == ()
    ok = _idx(_pair(["a", "m", "z"]))
    assert ri.plan_route_bridges(["a", "z"], DB, index=ok, available={"a", "z"}).bridges == ()  # bridge not in the live schema
    assert ri.plan_route_bridges(["a", "m", "z"], DB, index=ok, available=avail).bridges == ()  # bridge already a seed
    assert ri.plan_route_bridges(["a"], DB, index=ok, available=avail).bridges == ()  # one seed: no pair


def test_planner_prefers_the_stronger_route_when_the_cap_forces_a_choice() -> None:
    idx = _idx(_pair(["a", "p1", "p2", "z"], score=0.9), _pair(["a", "q1", "q2", "y"], score=0.5))
    avail = {"a", "z", "y", "p1", "p2", "q1", "q2"}
    plan = ri.plan_route_bridges(["a", "z", "y"], DB, index=idx, available=avail, max_add=2)
    assert plan.bridges == ("p1", "p2")


def test_planner_without_a_file_is_none(dbs: Path) -> None:
    assert ri.plan_route_bridges(["a", "b"], DB) is None


def test_endpoint_recovery_requires_an_evidenced_missing_endpoint_and_the_same_safe_route() -> None:
    chain = ["hdr", "b1", "b2", "b3", "kind"]
    idx = _idx(_pair(chain, score=0.42, tier="deep"))
    recovery = ri.recover_route_endpoint(["hdr", "d1"], {"kind": 3.0}, DB, index=idx, available=_avail(chain + ["d1"]))
    assert recovery is not None
    assert recovery.endpoint == "kind" and recovery.via == "hdr" and recovery.route.tables == tuple(chain)
    assert recovery.route.tier == "deep" and recovery.evidence_score == 3.0
    assert ri.recover_route_endpoint(["hdr"], {"kind": 0.0}, DB, index=idx, available=_avail(chain)) is None
    sibling = _idx(_pair(chain, shape="siblings", tier="deep"))
    assert ri.recover_route_endpoint(["hdr"], {"kind": 3.0}, DB, index=sibling, available=_avail(chain)) is None


def test_endpoint_recovery_adds_every_safe_evidenced_route_that_fits_the_shared_cap() -> None:
    first = ["hdr", "b1", "kind"]
    second = ["hdr", "b2", "type"]
    idx = _idx(_pair(first), _pair(second, score=0.7))
    recovered = ri.recover_route_endpoints(
        ["hdr", "d1"], {"kind": 3.0, "type": 4.0}, DB, index=idx,
        available=_avail(first + second + ["d1"]), max_add=4,
    )
    assert [item.endpoint for item in recovered] == ["type", "kind"]
    assert [item.route.tables for item in recovered] == [tuple(second), tuple(first)]
    assert ri.recover_route_endpoints(
        ["hdr"], {"kind": 3.0, "type": 4.0}, DB, index=idx,
        available=_avail(first + second), max_add=3,
    ) == (recovered[0],)  # each endpoint and its bridge are indivisible; the second route cannot fit


def test_hint_lines_show_only_routes_that_fully_survived_the_budget() -> None:
    idx = _idx(_pair(["a", "m", "z"]))
    plan = ri.plan_route_bridges(["a", "z"], DB, index=idx, available={"a", "m", "z"})
    assert plan.hint_lines(["a", "m", "z"]) == ["- a.m_id -> m.m_id", "- m.z_id -> z.z_id"]
    assert plan.hint_lines(["a", "z"]) == []  # the bridge was dropped by the budget: no dangling hint


def test_merge_join_hints_keeps_the_existing_block_and_skips_repeats() -> None:
    assert ri.merge_join_hints("Join Hints:\n- a.x -> b.y", ["- a.x -> b.y", "- b.y -> c.z"]) == "Join Hints:\n- a.x -> b.y\n- b.y -> c.z"
    assert ri.merge_join_hints("", ["- a.x -> b.y"]) == "Join Hints:\n- a.x -> b.y"
    assert ri.merge_join_hints("Join Hints:\n- a.x -> b.y", []) == "Join Hints:\n- a.x -> b.y"


# ----------------------------------------------------------------------------------------------- the budget hook


def test_budget_selector_is_unchanged_without_a_cost_function() -> None:
    cands = [{"table_name": f"t{i}", "ddl": "x" * 400} for i in range(5)]  # ~100 tokens each
    base = select_schema_within_budget(cands, token_budget=250)
    assert [c["table_name"] for c in base[0]] == ["t0", "t1"]
    cheap = select_schema_within_budget(cands, token_budget=250, cost_fn=lambda c: 40)
    assert len(cheap[0]) == 5 and cheap[1] == []


# ----------------------------------------------------------------------------------------------- retrieval wiring


def _ddl(name: str, cols: int) -> str:
    body = [f"  {name}_id int"] + [f"  {name}_c{i} varchar" for i in range(cols)] + ["  deleted_at datetime"]
    return f"TABLE {name} (\n" + ",\n".join(body) + "\n)"


class _Emb:
    async def embed_query(self, q: str) -> tuple[list[float], dict]:
        return [0.0], {}


def _store(tables: dict[str, str], hits: list[str]) -> Any:
    class _Chunk:
        def __init__(self, t: str) -> None:
            self.content, self.document_id, self.db_id, self.metadata = tables[t], f"schema:{DB}", DB, {"db_id": DB}

    class _Hit:
        def __init__(self, t: str) -> None:
            self.chunk = _Chunk(t)

    class _Store:
        async def search_hybrid(self, **_kw: Any) -> list[Any]:
            return [_Hit(t) for t in hits]

    return _Store()


def _world(monkeypatch: pytest.MonkeyPatch, chain_len: int, cols: int, hubs: int, flags: dict[str, bool]) -> tuple[list[str], dict[str, str], str]:
    chain = ["hdr"] + [f"b{i}" for i in range(1, chain_len)] + ["kind"]
    hub_names = [f"hub{i}" for i in range(hubs)]
    others = ["d1", "d2"]
    tables = {t: _ddl(t, cols) for t in chain + hub_names + others}
    edges = list(itertools.pairwise(chain)) + [(t, h) for h in hub_names for t in chain + others]
    raw = [{"from_table": a, "from_column": f"{b}_id", "to_table": b, "to_column": f"{b}_id"} for a, b in edges]
    monkeypatch.setattr(pb, "get_raw_relationships", lambda db_id=DB: raw)
    monkeypatch.setattr(pb, "build_column_glossary_for_query", lambda q, db_id=DB: "")
    monkeypatch.setattr(sr, "route_anchor_tables", lambda q, db_id=DB: set())
    monkeypatch.setattr(sr, "is_feature_enabled", lambda f: True)
    monkeypatch.setattr("src.utils.feature_flags.is_db_feature_enabled", lambda f, db: flags.get(f, False))
    return chain, tables, "\n\n".join(tables.values())


def _retrieve(tables: dict[str, str], full: str, *, query: str = "q", hits: list[str] | None = None) -> str:
    return asyncio.run(sr.retrieve_schema_from_qdrant(query, full, _store(tables, hits or ["hdr", "kind", "d1", "d2"]), _Emb(), db_id=DB))


def _present(out: str) -> set[str]:
    return set(re.findall(r"(?im)^(?:table\s+)?(\w+)\s*(?:\(|:)", out))


def test_long_route_is_completed_when_the_flag_is_on_and_unchanged_otherwise(dbs: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    chain, tables, full = _world(monkeypatch, chain_len=4, cols=60, hubs=6, flags={})
    _write(dbs, [_pair(chain)])
    off = _retrieve(tables, full)
    assert not set(chain) <= _present(off)  # the failure this phase fixes: bridges are missing from the prompt

    _world(monkeypatch, 4, 60, 6, {"auto_prompt_shadow": True})
    assert _retrieve(tables, full) == off  # shadow mode: logged only, the prompt is byte-for-byte the same

    _world(monkeypatch, 4, 60, 6, {"auto_prompt_inject": True})
    on = _retrieve(tables, full)
    assert set(chain) <= _present(on)  # every table of the route is now shown
    assert "- b1.b2_id -> b2.b2_id" in on and on.count("Join Hints:") == 1  # and so are its join conditions


def test_nothing_changes_without_a_route_file_or_for_the_pinned_database(dbs: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _, tables, full = _world(monkeypatch, 4, 25, 3, {})
    off = _retrieve(tables, full)
    _world(monkeypatch, 4, 25, 3, {"auto_prompt_inject": True, "auto_prompt_shadow": True})
    assert _retrieve(tables, full) == off  # flags on but no join_paths.json: identical to before


def test_a_broken_route_file_never_breaks_retrieval(dbs: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _, tables, full = _world(monkeypatch, 4, 25, 3, {})
    off = _retrieve(tables, full)
    folder = dbs / DB / "schema"
    folder.mkdir(parents=True)
    (folder / "join_paths.json").write_text("{broken", encoding="utf-8")
    _world(monkeypatch, 4, 25, 3, {"auto_prompt_inject": True})
    assert _retrieve(tables, full) == off


def test_a_planner_crash_never_breaks_retrieval(dbs: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    chain, tables, full = _world(monkeypatch, 4, 25, 3, {})
    _write(dbs, [_pair(chain)])
    off = _retrieve(tables, full)
    _world(monkeypatch, 4, 25, 3, {"auto_prompt_inject": True})

    def boom(*_a: Any, **_k: Any) -> None:
        raise RuntimeError("boom")

    monkeypatch.setattr(ri, "plan_route_bridges", boom)
    assert _retrieve(tables, full) == off


def test_route_bridge_telemetry_stages_are_kept_and_not_recorded_as_unknown() -> None:
    from src.utils.telemetry import ALLOWED_STAGES

    assert {"route_bridge_shadow", "route_bridge_applied", "route_budget_outcome"} <= ALLOWED_STAGES


def test_an_explicit_missing_endpoint_recovers_one_long_route_and_is_budgeted_with_its_bridges(dbs: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from src.sql.retrieval_terms import TableEvidence

    chain, tables, full = _world(
        monkeypatch,
        chain_len=4,
        cols=25,
        hubs=0,
        flags={"auto_prompt_inject": True, "auto_retrieval_apply": True},
    )
    _write(dbs, [_pair(chain, score=0.42, tier="deep")])
    monkeypatch.setattr(
        "src.sql.retrieval_terms.question_evidence",
        lambda *_args, **_kwargs: {"kind": TableEvidence("kind", 3.0, ("table name: kind",), True)},
    )
    calls = _telemetry(monkeypatch)
    groups: list[Any] = []
    real = sr.select_schema_within_budget
    monkeypatch.setattr(sr, "select_schema_within_budget", lambda *a, **kw: (groups.append(kw.get("atomic_groups")), real(*a, **kw))[1])

    out = _retrieve(tables, full, query="show hdr by kind", hits=["hdr", "d1", "d2"])

    assert set(chain) <= _present(out)
    assert any(chain[1:] in group_set for group_set in groups if group_set)  # missing endpoint + every bridge fit or are dropped together
    planned = next(c for c in calls if c["stage"] == "route_bridge_applied")["extra"]
    assert planned["endpoint_recovery"] == {
        "endpoint": "kind",
        "via": "hdr",
        "evidence_score": 3.0,
        "route": chain,
    }


def test_endpoint_recovery_never_uses_column_or_meaning_evidence_alone(dbs: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from src.sql.retrieval_terms import TableEvidence

    chain, tables, full = _world(
        monkeypatch,
        chain_len=4,
        cols=25,
        hubs=0,
        flags={"auto_prompt_inject": True, "auto_retrieval_apply": True},
    )
    _write(dbs, [_pair(chain, score=0.42, tier="deep")])
    monkeypatch.setattr(
        "src.sql.retrieval_terms.question_evidence",
        lambda *_args, **_kwargs: {"kind": TableEvidence("kind", 2.0, ("column name: kind",), False)},
    )

    out = _retrieve(tables, full, query="show hdr detail", hits=["hdr", "d1", "d2"])

    assert "kind" not in _present(out) and "Join Hints:" not in out


# ----------------------------------------------------------------------------------------------- deep routes keep their own floor


def _avail(tables: list[str]) -> set[str]:
    return set(tables)


def test_the_deep_tier_floor_and_hops_are_the_ones_phase_8_generates() -> None:
    p = Params()
    assert ri.DEEP_MIN_ROUTE_SCORE == p.deep_min_score and ri.DEEP_HOPS == (p.max_depth + 1, p.deep_depth)
    assert ri.DEEP_MIN_ROUTE_SCORE < ri.MIN_ROUTE_SCORE  # the contradiction this fixes: stored at 0.40, never usable at 0.45


def test_a_stored_deep_route_between_040_and_0449_is_planned_but_a_near_route_with_the_same_score_is_not(dbs: Path) -> None:
    chain = ["a", "b1", "b2", "b3", "z"]  # five hops would be 6 tables; four hops here, the deep tier starts at four
    _write(dbs, [_pair(chain, score=0.4129, tier="deep")])
    idx = ri.load_route_index(DB)
    assert idx is not None
    best, back = idx.best("a", "z"), idx.best("z", "a")
    assert best is not None and back is not None and best.tier == back.tier == "deep"  # the reverse keeps the tier
    plan = ri.plan_route_bridges(["a", "z"], DB, index=idx, available=_avail(chain))
    assert plan is not None and plan.bridges == ("b1", "b2", "b3") and plan.deep_considered == 1 and plan.routes[0].tier == "deep" and plan.skipped == ()

    near = _idx(_pair(["a", "m1", "m2", "z"], score=0.4129))  # three hops: near tier, same score
    rejected = ri.plan_route_bridges(["a", "z"], DB, index=near, available=_avail(["a", "m1", "m2", "z"]))
    assert rejected is not None and rejected.bridges == () and dict(rejected.skipped) == {"low_score": 1} and rejected.deep_considered == 0
    below = ri.plan_route_bridges(["a", "z"], DB, index=_idx(_pair(chain, score=0.399, tier="deep")), available=_avail(chain))
    assert below is not None and below.bridges == () and dict(below.skipped) == {"low_score": 1}  # the deep floor is still a floor
    at_floor = ri.plan_route_bridges(["a", "z"], DB, index=_idx(_pair(["a", "m1", "m2", "z"], score=ri.MIN_ROUTE_SCORE)), available=_avail(["a", "m1", "m2", "z"]))
    assert at_floor is not None and at_floor.bridges == ("m1", "m2")  # the ordinary floor is unchanged


def test_an_entry_that_is_not_really_a_deep_route_stays_on_the_strict_floor() -> None:
    four = ["a", "b1", "b2", "b3", "z"]
    cases = {
        "no tier": _pair(four, 0.42, tier=""),
        "unknown tier": _pair(four, 0.42, tier="deeper"),
        "deep but three hops": _pair(["a", "b1", "b2", "z"], 0.42, tier="deep"),
        "deep but six hops": _pair(["a", "b1", "b2", "b3", "b4", "b5", "z"], 0.42, tier="deep"),
        "deep but mixed shape": _pair(four, 0.42, shape="mixed", tier="deep"),
    }
    for name, pair in cases.items():
        route = pair["routes"][0]["tables"]
        plan = ri.plan_route_bridges([route[0], route[-1]], DB, index=_idx(pair), available=_avail(route))
        assert plan is not None and plan.bridges == () and dict(plan.skipped).get("low_score") == 1, name
    shouted = ri.plan_route_bridges(["a", "z"], DB, index=_idx(_pair(four, 0.42, tier=" DEEP ")), available=_avail(four))
    assert shouted is not None and shouted.bridges == ("b1", "b2", "b3")


def test_sibling_routes_stay_excluded_even_when_stored_as_deep() -> None:
    four = ["a", "b1", "b2", "b3", "z"]
    sib = ri.plan_route_bridges(["a", "z"], DB, index=_idx(_pair(four, 0.9, shape="siblings", tier="deep")), available=_avail(four))
    assert sib is not None and sib.bridges == () and dict(sib.skipped) == {"siblings": 1}


def test_a_stricter_caller_floor_and_a_deep_floor_can_still_be_set() -> None:
    four = ["a", "b1", "b2", "b3", "z"]
    idx = _idx(_pair(four, 0.42, tier="deep"))
    assert ri.plan_route_bridges(["a", "z"], DB, index=idx, available=_avail(four), deep_min_score=0.5).bridges == ()  # type: ignore[union-attr]
    assert ri.plan_route_bridges(["a", "z"], DB, index=idx, available=_avail(four), min_score=0.3, deep_min_score=0.5).bridges == ()  # type: ignore[union-attr]  # an explicit deep floor is the floor, whatever min_score says
    assert ri.plan_route_bridges(["a", "z"], DB, index=idx, available=_avail(four), min_score=0.9, deep_min_score=0.4).bridges == ("b1", "b2", "b3")  # type: ignore[union-attr]  # and a lower one is honoured too


def test_the_outcome_of_a_plan_says_why_a_route_was_not_shown() -> None:
    deep = ["a", "b1", "b2", "b3", "z"]
    plan = ri.plan_route_bridges(["a", "z"], DB, index=_idx(_pair(deep, 0.5, tier="deep")), available=_avail(deep))
    assert plan is not None
    assert plan.outcome(deep) == {"applied": 1, "deep_applied": 1, "skipped_budget": 0, "skipped_missing_endpoint": 0}
    assert plan.outcome(["a", "b1", "b2", "z"]) == {"applied": 0, "deep_applied": 0, "skipped_budget": 1, "skipped_missing_endpoint": 0}
    assert plan.outcome(["b1", "b2", "b3", "z"]) == {"applied": 0, "deep_applied": 0, "skipped_budget": 0, "skipped_missing_endpoint": 1}
    assert plan.outcome([]) == {"applied": 0, "deep_applied": 0, "skipped_budget": 1, "skipped_missing_endpoint": 0}


def test_two_databases_keep_their_own_route_indexes_and_plans(dbs: Path) -> None:
    _write(dbs, [_pair(["a", "m", "z"])], db="route_db")
    _write(dbs, [_pair(["a", "n", "z"])], db="route_db_two")
    one, two = ri.load_route_index("route_db"), ri.load_route_index("route_db_two")
    assert one is not None and two is not None and one is not two
    assert one.best("a", "z").tables == ("a", "m", "z") and two.best("a", "z").tables == ("a", "n", "z")  # type: ignore[union-attr]
    avail = {"a", "m", "n", "z"}
    assert ri.plan_route_bridges(["a", "z"], "route_db", available=avail).bridges == ("m",)  # type: ignore[union-attr]
    assert ri.plan_route_bridges(["a", "z"], "route_db_two", available=avail).bridges == ("n",)  # type: ignore[union-attr]
    ri.clear_route_index_cache("route_db")
    assert ri.load_route_index("route_db_two") is two and ri.load_route_index("route_db") is not one  # clearing one leaves the other


# ----------------------------------------------------------------------------------------------- the budget keeps a route whole


def _cands(n: int) -> list[dict[str, str]]:
    return [{"table_name": f"t{i}", "ddl": "x" * 400} for i in range(n)]  # about 100 tokens each


def _names(result: tuple[list[Any], list[Any]]) -> tuple[list[str], list[str]]:
    return [c["table_name"] for c in result[0]], [c["table_name"] for c in result[1]]


def test_atomic_groups_are_taken_whole_or_not_at_all_and_the_order_is_kept() -> None:
    cands = _cands(6)  # t0 t1 seeds, t2 t3 t4 one route's bridges, t5 another table
    group = [["t2", "t3", "t4"]]
    assert _names(select_schema_within_budget(cands, token_budget=350))[0] == ["t0", "t1", "t2"]  # without groups: a bridge chain cut in two
    kept, dropped = _names(select_schema_within_budget(cands, token_budget=350, atomic_groups=group))
    assert kept == ["t0", "t1", "t5"] and dropped == ["t2", "t3", "t4"]  # none of the bridges, and the later table still gets its turn
    assert _names(select_schema_within_budget(cands, token_budget=600, atomic_groups=group)) == (["t0", "t1", "t2", "t3", "t4", "t5"], [])
    assert _names(select_schema_within_budget(cands, token_budget=350, atomic_groups=None)) == _names(select_schema_within_budget(cands, token_budget=350))
    assert _names(select_schema_within_budget(cands, token_budget=350, atomic_groups=[])) == _names(select_schema_within_budget(cands, token_budget=350))


def test_atomic_groups_ignore_unknown_ids_single_members_and_letter_case() -> None:
    cands = _cands(5)
    plain = _names(select_schema_within_budget(cands, token_budget=250))
    assert _names(select_schema_within_budget(cands, token_budget=250, atomic_groups=[["t3"], ["nope", "t4"], []])) == plain
    assert _names(select_schema_within_budget(cands, token_budget=250, atomic_groups=[["T2", "T3"]]))[0] == ["t0", "t1"]
    assert _names(select_schema_within_budget(cands, token_budget=1000, atomic_groups=[["T2", "T3"]]))[1] == []


def test_a_member_shared_by_two_groups_and_a_dropped_member_sink_the_right_groups() -> None:
    cands = _cands(6)
    shared = [["t2", "t3"], ["t3", "t4"]]  # t3 belongs to both routes
    kept, dropped = _names(select_schema_within_budget(cands, token_budget=400, atomic_groups=shared))
    assert kept == ["t0", "t1", "t2", "t3"] and dropped == ["t4", "t5"]  # the first route fits whole; the second cannot, so its other bridge is out
    kept, dropped = _names(select_schema_within_budget(cands, token_budget=250, atomic_groups=shared))
    assert kept == ["t0", "t1"] and {"t2", "t3", "t4"} <= set(dropped)  # a dropped member sinks every group it is in


def test_a_group_that_leads_never_leaves_an_empty_schema() -> None:
    cands = _cands(3)
    kept, _ = _names(select_schema_within_budget(cands, token_budget=50, atomic_groups=[["t0", "t1", "t2"]]))
    assert kept == ["t0"]  # same promise as the plain selector: the first candidate is always there


# ----------------------------------------------------------------------------------------------- long routes through retrieval


def _telemetry(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
    calls: list[dict[str, Any]] = []
    monkeypatch.setattr(sr, "log_telemetry", lambda **kw: calls.append(kw))
    return calls


def test_a_five_hop_deep_route_with_four_bridges_is_injected_with_every_join_hint(dbs: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    chain, tables, full = _world(monkeypatch, chain_len=5, cols=60, hubs=3, flags={"auto_prompt_inject": True})
    calls = _telemetry(monkeypatch)
    path = _write(dbs, [_pair(chain, score=0.4129, tier="deep")])
    assert len(chain) == 6
    out = _retrieve(tables, full)
    assert set(chain) <= _present(out) and out.count("Join Hints:") == 1
    for x, y in itertools.pairwise(chain):
        assert f"- {x}.{y}_id -> {y}.{y}_id" in out
    planned = next(c for c in calls if c["stage"] == "route_bridge_applied")["extra"]
    assert planned["deep_routes_considered"] == 1 and planned["route_skipped_low_score"] == 0 and planned["route_skipped_sibling"] == 0
    from src.utils.telemetry import ALLOWED_STAGES

    assert {c["stage"] for c in calls} <= ALLOWED_STAGES  # the real logger turns any other stage into "unknown"
    done = next(c for c in calls if c["stage"] == "route_budget_outcome")["extra"]
    assert done["routes_applied"] == 1 and done["deep_routes_applied"] == 1 and done["route_skipped_budget"] == 0 and done["route_skipped_missing_endpoint"] == 0

    _write(dbs, [_pair(chain, score=0.4129, tier="near")])  # the same route, same score, stored as a near route: still rejected
    path.touch()
    ri.clear_route_index_cache()
    calls.clear()
    assert not set(chain) <= _present(_retrieve(tables, full))
    assert next(c for c in calls if c["stage"] == "route_bridge_applied")["extra"]["route_skipped_low_score"] == 1


def test_a_route_too_big_for_the_budget_contributes_no_partial_bridge_chain_and_no_dangling_hint(dbs: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    chain, tables, full = _world(monkeypatch, chain_len=5, cols=120, hubs=3, flags={"auto_prompt_inject": True})
    calls = _telemetry(monkeypatch)
    _write(dbs, [_pair(chain, score=0.5, tier="deep")])
    bridges = set(chain[1:-1])
    out = _retrieve(tables, full)
    assert not bridges & _present(out) and "Join Hints:" not in out and "->" not in out
    done = next(c for c in calls if c["stage"] == "route_budget_outcome")["extra"]
    assert done["route_skipped_budget"] == 1 and done["routes_applied"] == 0 and done["deep_routes_applied"] == 0

    # What the same budget did before the group rule: some of the bridges, never all, and no join conditions.
    real = sr.select_schema_within_budget
    monkeypatch.setattr(sr, "select_schema_within_budget", lambda *a, **kw: real(*a, **{k: v for k, v in kw.items() if k != "atomic_groups"}))
    partial = bridges & _present(_retrieve(tables, full))
    assert partial and partial != bridges


def test_without_route_groups_the_budget_call_is_exactly_what_it_was(dbs: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _, tables, full = _world(monkeypatch, 4, 25, 3, {"auto_prompt_inject": True})  # no join_paths.json: no route, no group
    seen: list[Any] = []
    real = sr.select_schema_within_budget
    monkeypatch.setattr(sr, "select_schema_within_budget", lambda *a, **kw: (seen.append(kw.get("atomic_groups")), real(*a, **kw))[1])
    _retrieve(tables, full)
    assert seen and all(groups is None for groups in seen)


def test_when_every_route_fits_the_prompt_is_byte_for_byte_what_it_was_without_groups(dbs: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    chain, tables, full = _world(monkeypatch, chain_len=4, cols=60, hubs=6, flags={"auto_prompt_inject": True})
    _write(dbs, [_pair(chain)])
    with_groups = _retrieve(tables, full)
    assert set(chain) <= _present(with_groups)
    real = sr.select_schema_within_budget
    monkeypatch.setattr(sr, "select_schema_within_budget", lambda *a, **kw: real(*a, **{k: v for k, v in kw.items() if k != "atomic_groups"}))
    assert _retrieve(tables, full) == with_groups
