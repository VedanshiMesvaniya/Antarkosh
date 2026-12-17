"""Dynamic Schema Token Budget selector.

Selects candidate schema tables/chunks sequentially in relevance priority order
until the strict token budget is exhausted.

Origin: moved from src/utils/schema_budget.py
"""

from __future__ import annotations

import logging
from collections.abc import Callable, Sequence
from typing import Any

from src.sql.schema_token_estimator import estimate_schema_tokens

logger = logging.getLogger(__name__)

DEFAULT_SCHEMA_TOKEN_BUDGET = 4000  # raised from 1500: gemini-3.1-flash-lite can handle ~30 tables; 1500 was too tight and caused status/lookup tables to be dropped before the model ever saw them


def select_schema_within_budget(
    candidates: list[dict[str, Any] | str | Any],
    token_budget: int = DEFAULT_SCHEMA_TOKEN_BUDGET,  # 4000 tokens (~30 avg tables); override per-call if needed
    id_key: str = "table_name",
    cost_fn: Callable[[Any], int] | None = None,
    atomic_groups: Sequence[Sequence[str]] | None = None,
) -> tuple[list[Any], list[Any]]:
    """Iterate through candidate tables/chunks and select them until token_budget is reached.

    Args:
        candidates: List of schema candidate chunks, DDL strings, or metadata dicts.
        token_budget: Maximum allowed token ceiling for selected schema (default: 1500).
        id_key: Key name used to extract identifier from dictionary candidates.
        cost_fn: Optional replacement for the token estimate of one candidate. Used when the prompt will show the compacted
            form of a table, so the budget is spent on what the model really sees. None keeps the original estimate.
        atomic_groups: Optional groups of candidate ids (``id_key`` values, any case) that are taken together or not at all: the
            bridge tables of one join route, which only help when every one of them is in the prompt. A group is judged when its
            first member comes up, for the cost of its members not yet chosen; if that does not fit, none of them is added. A
            member already dropped by an earlier group sinks the group. Everything else, and the order of the result, is as
            without groups. None (the default) is the original behaviour, line for line.

    Returns:
        tuple[list[Any], list[Any]]:
            - selected_candidates: List of candidates fitting within budget.
            - dropped_candidates: List of candidates excluded due to budget constraints.
    """
    if not candidates:
        return [], []

    if atomic_groups:
        return _select_with_atomic_groups(candidates, token_budget, id_key, cost_fn, atomic_groups)

    selected: list[Any] = []
    dropped: list[Any] = []
    current_tokens = 0

    for idx, cand in enumerate(candidates):
        try:
            cost = cost_fn(cand) if cost_fn is not None else estimate_schema_tokens(cand)
        except Exception as err:
            logger.warning("Failed to estimate schema tokens for candidate %r: %s", cand, err)
            cost = 100

        cand_id = cand.get(id_key) if isinstance(cand, dict) else f"item_{idx}"

        # Rule: Always include the very first candidate even if it alone exceeds budget
        if idx == 0 and cost > token_budget:
            logger.warning(
                "First candidate '%s' cost (%d tokens) exceeds total budget (%d tokens). Including to avoid empty schema.",
                cand_id, cost, token_budget,
            )
            selected.append(cand)
            current_tokens += cost
            continue

        if current_tokens + cost <= token_budget:
            selected.append(cand)
            current_tokens += cost
        else:
            logger.debug(
                "Schema token budget reached (%d + %d > %d). Dropping candidate '%s'.",
                current_tokens, cost, token_budget, cand_id,
            )
            dropped.append(cand)

    return selected, dropped


def _select_with_atomic_groups(
    candidates: list[dict[str, Any] | str | Any],
    token_budget: int,
    id_key: str,
    cost_fn: Callable[[Any], int] | None,
    atomic_groups: Sequence[Sequence[str]],
) -> tuple[list[Any], list[Any]]:
    """The same selection as ``select_schema_within_budget``, with groups of candidates chosen all-or-none."""

    def cost_of(cand: Any) -> int:
        try:
            return cost_fn(cand) if cost_fn is not None else estimate_schema_tokens(cand)
        except Exception as err:  # noqa: BLE001 - same fallback as the plain selector
            logger.warning("Failed to estimate schema tokens for candidate %r: %s", cand, err)
            return 100

    index_of: dict[str, int] = {}
    for idx, cand in enumerate(candidates):
        if isinstance(cand, dict) and cand.get(id_key) is not None:
            index_of.setdefault(str(cand[id_key]).lower(), idx)
    groups: list[list[int]] = []
    for group in atomic_groups:
        members = sorted({index_of[str(m).lower()] for m in group if str(m).lower() in index_of})
        if len(members) >= 2:  # one member is an ordinary candidate
            groups.append(members)
    in_groups: dict[int, list[list[int]]] = {}
    for members in groups:
        for m in members:
            in_groups.setdefault(m, []).append(members)

    chosen: dict[int, bool] = {}
    current_tokens = 0
    for idx, cand in enumerate(candidates):
        if idx in chosen:
            continue
        if idx not in in_groups:
            cost = cost_of(cand)
            if idx == 0 and cost > token_budget:  # same rule as the plain selector: never start with an empty schema
                logger.warning("First candidate cost (%d tokens) exceeds total budget (%d tokens). Including to avoid empty schema.", cost, token_budget)
                chosen[idx] = True
                current_tokens += cost
            elif current_tokens + cost <= token_budget:
                chosen[idx] = True
                current_tokens += cost
            else:
                chosen[idx] = False
            continue
        for members in in_groups[idx]:
            pending = [m for m in members if m not in chosen]
            if not pending:
                continue
            sunk = any(chosen.get(m) is False for m in members)
            cost = sum(cost_of(candidates[m]) for m in pending)
            fits = not sunk and current_tokens + cost <= token_budget
            for m in pending:
                chosen[m] = fits
            if fits:
                current_tokens += cost
            else:
                logger.debug("Schema token budget: dropping the whole group of %d candidates (%d + %d > %d).", len(pending), current_tokens, cost, token_budget)
            if idx in chosen:
                break

    if not any(chosen.values()):  # never an empty schema, as in the plain selector
        chosen[0] = True
    selected = [c for i, c in enumerate(candidates) if chosen.get(i)]
    dropped = [c for i, c in enumerate(candidates) if not chosen.get(i)]
    return selected, dropped
