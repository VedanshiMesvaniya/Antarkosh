"""The shipped provider chains use only live free models, keep every task, and reasoning models get room to answer."""

from __future__ import annotations

from pathlib import Path

import pytest
import yaml

from src.core.config import settings
from src.core.provider_client import DEFAULT_ROUTES, MIN_THINKING_MAX_TOKENS, effective_max_tokens

CONFIG = yaml.safe_load((Path(__file__).resolve().parents[2] / "config" / "providers.yaml").read_text(encoding="utf-8"))

# Verified dead on 2026-11-05 / 2026-12-14 (404/410 EOL / removed / replaced): none may come back by accident.
DEAD = {
    "meta-llama/llama-3.3-70b-instruct:free", "qwen/qwq-32b:free", "qwen/qwen3.6-plus-preview:free", "openai/gpt-oss-120b:free",
    "meta-llama/llama-3.2-11b-vision-instruct:free", "meta/llama-3.2-11b-vision-instruct", "qwen/qwen3.6-27b",
    "openai/gpt-oss-20b",
}
PROVIDERS = {"gemini", "groq", "nvidia_nim", "openrouter"}
SQL_TASKS = {"reasoning", "repair"}


def all_pairs():
    for task, spec in CONFIG["tasks"].items():
        for p in spec["providers"]:
            yield task, p["provider"], p["model"], p["priority"]


def test_every_task_is_kept_and_no_dead_model_is_configured_anywhere():
    assert set(CONFIG["tasks"]) == {
        "semantic_classification", "ocr_vision", "layout_analysis", "table_extraction", "chart_analysis", "image_understanding",
        "general_qa", "reasoning", "extraction", "summarization", "fast_support", "chat_title", "classification", "repair",
        "synthesis", "micro_synthesis", "schema_sync",
    }
    for task, provider, model, _ in all_pairs():
        assert model not in DEAD and provider in PROVIDERS, (task, provider, model)
    for route in DEFAULT_ROUTES.values():
        assert all(o.model not in DEAD for o in route.options)
    assert settings.openrouter_text_model not in DEAD and settings.openrouter_vision_model not in DEAD
    assert settings.openrouter_text_model.endswith(":free") and settings.openrouter_vision_model.endswith(":free")


def test_priorities_are_one_to_n_and_every_chain_has_more_than_one_provider():
    for task, spec in CONFIG["tasks"].items():
        prios = [p["priority"] for p in spec["providers"]]
        assert prios == list(range(1, len(prios) + 1)), task
        assert len({p["provider"] for p in spec["providers"]}) >= 2, task


def test_openrouter_models_are_free_variants_and_vision_tasks_have_a_vision_model():
    for task, provider, model, _ in all_pairs():
        if provider == "openrouter":
            assert model.endswith(":free"), (task, model)
    for task in ("ocr_vision", "layout_analysis", "table_extraction", "chart_analysis", "image_understanding"):
        models = [p["model"] for p in CONFIG["tasks"][task]["providers"]]
        assert "nvidia/nemotron-3.5-super-vl:free" in models
        assert "google/gemma-4-31b-it:free" in models
        assert "google/gemma-4-26b-a4b-it:free" in models
        assert "nvidia/nemotron-3.5-super-vl-120b-a12b" in models, task


def test_everyday_tasks_go_openrouter_then_groq_gpt_oss_120b_then_nvidia_with_gemini_last():
    for task in ("semantic_classification", "general_qa", "extraction", "summarization", "fast_support", "chat_title", "classification", "micro_synthesis"):
        chain = CONFIG["tasks"][task]["providers"]
        firsts = list(dict.fromkeys(p["provider"] for p in chain))
        assert firsts == ["openrouter", "groq", "nvidia_nim", "gemini"], (task, firsts)
        groq_models = [p["model"] for p in chain if p["provider"] == "groq"]
        assert groq_models == ["openai/gpt-oss-120b"], (task, groq_models)


def test_schema_sync_batches_use_their_own_chain_and_spare_the_interactive_free_quotas():
    from src.sql.sa.meaning_phase import LLM_TASK

    assert LLM_TASK == "schema_sync"
    order = list(dict.fromkeys(p["provider"] for p in CONFIG["tasks"]["schema_sync"]["providers"]))
    assert order[0] == "nvidia_nim" and order[-2:] == ["openrouter", "gemini"]
    groq_models = [p["model"] for p in CONFIG["tasks"]["schema_sync"]["providers"] if p["provider"] == "groq"]
    assert groq_models == ["openai/gpt-oss-120b"]


