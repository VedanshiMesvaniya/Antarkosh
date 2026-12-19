"""SQL generation prompt builder, domain knowledge loaders, and readability rules.

Constructs comprehensive, token-bounded reasoning prompts for text-to-SQL translation,
including analytical intent, scoped readability protocols, behavioral schema atlas,
table relationships, column glossaries, and dialect date/time rules.

Origin: extracted from src/stages/s12b_sql_retrieval.py (get_raw_relationships, load_relationships, load_glossary, get_raw_column_glossary, get_raw_behavioral_atlas, stem_word, matches_glossary_candidate, build_column_glossary_for_query, build_behavioral_atlas_for_query, get_scoped_readability_rules, build_sql_prompt)
"""

from __future__ import annotations

from collections.abc import Iterable
import datetime
import json
import logging
import re
from typing import Any

from src.sql import assume, country_guard, policy_guard
from src.sql.intent import extract_analytical_intent
from src.sql.knowledge.loaders import DEFAULT_DB_ID, get_knowledge_path
from src.sql.schema_retrieval import extract_schema_table_names, format_scoped_relationships
from src.sql.soft_delete import detect_soft_delete_intent

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Per-database knowledge caches
# ---------------------------------------------------------------------------

_RAW_RELATIONSHIPS_CACHE: dict[str, list[dict[str, Any]]] = {}
_LOAD_RELATIONSHIPS_CACHE: dict[str, str] = {}
_LOAD_GLOSSARY_CACHE: dict[str, str] = {}
_RAW_COLUMN_GLOSSARY_CACHE: dict[str, dict] = {}
_BEHAVIORAL_ATLAS_CACHE: dict[str, dict[str, Any]] = {}
_RAW_COLUMN_HINTS_CACHE: dict[str, dict[str, Any]] = {}

RAW_RELATIONSHIPS_CACHE = _RAW_RELATIONSHIPS_CACHE
LOAD_RELATIONSHIPS_CACHE = _LOAD_RELATIONSHIPS_CACHE
LOAD_GLOSSARY_CACHE = _LOAD_GLOSSARY_CACHE
RAW_COLUMN_GLOSSARY_CACHE = _RAW_COLUMN_GLOSSARY_CACHE
BEHAVIORAL_ATLAS_CACHE = _BEHAVIORAL_ATLAS_CACHE
RAW_COLUMN_HINTS_CACHE = _RAW_COLUMN_HINTS_CACHE


def get_raw_relationships(db_id: str = DEFAULT_DB_ID) -> list[dict[str, Any]]:
    """Load raw relationship list via knowledge loader for db_id."""
    normalized_id = (db_id or DEFAULT_DB_ID).strip()
    if normalized_id not in _RAW_RELATIONSHIPS_CACHE:
        try:
            path = get_knowledge_path("relationships", db_id=normalized_id)
            data = json.loads(path.read_text(encoding="utf-8"))
            rels = data.get("relationships") if isinstance(data, dict) else data
            _RAW_RELATIONSHIPS_CACHE[normalized_id] = rels if isinstance(rels, list) else []
        except Exception:  # noqa: BLE001
            _RAW_RELATIONSHIPS_CACHE[normalized_id] = []
    return _RAW_RELATIONSHIPS_CACHE[normalized_id]


def get_confirmed_policy_joins(db_id: str = DEFAULT_DB_ID) -> list[dict[str, Any]]:
    """Return explicitly ``CONFIRMED`` policy joins from ``column_hints.json`` as approved relationship edges.

    Never reads inferred or unresolved rows, and never modifies ``schema/relationships.json``.
    """
    normalized_id = (db_id or DEFAULT_DB_ID).strip()
    try:
        raw_joins = get_raw_column_hints(normalized_id).get("policy_joins") or []
    except Exception:  # noqa: BLE001
        return []
    if not isinstance(raw_joins, list):
        return []
    edges: list[dict[str, Any]] = []
    seen: set[tuple[tuple[str, str], tuple[str, str]]] = set()
    for row in raw_joins:
        if not isinstance(row, dict):
            continue
        if str(row.get("confidence", "")).upper() != "CONFIRMED":
            continue
        raw_from = str(row.get("from_table") or "").strip()
        raw_to = str(row.get("to_table") or "").strip()
        from_col = str(row.get("from_column") or "").strip().lower()
        to_col = str(row.get("to_column") or "").strip().lower()
        from_table = _bare_table_name(raw_from)
        to_table = _bare_table_name(raw_to)
        if not (from_table and from_col and to_table and to_col) or from_table == to_table:
            continue
        left = (from_table, from_col)
        right = (to_table, to_col)
        pair_key = (left, right) if left <= right else (right, left)
        if pair_key in seen:
            continue
        seen.add(pair_key)
        entry: dict[str, Any] = {
            "from_table": from_table,
            "from_column": from_col,
            "to_table": to_table,
            "to_column": to_col,
            "confidence": "CONFIRMED",
            "source": "policy_confirmed_join_paths",
            "policy_source": str(row.get("source") or ""),
            "evidence": str(row.get("evidence") or ""),
            "query_hint": str(row.get("query_hint") or ""),
        }
        if "." in raw_from:
            entry["from_schema"] = raw_from.rsplit(".", 1)[0].strip("[]`\"").lower()
        if "." in raw_to:
            entry["to_schema"] = raw_to.rsplit(".", 1)[0].strip("[]`\"").lower()
        edges.append(entry)
    return edges


def get_confirmed_policy_composite_joins(db_id: str = DEFAULT_DB_ID) -> list[dict[str, Any]]:
    """Return explicitly ``CONFIRMED`` composite joins from ``column_hints.json`` (empty when the policy has none).

    Each item is ``{"from_table", "to_table", "pairs": ((from_col, to_col), ...), "evidence", "query_hint"}`` with lower-case bare
    names. A composite key only means something as a whole, so it is kept as one item and never split into approved joins.
    """
    normalized_id = (db_id or DEFAULT_DB_ID).strip()
    try:
        raw = get_raw_column_hints(normalized_id).get("policy_composite_joins") or []
    except Exception:  # noqa: BLE001
        return []
    if not isinstance(raw, list):
        return []
    groups: list[dict[str, Any]] = []
    for row in raw:
        if not isinstance(row, dict) or str(row.get("confidence", "")).upper() != "CONFIRMED":
            continue
        from_table = _bare_table_name(str(row.get("from_table") or ""))
        to_table = _bare_table_name(str(row.get("to_table") or ""))
        from_cols = [str(c).strip().lower() for c in (row.get("from_columns") or []) if str(c).strip()]
        to_cols = [str(c).strip().lower() for c in (row.get("to_columns") or []) if str(c).strip()]
        if not (from_table and to_table) or from_table == to_table or len(from_cols) < 2 or len(from_cols) != len(to_cols):
            continue
        groups.append({
            "from_table": from_table,
            "to_table": to_table,
            "pairs": tuple(zip(from_cols, to_cols, strict=True)),
            "evidence": str(row.get("evidence") or ""),
            "query_hint": str(row.get("query_hint") or ""),
        })
    return groups


def merge_approved_relationships(base: Iterable[dict[str, Any]] | None, db_id: str = DEFAULT_DB_ID) -> list[dict[str, Any]]:
    """Merge ``base`` approved edges with explicitly ``CONFIRMED`` policy joins (in-memory only).

    A ``CONFIRMED`` composite policy join adds one edge per column pair, each carrying ``composite_pairs`` (every pair of the
    key) so a reader can tell that the pairs belong together. An edge that is already approved is kept, with the same marker.
    """
    normalized_id = (db_id or DEFAULT_DB_ID).strip()
    merged = list(base or ())
    policy_edges = get_confirmed_policy_joins(normalized_id)
    composite = get_confirmed_policy_composite_joins(normalized_id)
    if not policy_edges and not composite:
        return merged
    seen: dict[tuple[tuple[str, str], tuple[str, str]], int] = {}
    for index, rel in enumerate(merged):
        if not isinstance(rel, dict):
            continue
        ft = _bare_table_name(rel.get("from_table") or "")
        fc = str(rel.get("from_column") or "").strip().lower()
        tt = _bare_table_name(rel.get("to_table") or "")
        tc = str(rel.get("to_column") or "").strip().lower()
        if ft and fc and tt and tc:
            left, right = (ft, fc), (tt, tc)
            seen.setdefault((left, right) if left <= right else (right, left), index)
    for edge in policy_edges:
        left = (edge["from_table"], edge["from_column"])
        right = (edge["to_table"], edge["to_column"])
        pair_key = (left, right) if left <= right else (right, left)
        if pair_key not in seen:
            seen[pair_key] = len(merged)
            merged.append(edge)
    for group in composite:
        pairs = [[fc, tc] for fc, tc in group["pairs"]]
        for fc, tc in group["pairs"]:
            left, right = (group["from_table"], fc), (group["to_table"], tc)
            pair_key = (left, right) if left <= right else (right, left)
            position = seen.get(pair_key)
            if position is None:
                seen[pair_key] = len(merged)
                merged.append({
                    "from_table": group["from_table"],
                    "from_column": fc,
                    "to_table": group["to_table"],
                    "to_column": tc,
                    "confidence": "CONFIRMED",
                    "source": "policy_confirmed_join_paths",
                    "policy_source": "policy_confirmed_composite_join_paths",
                    "evidence": group["evidence"],
                    "query_hint": group["query_hint"],
                    "composite_pairs": pairs,
                })
            elif isinstance(merged[position], dict) and "composite_pairs" not in merged[position]:
                merged[position] = {**merged[position], "composite_pairs": pairs}  # a copy: the cached base rows stay untouched
    return merged


def get_approved_relationships(db_id: str = DEFAULT_DB_ID) -> list[dict[str, Any]]:
    """Return ``relationships.json`` edges plus explicitly ``CONFIRMED`` policy joins (in-memory only)."""
    normalized_id = (db_id or DEFAULT_DB_ID).strip()
    return merge_approved_relationships(get_raw_relationships(normalized_id), normalized_id)


def clear_raw_relationships_cache(db_id: str | None = None) -> None:
    if db_id is None:
        _RAW_RELATIONSHIPS_CACHE.clear()
    else:
        _RAW_RELATIONSHIPS_CACHE.pop((db_id or DEFAULT_DB_ID).strip(), None)


get_raw_relationships.cache_clear = clear_raw_relationships_cache  # type: ignore[attr-defined]


def load_relationships(db_id: str = DEFAULT_DB_ID) -> str:
    """Load the inferred join map from disk, cached per database."""
    normalized_id = (db_id or DEFAULT_DB_ID).strip()
    if normalized_id not in _LOAD_RELATIONSHIPS_CACHE:
        rels = get_raw_relationships(normalized_id)
        if not rels:
            _LOAD_RELATIONSHIPS_CACHE[normalized_id] = ""
        else:
            grouped: dict[str, list[str]] = {}
            for r in rels:
                frm, fcol = r.get("from_table"), r.get("from_column")
                to, tcol = r.get("to_table"), r.get("to_column")
                if not all((frm, fcol, to, tcol)):
                    continue
                grouped.setdefault(frm, []).append(f"{fcol}->{to}.{tcol}")
            _LOAD_RELATIONSHIPS_CACHE[normalized_id] = "\n".join(
                f"- {table}: {', '.join(edges)}" for table, edges in sorted(grouped.items())
            )
    return _LOAD_RELATIONSHIPS_CACHE[normalized_id]


