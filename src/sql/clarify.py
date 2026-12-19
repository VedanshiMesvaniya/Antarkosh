"""Ask the user instead of guessing: a value the question leaves open, or a word the policy owner says to ask about.

Two checks run on the question text only (never on live data, never on generated SQL), before any SQL is written:

1. Missing values. A question that says "a selected country", "a selected date range" or "for a QN" names something it has not
   given. Writing SQL for it means inventing the value, so the user is asked for it. Only an explicit placeholder counts: the words
   ``selected`` / ``chosen`` / ``specified`` before a noun phrase, or ``for a/an/one <term>`` where the term is a glossary entity
   (for example "QN"). A value given next to the placeholder, or anywhere in the question for a country or a date, is a value.
2. Ambiguous words. A policy glossary row can say a word is ambiguous and when to ask: ``Ask which one is meant when a question
   mixes country with quantity``. Sync saves such rows as ``policy_ambiguous_terms`` (see ``extract_policy_ambiguous_terms``). When
   the question uses the word and mentions both things, the user is asked which meaning is meant, using the policy's own wording.
   A longer confirmed term that contains the word ("supplier code" inside "supplier") means the word was not used on its own.

Gated by ``auto_clarify_apply`` (starts off). With it off the checks only log ``clarify_shadow`` and nothing changes. ``erp_main`` is
never affected (its flags are pinned off). A missing file, no match or any error gives ``None``: the question goes on exactly as before.

Origin: new (no previous file)
"""

from __future__ import annotations

import logging
import re
from typing import Any

from src.sql.semantics.policy_glossary import (
    _phrase_pattern,
    load_policy_ambiguous_terms,
    load_policy_glossary,
)

logger = logging.getLogger(__name__)

FLAG = "auto_clarify_apply"
MAX_PARAM_WORDS = 4  # a placeholder noun phrase longer than this is prose, not a parameter name

_SELECTED = re.compile(
    r"\b(?:selected|chosen|specified)\s+([A-Za-z][\w\- ]{1,60}?)(?=\s+(?:by|for|from|with|where|to|per|in|on|using|show|list)\b|[,.;:?!]|$)",
    re.IGNORECASE,
)
_VALUE_AFTER = re.compile(r"""^\s*(?:(?:=|:)\s*\S|(?:is|equals?)\b\s*\S|['"\u2018\u2019\u201c\u201d])""", re.IGNORECASE)
_DATE_LIKE = re.compile(r"\b(?:19|20)\d{2}\b|\b\d{1,2}[/-]\d{1,2}[/-]\d{2,4}\b")
_DATE_WORDS = re.compile(r"\b(?:date|dates|day|days|period|range|year|years|month|months|quarter|week|weeks|time)\b", re.IGNORECASE)
_SYNONYMS = {"quantity": ("qty", "qtys")}


def clarify_mode(db_id: str) -> str:
    """``"apply"`` when ``auto_clarify_apply`` is on for the database, else ``"shadow"`` (log only). Never raises."""
    try:
        from src.utils.feature_flags import is_db_feature_enabled

        return "apply" if is_db_feature_enabled(FLAG, db_id) else "shadow"
    except Exception as exc:  # noqa: BLE001 - on any doubt the check only logs
        logger.debug("Clarify mode unreadable for %s: %s", db_id, exc)
        return "shadow"


def is_range_value(param: str) -> bool:
    """A date, period or year: a value that can safely be left open by including every one."""
    return _DATE_WORDS.search(param or "") is not None


def _forms(word: str) -> set[str]:
    base = word.strip().lower()
    forms = {base, f"{base}s", f"{base}es"}
    if base.endswith("y"):
        forms.add(f"{base[:-1]}ies")
    forms.update(_SYNONYMS.get(base, ()))
    return forms


def _mentions(word: str, question: str) -> bool:
    """The question uses this word (any simple form of it); for ``country`` a named country counts too."""
    if word.strip().lower() == "country":
        try:
            from src.sql.country_guard import country_spellings

            if country_spellings(question):
                return True
        except Exception as exc:  # noqa: BLE001 - the word check below still works
            logger.debug("Country spellings unavailable: %s", exc)
        forms = _forms("country") | {"countries"}
    else:
        forms = _forms(word)
    pattern = r"(?<![A-Za-z0-9_])(?:" + "|".join(re.escape(f) for f in sorted(forms, key=len, reverse=True)) + r")(?![A-Za-z0-9_])"
    return re.search(pattern, question, re.IGNORECASE) is not None


def _value_given(param: str, question: str, after: str) -> bool:
    low = param.lower()
    if _VALUE_AFTER.match(after):
        return True
    if "country" in low:
        return _named_country(question)
    if _DATE_WORDS.search(low):
        return _DATE_LIKE.search(question) is not None
    return False


def _named_country(question: str) -> bool:
    try:
        from src.sql.country_guard import country_spellings

        return bool(country_spellings(question))
    except Exception:  # noqa: BLE001 - cannot tell: do not claim a country was given
        return False


