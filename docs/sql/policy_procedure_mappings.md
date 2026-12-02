# Static policy mappings and confirmed joins from local procedure scripts

> The complete, database-owner authoring contract is in
> [Policy script requirements](policy_script_requirements.md). This document describes
> only the subset that the current sync and SQL guards actively import.

## Why this exists

`databases/<db_id>/procedures/` is a safe place to keep local SQL policy definitions that explain an application's schema. A
policy file is **not deployed or executed** by Antarkosh. During sync it is read locally as static text, catalog-validated, and
discarded after generated metadata is written.

Three read-only static policy objects are imported:

1. `policy_column_value_mappings` (or legacy `Policy_GetColumnValueMappings` procedure): column storage-value rules and guidance.
2. `policy_confirmed_join_paths`: explicitly owner-confirmed join relationships that supplement the approved join graph in memory
   without overwriting `schema/relationships.json`.
3. `policy_value_encodings`: owner-confirmed storage format and matching strategy. A confirmed ISO country encoding may use public
   ISO reference data to resolve a user country name to the correct public code; it never reads database values.

All other `policy_*` views (including `policy_join_paths`, `policy_global_rules`, `policy_table_facts`, `policy_lookup_map`,
`policy_glossary`, `policy_sensitive_columns`) are deliberately ignored so inferred/observed rows cannot pollute the approved
graph or conflict with soft-delete rules.

## Required shapes

### 1. Column value mappings (`policy_column_value_mappings`)

Keep the mappings as literal string rows (`FROM (VALUES ...)` or `SELECT ... UNION ALL SELECT ...`) with seven fields:

```sql
(N'table_name', N'column_name', N'stored_value', N'meaning',
 N'CONFIRMED' /* or INFERRED / UNRESOLVED */, N'evidence', N'query guidance')
```

- Both table and column must exist in `schema/schema.json`. Unknown names and malformed rows are discarded.
- `UNRESOLVED` rows are retained in `schema/column_hints.json` for transparency but are never sent to the LLM as query guidance.
- Do not mark a convention like `India = IND` as `CONFIRMED` unless application code or the database owner proves the column
  stores only that representation; otherwise mark it `INFERRED`, or `UNRESOLVED` / free-text if unverified.

### 2. Confirmed join paths (`policy_confirmed_join_paths`)

Optional view (may have zero rows) with seven literal string fields:

```sql
(N'from_table', N'from_column', N'to_table', N'to_column',
 N'CONFIRMED', N'owner-confirmed application relationship',
 N'Join from_table.from_column = to_table.to_column.')
```

- Only rows with `confidence = 'CONFIRMED'` are accepted. `INFERRED`, `UNRESOLVED`, malformed, self-referential, duplicate, or
  unknown table/column rows are discarded.
- Never invent or infer a join from matching column names.
- Validated joins are saved in `schema/column_hints.json` under `policy_joins` (with `stats.policy_joins`). When neither
  `policy_mappings` nor `policy_joins` exists, `column_hints.json` remains at schema version `1`.
- Confirmed `policy_joins` are merged in memory for scoped relationship prompting, approved join-path/routing checks, and country
  route validation without modifying `schema/relationships.json`, `inferred_relationships.json`, or catalog foreign keys.

## What a sync does

```text
procedures/Policy_SP.sql (local static text; never deployed or executed)
  -> literal policy_column_value_mappings / Policy_GetColumnValueMappings rows
     -> catalog validation -> schema/column_hints.json.policy_mappings
  -> literal policy_confirmed_join_paths rows (CONFIRMED only)
     -> catalog validation -> schema/column_hints.json.policy_joins
  -> literal policy_value_encodings rows
     -> catalog and enum validation -> schema/column_hints.json.policy_value_encodings
  -> pure policy-view scripts are skipped by procedure mining (sp_evidence.json unchanged)
```

## Privacy boundary

No live data reaches the LLM through this feature. Antarkosh never connects to the database to evaluate policy views, never
executes `Policy_SP.sql`, and never runs `SELECT DISTINCT` or profile queries for policy rows. Do not put live row data or
example data dumps inside `Policy_SP.sql`.

## Operating it

1. Edit `databases/<db_id>/procedures/Policy_SP.sql` locally (do not deploy it to the connected database).
2. Run a normal schema sync for that database. Restarting alone does not regenerate `schema/column_hints.json`.
3. Confirm the sync report shows `column_hints.policy_mappings`, `column_hints.policy_value_encodings`, and (when confirmed joins
   are defined) `column_hints.policy_joins`,
   and inspect `databases/<db_id>/schema/column_hints.json`.
4. To add a missing business bridge once the application owner confirms it, add a `CONFIRMED` row to `policy_confirmed_join_paths`
   and re-sync.