def clear_relationships_cache(db_id: str | None = None) -> None:
    if db_id is None:
        _LOAD_RELATIONSHIPS_CACHE.clear()
    else:
        _LOAD_RELATIONSHIPS_CACHE.pop((db_id or DEFAULT_DB_ID).strip(), None)


load_relationships.cache_clear = clear_relationships_cache  # type: ignore[attr-defined]


def load_glossary(db_id: str = DEFAULT_DB_ID) -> str:
    """Load SQL glossary from disk, cached per database."""
    normalized_id = (db_id or DEFAULT_DB_ID).strip()
    if normalized_id not in _LOAD_GLOSSARY_CACHE:
        try:
            path = get_knowledge_path("glossary", db_id=normalized_id)
            groups = json.loads(path.read_text(encoding="utf-8"))
            if not isinstance(groups, dict) or not groups:
                _LOAD_GLOSSARY_CACHE[normalized_id] = ""
            else:
                lines: list[str] = []
                for concept, syns in groups.items():
                    if isinstance(syns, str):
                        synonym_text = syns
                    elif isinstance(syns, list):
                        synonym_text = ", ".join(str(item) for item in syns if str(item).strip())
                    else:
                        synonym_text = str(syns)

                    synonym_text = synonym_text.strip()
                    if synonym_text:
                        lines.append(f"- {concept}: {synonym_text}")
                _LOAD_GLOSSARY_CACHE[normalized_id] = "\n".join(lines)
        except Exception:  # noqa: BLE001
            _LOAD_GLOSSARY_CACHE[normalized_id] = ""
    return _LOAD_GLOSSARY_CACHE[normalized_id]


def clear_glossary_cache(db_id: str | None = None) -> None:
    if db_id is None:
        _LOAD_GLOSSARY_CACHE.clear()
    else:
        _LOAD_GLOSSARY_CACHE.pop((db_id or DEFAULT_DB_ID).strip(), None)


load_glossary.cache_clear = clear_glossary_cache  # type: ignore[attr-defined]


def get_raw_column_glossary(db_id: str = DEFAULT_DB_ID) -> dict:
    """Load column-mapped glossary dict from disk, cached per database."""
    normalized_id = (db_id or DEFAULT_DB_ID).strip()
    if normalized_id not in _RAW_COLUMN_GLOSSARY_CACHE:
        try:
            path = get_knowledge_path("column_glossary", db_id=normalized_id)
            data = json.loads(path.read_text(encoding="utf-8"))
            if not isinstance(data, dict):
                _RAW_COLUMN_GLOSSARY_CACHE[normalized_id] = {}
            else:
                _RAW_COLUMN_GLOSSARY_CACHE[normalized_id] = data
        except Exception:  # noqa: BLE001
            _RAW_COLUMN_GLOSSARY_CACHE[normalized_id] = {}
    return _RAW_COLUMN_GLOSSARY_CACHE[normalized_id]


def clear_raw_column_glossary_cache(db_id: str | None = None) -> None:
    if db_id is None:
        _RAW_COLUMN_GLOSSARY_CACHE.clear()
    else:
        _RAW_COLUMN_GLOSSARY_CACHE.pop((db_id or DEFAULT_DB_ID).strip(), None)


get_raw_column_glossary.cache_clear = clear_raw_column_glossary_cache  # type: ignore[attr-defined]


def get_raw_behavioral_atlas(db_id: str = DEFAULT_DB_ID) -> dict[str, Any]:
    """Load behavioral schema atlas dict from disk, cached per database."""
    norm_id = (db_id or DEFAULT_DB_ID).strip()
    if norm_id in _BEHAVIORAL_ATLAS_CACHE:
        return _BEHAVIORAL_ATLAS_CACHE[norm_id]
    try:
        atlas_path = get_knowledge_path("behavioral_atlas", db_id=norm_id)
        if atlas_path.exists():
            with open(atlas_path, "r", encoding="utf-8") as f:
                _BEHAVIORAL_ATLAS_CACHE[norm_id] = json.load(f)
        else:
            _BEHAVIORAL_ATLAS_CACHE[norm_id] = {}
    except Exception:  # noqa: BLE001
        _BEHAVIORAL_ATLAS_CACHE[norm_id] = {}
    return _BEHAVIORAL_ATLAS_CACHE[norm_id]


def clear_behavioral_atlas_cache(db_id: str | None = None) -> None:
    if db_id is None:
        _BEHAVIORAL_ATLAS_CACHE.clear()
    else:
        _BEHAVIORAL_ATLAS_CACHE.pop(db_id, None)


get_raw_behavioral_atlas.cache_clear = clear_behavioral_atlas_cache  # type: ignore[attr-defined]


def get_raw_column_hints(db_id: str = DEFAULT_DB_ID) -> dict[str, Any]:
    """Load generated column hints and static local policy mappings, cached per database."""
    normalized_id = (db_id or DEFAULT_DB_ID).strip()
    if normalized_id not in _RAW_COLUMN_HINTS_CACHE:
        try:
            path = get_knowledge_path("column_hints", db_id=normalized_id)
            data = json.loads(path.read_text(encoding="utf-8"))
            _RAW_COLUMN_HINTS_CACHE[normalized_id] = data if isinstance(data, dict) else {}
        except Exception:  # noqa: BLE001 - optional prompt guidance must never block SQL generation
            _RAW_COLUMN_HINTS_CACHE[normalized_id] = {}
    return _RAW_COLUMN_HINTS_CACHE[normalized_id]


def clear_raw_column_hints_cache(db_id: str | None = None) -> None:
    if db_id is None:
        _RAW_COLUMN_HINTS_CACHE.clear()
    else:
        _RAW_COLUMN_HINTS_CACHE.pop((db_id or DEFAULT_DB_ID).strip(), None)


get_raw_column_hints.cache_clear = clear_raw_column_hints_cache  # type: ignore[attr-defined]


def clear_prompt_caches(db_id: str | None = None) -> None:
    """Clear all prompt-related knowledge caches for db_id or globally."""
    clear_raw_relationships_cache(db_id)
    clear_relationships_cache(db_id)
    clear_glossary_cache(db_id)
    clear_raw_column_glossary_cache(db_id)
    clear_behavioral_atlas_cache(db_id)
    clear_raw_column_hints_cache(db_id)


# ---------------------------------------------------------------------------
# Glossary Stemming & Matching
# ---------------------------------------------------------------------------

GLOSSARY_STOP_WORDS = frozenset({
    "a", "an", "the", "is", "are", "was", "were", "of", "for", "in", "on", "at",
    "to", "by", "with", "and", "or", "our", "my", "your", "who", "what", "which",
    "show", "get", "list", "how", "much", "many", "this", "that", "from", "tell",
})


def stem_word(w: str) -> str:
    w = w.lower()
    if w.endswith("ies") and len(w) > 4:
        return w[:-3] + "y"
    if w.endswith("es") and len(w) > 3 and not w.endswith("tes"):
        return w[:-2]
    if w.endswith("s") and not w.endswith("ss") and len(w) > 3:
        return w[:-1]
    return w


def matches_glossary_candidate(candidate: str, query_lower: str, query_words: set[str], query_stems: set[str]) -> bool:
    cand_lower = candidate.lower().replace("_", " ").strip()
    if not cand_lower:
        return False
    # 1. Exact phrase with word boundaries & optional plural (e.g. "buyer/buyers", "estimate/estimates")
    if re.search(r"\b" + re.escape(cand_lower) + r"(?:s|es|ies)?\b", query_lower):
        return True
    # 2. Check stemmed candidate against query stems
    cand_words = [w for w in re.findall(r"\w+", cand_lower) if w not in GLOSSARY_STOP_WORDS]
    if not cand_words:
        return False
    if len(cand_words) == 1:
        w = cand_words[0]
        if w in query_words or stem_word(w) in query_stems:
            return True
    else:
        # Multi-word candidate: all significant stems must match
        cand_stems = {stem_word(w) for w in cand_words}
        if cand_stems.issubset(query_stems):
            return True
    return False


def build_column_glossary_for_query(query: str, db_id: str = DEFAULT_DB_ID) -> str:
    """Filter the glossary to only include terms/synonyms relevant to the query to save tokens."""
    data = get_raw_column_glossary(db_id)
    if not data:
        return ""

    query_lower = query.lower()
    raw_words = set(re.findall(r"\w+", query_lower)) - GLOSSARY_STOP_WORDS
    query_stems = {stem_word(w) for w in raw_words}

    lines: list[str] = []
    for term, details in data.items():
        if not isinstance(details, dict) or details.get("safe_for_prompt") is False:
            continue  # an entry marked not safe for prompts (the mapping is not trustworthy enough) is never shown or used to route
        candidates = [term] + details.get("synonyms", [])
        if any(matches_glossary_candidate(c, query_lower, raw_words, query_stems) for c in candidates if isinstance(c, str)):
            maps_to = details.get("maps_to")
            if maps_to:
                note = details.get("note", "")
                note_str = f" ({note})" if note else ""
                lines.append(f'- "{term}" → {maps_to}{note_str}')
                if len(lines) >= 15:
                    break

    return "\n".join(lines)


def _with_learned_terms(column_glossary: str, query: str, db_id: str) -> str:
    """Append phrases users confirmed repeatedly (Phase 14) AFTER the curated/generated entries. Off unless ``auto_learning_apply``.

    Only the prompt text changes: table retrieval still uses ``build_column_glossary_for_query`` alone. Any problem returns the
    glossary exactly as it was.
    """
    try:
        from src.utils.feature_flags import is_db_feature_enabled

        if not is_db_feature_enabled("auto_learning_apply", db_id):
            return column_glossary
        from src.sql.learning.term_pairs import learned_glossary_lines

        extra = learned_glossary_lines(query, column_glossary, db_id)
    except Exception:  # noqa: BLE001 - an optional hint must never break prompt building
        return column_glossary
    if not extra:
        return column_glossary
    return "\n".join([column_glossary, *extra]) if column_glossary else "\n".join(extra)


def build_behavioral_atlas_for_query(schema_tables: set[str], query: str, db_id: str = DEFAULT_DB_ID) -> str:
    """Extract dynamically filtered behavioral rules and formulas for active tables."""
    atlas_data = get_raw_behavioral_atlas(db_id)
    if not atlas_data or "tables" not in atlas_data:
        return ""

    tables = atlas_data["tables"]
    lines: list[str] = []

    soft_intent = detect_soft_delete_intent(query)

    # Cap to at most 4 active tables to strictly avoid LLM payload/TPM limits (under 8000 TPM)
    active_tables = sorted(schema_tables)[:4]

    for t_name in active_tables:
        if t_name not in tables:
            continue
        t_data = tables[t_name]
        lines.append(f"### Table `{t_name}`: {t_data.get('table_meaning', '')}")
        for r in t_data.get("table_behavioral_rules", [])[:2]:
            if "deleted_at" in r.lower():
                if soft_intent == "DELETED_ONLY":
                    r = re.sub(r"alias\.deleted_at\s+IS\s+NULL", f"{t_name}.deleted_at IS NOT NULL", r, flags=re.IGNORECASE)
                    r = re.sub(r"\bdeleted_at\s+IS\s+NULL\b", "deleted_at IS NOT NULL", r, flags=re.IGNORECASE)
                    r = re.sub(r"exclude soft-deleted", "include only soft-deleted", r, flags=re.IGNORECASE)
                    r += " (OVERRIDE: User explicitly requested DELETED records; use IS NOT NULL)"
                elif soft_intent == "INCLUDE_ARCHIVED":
                    r = f"Omit `{t_name}.deleted_at` filter to return all records (both active and deleted/historical)."
            lines.append(f"  - Rule: {r}")
        for w in t_data.get("join_warnings", [])[:1]:
            lines.append(f"  - ⚠️ Warning: {w}")

        # List columns with rules or formulas (max 4 per table)
        col_count = 0
        for c_name, c_data in t_data.get("columns", {}).items():
            c_rules = list(c_data.get("behavioral_rules", []))
            formula = c_data.get("aggregation_formula")
            c_warns = c_data.get("join_warnings", [])
            if c_name == "deleted_at":
                if soft_intent == "DELETED_ONLY":
                    c_rules = ["Filter WHERE deleted_at IS NOT NULL when targeting deleted records."]
                elif soft_intent == "INCLUDE_ARCHIVED":
                    c_rules = ["Omit deleted_at filter to return both active and historical/deleted records."]
            if c_rules or formula or c_warns:
                parts = []
                if c_rules:
                    parts.append(" | ".join(c_rules[:2]))
                if c_warns:
                    parts.append("⚠️ " + " | ".join(c_warns[:1]))
                if formula:
                    parts.append(f"Formula: `{formula}`")
                lines.append(f"  - `{t_name}.{c_name}` ({c_data.get('type', 'VARCHAR')}): {'; '.join(parts)}")
                col_count += 1
                if col_count >= 4:
                    break
        lines.append("")

    return "\n".join(lines)