def test_qwen3_8_27b_is_exclusively_used_for_sql_tasks():
    for task, provider, model, _ in all_pairs():
        if model == "qwen/qwen3.8-27b":
            assert task in SQL_TASKS and provider == "groq", (task, provider, model)
    for task in SQL_TASKS:
        models = [(p["provider"], p["model"]) for p in CONFIG["tasks"][task]["providers"]]
        assert models[0] == ("groq", "qwen/qwen3.8-27b")
    for task_name, route in DEFAULT_ROUTES.items():
        for opt in route.options:
            if opt.model == "qwen/qwen3.8-27b":
                assert task_name in SQL_TASKS and opt.provider_name == "groq", (task_name, opt)


def test_sql_tasks_use_groq_qwen_first_with_gemini_36_flash_fallback_and_synthesis_stays_gemini_first():
    for task in ("reasoning", "repair"):
        chain = CONFIG["tasks"][task]["providers"]
        assert (chain[0]["provider"], chain[0]["model"]) == ("groq", "qwen/qwen3.8-27b"), task
        assert (chain[1]["provider"], chain[1]["model"]) == ("gemini", "gemini-3.6-flash"), task
        assert {p["provider"] for p in chain[2:]} >= {"nvidia_nim", "openrouter"}, task
    assert "nvidia/nemotron-3-ultra-550b-a55b" in [p["model"] for p in CONFIG["tasks"]["reasoning"]["providers"]]

    synth_chain = CONFIG["tasks"]["synthesis"]["providers"]
    assert (synth_chain[0]["provider"], synth_chain[0]["model"]) == ("gemini", "gemini-3.1-flash-lite")
    assert ("groq", "openai/gpt-oss-120b") in [(p["provider"], p["model"]) for p in synth_chain]

    routing = CONFIG["provider_routing"]
    for task in ("reasoning", "repair"):
        assert routing[task]["preferred"] == ["groq", "gemini"]
    assert routing["synthesis"]["preferred"][0] == "gemini"
    assert routing["micro_synthesis"]["preferred"] == ["openrouter", "groq"]


def test_every_gemini_model_matches_clients_thinking_config_support():
    """Gemini <= 3.1 sends thinkingBudget:0 while 3.5+ (including SQL fallback gemini-3.6-flash) sends thinkingLevel."""
    from src.core.provider_client import GeminiProvider

    for task, provider, model, _ in all_pairs():
        if provider == "gemini":
            cfg = GeminiProvider._thinking_config(model)
            assert cfg is not None, (task, model)
            if task in SQL_TASKS:
                assert model == "gemini-3.6-flash" and "thinkingLevel" in cfg
            else:
                assert model == "gemini-3.1-flash-lite" and cfg == {"thinkingBudget": 0}


def test_default_provider_is_auto_so_the_yaml_order_is_not_overridden():
    assert settings.default_provider == "auto"


@pytest.mark.parametrize("model", ["openai/gpt-oss-120b", "qwen/qwen3.8-27b", "nvidia/nemotron-3-ultra-550b-a55b:free", "nvidia/nemotron-3.5-lightning-30b-a3b", "nvidia/nemotron-3.5-super-vl-120b-a12b"])
def test_a_reasoning_model_asked_for_a_short_answer_gets_room_to_think(model: str):
    assert effective_max_tokens(model, 120) == MIN_THINKING_MAX_TOKENS
    assert effective_max_tokens(model, 4096) == 4096  # a bigger request is never lowered
    assert effective_max_tokens(model, MIN_THINKING_MAX_TOKENS) == MIN_THINKING_MAX_TOKENS


@pytest.mark.parametrize("model", ["meta/llama-3.1-70b-instruct", "google/gemma-4-31b-it:free", "", "gemini-3.1-flash-lite"])
def test_other_models_keep_exactly_the_budget_they_asked_for(model: str):
    assert effective_max_tokens(model, 10) == 10 and effective_max_tokens(model, 120) == 120
