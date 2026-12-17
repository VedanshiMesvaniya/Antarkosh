"""Route-aware bridge tables for the schema prompt (auto-schema Phase 12, part 1).

Phase 8 writes ``databases/<db_id>/schema/join_paths.json``: for tables that do not join directly, the best indirect routes
(2 to 5 joins), scored with hub damping. Nothing read that file, so a question that needs a route such as
``A -> B -> C -> D`` only worked when the retriever happened to pick B and C as well. Schema retrieval picks a few tables by
meaning and then adds only their direct neighbours, which can never reach the middle of a route of four or more joins.

This module closes that gap without changing how anything else works:

* ``load_route_index`` reads the file once per database and keeps it until the file changes (size + mtime).
* ``plan_route_bridges`` takes the tables retrieval already chose and returns the bridge tables that connect pairs of them,
  plus the join conditions of those routes. It never invents a table: every bridge must exist in the live schema.

Safety rules, each tested:

* ``erp_main`` is never read (its curated files are pinned).
* A missing, unreadable, empty or differently shaped file gives ``None`` - the caller then behaves exactly as before.
* A route is added whole or not at all, and the number of added tables is capped, so the prompt cannot grow without limit.
* Routes that only join two tables through a shared parent ("siblings": rows multiply) and weak routes are left out. A route
  Phase 8 stored in its strict ``deep`` tier (4 to 5 joins, at most one change of direction) is judged against that tier's own
  floor, which is what it was generated to pass; every other route keeps the stricter runtime floor.
* Pure reading: no database access, no writes, no clock.

Origin: new (no previous file)
"""

from __future__ import annotations

import json
import logging
import sys
import threading
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from src.sql import registry
from src.sql.knowledge.loaders import DEFAULT_DB_ID, validate_db_id

logger = logging.getLogger(__name__)

PATHS_REL = "schema/join_paths.json"
SCHEMA_REL = "schema/schema.json"

MAX_BRIDGES = 4  # most tables one question may gain from routes
MAX_SEEDS = 6  # retrieval seeds considered for pairing (anchors first, then vector hits)
MIN_ROUTE_SCORE = 0.45  # Phase 8 floors are 0.30 (near) and 0.40 (deep); a bridge must be convincing
DEEP_MIN_ROUTE_SCORE = 0.40  # the deep tier's own floor (``Params.deep_min_score``): a stored deep route is already strict, so 0.45 would reject it for good
DEEP_HOPS = (4, 5)  # joins of a deep-tier route (``Params.max_depth + 1`` to ``Params.deep_depth``)
EXCLUDED_SHAPES = frozenset({"siblings"})  # two tables that only share a parent: joining them multiplies rows


@dataclass(frozen=True)
class IndexedRoute:
    tables: tuple[str, ...]  # lower-case, first to last
    score: float
    shape: str
    steps: tuple[tuple[str, str], ...]  # one (``table.column``, ``table.column``) pair per join, in route order
    tier: str = "near"  # "deep" only for a pair Phase 8 stored with ``"tier": "deep"`` that really is a 4 to 5 join route


@dataclass(frozen=True)
class PlannedRoute:
    tables: tuple[str, ...]
    score: float
    hint_lines: tuple[str, ...]  # ``- a.col -> b.col``, the same shape the compactor's "Join Hints:" block uses
    tier: str = "near"