def get_scoped_readability_rules(query: str, schema_tables: list[str], db_id: str = DEFAULT_DB_ID) -> str:
    """Dynamically scope readability rules to only those relevant to the query & schema tables,
    reducing SQL prompt tokens by 60% while preserving all critical schema nuances.
    """
    q = query.lower()
    tables = {t.lower() for t in schema_tables}
    # A non-ERP database in apply mode must not be steered by the ERP rulebook below through everyday words ("order",
    # "number", "latest", "report"): there its rules need their tables, not just a keyword. Everyone else: unchanged.
    trim = _trim_erp_rules(db_id)

    def has_kw(words: list[str]) -> bool:
        return not trim and any(k in q for k in words)

    soft_intent = detect_soft_delete_intent(query)
    if soft_intent == "DELETED_ONLY":
        soft_delete_rule = (
            "- Mandatory Soft-Delete Rule (EXPLICIT DELETED QUERY): The user explicitly requests DELETED/INACTIVE records. "
            "Filter for deleted records following the exact table-specific conditions specified below. "
            "This strictly overrides standard active-only filtering."
        )
    elif soft_intent == "INCLUDE_ARCHIVED":
        soft_delete_rule = (
            "- Mandatory Soft-Delete Rule (AUDIT / HISTORY QUERY): The user is querying audit history, past records, or archived data. "
            "Return ALL records (both active and deleted) without soft-delete exclusion filters."
        )
    else:
        soft_delete_rule = (
            "- Mandatory Soft-Delete Rule: Apply a soft-delete condition only when this prompt supplies an exact "
            "table-specific soft-delete column and condition. Do not infer that active, status, enabled, or similar columns "
            "mean deleted records. Use such a column only when the user explicitly asks for that status. "
            "For every queried table that does have an exact soft-delete column and condition in this prompt "
            "(e.g. `is_deleted = 0`, `deleted_at IS NULL`, or flag condition), that filter is STRICTLY REQUIRED for operational "
            "queries and must never be omitted."
        )

    rules: list[str] = [
        "Core SQL Generation & Schema Mapping Protocol:",
        "- Primary Key & Column Projection: For non-aggregate record queries, ALWAYS include the primary key column (e.g. table.id AS id) as the first selected column to serve as an anchor reference point, unless explicitly excluded by the user. Do not alias it confusingly (use alias.id AS id, not alias.id AS something_id unless requested). Follow the ID with only the specific columns or metrics asked by the user. Never bloat results with unsolicited columns (e.g. status, created_at, deleted_at).",
        "- Deduplication (DISTINCT): When looking up entity names, machine names, warehouses, or customer/vendor names from transactional or production tables (e.g. 'which machines produce product X', 'machines for product Y'), ALWAYS use SELECT DISTINCT (e.g. SELECT DISTINCT m.machine_name) or GROUP BY so that all unique entities appear within the row limit instead of repeating the same entity multiple times.",
        "- SELECT read-only queries only. Never return raw ID columns without their human-readable name (use AS descriptive_alias).",
        soft_delete_rule,
        "- Status flags: party.status, product.status, category.status use 'Y'/'N'. Stock booked='B', dispatched='D'.",
        "- Fuzzy LIKE Filtering: Always filter descriptive text columns (categories, products, colors, names) using `LIKE '%<term>%'` rather than strict `=`. For categories with spelling variations like 'CHANGABLE PACK', match `c.category_name LIKE '%CHANG%PACK%'` (the database category is 'CHANGEABLE PACK').",
        "- Temporal Scope & Financial Year Filtering: ONLY add `financial_year.current_year = 'Y'` if the user query contains explicit temporal markers such as 'current', 'this year', 'latest', 'active', or 'ongoing'. If the query asks for 'total', 'all', 'history', or implies a cumulative sum without a time qualifier (e.g. 'quantity adjusted', 'total sales', 'overall quantity'), DO NOT filter by current_year. Sum across all available years. When the user DOES explicitly request the current financial year, NEVER filter using `YEAR(date) = YEAR(CURDATE())`; ALWAYS join `financial_year fy ON t.financial_id = fy.id` (or `WHERE t.financial_id = (SELECT id FROM financial_year WHERE current_year = 'Y')`) with `fy.current_year = 'Y'`.",
    ]

    if trim:
        rules = _trim_unconditional_erp_rules(rules, tables)

    # Machine & Product Production
    if (
        "machine" in tables
        or "production" in tables
        or "actual_production" in tables
        or has_kw(["machine", "produce", "production", "batch", "apq", "ppq"])
    ):
        rules.append(
            "- Production Quantity & Batches: In the `production` table, the primary production/batch quantity is stored in `production.qty`. "
            "When asked for the production quantity, batch quantity, or quantity produced for a batch or product, ALWAYS select `production.qty AS production_quantity` (or `SUM(prd.qty)`). "
            "NEVER select `actual_production.apq` as the default production quantity, because `actual_production.apq` is unpopulated or 0 for many batches (which causes queries to return 0), while `production.qty` contains the true quantity. "
            "Only query `actual_production.apq` if the user explicitly asks for 'actual production quantity' or 'APQ' compared to planned targets."
        )
        rules.append(
            "- Machine & Product Production: Product names/codes (e.g. 'CAP03', 'CHP06070110-INNER') are stored in `product.product_name` (NEVER in `production.batch_no` or `stock.batch_no`). "
            "To find which machine was used to create or produce a product, ALWAYS join: `production prd JOIN product p ON prd.product_id = p.id JOIN machine m ON prd.machine_id = m.id WHERE p.product_name LIKE '%<product_name>%' AND prd.deleted_at IS NULL AND m.deleted_at IS NULL`. Return `SELECT DISTINCT m.machine_name`."
        )
    if has_kw(["invoice", "gt/", "pi_no", "pi number", "purchase invoice"]):
        if soft_intent == "DELETED_ONLY":
            rules.append(
                "- Invoices & Purchase Invoices (PI) [DELETED RECORDS]: Purchase invoice numbers are stored in `purchase.pi_no` (and invoices in `stock` where `stock_type = 'PI'`). "
                "For DELETED invoices, query `purchase pur JOIN party p ON pur.party_id = p.id WHERE pur.deleted_at IS NOT NULL AND p.deleted_at IS NULL` (or `stock s JOIN party p ON s.party_id = p.id WHERE s.stock_type = 'PI' AND s.deleted_at IS NOT NULL AND p.deleted_at IS NULL`). "
                "DO NOT filter `pur.deleted_at IS NULL` or `s.deleted_at IS NULL`!"
            )
        elif soft_intent == "INCLUDE_ARCHIVED":
            rules.append(
                "- Invoices & Purchase Invoices (PI) [HISTORY/AUDIT]: Query `purchase pur JOIN party p ON pur.party_id = p.id` (or `stock s JOIN party p ON s.party_id = p.id WHERE s.stock_type = 'PI'`) without `deleted_at IS NULL` on invoice tables to include all historical records."
            )
        else:
            rules.append(
                "- Invoices & Purchase Invoices (PI): Purchase invoice numbers (e.g. 'GT/0091', 'PI-...') are stored in the `purchase` table with column `purchase.pi_no`. "
                "To find the party or details for an invoice like 'GT/0091', ALWAYS query: `purchase pur JOIN party p ON pur.party_id = p.id WHERE pur.pi_no LIKE '%<invoice_no>%' AND pur.deleted_at IS NULL AND p.deleted_at IS NULL`. Return `p.party_name AS customer_or_supplier_name`."
            )

    # Product Units of Measure
    if "unit" in tables or has_kw(["unit", "uom", "measurement"]):
        rules.append(
            "- Product Units of Measure: The unit table contains unit definitions ('Pcs', 'Kg', 'Nos', etc.) and NEVER contains product names. "
            "To find the unit for a product (e.g. 'CAP03'), ALWAYS query: `product p JOIN unit u ON p.unit_id = u.id WHERE p.product_name LIKE '%<product>%' AND p.deleted_at IS NULL AND u.deleted_at IS NULL`. "
            "Return `p.product_name` and `u.unit_name AS unit_of_measure`. Never search `unit.unit_name` for product names."
        )

    # Product Color Linkage
    if "product_color" in tables or has_kw(["color", "colour"]):
        rules.append(
            "- Product Color Linkage: In `production`, `actual_production`, `stock`, and `sales_order_products`, the `product_color_id` column links directly to `product_color.id` (table `product_color`, column `product_color.color`) — NOT to the `color` table! "
            "ALWAYS join `product_color pc ON prd.product_color_id = pc.id` and select `pc.color AS color`. NEVER join with the `color` table; `color` is a separate master list whose IDs do not match `product_color_id`, which causes completely wrong colors to be returned."
        )

    # Product Type vs Category
    if ("product_type" in tables or "category" in tables) and has_kw(["type", "category", "raw material", "finished good", "carton"]):
        rules.append(
            "- Product Type vs Category: There are two places with product type: (1) `category.product_type` stores enum `'RM'` (Raw Material). "
            "(2) `product_type.product_type` stores text `'Raw Material'` (id=1) and `'Finished Goods'` (id=2). When querying products by category (e.g. 'Carton') and product type ('Raw Material'), ALWAYS include BOTH filters: `product p JOIN category c ON p.category_id = c.id WHERE c.category_name LIKE '%Carton%' AND (c.product_type = 'RM' OR p.product_type_id = 1)`. Never omit the category filter, and never compare `category.product_type = 'Raw Material'` directly (use `'RM'`)."
        )

    # Warehouse & Packaging
    if "packagings" in tables or "warehouse" in tables or has_kw(["warehouse", "carton", "bin", "rack", "stored", "storage", "location"]):
        rules.append(
            "- Warehouse & Packaging: Warehouse Identification, Carton Count vs Carton Quantity:\n"
            "  (1) Warehouse Identification: Warehouse codes (e.g. 'pm2bzd19') and warehouse names/numbers (e.g. '110') are stored in the `warehouse` table: `warehouse.warehouse_code` and `warehouse.location_name`. When matching a warehouse, ALWAYS join `warehouse w ON pk.warehouse_id = w.id` and filter `(w.warehouse_code = '<code_or_name>' OR w.location_name = '<code_or_name>')`. NEVER search `packagings.location_code` for warehouse codes (`packagings.location_code` only stores internal bin/rack shelf codes).\n"
            "  (2) Carton Count vs Carton Quantity: In the `packagings` table, each row represents ONE physical carton box. `COUNT(pk.id)` or `COUNT(*)` returns the number of carton boxes (e.g. 412 cartons). `pk.qty` stores the number of product units inside each carton. Therefore, when asked for 'carton quantity', 'total carton quantity', 'quantity in cartons', or 'stock quantity in warehouse', ALWAYS use `SUM(pk.qty) AS total_carton_quantity` (e.g. 152,354 units), NEVER `COUNT(*)`! You may return both: `COUNT(pk.id) AS total_cartons, SUM(pk.qty) AS total_carton_quantity`.\n"
            "  (3) Product Storage Locations: To find where a product is stored or what warehouse/bin it is in, join `packagings pk JOIN warehouse w ON pk.warehouse_id = w.id JOIN product p ON pk.product_id = p.id WHERE p.product_name LIKE '%<term>%'`. Return `p.product_name`, `w.warehouse_code`, `w.location_name AS warehouse_location`, `pk.location_code AS bin_location`, `pk.carton_no`, `pk.qty AS carton_qty`."
        )

    # Stock Adjustments
    if "stock_adjustment" in tables or has_kw(["adjustment", "adjust", "stock-out", "stock out", "stockout", "stock-in", "stock in", "stockin"]):
        rules.append(
            "- Stock Adjustments (StockOut vs StockIn): All inventory stock adjustments (stock-in additions, stock-out write-offs, physical count adjustments) are stored in the dedicated `stock_adjustment` table:\n"
            "  (1) Table Selection: ALWAYS use `stock_adjustment` when asked about stock adjustments, stock-out, stock-in, or adjusted quantity. NEVER use `stock` (which is for purchase inward and sales dispatches) and NEVER use `product_packaging_detail` (which is a packaging BOM master table).\n"
            "  (2) Transaction Type Enum: `stock_adjustment.transaction_type` has ONLY TWO exact enum values: `'StockOut'` (stock reduction / outward adjustment) and `'StockIn'` (stock addition / inward adjustment). NEVER use `'OUT'`, `'IN'`, `'Stock-Out'`, `'STOCK_OUT'`, or lowercase strings. For stock-out queries, filter `sa.transaction_type = 'StockOut'`. For stock-in queries, filter `sa.transaction_type = 'StockIn'`.\n"
            "  (3) Columns & Direct Foreign Keys: Adjustment Date `sa.stock_adjustment_date`, Adjusted Quantity `sa.qty` (or `SUM(sa.qty) AS total_adjusted_quantity`), Category Link `JOIN category c ON sa.category_id = c.id`, Product Link `JOIN product p ON sa.product_id = p.id`, Color Link `JOIN product_color pc ON sa.product_color_id = pc.id`.\n"
            "  (4) All-Time vs Current Year: For 'quantity adjusted' or 'total adjusted quantity' without an explicit year qualifier, DO NOT join financial_year and DO NOT filter current_year = 'Y'! Sum across all records: `SELECT SUM(sa.qty) AS total_adjusted_quantity FROM stock_adjustment sa JOIN product p ON sa.product_id = p.id WHERE sa.deleted_at IS NULL AND p.deleted_at IS NULL AND p.product_name LIKE '%<product>%'`."
        )

    # Delivery Challan & Pending Sales Orders
    if "delivery_challan" in tables or "delivery_challan_products" in tables or has_kw(["challan", "delivery", "dc", "dc_no", "shipment", "transporter", "lr"]):
        rules.append(
            "- Delivery Challan (DC) vs Invoice & Due Date: A Delivery Challan (DC) and an Invoice are completely separate documents! Actual DC numbers and dates are stored in the `delivery_challan` table: `dc.dc_no` (DC number) and `dc.dc_date` (DC date). Logistics columns: `dc.transport_name` (carrier name) and `dc.lr_number` (Lorry Receipt / LR number — NOT `lr_no`). The customer/party is linked directly via `delivery_challan.party_id = party.id`. NEVER search for DC numbers in `stock.invoice_no` or `stock`! IMPORTANT: `delivery_challan` has NO due date column; the order due date is stored in `sales_order.so_due_date`. When a query asks for the due date of a DC, you MUST join `sales_order`: `LEFT JOIN sales_order so ON dc.sales_order_id = so.id` and select `so.so_due_date AS due_date`."
        )
        rules.append(
            "- Delivery Challan & Pending Sales Orders: To find Sales Orders with pending/undelivered quantity for delivery challan creation, query: "
            "SELECT so.sales_order_no AS sales_order_number, so.sales_order_date AS order_date, p.party_name AS customer_name, pr.product_name AS product_name, sop.qty AS ordered_quantity, COALESCE(SUM(dcp.qty), 0) AS delivered_quantity, (sop.qty - COALESCE(SUM(dcp.qty), 0)) AS pending_quantity FROM sales_order so JOIN sales_order_products sop ON so.id = sop.sales_order_id JOIN party p ON so.party_id = p.id JOIN product pr ON sop.product_id = pr.id LEFT JOIN delivery_challan dc ON so.id = dc.sales_order_id AND dc.deleted_at IS NULL LEFT JOIN delivery_challan_products dcp ON dc.id = dcp.dc_id AND dcp.product_id = sop.product_id AND dcp.deleted_at IS NULL WHERE so.deleted_at IS NULL AND sop.deleted_at IS NULL AND p.deleted_at IS NULL AND pr.deleted_at IS NULL AND p.status = 'Y' GROUP BY so.sales_order_no, so.sales_order_date, p.party_name, pr.product_name, sop.qty HAVING pending_quantity > 0 ORDER BY so.sales_order_no, pr.product_name;"
        )

    # Sales Order & PO
    if "sales_order" in tables or "purchase" in tables or has_kw(["sales_order", "order", "party_po_no", "po", "due date"]):
        rules.append(
            "- Customer PO vs Supplier PO vs Proforma PO: PO numbers exist in 3 distinct places: (1) Customer/Party PO: `sales_order.party_po_no` (and `sales_order.party_po_date`). For questions asking for 'party's PO number', 'customer PO', or 'PO number for sales order/party', ALWAYS query `sales_order so JOIN party p ON so.party_id = p.id`. (2) Proforma PO: `proforma.po_no` (only for proforma invoice questions). (3) Supplier/Vendor PO: `purchase.ref_po_no` (only for supplier inward purchase orders). NEVER use `purchase.ref_po_no` for customer/party PO requests."
        )
        rules.append(
            "- Blocked Cartons: In `stock`, `party_id` is NULL. Join party through `sales_order`: `stock s JOIN sales_order so ON s.so_id = so.id JOIN party p ON so.party_id = p.id WHERE s.status = 'B'`."
        )

    # Invoices vs Proforma
    if "stock" in tables or "proforma" in tables or has_kw(["invoice", "invoices", "invoice_no", "proforma", "pi"]):
        if soft_intent == "DELETED_ONLY":
            rules.append(
                "- Invoices vs Proforma [DELETED RECORDS]: Actual invoice details are stored in the `stock` table where `stock.stock_type = 'PI'`, or in `purchase` for purchase invoices. "
                "For questions asking about DELETED invoices: (1) Query `stock s JOIN party p ON s.party_id = p.id WHERE s.stock_type = 'PI' AND s.deleted_at IS NOT NULL AND p.deleted_at IS NULL` (or from `purchase pur JOIN party p ON pur.party_id = p.id WHERE pur.deleted_at IS NOT NULL AND p.deleted_at IS NULL`). "
                "(2) DO NOT add `deleted_at IS NULL` on the invoice table; use `deleted_at IS NOT NULL`!"
            )
        elif soft_intent == "INCLUDE_ARCHIVED":
            rules.append(
                "- Invoices vs Proforma [HISTORY/AUDIT]: Actual invoice details are in `stock` (where `stock_type = 'PI'`) or `purchase`. "
                "For history/audit queries, omit `deleted_at IS NULL` on invoice tables to include all historical records."
            )
        else:
            rules.append(
                "- Invoices vs Proforma: Actual invoice details (numbers, dates, parties) are stored in the `stock` table where `stock.stock_type = 'PI'`, NOT in the `proforma` table! For questions asking about invoices, invoice lists, or invoice counts: (1) Query `stock s JOIN party p ON s.party_id = p.id WHERE s.stock_type = 'PI' AND s.deleted_at IS NULL AND p.deleted_at IS NULL`. (2) When `stock_type = 'PI'`, `s.party_id` connects DIRECTLY to `party.id` (do NOT route through sales_order). (3) Always filter `s.stock_type = 'PI'`. (4) Calculate invoice count as `COUNT(DISTINCT s.invoice_no)`. Only query `proforma` table if user explicitly specifies 'proforma'."
            )

    # Party & Leads
    if "party" in tables or "lead" in tables or has_kw(["party", "customer", "supplier", "vendor", "contact", "lead", "inquiry"]):
        rules.append(
            "- In party table, customer/supplier name is `party.party_name` (NEVER party.name). Contact persons are `party.contact_person1`.\n"
            "- In lead table, search `(lead.contact_name LIKE '%<name>%' OR lead.company_name LIKE '%<name>%')`.\n"
            "- Unified Contact Search: For generic contact info without 'lead'/'customer', UNION ALL across party and lead."
        )

    # Document Number Uniqueness Across Financial Years
    if any(t in tables for t in ["delivery_challan", "sales_order", "purchase", "proforma", "production"]) or has_kw(["dc_no", "so_no", "order_no", "number", "latest"]):
        rules.append(
            "- Document Number Uniqueness Across Financial Years (DC, Sales Order, PO, etc.): Document numbers (`dc_no`, `sales_order_no`, `purchase_no`, `proforma_no`, `production_no`) are NOT globally unique; they repeat across different financial years! "
            "If a financial year is specified, join `financial_year fy ON t.financial_id = fy.id`. If NO financial year is specified for a SINGLE DOCUMENT LOOKUP: the user intends the LATEST record! Sort by date DESC with `LIMIT 1` and include `fy.fyear AS financial_year` in SELECT. Do NOT apply LIMIT 1 or current_year filtering to cumulative/aggregate queries."
        )

    # Multi-domain Report
    if has_kw(["report", "summary", "combined", "ppq", "apq"]):
        rules.append(
            "- Combined Production, Stock & Sales Order Report: When queried for a multi-domain report (PPQ, APQ, Stock, Pending SOs) grouped by Category, Product, Color, use CTE subqueries aggregated per `(product_id, product_color_id)` before joining to `product p`."
        )

    if soft_intent == "DELETED_ONLY":
        rules.append(
            "- ⚠️ CRITICAL INTENT OVERRIDE: The user explicitly requested DELETED records. "
            "Use only each requested table's exact deleted-record condition from the soft-delete section; do not invent a marker column."
        )
    elif soft_intent == "INCLUDE_ARCHIVED":
        rules.append(
            "- ⚠️ CRITICAL INTENT OVERRIDE: The user explicitly requested AUDIT / HISTORY / ARCHIVED records. "
            "Do not apply a soft-delete exclusion condition. Allow all records (both live and deleted) to be returned."
        )

    return "\n".join(rules)


