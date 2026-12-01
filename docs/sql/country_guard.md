# Country filter guard (`auto_country_guard_apply`)

## The problem it closes

A question such as "suppliers from India ranked by supplied quantity" names a country, and the quantity tables have no approved
join to the table that holds the supplier's country. The model then compares the country with whatever column it can reach
(`gen_supplier_codes.prinbr`, a plant number; `ki_gm_creativity_bid_list.lead_region`, a sales region). The joins are approved,
the SQL runs, and the answer is empty or wrong with no hint why. Two separate causes made this possible:

1. Routing: the country route planner accepted a table that merely held a "region" as the carrier of a country, and added it to the
   prompt even though a real country table existed but was unreachable.
2. Nothing checked that the column compared with the country can hold a country.

A third gap is the stored spelling: whether a column stores `India` or `IND` is unknown, so the model picked one.

## What it does (all off until the flag is on; then per database)

| Part | Where | Effect |
|---|---|---|
| Check | `src/sql/country_guard.py`, called from `generate_sql` and the delta repair | A country literal (name, alias, ISO alpha-3 or alpha-2 of the country named in the question) compared with a column that cannot hold a country is reported. One rewrite with the reason; if still misplaced, or the model answers `NO_SQL`, the query is **not run** and the user gets a plain "no verified join" message. |
| Routing | `schema_retrieval.py` (country route planner) | With a country column anywhere in the schema, only tables holding a country are routed to. A table whose only country columns are `UNRESOLVED` in the policy is left out while another country table remains. |
| Prompt line | `prompt_builder.py` | One line: the country columns shown and the spellings to match (name and ISO codes), and "reply NO_SQL when no approved join connects a country column". |

A column "may hold a country" when its name says so (`country`, `cntry`, `ctry`, `nation`), its generated meaning or comment says
so, it sits in a table named for countries, a CONFIRMED/INFERRED policy row says so, or it is free text that may mention one in
passing (name, description, title, comment, note, remark, address, city, location). Every doubt means "no verdict", so the guard never
blocks a query on a guess. With the flag off it only logs `country_guard_shadow`.

## What it cannot do

It cannot create a join. If the database really has no link between supplier master and supplier code, the correct answer to
"suppliers from India ranked by supplied quantity" is "no verified route" until the application owner confirms the link. The guard
makes that outcome honest (a refusal or a route-based answer) instead of a silent wrong filter.

## Privacy

No row, count or value is read, stored or sent. `config/iso_country_codes.json` is public ISO 3166-1 reference data (names to
alpha-3/alpha-2), the same kind of file as `config/iso_country_terms.json`.

## Rollout

1. Add `auto_country_guard_apply: false` to the database block (new databases get it automatically, off).
2. Ask the country questions; look for `country_guard_shadow` in the log: those are queries the guard would have stopped.
3. Set `auto_country_guard_apply: true` for the database and restart.
