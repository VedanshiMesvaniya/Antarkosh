# Antarkosh policy script requirements

## Purpose and privacy boundary

A policy script describes a database's structure and documented business rules. It is
metadata, not a data extract. Antarkosh reads a submitted policy file only as local
static text: it never deploys it, executes it, connects to a database through it, or
profiles values from it.

The empty-database rule applies to every line: if a statement would not still be true
on an empty copy of the database, it is data and must not be included.

Allowed examples are a documented flag rule (`orders.deleted = 'Y'` means deleted), a
foreign-key relationship, or a public standard that a documented feed contract proves
the column uses. Prohibited examples are customer or supplier identities, observed
country codes, sample rows, counts, totals, distinct values, or values obtained from a
live lookup table.

Public standards are not database evidence. For example, ISO 3166 defines `IND`, but
it does not prove that a particular `country` column stores `IND`. A constraint, feed
contract, application code, or documented business rule must prove that separately.

## Delivery format

The supported delivery is one UTF-8 `.sql` file under:

```text
databases/<database_id>/procedures/Policy_SP.sql
```

It defines only lower-case `policy_*` read-only views. Every view returns fixed literal
rows using `VALUES` or `SELECT` literals joined by `UNION ALL`. It must not contain a
procedure, function, trigger, scheduled job, parameter, dynamic SQL, `INSERT`,
`UPDATE`, `DELETE`, `TRUNCATE`, or a query against an application table.

The file can be deployed by its owner only to validate SQL syntax. Deployment and
database access are not part of Antarkosh sync.

## Contract version and validation

`policy_meta` declares `policy_contract_version`. A sync must reject an unsupported
version, malformed literal rows, duplicate contradictory rules, unknown table or
column references, invalid enum values, and composite rows in approved joins. It must
not silently ignore a rule that the installed contract claims to enforce.

Every factual row uses one of these confidence values:

| Value | Meaning | SQL use |
|---|---|---|
| `CONFIRMED` | Proven by a constraint, application contract/code, or documented business rule. | May be used after validation. |
| `INFERRED` | A reasonable reading of metadata, not proven. | Explanation only; never creates a join, literal, lifecycle predicate, or automatic filter. |
| `UNRESOLVED` | Available evidence does not define it. | Never used to generate SQL automatically. |

Evidence names the source object or document; it must not contain result data.

## Required views

| View | Columns | Rule |
|---|---|---|
| `policy_meta` | `policy_contract_version, policy_version, generated_on, dialect, database_name, author_team` | One static version row. Database/team labels must not contain credentials or personal contact data. |
| `policy_global_rules` | `category, rule_text, confidence, evidence` | Explanation only. A machine-enforced rule must also appear in a structured view below. |
| `policy_table_facts` | `table_name, table_kind, primary_key, flag_columns, text_typed_columns, translation_table, language_column, usage_class, note` | One row per table, including backup, temporary, and system tables. |
| `policy_join_paths` | `table_a, columns_a, table_b, columns_b, source, confidence, evidence` | Documents all known joins, including composite joins. It does not approve SQL joins. |
| `policy_confirmed_join_paths` | `from_table, from_column, to_table, to_column, confidence, evidence, query_hint` | The only extra joins that SQL generation may use. Contract 1.0 permits one physical column on each side only. |
| `policy_column_semantics` | `table_name, column_name, semantic_type, role, confidence, evidence, note` | Defines what a column means; never infer that from its name alone. |
| `policy_value_encodings` | `table_name, column_name, semantic_type, storage_format, match_strategy, external_standard, confidence, evidence, query_hint` | Defines the proven stored representation and safe matching method. |
| `policy_column_value_mappings` | `table_name, column_name, stored_value, meaning, confidence, evidence, query_hint` | Documents non-data code/flag/enum values from code or rules. |
| `policy_row_lifecycle` | `table_name, column_name, lifecycle_type, live_value, inactive_value, null_behavior, confidence, evidence, query_hint` | Defines a proven live/deleted/archive rule only. |

## Optional views

| View | Columns | When to use it |
|---|---|---|
| `policy_metric_definitions` | `table_name, column_name, metric_name, default_aggregation, unit_column, grain, confidence, evidence, query_hint` | Required for any column Antarkosh may total, rank, average, or compare. |
| `policy_lookup_map` | `table_name, column_name, lookup_table, lookup_key_column, lookup_label_column, confidence, evidence` | Identifies the label table for a documented lookup-key column. It contains no lookup values. |
| `policy_glossary` | `term, meaning, maps_to, confidence, evidence` | Business terms and abbreviations. |
| `policy_sensitive_columns` | `table_name, column_name, category` | Personal, financial, credential, or confidential columns. |
| `policy_label_functions` | `function_name, parameters, returns, reads_tables` | Lists existing database label functions; it does not invoke them. |
| `policy_view_list` | `view_name, reads_tables` | Lists existing application views. |
| `policy_confirmed_composite_join_paths` | `from_table, from_columns, to_table, to_columns, confidence, evidence, query_hint` | Extension to contract 1.0. A key that only means something as a whole (for example `fob_id, fob_seq`). Columns are comma-separated lists of 2 to 4 names, the same length on both sides, matched by position. Only `CONFIRMED` rows are read. |

## Allowed value sets