OUTPUT_READABILITY_RULES = """
Core SQL Generation & Schema Mapping Protocol:
- 4-Step Schema Resolution: Before writing any SQL, strictly resolve:
  1. Business Intent: What is the user asking for? (Identify exact business entities and metrics).
  2. Table Selection: Which table physically stores that data? (e.g. product definitions in `product`, machine definitions in `machine`, batch production quantities in `production`, actual invoices in `stock` where `stock_type = 'PI'`, delivery challans in `delivery_challan`, stock adjustments in `stock_adjustment` (NOT `stock` or `product_packaging_detail`), order due dates in `sales_order`, product colors in `product_color`, bin/carton storage locations in `packagings`, measurement units in `unit`, customer orders in `sales_order`).
  3. Column Resolution: Which specific column stores the value? (e.g. stock adjustment transaction type in `stock_adjustment.transaction_type` with exact values `'StockOut'` and `'StockIn'` (NEVER `'OUT'` or `'IN'`); adjusted quantity in `SUM(stock_adjustment.qty)`; warehouse code in `warehouse.warehouse_code`, NOT in `packagings.location_code`; total carton quantity in `SUM(packagings.qty)`, NOT `COUNT(*)`; order/delivery due date in `sales_order.so_due_date`; DC numbers in `delivery_challan.dc_no`, NOT in `stock.invoice_no`; product color in `product_color.color`, NOT in table `color`; production quantity in `production.qty`, NOT in `actual_production.apq`; product names/codes in `product.product_name`, not in `batch_no` or `unit_name`; storage codes in `packagings.location_code`, not `warehouse`; customer PO in `sales_order.party_po_no`, not `purchase.ref_po_no`).
  4. Relationship & Join Graph: How should the tables be joined? (Follow verified foreign keys directly: `stock_adjustment.category_id = category.id`; `stock_adjustment.product_id = product.id`; `stock_adjustment.product_color_id = product_color.id`; `packagings.warehouse_id = warehouse.id`; `delivery_challan.sales_order_id = sales_order.id` for due dates; `delivery_challan.party_id = party.id`; `production.product_color_id = product_color.id`; `production.product_id = product.id`; `production.machine_id = machine.id`; `stock.party_id = party.id` for invoices).
- SELECT read-only queries only.
- Primary Key & Column Projection: For non-aggregate record queries, ALWAYS include the primary key column (e.g. table.id AS id) as the first selected column to serve as an anchor reference point, unless explicitly excluded by the user. Do not alias it confusingly (use alias.id AS id, not alias.id AS something_id unless requested). Follow the ID with only the specific columns or metrics asked by the user. Never bloat results with unsolicited columns (e.g. status, created_at, deleted_at). Never return raw foreign key ID columns without their human-readable name (use AS descriptive_alias).
- Dynamic Soft-Delete Filtering: For standard operational queries, use only the exact table-specific soft-delete condition supplied below. If no condition is supplied for a table, do not invent a delete, active, status, enabled, or inactive filter. If the user explicitly mentions 'deleted', 'removed', or 'dropped', use only each table's exact deleted-record condition supplied below. If asking for 'history', 'audit', or 'archived', omit soft-delete exclusion conditions to return all records.
- Status flags: party.status, product.status, category.status use 'Y'/'N'. Stock booked='B', dispatched='D'.
- In party table, customer/supplier name is `party.party_name` (NEVER party.name). Contact persons are `party.contact_person1`.
- In lead table, search `(lead.contact_name LIKE '%<name>%' OR lead.company_name LIKE '%<name>%')`.
- Unified Contact Search: For generic contact info without 'lead'/'customer', UNION ALL across party and lead.
- Product Color Linkage: In `production`, `actual_production`, `stock`, and `sales_order_products`, the `product_color_id` column links directly to `product_color.id` (table `product_color`, column `product_color.color`) — NOT to the `color` table! ALWAYS join `product_color pc ON prd.product_color_id = pc.id` and select `pc.color AS color`. NEVER join with the `color` table; `color` is a separate master list whose IDs do not match `product_color_id`, which causes completely wrong colors to be returned.
- Blocked Cartons: In `stock`, `party_id` is NULL. Join party through `sales_order`: `stock s JOIN sales_order so ON s.so_id = so.id JOIN party p ON so.party_id = p.id WHERE s.status = 'B'`.
- Delivery Challan & Pending Sales Orders: To find Sales Orders with pending/undelivered quantity for delivery challan creation, query:
SELECT so.sales_order_no AS sales_order_number, so.sales_order_date AS order_date, p.party_name AS customer_name, pr.product_name AS product_name, sop.qty AS ordered_quantity, COALESCE(SUM(dcp.qty), 0) AS delivered_quantity, (sop.qty - COALESCE(SUM(dcp.qty), 0)) AS pending_quantity FROM sales_order so JOIN sales_order_products sop ON so.id = sop.sales_order_id JOIN party p ON so.party_id = p.id JOIN product pr ON sop.product_id = pr.id LEFT JOIN delivery_challan dc ON so.id = dc.sales_order_id AND dc.deleted_at IS NULL LEFT JOIN delivery_challan_products dcp ON dc.id = dcp.dc_id AND dcp.product_id = sop.product_id AND dcp.deleted_at IS NULL WHERE so.deleted_at IS NULL AND sop.deleted_at IS NULL AND p.deleted_at IS NULL AND pr.deleted_at IS NULL AND p.status = 'Y' GROUP BY so.sales_order_no, so.sales_order_date, p.party_name, pr.product_name, sop.qty HAVING pending_quantity > 0 ORDER BY so.sales_order_no, pr.product_name;
- Fuzzy LIKE Filtering: Always filter descriptive text columns (categories, products, colors, names) using `LIKE '%<term>%'` rather than strict `=`. For categories with spelling variations like 'CHANGABLE PACK', match `c.category_name LIKE '%CHANG%PACK%'` (the database category is 'CHANGEABLE PACK').
- Production Quantity & Batches: In the `production` table, the primary production/batch quantity is stored in `production.qty`. When asked for the production quantity, batch quantity, or quantity produced for a batch or product, ALWAYS select `production.qty AS production_quantity` (or `SUM(prd.qty)`). NEVER select `actual_production.apq` as the default production quantity, because `actual_production.apq` is unpopulated or 0 for many batches (which causes queries to return 0), while `production.qty` contains the true quantity. Only query `actual_production.apq` if the user explicitly asks for 'actual production quantity' or 'APQ' compared to planned targets.
- Machine & Product Production: Product names/codes (e.g. 'CAP03', 'CHP06070110-INNER') are stored in `product.product_name` (NEVER in `production.batch_no` or `stock.batch_no`). To find which machine was used to create or produce a product, ALWAYS join: `production prd JOIN product p ON prd.product_id = p.id JOIN machine m ON prd.machine_id = m.id WHERE p.product_name LIKE '%<product_name>%' AND prd.deleted_at IS NULL AND m.deleted_at IS NULL`. Return `m.machine_name`.
- Warehouse & Packaging: Warehouse Identification, Carton Count vs Carton Quantity:
  (1) Warehouse Identification: Warehouse codes (e.g. 'pm2bzd19') and warehouse names/numbers (e.g. '110') are stored in the `warehouse` table: `warehouse.warehouse_code` and `warehouse.location_name`. When matching a warehouse, ALWAYS join `warehouse w ON pk.warehouse_id = w.id` and filter `(w.warehouse_code = '<code_or_name>' OR w.location_name = '<code_or_name>')`. NEVER search `packagings.location_code` for warehouse codes (`packagings.location_code` only stores internal bin/rack shelf codes).
  (2) Carton Count vs Carton Quantity: In the `packagings` table, each row represents ONE physical carton box. `COUNT(pk.id)` or `COUNT(*)` returns the number of carton boxes (e.g. 412 cartons). `pk.qty` stores the number of product units inside each carton. Therefore, when asked for 'carton quantity', 'total carton quantity', 'quantity in cartons', or 'stock quantity in warehouse', ALWAYS use `SUM(pk.qty) AS total_carton_quantity` (e.g. 152,354 units), NEVER `COUNT(*)`! You may return both: `COUNT(pk.id) AS total_cartons, SUM(pk.qty) AS total_carton_quantity`.
  (3) Product Storage Locations: To find where a product is stored or what warehouse/bin it is in, join `packagings pk JOIN warehouse w ON pk.warehouse_id = w.id JOIN product p ON pk.product_id = p.id WHERE p.product_name LIKE '%<term>%'`. Return `p.product_name`, `w.warehouse_code`, `w.location_name AS warehouse_location`, `pk.location_code AS bin_location`, `pk.carton_no`, `pk.qty AS carton_qty`.
- Stock Adjustments (StockOut vs StockIn): All inventory stock adjustments (stock-in additions, stock-out write-offs, physical count adjustments) are stored in the dedicated `stock_adjustment` table:
  (1) Table Selection: ALWAYS use `stock_adjustment` when asked about stock adjustments, stock-out, stock-in, or adjusted quantity. NEVER use `stock` (which is for purchase inward and sales dispatches) and NEVER use `product_packaging_detail` (which is a packaging BOM master table).
  (2) Transaction Type Enum: `stock_adjustment.transaction_type` has ONLY TWO exact enum values: `'StockOut'` (stock reduction / outward adjustment) and `'StockIn'` (stock addition / inward adjustment). NEVER use `'OUT'`, `'IN'`, `'Stock-Out'`, `'STOCK_OUT'`, or lowercase strings. For stock-out queries, filter `sa.transaction_type = 'StockOut'`. For stock-in queries, filter `sa.transaction_type = 'StockIn'`.
  (3) Columns & Direct Foreign Keys:
      - Adjustment Date: `sa.stock_adjustment_date` (e.g. `WHERE sa.stock_adjustment_date = '2025-06-03'`).
      - Adjusted Quantity: `sa.qty` (or `SUM(sa.qty) AS total_adjusted_quantity`).
      - Category Link: `JOIN category c ON sa.category_id = c.id WHERE c.category_name LIKE '%<name>%'`.
      - Product Link: `JOIN product p ON sa.product_id = p.id WHERE p.product_name LIKE '%<name>%'`.
      - Color Link: `JOIN product_color pc ON sa.product_color_id = pc.id`.
  (4) Canonical Query Templates:
      - Adjustment Count by Date: `SELECT COUNT(*) AS stock_out_adjustment_count FROM stock_adjustment sa WHERE sa.deleted_at IS NULL AND sa.stock_adjustment_date = '<date>' AND sa.transaction_type = 'StockOut';`
      - Category Stock-out Quantity: `SELECT c.category_name, SUM(sa.qty) AS total_stock_out_quantity FROM stock_adjustment sa JOIN category c ON sa.category_id = c.id WHERE sa.deleted_at IS NULL AND c.deleted_at IS NULL AND c.category_name LIKE '%<cat>%' AND sa.transaction_type = 'StockOut' AND sa.stock_adjustment_date = '<date>' GROUP BY c.category_name;`
      - Product Adjusted Quantity: `SELECT p.product_name, sa.transaction_type, SUM(sa.qty) AS total_qty_adjusted FROM stock_adjustment sa JOIN product p ON sa.product_id = p.id WHERE sa.deleted_at IS NULL AND p.deleted_at IS NULL AND p.product_name LIKE '%<product>%' GROUP BY p.product_name, sa.transaction_type;`
      - Product Total Adjusted Quantity (All-Time): `SELECT SUM(sa.qty) AS total_qty_adjusted FROM stock_adjustment sa JOIN product p ON sa.product_id = p.id WHERE sa.deleted_at IS NULL AND p.deleted_at IS NULL AND p.product_name LIKE '%<product>%';`
- Product Units of Measure: The unit table contains unit definitions ('Pcs', 'Kg', 'Nos', etc.) and NEVER contains product names. To find the unit for a product (e.g. 'CAP03'), ALWAYS query: `product p JOIN unit u ON p.unit_id = u.id WHERE p.product_name LIKE '%<product>%' AND p.deleted_at IS NULL AND u.deleted_at IS NULL`. Return `p.product_name` and `u.unit_name AS unit_of_measure`. Never search `unit.unit_name` for product names.
- Product Type vs Category: There are two places with product type: (1) `category.product_type` stores enum `'RM'` (Raw Material). (2) `product_type.product_type` stores text `'Raw Material'` (id=1) and `'Finished Goods'` (id=2). When querying products by category (e.g. 'Carton') and product type ('Raw Material'), ALWAYS include BOTH filters: `product p JOIN category c ON p.category_id = c.id WHERE c.category_name LIKE '%Carton%' AND (c.product_type = 'RM' OR p.product_type_id = 1)`. Never omit the category filter, and never compare `category.product_type = 'Raw Material'` directly (use `'RM'`).
- Customer PO vs Supplier PO vs Proforma PO: PO numbers exist in 3 distinct places: (1) Customer/Party PO: `sales_order.party_po_no` (and `sales_order.party_po_date`). For questions asking for "party's PO number", "customer PO", or "PO number for sales order/party", ALWAYS query `sales_order so JOIN party p ON so.party_id = p.id`. (2) Proforma PO: `proforma.po_no` (only for proforma invoice questions). (3) Supplier/Vendor PO: `purchase.ref_po_no` (only for supplier inward purchase orders). NEVER use `purchase.ref_po_no` for customer/party PO requests.
- Invoices vs Proforma: Actual invoice details (numbers, dates, parties) are stored in the `stock` table where `stock.stock_type = 'PI'`, NOT in the `proforma` table! For questions asking about invoices, invoice lists, or invoice counts: (1) Query `stock s JOIN party p ON s.party_id = p.id WHERE s.stock_type = 'PI' AND s.deleted_at IS NULL AND p.deleted_at IS NULL`. (2) When `stock_type = 'PI'`, `s.party_id` connects DIRECTLY to `party.id` (do NOT route through sales_order). (3) Always filter `s.stock_type = 'PI'`. (4) Calculate invoice count as `COUNT(DISTINCT s.invoice_no)`. Only query `proforma` table if user explicitly specifies "proforma".
- Delivery Challan (DC) vs Invoice & Due Date: A Delivery Challan (DC) and an Invoice are completely separate documents! Actual DC numbers and dates are stored in the `delivery_challan` table: `dc.dc_no` (DC number) and `dc.dc_date` (DC date). Logistics columns: `dc.transport_name` (carrier name) and `dc.lr_number` (Lorry Receipt / LR number — NOT `lr_no`). The customer/party is linked directly via `delivery_challan.party_id = party.id`. NEVER search for DC numbers in `stock.invoice_no` or `stock`! IMPORTANT: `delivery_challan` has NO due date column; the order due date is stored in `sales_order.so_due_date`. When a query asks for the due date of a DC, you MUST join `sales_order`: `LEFT JOIN sales_order so ON dc.sales_order_id = so.id` and select `so.so_due_date AS due_date`.
- Document Number Uniqueness Across Financial Years (DC, Sales Order, PO, etc.): Document numbers (`dc_no`, `sales_order_no`, `purchase_no`, `proforma_no`, `production_no`) are NOT globally unique; they repeat across different financial years! For example, `dc_no = 527` and `sales_order_no = 405` exist in multiple financial years for completely different parties. (1) If a financial year is specified (e.g. 'in 2024-2025' or 'this year'), join `financial_year fy ON t.financial_id = fy.id` and filter `fy.fyear = '...'` or `fy.current_year = 'Y'`. (2) If NO financial year is specified for a SINGLE DOCUMENT LOOKUP: the user intends the LATEST / CURRENT record! ALWAYS sort by date DESC with `LIMIT 1` (e.g. `ORDER BY dc.dc_date DESC LIMIT 1` or `ORDER BY so.sales_order_date DESC LIMIT 1`), and include `fy.fyear AS financial_year` in the SELECT clause so the user knows which financial year the document belongs to. (3) For AGGREGATE or cumulative metric queries (e.g. sums, counts, totals), do NOT apply LIMIT 1 and do NOT filter by current_year unless explicitly asked.
- Temporal Scope & Financial Year Filtering: ONLY add `financial_year.current_year = 'Y'` if the user query contains explicit temporal markers such as 'current', 'this year', 'latest', 'active', or 'ongoing'. If the query asks for 'total', 'all', 'history', or implies a cumulative sum without a time qualifier (e.g. 'quantity adjusted', 'total sales', 'overall quantity'), DO NOT filter by current_year. Sum across all available years. When the user DOES explicitly request the current financial year, NEVER filter using `YEAR(date) = YEAR(CURDATE())`; ALWAYS join `financial_year fy ON t.financial_id = fy.id` (or `WHERE t.financial_id = (SELECT id FROM financial_year WHERE current_year = 'Y')`) with `fy.current_year = 'Y'`.
- Combined Production, Stock & Sales Order Report: When queried for a multi-domain report (PPQ, APQ, Stock, Pending SOs) grouped by Category, Product, Color, use CTE subqueries (WITH prod_m AS (...), stock_m AS (...), so_m AS (...)) aggregated per `(product_id, product_color_id)` before joining to `product p` to prevent Cartesian join multiplication.
"""