def missing_value_prompts(question: str, glossary_rows: list[dict[str, Any]] | None = None) -> list[str]:
    """The things the question asks for but does not give (``["country", "date range"]``); ``[]`` when it is complete."""
    missing: list[str] = []
    for match in _SELECTED.finditer(question or ""):
        phrase = match.group(1).strip()
        after = (question or "")[match.end():]
        params = [p.strip() for p in re.split(r"\s+and\s+|\s*,\s*", phrase)]
        for index, param in enumerate(params):
            if not param or len(param.split()) > MAX_PARAM_WORDS:
                continue
            # Only the last name in "a selected year and data source" has text right after it.
            if _value_given(param, question, after if index == len(params) - 1 else ""):
                continue
            if param.lower() not in (m.lower() for m in missing):
                missing.append(param)
    for row in glossary_rows or []:
        for term in row.get("terms", []):
            pattern = re.compile(
                rf"\bfor\s+(?:a|an|one)\s+(?:single\s+)?{re.escape(term.strip())}\b(?=\s*(?:[,.;:?!]|$|\b(?:show|list|display|give|find|get|what|and|with\s+its)\b))",
                re.IGNORECASE,
            )
            if pattern.search(question or "") and term not in missing:
                missing.append(term.strip())
    return missing


def _sentences(text: str) -> list[str]:
    return [p.strip() for p in re.split(r"(?<=[.!?])\s+", text.strip()) if p.strip()]


def policy_body(row: dict[str, Any]) -> str:
    """The policy's own explanation of an ambiguous word, without its "Ambiguous word." label and its "Ask ..." instruction."""
    return " ".join(
        sentence for sentence in _sentences(str(row.get("meaning", ""))) if not re.match(r"(?i)\s*(?:ambiguous\b|ask\b)", sentence)
    )


def ambiguous_matches(
    question: str, ambiguous_rows: list[dict[str, Any]], glossary_rows: list[dict[str, Any]] | None = None
) -> list[tuple[dict[str, Any], str]]:
    """``[(policy row, the word used)]`` for each ambiguous word the user used on its own while mixing the two things the policy names."""
    found: list[tuple[dict[str, Any], str]] = []
    longer = []
    for row in glossary_rows or []:
        for term in row.get("terms", []):
            for m in _phrase_pattern(term.strip()).finditer(question or ""):
                longer.append((m.start(), m.end()))
    for row in ambiguous_rows:
        mixes = row.get("mixes") or []
        if len(mixes) != 2 or not all(_mentions(word, question) for word in mixes):
            continue
        for term in row.get("terms", []):
            spans = [(m.start(), m.end()) for m in _phrase_pattern(term.strip()).finditer(question or "")]
            alone = [s for s in spans if not any(ls <= s[0] and s[1] <= le and (le - ls) > (s[1] - s[0]) for ls, le in longer)]
            if not alone:
                continue
            found.append((row, term.strip()))
            break
    return found


def ambiguous_term_prompts(
    question: str, ambiguous_rows: list[dict[str, Any]], glossary_rows: list[dict[str, Any]] | None = None
) -> list[str]:
    """One question per ambiguous word the user used on its own while mixing the two things the policy names."""
    return [
        f'In this database "{term}" can mean more than one thing. {policy_body(row)} Which one do you mean?'.replace("  ", " ")
        for row, term in ambiguous_matches(question, ambiguous_rows, glossary_rows)
    ]


def build_message(ambiguous: list[str], missing: list[str]) -> str:
    """The reply that asks the user: ambiguous words first, then the missing values."""
    parts = list(ambiguous)
    if missing:
        listed = missing[0] if len(missing) == 1 else ", ".join(missing[:-1]) + " and " + missing[-1]
        parts.append(
            f"To answer this I need {listed}. Please send {'it' if len(missing) == 1 else 'them'} "
            "and I will run the question."
        )
    return " ".join(parts)


def clarification_for(question: str, db_id: str) -> str | None:
    """The message to send instead of running the question, or ``None`` (off, nothing to ask, or any doubt). Never raises."""
    try:
        if not question:
            return None
        glossary = load_policy_glossary(db_id)
        missing = missing_value_prompts(question, glossary)
        ambiguous = ambiguous_term_prompts(question, load_policy_ambiguous_terms(db_id), glossary)
        if not missing and not ambiguous:
            return None
        if clarify_mode(db_id) != "apply":
            logger.info("clarify_shadow: would ask for missing=%s ambiguous=%d for %s (not applied).", missing, len(ambiguous), db_id)
            return None
        logger.info("clarify_applied: asking for missing=%s ambiguous=%d for %s.", missing, len(ambiguous), db_id)
        return build_message(ambiguous, missing)
    except Exception as exc:  # noqa: BLE001 - an extra step: the question carries on without it
        logger.debug("Clarification skipped: %s", exc)
        return None


__all__ = [
    "FLAG",
    "ambiguous_matches",
    "ambiguous_term_prompts",
    "build_message",
    "clarification_for",
    "clarify_mode",
    "is_range_value",
    "missing_value_prompts",
    "policy_body",
]