@dataclass(frozen=True)
class RoutePlan:
    bridges: tuple[str, ...]  # tables to add, in the order they should be offered to the budget
    routes: tuple[PlannedRoute, ...]  # the routes that justify them
    pairs_checked: int  # seed pairs that were looked up
    pairs_routed: int  # of those, pairs that have an indirect route in the file
    skipped: tuple[tuple[str, int], ...] = ()  # why routes that exist were not used: (reason, count), for telemetry only
    deep_considered: int = 0  # seed pairs whose best route is a deep-tier route (before any score or shape check)

    def hint_lines(self, present: Iterable[str]) -> list[str]:
        """Join conditions of every planned route whose tables are ALL in ``present`` (a route cut by the budget is not shown)."""
        have = {t.lower() for t in present}
        out: list[str] = []
        for route in self.routes:
            if all(t in have for t in route.tables):
                for line in route.hint_lines:
                    if line not in out:
                        out.append(line)
        return out

    def outcome(self, present: Iterable[str]) -> dict[str, int]:
        """What happened to each planned route once the token budget has chosen the tables that are in the prompt.

        ``applied``: every table of the route survived, so its join hints are shown. ``deep_applied``: of those, deep routes.
        ``skipped_budget``: a bridge table of the route did not fit. ``skipped_missing_endpoint``: the bridges survived but an
        end table of the route did not, so no hint is shown. Telemetry only; the hints themselves follow ``hint_lines``.
        """
        have = {t.lower() for t in present}
        counts = {"applied": 0, "deep_applied": 0, "skipped_budget": 0, "skipped_missing_endpoint": 0}
        for route in self.routes:
            if all(t in have for t in route.tables):
                counts["applied"] += 1
                counts["deep_applied"] += route.tier == "deep"
            elif any(t not in have for t in route.tables[1:-1]):
                counts["skipped_budget"] += 1
            else:
                counts["skipped_missing_endpoint"] += 1
        return counts


@dataclass(frozen=True)
class EndpointRecovery:
    """One independently evidenced endpoint that completes an otherwise unreachable indirect route."""

    endpoint: str
    via: str
    route: PlannedRoute
    evidence_score: float


class RouteIndex:
    """Best indirect route per table pair, looked up in either direction."""

    def __init__(self, pairs: dict[tuple[str, str], IndexedRoute]) -> None:
        self._pairs = pairs

    def __len__(self) -> int:
        return len(self._pairs)

    def best(self, a: str, b: str) -> IndexedRoute | None:
        a, b = _route_table(a), _route_table(b)
        route = self._pairs.get((a, b))
        if route is not None:
            return route
        reverse = self._pairs.get((b, a))
        if reverse is None:
            return None
        return IndexedRoute(
            tables=tuple(reversed(reverse.tables)),
            score=reverse.score,
            shape=reverse.shape,
            steps=tuple((right, left) for left, right in reversed(reverse.steps)),
            tier=reverse.tier,
        )


# --------------------------------------------------------------------------- loading (cached until the file changes)

_CACHE: dict[str, tuple[tuple[Any, ...], RouteIndex | None]] = {}
_LOCK = threading.Lock()


def clear_route_index_cache(db_id: str | None = None) -> None:
    with _LOCK:
        if db_id is None:
            _CACHE.clear()
        else:
            _CACHE.pop(db_id, None)


def _intern(value: Any) -> str:
    return sys.intern(str(value).strip().lower())


def _route_table(value: Any) -> str:
    """The catalog name retrieval uses for a route table.

    Phase 8 stores catalog-qualified names (``dbo.orders``) but schema retrieval deliberately works with unique bare names
    (``orders``). A route is ignored when that shortening would be ambiguous; callers can then never turn two same-named tables
    from separate schemas into a guessed join.
    """
    return _intern(value).rsplit(".", 1)[-1]


def _route_column(value: Any) -> str:
    """``dbo.table.column`` -> ``table.column``, matching the compact DDL and route-table names."""
    parts = _intern(value).split(".")
    return ".".join(parts[-2:]) if len(parts) >= 2 else _intern(value)


def _ambiguous_route_names(entries: Sequence[Any]) -> set[str]:
    """Bare names that refer to more than one fully-qualified table in one route document."""
    qualified: dict[str, set[str]] = {}
    for entry in entries:
        if not isinstance(entry, dict):
            continue
        for route in entry.get("routes") or ():
            if not isinstance(route, dict):
                continue
            for table in route.get("tables") or ():
                full = _intern(table)
                bare = _route_table(full)
                if full and bare:
                    qualified.setdefault(bare, set()).add(full)
    return {bare for bare, names in qualified.items() if len(names) > 1}