# Rules written for the ERP schema. They are kept word for word for the ERP database, and for any database whose schema in the
# prompt actually contains the tables they talk about; with the Phase 12 flags in apply mode they are left out of other
# databases' prompts, where they described tables that do not exist.
_RULE_STATUS = """- Status Flags: Active='Y', Inactive='N'. Stock booked='B', dispatched='D'.
"""
_RULE_PARTY = """- Customer vs Supplier: In party table, join to sales_order for Customers, or purchase for Suppliers.
"""
_RULE_TEMPORAL = """- Temporal Scope & Financial Year Filtering:
  * ONLY add `financial_year.current_year = 'Y'` if the user query contains explicit temporal markers such as 'current', 'this year', 'latest', 'active', or 'ongoing'.
  * Negative Constraint: If the query asks for 'total', 'all', 'history', or implies a cumulative sum without a time qualifier (e.g. 'quantity adjusted', 'total sales', 'overall quantity'), DO NOT filter by current_year. Sum across all available years.
  * Ambiguity Handling: If the temporal intent is ambiguous between current vs all-time, PREFER the broader scope (all-time). NEVER silently narrow cumulative or aggregate queries to the current financial year.
"""
_ERP_STATUS_ANCHORS = frozenset({"stock", "party", "sales_order", "purchase"})
_ERP_PARTY_ANCHORS = frozenset({"party"})
_ERP_TEMPORAL_ANCHORS = frozenset({"financial_year"})


