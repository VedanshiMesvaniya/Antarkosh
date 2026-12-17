# Indirect route recovery: safe multi-hop SQL prompts

## Problem observed after the QTS resync

`join_paths.json` contains safe 2-to-5-hop routes, including routes built from confirmed policy joins. The existing prompt path initially planned a route only after **both endpoints** were already in the retrieval candidates. QTS also writes those routes as `dbo.table` while retrieval uses `table`, making otherwise valid indirect routes invisible.

This is a retrieval gap, not a reason to publish inferred relationships or make one database policy authoritative.

## Implementation

Recovery is a guarded extension of the Phase 12 route-bridge flow:

1. Normal `plan_route_bridges()` runs first unchanged.
2. Route names and join hints are normalized from a schema-qualified name only when that bare name is unique. An ambiguous same-named table from two schemas is ignored rather than guessed.
3. Catalog evidence identifies every relevant missing endpoint, not just one. A candidate needs independent local metadata evidence of at least `3.0`; a table or join is never invented.
4. `recover_route_endpoints()` accepts every route that fits the shared route cap and passes normal safeguards: route score floor, not `siblings`, and every table present.
5. Apply mode adds each endpoint and all of its bridges as an atomic token-budget bundle. The prompt gets a full usable route or none of its new tables and no dangling join hint.

Code: `src/sql/paths/route_index.py` and `src/sql/schema_retrieval.py`.

## Modes and scope

| Current mode | Result |
|---|---|
| Both prompt flags off | Off; previous retrieval path is unchanged. |
| `auto_prompt_shadow: true` | Logs a possible recovery only; no prompt or contract change. |
| `auto_prompt_inject: true` and `auto_retrieval_apply: true` | Adds all validated endpoint/bridge bundles that fit the existing cap. |

No feature-flag YAML change is needed: QTS already has both apply flags. Other databases remain unchanged unless they already opted into both features. `erp_main` stays pinned because its route index is never read.

## Deliberately unchanged

* No database read, data scan, relationship creation or policy publication.
* No change to `relationships.json`, publish thresholds, policy parsing or composite-policy treatment.
* No replacement of normal vector retrieval, anchors, graph expansion or normal seed-pair planning.
* No recovery of arbitrary tables for a vague question; multiple endpoints require independent metadata evidence and a stored safe route.

## Observability and tests

`route_bridge_applied` / `route_bridge_shadow` retain `endpoint_recovery` for compatibility and add `endpoint_recoveries` for every accepted endpoint. The existing `route_budget_outcome` says whether each bundle survived.

`tests/sql/test_route_bridges.py` covers qualified QTS-style names, ambiguous schema-name rejection, multiple recoveries, deep-score and sibling rejection, atomic budgeting, shadow mode, direct route planning and no-route behavior.

Focused verification: route, country-guard, and schema-contract coverage passes with the generalized route cases; the full `tests/sql` suite also passes.

## QTS validation

Ask a question whose business nouns name the two ends of a known commodity/customer or procedure/audit route. Confirm telemetry has the expected `endpoint_recovery`, then `route_budget_outcome.routes_applied: 1`. For a vague question, `endpoint_recovery: null` is the expected safe result.