def _catalog_ambiguous_names(db_id: str) -> set[str]:
    """Bare table names duplicated across schemas in this database's local catalog.

    The artifact may omit one of the colliding tables because it has no routes. Reading the catalog closes that gap: a qualified
    route is never shortened unless the database itself says the bare name is unambiguous. An unreadable catalog contributes no
    names; the route-document collision check remains the conservative fallback.
    """
    try:
        path = registry.DATABASES_DIR / db_id / SCHEMA_REL
        doc = json.loads(path.read_text(encoding="utf-8"))
        tables = doc.get("tables") if isinstance(doc, dict) else None
        found: dict[str, set[str]] = {}
        for entry in tables or ():
            if not isinstance(entry, dict):
                continue
            raw_name, raw_schema, raw_qualified = entry.get("name"), entry.get("schema"), entry.get("qualified_name")
            name = _intern(raw_name) if isinstance(raw_name, str) and raw_name.strip() else ""
            schema = _intern(raw_schema) if isinstance(raw_schema, str) and raw_schema.strip() else ""
            qualified = _intern(raw_qualified) if isinstance(raw_qualified, str) and raw_qualified.strip() else (f"{schema}.{name}" if schema and name else name)
            if name and qualified:
                found.setdefault(name, set()).add(qualified)
        return {name for name, qualified in found.items() if len(qualified) > 1}
    except (OSError, ValueError, AttributeError, TypeError):
        return set()


def _parse_pair(entry: Any, *, ambiguous_names: frozenset[str] = frozenset()) -> tuple[tuple[str, str], IndexedRoute] | None:
    """One ``pairs`` entry -> ``((a, b), best route)``, or None when it is not shaped as Phase 8 writes it."""
    if not isinstance(entry, dict):
        return None
    routes = entry.get("routes")
    if not isinstance(routes, list) or not routes or not isinstance(routes[0], dict):
        return None
    best = routes[0]  # Phase 8 lists a pair's routes best first
    tables = best.get("tables")
    joins = best.get("joins")
    if not isinstance(tables, list) or len(tables) < 3 or not isinstance(joins, list) or len(joins) != len(tables) - 1:
        return None  # a direct join (2 tables) is not a multi-hop route and needs no bridge
    steps: list[tuple[str, str]] = []
    for join in joins:
        if not isinstance(join, dict) or not join.get("from") or not join.get("to"):
            return None
        steps.append((_route_column(join["from"]), _route_column(join["to"])))
    try:
        score = float(best.get("score", entry.get("score", 0.0)))
    except (TypeError, ValueError):
        return None
    names = tuple(_route_table(t) for t in tables)
    if not all(names) or any(name in ambiguous_names for name in names):
        return None
    shape = str(best.get("shape") or "unknown").lower()
    # Only a route Phase 8 stored as deep is judged by the deep floor, and only if it really has the deep tier's shape: 4 to 5
    # joins and at most one change of direction ("mixed" has more). Anything else, a hand-written entry included, stays strict.
    deep = str(entry.get("tier") or "").strip().lower() == "deep" and DEEP_HOPS[0] <= len(names) - 1 <= DEEP_HOPS[1] and shape != "mixed"
    return (names[0], names[-1]), IndexedRoute(names, score, shape, tuple(steps), "deep" if deep else "near")


def load_route_index(db_id: str) -> RouteIndex | None:
    """The route index for ``db_id``, or None when there is no usable ``join_paths.json`` (never raises)."""
    try:
        validate_db_id(db_id)
        if db_id == DEFAULT_DB_ID:
            return None  # pinned database: curated files only
        path: Path = registry.DATABASES_DIR / db_id / PATHS_REL
        catalog_path: Path = registry.DATABASES_DIR / db_id / SCHEMA_REL
        try:
            stat = path.stat()
            route_stamp: tuple[int, int] | None = (stat.st_mtime_ns, stat.st_size)
        except OSError:
            route_stamp = None
        try:
            catalog_stat = catalog_path.stat()
            catalog_stamp: tuple[int, int] | None = (catalog_stat.st_mtime_ns, catalog_stat.st_size)
        except OSError:
            catalog_stamp = None
        stamp = (route_stamp, catalog_stamp)
        with _LOCK:
            cached = _CACHE.get(db_id)
        if cached is not None and cached[0] == stamp:
            return cached[1]
        index: RouteIndex | None = None
        if route_stamp is not None:
            doc = json.loads(path.read_text(encoding="utf-8"))
            entries = doc.get("pairs") if isinstance(doc, dict) else None
            if isinstance(entries, list):
                pairs: dict[tuple[str, str], IndexedRoute] = {}
                ambiguous_names = frozenset(_ambiguous_route_names(entries) | _catalog_ambiguous_names(db_id))
                for entry in entries:
                    parsed = _parse_pair(entry, ambiguous_names=ambiguous_names)
                    if parsed is not None:
                        pairs[parsed[0]] = parsed[1]
                index = RouteIndex(pairs) if pairs else None
        with _LOCK:
            _CACHE[db_id] = (stamp, index)
        return index
    except Exception as exc:  # noqa: BLE001 - an unreadable file must never break a question
        logger.warning("Route index for %s unavailable: %s: %s", db_id, type(exc).__name__, str(exc)[:200])
        return None