def _prompt_table_names(schema: str) -> set[str]:
    """Tables the prompt schema shows, in raw ``TABLE x (...)`` form or compacted ``x: col(type), ...`` form."""
    names = set(extract_schema_table_names(schema))
    names.update(m.group(1).lower() for m in re.finditer(r"(?m)^(\w+):\s", schema))
    return names


_POLICY_PROMPT_MAX_ROWS = 8
_POLICY_PROMPT_FIELD_CHARS = 440
_POLICY_STOP_WORDS = GLOSSARY_STOP_WORDS | frozenset({"all", "data", "detail", "details", "record", "records", "please"})


def _bare_table_name(name: str) -> str:
    return str(name).strip().strip("[]`\"").lower().rsplit(".", 1)[-1].strip("[]`\"")


def _policy_text(value: Any) -> str:
    """Keep local policy prose readable and bounded before it reaches a prompt."""
    return " ".join(str(value or "").split())[:_POLICY_PROMPT_FIELD_CHARS]


def _policy_mapping_block(db_id: str, query: str, shown_tables: set[str]) -> str:
    """Return query-relevant static local policy mappings for tables in this prompt.

    The mappings are metadata extracted during sync from a literal VALUES table in a
    folder script.  This function neither reads procedure text nor contacts a
    database, and it deliberately omits ``UNRESOLVED`` rows.
    """
    try:
        mappings = get_raw_column_hints(db_id).get("policy_mappings", [])
    except Exception:  # noqa: BLE001 - optional prompt context must never break a request
        return ""
    if not isinstance(mappings, list) or not shown_tables:
        return ""

    visible_tables = {_bare_table_name(table) for table in shown_tables}
    query_words = {
        stem_word(word)
        for word in re.findall(r"[a-z0-9]+", query.lower())
        if len(word) >= 3 and word not in _POLICY_STOP_WORDS
    }
    if not query_words:
        return ""

    scored: list[tuple[int, int, dict[str, str]]] = []
    confidence_rank = {"CONFIRMED": 1, "INFERRED": 0}
    for row in mappings:
        if not isinstance(row, dict):
            continue
        confidence = str(row.get("confidence", "")).upper()
        table = _policy_text(row.get("table"))
        column = _policy_text(row.get("column"))
        if confidence not in confidence_rank or not table or not column or _bare_table_name(table) not in visible_tables:
            continue
        # Do not make every query about a table carry unrelated policy lines.  A
        # user term must match the column, values, explanation, or SQL guidance.
        searchable = " ".join(_policy_text(row.get(field)).lower().replace("_", " ") for field in ("column", "stored_value", "meaning", "query_hint"))
        policy_words = {stem_word(word) for word in re.findall(r"[a-z0-9]+", searchable) if len(word) >= 3}
        score = len(query_words & policy_words)
        if score:
            scored.append((score, confidence_rank[confidence], {
                "table": table,
                "column": column,
                "stored_value": _policy_text(row.get("stored_value")),
                "meaning": _policy_text(row.get("meaning")),
                "confidence": confidence,
                "query_hint": _policy_text(row.get("query_hint")),
            }))
    if not scored:
        return ""

    scored.sort(key=lambda item: (-item[0], -item[1], item[2]["table"], item[2]["column"]))
    lines: list[str] = []
    for _, _, row in scored[:_POLICY_PROMPT_MAX_ROWS]:
        guidance = f" SQL guidance: {row['query_hint']}" if row["query_hint"] else ""
        lines.append(
            f"- `{row['table']}.{row['column']}` [{row['confidence']} policy]: "
            f"Stored value(s): {row['stored_value']}. Meaning: {row['meaning']}.{guidance}"
        )
    return (
        "\n\nStatic policy mappings (local authored metadata, not live query results):\n"
        "Use a mapping only when it matches the user's requested value. These mappings do not imply a soft-delete rule; "
        "never add an active/status filter unless the user explicitly asks for that status.\n"
        + "\n".join(lines)
    )


