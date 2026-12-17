# Country filter guard (`auto_country_guard_apply`)

## The problem it closes

A question such as "suppliers from India ranked by supplied quantity" names a country, and the quantity tables may have no
approved join to the table that holds the supplier's country. A model can then fail in two ways:

1. **Wrong column:** it compares the country with whatever column it can reach (`gen_supplier_codes.prinbr`, a plant number;
   `ki_gm_creativity_bid_list.lead_region`, a sales region).
2. **Invented join:** it filters the real country column (`gen_supplier_master.country = 'IND'`) and invents an unsupported join
   to the quantity table (such as `sm.corp_id = q.supplier_code_id` or a `CROSS JOIN`).

In both cases the SQL runs, and the answer is empty or wrong with no hint why.

## What it does (gated by `auto_country_guard_apply`; shadow logs only when off)

| Part | Where | Effect |
|---|---|---|
| Column + Route + Storage Check | `src/sql/country_guard.py`, called from `generate_sql`, token-budget fallback, and delta repair | 1) Reports any non-country column compared with a country literal.<br>2) Validates that every SQL `JOIN` / correlation linking a country-filtered table to metric/target tables corresponds to an approved edge (declared schema FK in `schema.json`, `relationships.json`, or `CONFIRMED` `policy_joins`), with a complete approved path and no `CROSS JOIN` bypass.<br>3) Validates explicit column storage mappings when a `CONFIRMED`/`INFERRED` policy row specifies one.<br>Triggers one LLM rewrite with precise feedback; if still invalid or `NO_SQL`, refuses execution and shows the user: *"I can't answer this reliably because this database has no verified join from the country field to the quantity data. I won't guess a different column or join."* |
| Routing | `src/sql/schema_retrieval.py`, `src/sql/schema_contract.py` | Keeps both country and metric tables in retrieval context, adds bridge tables only along approved paths (including `CONFIRMED` `policy_joins`), and never substitutes a region or plant-number table as a country carrier. |
| Prompt line | `src/sql/prompt_builder.py` | Names candidate country columns, requires filtering only through an approved join path (`NO_SQL` if none exists), and never states that all columns accept ISO codes. |

### Conservative rules & storage-spelling truth

- Public ISO 3166-1 reference data (`config/iso_country_codes.json` + `config/iso_country_terms.json`) is used **only** to
  recognize country names and codes in questions and SQL. It never proves how a specific database column stores its values.
- A column counts as holding a country only when its name (`country`, `cntry`, `ctry`, `nation`), generated meaning/comment,
  country table name, or a `CONFIRMED`/`INFERRED` policy row says so.
- Broad free-text columns (`name`, `description`, `address`, `city`, `location`, etc.) remain "unknown/no-verdict" on single-table
  lookups (so `"customers named India Foods"` is not blocked), but they never count as proof that a column holds a country and
  never make an unsupported country-to-metric route valid.
- Unresolved storage formats (including `(3-char code or free text)` or missing mappings) never cause `IND` to be claimed as
  confirmed in the prompt. Exact storage rules come only from static policy mappings in `policy_column_value_mappings`.
- Unrelated scalar subqueries are ignored unless they contain a country filter or correlate to a country-filtered table.
- Same-name columns and `inferred_relationships.json` edges are never treated as approved relationships unless project policy
  already published them to `relationships.json`.

## Missing QTS master-to-code bridge

If the database has no link between `gen_supplier_master` and `gen_supplier_codes`, direct country listings (e.g. suppliers
from India) are allowed, while `"suppliers from India ranked by supplied quantity"` is safely refused rather than executing an
invented join. Once the QTS application owner confirms the real relationship, it can be added as a `CONFIRMED` row in
`policy_confirmed_join_paths` inside `databases/qts_ais/procedures/Policy_SP.sql` and picked up on the next schema sync.

## Privacy

No live row, count, or value is read, stored, or sent to the LLM. Policy views are parsed locally as static text only.

## Rollout

1. Keep `auto_country_guard_apply: false` under `qts_ais` in `config/feature_flags.yaml` (all other databases default to `false`).
2. Ask country questions and review `country_guard_shadow` log entries.
3. Enable `auto_country_guard_apply: true` for `qts_ais` and restart only after shadow logs look right.