# --------------------------------------------------------------------------- planning


def plan_route_bridges(
    seeds: Sequence[str],
    db_id: str,
    *,
    available: Iterable[str] | None = None,
    max_add: int = MAX_BRIDGES,
    min_score: float = MIN_ROUTE_SCORE,
    max_seeds: int = MAX_SEEDS,
    index: RouteIndex | None = None,
    deep_min_score: float = DEEP_MIN_ROUTE_SCORE,
) -> RoutePlan | None:
    """Bridge tables that connect pairs of already-selected tables.

    ``seeds`` are the tables retrieval chose, most relevant first. ``available`` is the set of tables that really exist in
    the live schema: a route through a table that is not there is skipped whole. Returns None when there is no route file
    (the caller then does nothing); otherwise a plan whose ``bridges`` may be empty.
    """
    idx = index if index is not None else load_route_index(db_id)
    if idx is None:
        return None

    ordered: list[str] = []
    for table in seeds:
        name = _route_table(table)
        if name and name not in ordered:
            ordered.append(name)
    ordered = ordered[:max_seeds]
    seed_set = set(ordered)
    exist = {t.lower() for t in available} if available is not None else None

    candidates: list[tuple[float, int, str, str, IndexedRoute]] = []
    checked = routed = deep_considered = 0
    skipped: dict[str, int] = {"low_score": 0, "siblings": 0, "missing_table": 0, "already_present": 0, "over_cap": 0}
    for i, a in enumerate(ordered):
        for b in ordered[i + 1 :]:
            checked += 1
            route = idx.best(a, b)
            if route is None:
                continue
            routed += 1
            deep_considered += route.tier == "deep"
            required_score = deep_min_score if route.tier == "deep" else min_score
            if route.score < required_score:
                skipped["low_score"] += 1
                continue
            if route.shape in EXCLUDED_SHAPES:
                skipped["siblings"] += 1
                continue
            middle = route.tables[1:-1]
            if exist is not None and any(t not in exist for t in middle):
                skipped["missing_table"] += 1
                continue
            if all(t in seed_set for t in middle):
                skipped["already_present"] += 1
                continue  # nothing to add: the whole route is already in the prompt
            candidates.append((-route.score, len(route.tables), a, b, route))
    candidates.sort(key=lambda c: (c[0], c[1], c[2], c[3]))  # best score, then fewest joins, then names (deterministic)

    chosen: list[str] = []
    planned: list[PlannedRoute] = []
    for _neg_score, _hops, _a, _b, route in candidates:
        new = [t for t in route.tables[1:-1] if t not in seed_set and t not in chosen]
        if len(chosen) + len(new) > max_add:
            skipped["over_cap"] += 1
            continue  # a route is added whole or not at all
        chosen.extend(new)
        planned.append(PlannedRoute(route.tables, route.score, tuple(f"- {left} -> {right}" for left, right in route.steps), route.tier))
    return RoutePlan(tuple(chosen), tuple(planned), checked, routed, tuple((k, v) for k, v in skipped.items() if v), deep_considered)