def _policy_value_encoding_block(db_id: str, query: str, shown_tables: set[str]) -> str:
    """Return query-relevant static storage rules for any database's documented columns.

    This is intentionally prompt guidance, not a live-value resolver.  In
    particular an ``UNRESOLVED`` row is surfaced only when the question names
    that column/type, so the model knows it must not invent a literal or a
    matching strategy.  The country guard separately performs deterministic
    validation for country SQL.
    """
    try:
        encodings = get_raw_column_hints(db_id).get("policy_value_encodings", [])
    except Exception:  # noqa: BLE001 - optional prompt context must never break a request
        return ""
    if not isinstance(encodings, list) or not shown_tables:
        return ""

    visible_tables = {_bare_table_name(table) for table in shown_tables}
    query_words = {
        stem_word(word)
        for word in re.findall(r"[a-z0-9]+", query.lower())
        if len(word) >= 3 and word not in _POLICY_STOP_WORDS
    }
    if not query_words:
        return ""

    confidence_rank = {"CONFIRMED": 2, "INFERRED": 1, "UNRESOLVED": 0}
    scored: list[tuple[int, int, dict[str, str]]] = []
    for row in encodings:
        if not isinstance(row, dict):
            continue
        confidence = str(row.get("confidence", "")).upper()
        table = _policy_text(row.get("table"))
        column = _policy_text(row.get("column"))
        semantic_type = _policy_text(row.get("semantic_type"))
        if (
            confidence not in confidence_rank
            or not table
            or not column
            or _bare_table_name(table) not in visible_tables
        ):
            continue
        searchable = " ".join(
            _policy_text(row.get(field)).lower().replace("_", " ")
            for field in ("column", "semantic_type", "storage_format", "match_strategy", "query_hint")
        )
        policy_words = {
            stem_word(word) for word in re.findall(r"[a-z0-9]+", searchable) if len(word) >= 3
        }
        score = len(query_words & policy_words)
        if score:
            scored.append((score, confidence_rank[confidence], {
                "table": table,
                "column": column,
                "semantic_type": semantic_type,
                "storage_format": _policy_text(row.get("storage_format")),
                "match_strategy": _policy_text(row.get("match_strategy")),
                "confidence": confidence,
                "query_hint": _policy_text(row.get("query_hint")),
            }))
    if not scored:
        return ""

    scored.sort(key=lambda item: (-item[0], -item[1], item[2]["table"], item[2]["column"]))
    lines: list[str] = []
    for _, _, row in scored[:_POLICY_PROMPT_MAX_ROWS]:
        guidance = f" SQL guidance: {row['query_hint']}" if row["query_hint"] else ""
        lines.append(
            f"- `{row['table']}.{row['column']}` [{row['confidence']} policy]: "
            f"{row['semantic_type']} stored as {row['storage_format']}; match strategy: {row['match_strategy']}.{guidance}"
        )
    return (
        "\n\nStatic policy storage rules (local authored metadata, not live query results):\n"
        "Use only the documented matching strategy. An UNRESOLVED or NO_AUTOMATIC_FILTER rule means do not invent a value, "
        "alias, join, or filter; ask for a documented mapping or return NO_SQL.\n"
        + "\n".join(lines)
    )


# Largest whole-database relationship map (in characters, about 4 per token) that may be placed in the prompt when no
# per-table scoping is possible. A small database fits and behaves exactly as before; a large one (hundreds of tables)
# would add thousands of tokens and push the prompt over the free-tier limits of the fallback models, so it is left out.
_MAX_UNSCOPED_RELATIONSHIP_CHARS = 6000


def _bounded_unscoped_relationships(relationships: str) -> str:
    """The unscoped relationship map, or "" when it is too large to be useful inside one prompt."""
    if not relationships or len(relationships) <= _MAX_UNSCOPED_RELATIONSHIP_CHARS:
        return relationships or ""
    logger.info(
        "Unscoped relationship map skipped for the SQL prompt: %d chars exceeds the %d char limit.",
        len(relationships),
        _MAX_UNSCOPED_RELATIONSHIP_CHARS,
    )
    return ""


def _erp_rule(db_id: str, shown_tables: set[str], anchors: frozenset[str], text: str) -> str:
    """The rule text, unless this is a non-ERP database in Phase 12 apply mode whose schema has none of the rule's tables."""
    if db_id == DEFAULT_DB_ID or (shown_tables & anchors):
        return text
    try:
        from src.sql.schema_retrieval import _route_bridge_mode

        return "" if _route_bridge_mode(db_id) == "apply" else text
    except Exception:  # noqa: BLE001 - on any doubt keep the rule exactly as it always was
        return text


def _trim_erp_rules(db_id: str) -> bool:
    """True for a non-ERP database in Phase 12 apply mode: rule text written for the ERP database is then left out.

    The same gate as ``_erp_rule`` (``erp_main`` and every database without the apply flag keep the text exactly as it always
    was; on any doubt the text stays). Used by ``get_scoped_readability_rules`` and the business-intent lines.
    """
    if db_id == DEFAULT_DB_ID:
        return False
    try:
        from src.sql.schema_retrieval import _route_bridge_mode

        return _route_bridge_mode(db_id) == "apply"
    except Exception:  # noqa: BLE001 - on any doubt keep the rule text exactly as it always was
        return False


# The ERP database stores soft deletes in `deleted_at`; other databases use record_deleted, is_deleted and so on. For them these
# lines (by their opening words) say "use the table's own marker condition" instead, and the typed soft-delete section names it.
_NEUTRAL_SOFT_DELETE = {
    "  * Exception Rule (Explicit Deleted Records):": "  * Exception Rule (Explicit Deleted Records): If the user explicitly asks for 'deleted', 'removed', 'dropped' or 'gone' records, filter for each table's deleted condition from the soft-delete section instead.",
    "  * Exception Rule (Audit / History / Archived Data):": "  * Exception Rule (Audit / History / Archived Data): For 'archived', 'history', 'audit' or 'past records', add no soft-delete filter and return both active and deleted rows.",
    "- Record Status / Soft-Delete Scope: EXPLICIT DELETED": "- Record Status / Soft-Delete Scope: EXPLICIT DELETED RECORDS (The user asked for deleted/removed records: use each table's deleted condition from the soft-delete section.)",
    "- Record Status / Soft-Delete Scope: AUDIT / HISTORY": "- Record Status / Soft-Delete Scope: AUDIT / HISTORY / ARCHIVED (The user asked for history or audit records: add no soft-delete filter; return both active and deleted rows.)",
}


def _neutral_soft_delete(prompt: str) -> str:
    return "\n".join(next((v for k, v in _NEUTRAL_SOFT_DELETE.items() if ln.startswith(k)), ln) for ln in prompt.split("\n"))


_NEUTRAL_DEDUP_RULE = (
    "- Deduplication (DISTINCT): When looking up entity names (for example customer, vendor or product names) from transactional "
    "tables, ALWAYS use SELECT DISTINCT or GROUP BY so that all unique entities appear within the row limit instead of repeating "
    "the same entity multiple times."
)
_NEUTRAL_FUZZY_RULE = (
    "- Fuzzy LIKE Filtering: Always filter descriptive text columns (categories, products, names) using `LIKE '%<term>%'` rather "
    "than strict `=`, so spelling variations and partial names still match."
)


def _trim_unconditional_erp_rules(rules: list[str], tables: set[str]) -> list[str]:
    """Drop or neutralise the always-on rules that only make sense for the ERP database (only called when trimming)."""
    out: list[str] = []
    for r in rules:
        if r.startswith("- Deduplication (DISTINCT):"):
            out.append(_NEUTRAL_DEDUP_RULE)
        elif r.startswith("- Fuzzy LIKE Filtering:"):
            out.append(_NEUTRAL_FUZZY_RULE)
        elif r.startswith("- Status flags:") and not (tables & _ERP_STATUS_ANCHORS):
            continue
        elif r.startswith("- Temporal Scope & Financial Year Filtering:") and not (tables & _ERP_TEMPORAL_ANCHORS):
            continue
        else:
            out.append(r)
    return out


def _log_prompt_sections(db_id: str, parts: dict[str, str]) -> None:
    """Record how many tokens each part of the SQL prompt adds, so a large prompt can be traced to its source.

    Only when the Phase 12 flags (shadow or apply) are on for the database; changes nothing in the prompt and never raises.
    """
    try:
        from src.sql.schema_retrieval import _route_bridge_mode
        from src.sql.schema_token_estimator import estimate_schema_tokens
        from src.utils.telemetry import log_telemetry

        if not _route_bridge_mode(db_id):
            return
        sizes = {name: (estimate_schema_tokens(text) if text else 0) for name, text in parts.items()}
        log_telemetry(query_id="", stage="prompt_sections", extra={"db_id": db_id, "tokens": sizes})
    except Exception as exc:  # noqa: BLE001 - diagnostics only
        logger.debug("Prompt section telemetry skipped: %s", exc)


def _table_notes_block(db_id: str, shown_tables: set[str]) -> str:
    """The ``Table notes`` block (Phase 12, part 2), or "" - never raises and never changes anything outside apply mode.

    Apply mode returns the block; shadow mode only records what it would have said. No profile file, no decided copy/real
    pair in this prompt, flags off, or any error: "".
    """
    try:
        from src.sql.profiles.hints import note_lines_for_prompt

        mode, lines = note_lines_for_prompt(shown_tables, db_id)
        if not lines:
            return ""
        from src.utils.telemetry import log_telemetry

        log_telemetry(
            query_id="",
            stage="table_authority_applied" if mode == "apply" else "table_authority_shadow",
            extra={"db_id": db_id, "notes": lines, "mode": mode},
        )
        if mode != "apply":
            return ""
        return "\n\nTable notes (similar tables):\n" + "\n".join(lines)
    except Exception as exc:  # noqa: BLE001 - a hint problem must never break a prompt
        logger.debug("Table notes skipped: %s", exc)
        return ""


_GROUNDING_RULES = (
    "\n\nSchema contract:\n"
    "- Use only the listed tables, columns and approved joins (the Table relationships above and the Join Hints in the schema).\n"
    "- Do not invent tables, columns or joins.\n"
    "- If no approved route is present, do not guess: use only the connected tables to answer what they can, "
    "or reply NO_SQL when nothing can be answered."
)
_NO_JOINS_LINE = "\n- No approved joins exist among the listed tables: query one listed table at a time, never join them."


def _schema_contract_active(db_id: str) -> bool:
    """True where the connected schema contract applies (Phase 12 apply flags + ``auto_schema_contract_apply`` + approved joins exist)."""
    try:
        from src.sql.schema_contract import contract_active

        return contract_active(db_id)
    except Exception as exc:  # noqa: BLE001 - on any doubt the prompt stays exactly as it always was
        logger.debug("Schema contract state unreadable for %s: %s", db_id, exc)
        return False


def _grounding_block(has_joins: bool, table_count: int = 0) -> str:
    """The three grounding lines, plus a fourth when several tables are listed and no approved join links any of them."""
    return _GROUNDING_RULES + (_NO_JOINS_LINE if table_count > 1 and not has_joins else "")


def _soft_delete_block(db_id: str, query: str, shown_tables: set[str], dialect: Any) -> str:
    """The prompt text naming each shown table's mandatory soft-delete column and condition; "" if none apply.

    Never raises. If no specs for this database or none of its tables shown, returns "".
    """
    try:
        from src.sql.soft_delete import detect_soft_delete_intent
        from src.sql.soft_delete_spec import load_specs, prompt_block

        specs = load_specs(db_id)
        if not specs:
            return ""
        return prompt_block(specs, shown_tables, detect_soft_delete_intent(query), getattr(dialect, "sqlglot_dialect", None) or "mysql")
    except Exception as exc:  # noqa: BLE001 - a hint problem must never break a prompt
        logger.debug("Soft-delete prompt block skipped: %s", exc)
        return ""