```text
semantic_type:
  COUNTRY, REGION, CURRENCY, LANGUAGE, UNIT, IDENTIFIER, METRIC, DATE,
  STATUS, LOOKUP_IDENTIFIER, BOOLEAN, FREE_TEXT, CUSTOM_<NAME>

role:
  FILTER_DIMENSION, GROUP_DIMENSION, OUTPUT_LABEL, FOREIGN_KEY, MEASURE,
  LIFECYCLE, STATUS_CONTROL

storage_format:
  ISO_3166_1_ALPHA_3, ISO_3166_1_ALPHA_2, FREE_TEXT, LOOKUP_TABLE,
  APPLICATION_ENUM, BOOLEAN_FLAG, MIXED, UNKNOWN

match_strategy:
  EXACT, UPPER_TRIM_EXACT, NORMALIZED_TEXT, LOOKUP_JOIN, NO_AUTOMATIC_FILTER

lifecycle_type:
  DELETED, INACTIVE, ARCHIVED, CURRENT_VERSION

null_behavior:
  NOT_NULLABLE, NULL_IS_LIVE, NULL_IS_INACTIVE, NULL_EXCLUDED, UNKNOWN

default_aggregation:
  SUM, COUNT, AVG, MIN, MAX, NONE

table_kind:
  BUSINESS, LOOKUP, TRANSLATION, BACKUP, TEMP, SYSTEM, REPORT_SNAPSHOT
```

`CUSTOM_<NAME>` is permitted only when its meaning is documented. Unknown malformed
values fail validation. `MIXED` or `UNKNOWN` storage always requires
`NO_AUTOMATIC_FILTER` and `UNRESOLVED` confidence.

## Values: the universal decision rule

Every user filter must take exactly one safe path:

1. **Confirmed public standard.** A country/currency/language/unit column with a
   confirmed standard and compatible match strategy may use Antarkosh's public
   standard resolver. Example: `India` becomes `IND` only for a column proven to
   store ISO 3166-1 alpha-3 codes.
2. **Confirmed application enum.** A static value mapping may be used only when the
   literal and meaning are documented in application code or a business rule.
3. **Confirmed lookup.** A lookup map plus an approved relationship permits a lookup
   join. The policy declares where labels live but never copies those labels into the
   policy file.
4. **Confirmed free text.** `NORMALIZED_TEXT` compares the user-provided text after
   the documented normalization. It does not invent aliases or codes.
5. **Mixed or unresolved storage.** Antarkosh asks for the stored value or returns
   `NO_SQL`. It does not try a code, `LIKE`, or a second column as a guess.

This same rule applies to country, status, unit, currency, language, and every other
coded column. A static policy never profiles live values to decide which case applies.

## Relationships and cross-domain questions

Matching names, matching data types, and matching observed values are not relationship
evidence. Only a declared foreign key, application contract/code, or documented
business rule may create a `CONFIRMED` row in `policy_confirmed_join_paths`.

A composite key is approved only as a whole: as one `CONFIRMED` row of the optional `policy_confirmed_composite_join_paths` view, which Antarkosh stores as one item, shows as one join (`a+b->t.a+b`), and enforces in the country guard (a join that equates only part of the key is refused). If the view is absent nothing changes. Any other composite relationship belongs only in `policy_join_paths`.

Composite relationships belong only in `policy_join_paths` in contract 1.0. Do not
split a composite key into individual approved joins; either single column may match
the wrong rows.

For a question that filters one business area and measures another, Antarkosh needs a
complete path of approved joins. If a route is incomplete, it returns:

```text
NO_SQL: no verified route between the requested filter and metric.
```

Resolving a country name to a code never creates a missing relationship. For example,
a country field on a supplier-master table and a quantity table linked to supplier-code
rows still require a confirmed supplier-master-to-supplier-code bridge.

## Row lifecycle and metrics

`active`, `status`, and soft-delete fields are separate concepts. An `active` field is
not a live-row filter unless a lifecycle rule proves it. `policy_row_lifecycle` may
describe a condition only when both its stored values and NULL behavior are confirmed.
If either is unknown, its values are empty, confidence is `UNRESOLVED`, and Antarkosh
does not add a predicate.

Metric rows state whether a value may be aggregated, its default aggregation, grain,
and unit. A metric with unknown grain, incompatible/missing unit, or aggregation
`NONE` must not be summed or ranked automatically.

## Required Antarkosh enforcement

To claim full support for this contract, sync and SQL generation must:

1. Parse and catalog-validate every required structured view.
2. Persist validated semantics, encodings, lifecycle rules, metrics, mappings, and
   approved joins as generated metadata.
3. Build prompts only from applicable confirmed metadata.
4. Validate generated SQL before execution: correct semantic column, permitted value
   strategy, complete approved route, proven lifecycle rule, and permitted metric
   aggregation.
5. Refuse SQL when a requirement is unresolved instead of weakening the rule.

The currently implemented static path imports `policy_column_value_mappings`,
`policy_value_encodings`, and `policy_confirmed_join_paths`. Confirmed country
encodings are enforced by the country guard. The other views are the contract source
for the next enforcement work; they must not be described as active safeguards until
their parser and SQL guard support is added.

## QTS-specific safe state

For QTS, `gen_supplier_master.country` and `gen_ship_point_master.country` remain
`MIXED`, `NO_AUTOMATIC_FILTER`, and `UNRESOLVED`. No policy row may claim that they
store ISO country values until the feed owner proves it. `gen_plant_master.country_name`
is confirmed free text and can use a user-provided country name with documented text
normalization.

No confirmed QTS path connects supplier-master country to supplier-code quantity.
Therefore country-filtered supplier quantities must refuse safely until the owner
supplies the actual bridge. This is correct behavior, not a model-reasoning failure.
