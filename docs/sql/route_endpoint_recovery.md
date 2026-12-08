# Route endpoint recovery: bounded fix for long indirect joins

## Problem observed after the QTS resync

`join_paths.json` contains safe 2-to-5-hop routes, including routes built from confirmed policy joins. The existing prompt path plans a route only after **both endpoints** are already in the retrieval candidates. A valid route is therefore missed when retrieval finds one business table but not the other.

This is a retrieval gap, not a reason to publish inferred relationships or make one database policy authoritative.

## Implementation

The recovery is a guarded extension of the Phase 12 route-bridge flow:

1. Normal `plan_route_bridges()` runs first unchanged.
2. Only when it finds no usable route, local catalog metadata is checked.
3. At most one missing endpoint is eligible. A word in the user's question must match the endpoint's own table name (`strong_table`, score at least `3.0`). Column, comment, glossary and generated-meaning matches alone do not qualify.
4. `recover_route_endpoint()` accepts it only when it and one existing seed have a stored indirect route that passes normal safeguards: route score floor, not `siblings`, every table present, at most four bridges.
5. Apply mode adds that endpoint and all its bridges as one atomic token-budget bundle. The prompt gets a full usable route or none of the new route tables and no dangling join hint.

Code: `src/sql/paths/route_index.py` and `src/sql/schema_retrieval.py`.

## Modes and scope

| Current mode | Result |
|---|---|
| Both prompt flags off | Off; previous retrieval path is unchanged. |
| `auto_prompt_shadow: true` | Logs a possible recovery only; no prompt or contract change. |
| `auto_prompt_inject: true` and `auto_retrieval_apply: true` | Adds one validated endpoint and its bridge bundle. |

No feature-flag YAML change is needed: QTS already has both apply flags. Other databases remain unchanged unless they already opted into both features. `erp_main` stays pinned because its route index is never read.

## Deliberately unchanged

* No database read, data scan, relationship creation or policy publication.
* No change to `relationships.json`, publish thresholds, policy parsing or composite-policy treatment.
* No replacement of normal vector retrieval, anchors, graph expansion or normal seed-pair planning.
* No recovery of several endpoints or arbitrary tables for a vague question.

## Observability and tests

`route_bridge_applied` / `route_bridge_shadow` now include `endpoint_recovery`: `null`, or the endpoint, existing seed, evidence score and stored route. The existing `route_budget_outcome` says whether the bundle survived.

`tests/sql/test_route_bridges.py` covers successful recovery, deep-score and sibling rejection, atomic budgeting, weak column/meaning-only evidence rejection, shadow mode, direct route planning and no-route behavior.

Focused verification: `35 passed` in `tests/sql/test_route_bridges.py`.

## QTS validation

Ask a question whose business nouns name the two ends of a known commodity/customer or procedure/audit route. Confirm telemetry has the expected `endpoint_recovery`, then `route_budget_outcome.routes_applied: 1`. For a vague question, `endpoint_recovery: null` is the expected safe result.