def build_sql_prompt(
    query: str,
    schema: str,
    dialect: Any,
    db_id: str = DEFAULT_DB_ID,
    last_error: str | None = None,
    relationships: str = "",
    pattern_learner: Any | None = None,
) -> str:
    current_date_str = datetime.date.today().isoformat()  # noqa: DTZ011
    intent = extract_analytical_intent(query)
    intent_summary_lines = []
    if intent.get("metrics"):
        intent_summary_lines.append(f"- Metrics: {', '.join(intent['metrics'])}")
    if intent.get("dimensions"):
        intent_summary_lines.append(f"- Dimensions: {', '.join(intent['dimensions'])}")
    if intent.get("filters"):
        intent_summary_lines.append(f"- Filters: {', '.join(intent['filters'])}")
    if intent.get("time_period"):
        intent_summary_lines.append(f"- Time Period: {intent['time_period']}")
    if intent.get("aggregation"):
        intent_summary_lines.append(f"- Aggregation: {intent['aggregation']}")
    if intent.get("limit"):
        intent_summary_lines.append(f"- Limit: {intent['limit']} (Sorting: {intent['sorting'] or 'DESC'})")
    # `financial_year` is a table of the ERP database: a non-ERP database in apply mode whose schema has no such table is told
    # about the date columns it does have instead (everyone else: the original text).
    no_financial_year = _trim_erp_rules(db_id) and "financial_year" not in _prompt_table_names(schema)
    if intent.get("temporal_scope") == "CURRENT_YEAR":
        intent_summary_lines.append(
            "- Temporal Scope: CURRENT PERIOD (restrict to the current date range using the date columns of the queried tables)"
            if no_financial_year
            else "- Temporal Scope: CURRENT FINANCIAL YEAR (Join financial_year and filter `financial_year.current_year = 'Y'`)"
        )
    elif intent.get("temporal_scope") == "ALL_TIME":
        intent_summary_lines.append(
            "- Temporal Scope: ALL-TIME / CUMULATIVE (DO NOT restrict by date. Sum/aggregate across ALL available records!)"
            if no_financial_year
            else "- Temporal Scope: ALL-TIME / CUMULATIVE (DO NOT filter by `financial_year.current_year = 'Y'`. Sum/aggregate across ALL available years!)"
        )

    soft_intent = intent.get("soft_delete_intent", "ACTIVE_ONLY")
    if soft_intent == "DELETED_ONLY":
        intent_summary_lines.append(
            "- Record Status / Soft-Delete Scope: EXPLICIT DELETED RECORDS (User explicitly requested deleted/removed records. Use only each table's exact deleted-record condition supplied below. Do not invent a marker column.)"
        )
    elif soft_intent == "INCLUDE_ARCHIVED":
        intent_summary_lines.append(
            "- Record Status / Soft-Delete Scope: AUDIT / HISTORY / ARCHIVED (User explicitly requested history, audit trail, or archived records. Do not add a soft-delete exclusion condition. Allow all records—both live and deleted—to be returned.)"
        )
    else:
        intent_summary_lines.append(
            "- Record Status / Soft-Delete Scope: ACTIVE OPERATIONAL (Default rule. Use only the exact table-specific soft-delete condition supplied below. If no condition is supplied for a table, do not invent a delete, active, status, enabled, or inactive filter.)"
        )

    intent_section = (
        "\nExtracted Business Intent:\n" + "\n".join(intent_summary_lines) + "\n"
        if intent_summary_lines
        else ""
    )

    schema_tables = _prompt_table_names(schema)  # raw `TABLE x (...)` and compacted `x: col(type)` forms
    behavioral_atlas_text = build_behavioral_atlas_for_query(schema_tables, query, db_id=db_id)
    column_glossary = build_column_glossary_for_query(query, db_id=db_id)
    column_glossary = _with_learned_terms(column_glossary, query, db_id)

    dialect_name = getattr(dialect, "name", "SQL")
    shown_tables = _prompt_table_names(schema)
    rule_status = _erp_rule(db_id, shown_tables, _ERP_STATUS_ANCHORS, _RULE_STATUS)
    rule_party = _erp_rule(db_id, shown_tables, _ERP_PARTY_ANCHORS, _RULE_PARTY)
    rule_temporal = _erp_rule(db_id, shown_tables, _ERP_TEMPORAL_ANCHORS, _RULE_TEMPORAL)

    system_prompt = f"""You are Antarkosh, an expert Enterprise Business Intelligence Agent for {dialect_name}.
Your goal is to translate the business question into a valid, executable, read-only {dialect_name} SELECT query.

IMPORTANT: Output ONLY the final SQL query in a ```sql ... ``` code block. Strictly NO introductory explanations, NO conversational prose, NO step-by-step bullet points.

Rules:
- Read-Only: SELECT statements only.
- Stable list results: when returning detail/list rows and the user did not request an order, add an ORDER BY using stable projected business columns so repeated requests return the same displayed rows. Do not add an order to a single aggregate result.
- Mixed / Multi-part queries: If the user question contains both document/system questions (e.g. OCR, RAG architecture, policies, tax rates, general docs) and database questions (e.g. products, machines, orders, stock, production), IGNORE the document/system questions and generate SQL ONLY for the database portion! Only respond with NO_SQL if NO part of the question relates to the database schema.
- Dynamic Soft-Delete & Record Status:
  * Default Rule (Active Operational Data): Use only the exact table-specific soft-delete condition supplied below. If no condition is supplied for a table, do not invent a delete, active, status, enabled, or inactive filter.
  * Exception Rule (Explicit Deleted Records): If the user query explicitly mentions 'deleted', 'removed', 'dropped', or 'gone', use only each table's exact deleted-record condition supplied below. Do not invent a marker column.
  * Exception Rule (Audit / History / Archived Data): If the user query explicitly mentions 'archived', 'history', 'audit', or 'past records', do not add a soft-delete exclusion condition. Allow all records (both live and deleted) to be returned.
- Casting: Use CAST(col AS DECIMAL(10,2)) for numeric operations on VARCHAR columns (e.g. stock.qty).
- Aliases: Use descriptive aliases (e.g. AS customer_name, AS total_revenue). Never return raw IDs without names.
{rule_status}{rule_party}- Current Date: {current_date_str} (Use for relative date calculations like 'this year', 'last month').
{rule_temporal}
{intent_section}
Schema:
{schema}
"""
    if _trim_erp_rules(db_id):
        system_prompt = _neutral_soft_delete(system_prompt)
    readability_text = get_scoped_readability_rules(query, sorted(schema_tables), db_id=db_id)
    system_prompt += "\n\n" + readability_text

    if behavioral_atlas_text:
        system_prompt += (
            "\n\n=== BEHAVIORAL SCHEMA ATLAS & COGNITIVE ONTOLOGY ===\n"
            f"{behavioral_atlas_text}"
        )

    scoped_rels = format_scoped_relationships(schema_tables, query, db_id=db_id) if schema_tables else ""
    # Release 3: where the connected schema contract applies, the model may only use the approved joins among the tables it is
    # shown. The whole-database relationship map (joins to tables that are not listed) is then never offered in their place.
    contract_on = _schema_contract_active(db_id)
    if contract_on and schema_tables:
        rels_to_inject = scoped_rels
    else:
        rels_to_inject = scoped_rels or _bounded_unscoped_relationships(relationships)
    if rels_to_inject:
        system_prompt += (
            f"\n\nTable relationships:\n{rels_to_inject}"
        )
    if contract_on:
        system_prompt += _grounding_block(has_joins=bool(rels_to_inject) or "Join Hints:" in schema, table_count=len(schema_tables))

    table_notes_text = _table_notes_block(db_id, shown_tables)
    system_prompt += table_notes_text
    system_prompt += _soft_delete_block(db_id, query, shown_tables, dialect)
    policy_mappings_text = _policy_mapping_block(db_id, query, shown_tables)
    system_prompt += policy_mappings_text
    policy_value_encodings_text = _policy_value_encoding_block(db_id, query, shown_tables)
    system_prompt += policy_value_encodings_text
    # With auto_country_guard_apply on: candidate country columns, verified-route requirement, and any explicit policy storage mapping; "" otherwise.
    system_prompt += country_guard.country_filter_hint(db_id, query, {_bare_table_name(t) for t in shown_tables})
    # With auto_policy_facts_apply on: the policy's sensitive columns, backup/temporary tables and metric definitions for the tables shown; "" otherwise.
    system_prompt += policy_guard.policy_facts_hint(db_id, query, shown_tables)
    system_prompt += assume.hint_block()  # decisions made before writing the query ("" unless auto_assume_apply decided something)

    if column_glossary:
        system_prompt += (
            "\n\nColumn mapping (use these exact paths — do NOT invent columns):\n"
            f"{column_glossary}"
        )
    if getattr(dialect, "date_functions", None):
        system_prompt += (
            f"\n\nDate/time syntax for {dialect_name}:\n"
            f"{dialect.date_functions}"
        )
    if pattern_learner:
        learned_patterns = pattern_learner.get_patterns_for_query(query)
        if learned_patterns:
            pattern = learned_patterns[0]
            pattern_text = f"- Scenario: {pattern.business_scenario}\n  Reasoning: {pattern.cot_reasoning_snippet}\n  Template: `{pattern.sql_structure_template}`"
            system_prompt += f"\n\n=== RELEVANT LEARNED SQL PATTERN ===\n{pattern_text}"

    if last_error:
        system_prompt += f"\n\nWARNING: Your previous attempt failed with this error: {last_error}\nPlease fix the SQL query and try again."

    _log_prompt_sections(
        db_id,
        {
            "schema": schema,
            "behavioral_atlas": behavioral_atlas_text,
            "column_glossary": column_glossary,
            "policy_mappings": policy_mappings_text,
            "policy_value_encodings": policy_value_encodings_text,
            "relationships": rels_to_inject or "",
            "readability_rules": readability_text,
            "total_prompt": system_prompt,
        },
    )
    return system_prompt


# ---------------------------------------------------------------------------
# Re-export aliases for compatibility
# ---------------------------------------------------------------------------
_get_raw_relationships = get_raw_relationships
_get_approved_relationships = get_approved_relationships
_get_confirmed_policy_joins = get_confirmed_policy_joins
_clear_raw_relationships_cache = clear_raw_relationships_cache
_load_relationships = load_relationships
_clear_relationships_cache = clear_relationships_cache
_load_glossary = load_glossary
_clear_glossary_cache = clear_glossary_cache
_get_raw_column_glossary = get_raw_column_glossary
_clear_raw_column_glossary_cache = clear_raw_column_glossary_cache
_GLOSSARY_STOP_WORDS = GLOSSARY_STOP_WORDS
_stem_word = stem_word
_matches_glossary_candidate = matches_glossary_candidate
_build_column_glossary_for_query = build_column_glossary_for_query
_get_raw_behavioral_atlas = get_raw_behavioral_atlas
_clear_behavioral_atlas_cache = clear_behavioral_atlas_cache
_build_behavioral_atlas_for_query = build_behavioral_atlas_for_query
_get_raw_column_hints = get_raw_column_hints
_clear_raw_column_hints_cache = clear_raw_column_hints_cache
_get_scoped_readability_rules = get_scoped_readability_rules
_OUTPUT_READABILITY_RULES = OUTPUT_READABILITY_RULES
_build_sql_prompt = build_sql_prompt
_clear_prompt_caches = clear_prompt_caches