def recover_route_endpoint(
    seeds: Sequence[str],
    candidates: Mapping[str, float],
    db_id: str,
    *,
    available: Iterable[str] | None = None,
    max_add: int = MAX_BRIDGES,
    min_score: float = MIN_ROUTE_SCORE,
    max_seeds: int = MAX_SEEDS,
    index: RouteIndex | None = None,
    deep_min_score: float = DEEP_MIN_ROUTE_SCORE,
) -> EndpointRecovery | None:
    """Recover the best one missing endpoint; compatibility wrapper around ``recover_route_endpoints``."""
    recovered = recover_route_endpoints(
        seeds,
        candidates,
        db_id,
        available=available,
        max_add=max_add,
        min_score=min_score,
        max_seeds=max_seeds,
        index=index,
        deep_min_score=deep_min_score,
    )
    return recovered[0] if recovered else None


def recover_route_endpoints(
    seeds: Sequence[str],
    candidates: Mapping[str, float],
    db_id: str,
    *,
    available: Iterable[str] | None = None,
    max_add: int = MAX_BRIDGES,
    min_score: float = MIN_ROUTE_SCORE,
    max_seeds: int = MAX_SEEDS,
    index: RouteIndex | None = None,
    deep_min_score: float = DEEP_MIN_ROUTE_SCORE,
) -> tuple[EndpointRecovery, ...]:
    """Recover every independently evidenced endpoint that can fit as a complete, safe route.

    ``candidates`` must already be independently evidenced by the question. The total newly added endpoint and bridge tables
    across the result never exceeds ``max_add``. This helper neither searches data nor invents a relationship.
    """
    idx = index if index is not None else load_route_index(db_id)
    if idx is None:
        return None

    ordered: list[str] = []
    for table in seeds:
        name = _route_table(table)
        if name and name not in ordered:
            ordered.append(name)
    ordered = ordered[:max_seeds]
    if not ordered:
        return None
    seed_set = set(ordered)
    exist = {t.lower() for t in available} if available is not None else None

    safe: list[tuple[float, float, int, str, str, IndexedRoute]] = []
    for raw_endpoint, raw_evidence in candidates.items():
        endpoint = _route_table(raw_endpoint)
        try:
            evidence_score = float(raw_evidence)
        except (TypeError, ValueError):
            continue
        if not endpoint or endpoint in seed_set or evidence_score <= 0:
            continue
        for via in ordered:
            route = idx.best(via, endpoint)
            if route is None or route.shape in EXCLUDED_SHAPES:
                continue
            required_score = deep_min_score if route.tier == "deep" else min_score
            if route.score < required_score or len(route.tables[1:-1]) > max_add:
                continue
            if exist is not None and any(table not in exist for table in route.tables):
                continue
            safe.append((-evidence_score, -route.score, len(route.tables), endpoint, via, route))
    safe.sort(key=lambda item: item[:5])
    added: set[str] = set()
    recovered: list[EndpointRecovery] = []
    for neg_evidence, _neg_score, _hops, endpoint, via, route in safe:
        if endpoint in seed_set or endpoint in added:
            continue
        new = [table for table in route.tables if table not in seed_set and table not in added]
        if len(added) + len(new) > max_add:
            continue
        added.update(new)
        planned = PlannedRoute(route.tables, route.score, tuple(f"- {left} -> {right}" for left, right in route.steps), route.tier)
        recovered.append(EndpointRecovery(endpoint, via, planned, -neg_evidence))
    return tuple(recovered)


def merge_join_hints(existing: str, extra_lines: Sequence[str]) -> str:
    """Append route join lines to the compactor's ``Join Hints:`` block (creating it when there is none), skipping repeats."""
    if not extra_lines:
        return existing
    lines = existing.splitlines() if existing else ["Join Hints:"]
    seen = set(lines)
    for line in extra_lines:
        if line not in seen:
            seen.add(line)
            lines.append(line)
    return "\n".join(lines)


__all__ = [
    "DEEP_HOPS",
    "DEEP_MIN_ROUTE_SCORE",
    "MAX_BRIDGES",
    "MIN_ROUTE_SCORE",
    "EndpointRecovery",
    "IndexedRoute",
    "PlannedRoute",
    "RouteIndex",
    "RoutePlan",
    "clear_route_index_cache",
    "load_route_index",
    "merge_join_hints",
    "plan_route_bridges",
    "recover_route_endpoint",
    "recover_route_endpoints",
]
