"""Provider-agnostic LLM/vision client with automatic cross-provider fallback.

This is the load-bearing infrastructure layer. Every LLM and vision call in the
pipeline goes through ProviderRouter, which:
  1. Selects the best available provider for a given task type
  2. Falls back to the next provider on rate-limit (429) or server error (5xx)
  3. Tracks per-provider rate limits via the RateLimiter
  4. Presents a uniform interface regardless of provider-specific API quirks

Design decision: we use the OpenAI-compatible client for NIM, Groq, and OpenRouter
(they all support the OpenAI chat completions format). Gemini uses its own REST API
via httpx. This avoids pulling in provider-specific SDKs.
"""

from __future__ import annotations

import asyncio
import logging
import re
import time
from dataclasses import dataclass, field
from typing import Any, AsyncGenerator, Protocol, runtime_checkable

import httpx
from openai import AsyncOpenAI

from src.core.config import settings
from src.core.rate_limiter import RateLimiter, get_shared_rate_limiter
from src.models.schemas import TokenUsage
from src.utils.circuit_breaker import CircuitBreakerOpenError, get_shared_circuit_breaker
from src.utils.error_classification import classify_error
from src.utils.query_budget import FINAL_ANSWER_TASKS, QueryBudgetExceededError, get_current_budget_controller
from src.utils.stream_token_counter import StreamTokenCounter, TokenBudgetExceededError
from src.utils.telemetry import log_telemetry

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Shared HTTP clients (created once per process, reused across requests)
# ---------------------------------------------------------------------------
# A ProviderRouter is built fresh per request (so each query gets an isolated
# RateLimiter). If every provider also spun up its own AsyncOpenAI / httpx
# client, those connection pools would never be closed and would accumulate
# across requests, leaking sockets/file descriptors. Instead, the underlying
# clients live at module scope and are shared by all provider instances that
# target the same endpoint — the correct long-lived pattern for httpx clients.

_shared_openai_clients: dict[tuple[str, str], "AsyncOpenAI"] = {}
_shared_gemini_http: "httpx.AsyncClient | None" = None


# ---------------------------------------------------------------------------
# Rate-limit detection
# ---------------------------------------------------------------------------

_MAX_BACKOFF_SECONDS = 60.0


def _rate_limit_retry_after(exc: Exception) -> float | None:
    """Return a backoff duration (seconds) if ``exc`` is a 429, else ``None``.

    Detects a rate-limit response from either the OpenAI SDK (which exposes
    ``status_code``) or a raw ``httpx`` error (``exc.response.status_code``),
    and honours a ``Retry-After`` header when present. Returning ``None`` for
    anything that isn't a 429 keeps ordinary failures (5xx, timeouts) out of
    the cooldown path so they can still be retried normally on the next call.
    """
    status = getattr(exc, "status_code", None)
    response = getattr(exc, "response", None)
    if status is None and response is not None:
        status = getattr(response, "status_code", None)
    if status != 429:
        return None

    retry_after = 5.0
    headers = getattr(response, "headers", None)
    if headers is not None:
        raw = None
        try:
            raw = headers.get("retry-after") or headers.get("Retry-After")
        except Exception:
            raw = None
        if raw:
            try:
                retry_after = float(raw)
            except (TypeError, ValueError):
                retry_after = 5.0
    return min(max(retry_after, 0.0), _MAX_BACKOFF_SECONDS)


# How many times the whole fallback chain may be re-tried after waiting out a
# short backoff, and the longest single wait worth taking. Keeps a transient
# throttle (e.g. a 5s Gemini 429) from hard-failing the request, while bounding
# the extra latency and never waiting on a long cooldown (e.g. a daily cap).
_MAX_FALLBACK_PASSES = 2
_MAX_RETRY_WAIT_SECONDS = 8.0

# Substrings marking a PERMANENT provider failure — a dead/renamed model, an EOL
# slug, or an auth problem. These never recover by waiting, so a provider that
# fails this way is dropped for the rest of the call rather than retried.
_PERMANENT_ERROR_MARKERS = (
    "not found", "end of life", "gone", "does not exist", "invalid model",
    "unauthorized", "forbidden", "no api key", "daily rate limit",
    "tokens per day", "tpd", "daily quota",
)


def _is_transient_failure(exc: Exception) -> bool:
    """True if ``exc`` is a recoverable throttle (429 / short backoff), False if
    it's permanent (404/410/400/401/403, EOL slug, daily cap, unknown error).

    Only transient failures are worth waiting out and retrying; permanent ones
    mean the provider should be dropped from this call entirely.
    """
    status = getattr(exc, "status_code", None)
    response = getattr(exc, "response", None)
    if status is None and response is not None:
        status = getattr(response, "status_code", None)
    low = str(exc).lower()

    if status in (404, 410, 400, 401, 403, 413):
        return False
    if any(marker in low for marker in _PERMANENT_ERROR_MARKERS):
        return False
    if status == 429 or "rate limit" in low or "too many requests" in low \
            or "backoff" in low or "rpm limit" in low or "tpm limit" in low:
        return True
    # Unknown errors (5xx, timeouts): don't retry within the same call — avoid
    # amplifying an outage. They'll be retried naturally on the next request.
    return False


# ---------------------------------------------------------------------------
# Token-usage normalization
# ---------------------------------------------------------------------------
# Each provider reports usage in its own shape. These helpers write a single
# per-call TokenUsage sink so the router can accumulate a uniform total. The
# sink is always freshly created per call, so plain assignment (not +=) is
# correct here — accumulation happens one level up in the router.

def _apply_openai_usage(sink: TokenUsage, usage_obj: Any, *, provider: str, model: str) -> None:
    """Fill a sink from an OpenAI-style usage object.

    ``completion_tokens`` already *includes* any reasoning tokens, so the
    visible output is completion minus reasoning. Reasoning is exposed (when
    present) under ``completion_tokens_details.reasoning_tokens``.
    """
    if usage_obj is None:
        return
    prompt = getattr(usage_obj, "prompt_tokens", 0) or 0
    completion = getattr(usage_obj, "completion_tokens", 0) or 0
    reasoning = 0
    details = getattr(usage_obj, "completion_tokens_details", None)
    if details is not None:
        reasoning = getattr(details, "reasoning_tokens", 0) or 0
    sink.input_tokens = prompt
    sink.output_tokens = max(completion - reasoning, 0)
    sink.thinking_tokens = reasoning
    sink.provider = provider
    sink.model = model


def _apply_gemini_usage(sink: TokenUsage, meta: dict[str, Any] | None, *, provider: str, model: str) -> None:
    """Fill a sink from a Gemini ``usageMetadata`` block.

    Gemini reports thinking separately (``thoughtsTokenCount``) — it is NOT
    folded into ``candidatesTokenCount`` — which matches our shape exactly.
    """
    if not meta:
        return
    sink.input_tokens = meta.get("promptTokenCount", 0) or 0
    sink.output_tokens = meta.get("candidatesTokenCount", 0) or 0
    sink.thinking_tokens = meta.get("thoughtsTokenCount", 0) or 0
    sink.provider = provider
    sink.model = model


# Models that think before they answer spend part of ``max_tokens`` on reasoning. A caller that asks for a short answer (a chat title
# with max_tokens=120) can then get an EMPTY completion: the budget ran out inside the reasoning. A small budget is raised to this floor
# for those models only (the Gemini path already floors every call the same way); the model still stops when it is done.
_THINKING_MODEL_MARKERS = ("gpt-oss", "qwen3", "qwq", "deepseek-r1", "nemotron-3", "nemotron-nano", "magistral")
MIN_THINKING_MAX_TOKENS = 1024


def effective_max_tokens(model: str, max_tokens: int) -> int:
    """``max_tokens``, raised to ``MIN_THINKING_MAX_TOKENS`` for a reasoning model asked for fewer; unchanged for every other model."""
    name = (model or "").lower()
    if max_tokens < MIN_THINKING_MAX_TOKENS and any(marker in name for marker in _THINKING_MODEL_MARKERS):
        return MIN_THINKING_MAX_TOKENS
    return max_tokens


def _log_empty_completion(provider: str, model: str, response: Any, max_tokens: int) -> None:
    """Warn when a model returns no text, saying why (output cut off by max_tokens vs. nothing generated).

    Diagnostics only: never raises and never changes what the caller receives. A reasoning model that spends its whole
    output budget on thinking finishes with reason "length" and empty content, which otherwise looks like a success.
    """
    try:
        choice = response.choices[0]
        message = choice.message
        extra = getattr(message, "model_extra", None) or {}
        reasoning = getattr(message, "reasoning_content", None) or getattr(message, "reasoning", None) \
            or extra.get("reasoning_content") or extra.get("reasoning")
        usage = getattr(response, "usage", None)
        logger.warning(
            "Empty completion from %s/%s: finish_reason=%s, reasoning_text_present=%s, completion_tokens=%s, max_tokens=%s",
            provider,
            model,
            getattr(choice, "finish_reason", None),
            bool(reasoning),
            getattr(usage, "completion_tokens", None),
            max_tokens,
        )
    except Exception as exc:  # noqa: BLE001 - diagnostics must never break a call
        logger.debug("Could not describe empty completion from %s/%s: %s", provider, model, exc)


# ---------------------------------------------------------------------------
# Provider Protocol — the interface all providers implement
# ---------------------------------------------------------------------------

@runtime_checkable
class LLMProvider(Protocol):
    """Protocol for LLM providers — any new provider just implements this."""

    @property
    def name(self) -> str: ...

    @property
    def is_available(self) -> bool: ...

    async def chat(
        self,
        messages: list[dict[str, Any]],
        *,
        model: str,
        temperature: float = 0.0,
        max_tokens: int = 4096,
        response_format: dict[str, str] | None = None,
        usage: TokenUsage | None = None,
    ) -> str: ...

    async def chat_stream(
        self,
        messages: list[dict[str, Any]],
        *,
        model: str,
        temperature: float = 0.0,
        max_tokens: int = 4096,
        usage: TokenUsage | None = None,
    ) -> AsyncGenerator[str, None]: ...

    async def vision(
        self,
        image_data: bytes,
        prompt: str,
        *,
        model: str,
        mime_type: str = "image/png",
        temperature: float = 0.0,
        max_tokens: int = 4096,
    ) -> str: ...


# ---------------------------------------------------------------------------
# Concrete providers
# ---------------------------------------------------------------------------

class OpenAICompatibleProvider:
    """Provider for any OpenAI-compatible API (NIM, Groq, OpenRouter)."""

    def __init__(
        self,
        name: str,
        base_url: str,
        api_key: str,
        rate_limiter: RateLimiter,
        timeout: float = 60.0,
    ) -> None:
        self._name = name
        self._api_keys = [k.strip() for k in (api_key or "").split(",") if k.strip()]
        self._current_key_idx = 0
        self._rate_limiter = rate_limiter
        self._base_url = base_url
        self._timeout = timeout

    @property
    def name(self) -> str:
        return self._name

    @property
    def is_available(self) -> bool:
        return bool(self._api_keys)

    def _get_client_for_key(self, key_str: str) -> AsyncOpenAI:
        cache_key = (self._base_url, key_str)
        client = _shared_openai_clients.get(cache_key)
        if client is None:
            client = AsyncOpenAI(
                base_url=self._base_url,
                api_key=key_str,
                timeout=self._timeout,
                max_retries=0,
            )
            _shared_openai_clients[cache_key] = client
        return client

    def _get_client(self) -> AsyncOpenAI:
        if not self._api_keys:
            return self._get_client_for_key("")
        return self._get_client_for_key(self._api_keys[self._current_key_idx % len(self._api_keys)])

    @staticmethod
    def _is_key_quota_error(exc: Exception) -> bool:
        """True when an OpenAI-compatible key hit a rate or token quota limit."""
        low = str(exc).lower()
        return _rate_limit_retry_after(exc) is not None or "rate limit" in low or "tpd" in low

    def _rotate_key(self) -> None:
        if len(self._api_keys) > 1:
            self._current_key_idx = (self._current_key_idx + 1) % len(self._api_keys)

    async def chat(
        self,
        messages: list[dict[str, Any]],
        *,
        model: str,
        temperature: float = 0.0,
        max_tokens: int = 4096,
        response_format: dict[str, str] | None = None,
        usage: TokenUsage | None = None,
    ) -> str:
        await self._rate_limiter.acquire(self._name)
        max_tokens = effective_max_tokens(model, max_tokens)
        kwargs: dict[str, Any] = {
            "model": model,
            "messages": messages,
            "temperature": temperature,
            "max_tokens": max_tokens,
        }
        if response_format:
            kwargs["response_format"] = response_format

        num_keys = max(len(self._api_keys), 1)
        last_exc: Exception | None = None

        for _ in range(num_keys):
            client = self._get_client()
            try:
                response = await client.chat.completions.create(**kwargs)
                if usage is not None:
                    _apply_openai_usage(usage, getattr(response, "usage", None), provider=self._name, model=model)
                # Proactive round-robin: advance to next key for the next call
                self._rotate_key()
                text = response.choices[0].message.content or ""
                if not text:
                    _log_empty_completion(self._name, model, response, max_tokens)
                return text
            except Exception as e:
                last_exc = e
                if len(self._api_keys) > 1 and self._is_key_quota_error(e):
                    next_idx = (self._current_key_idx + 1) % len(self._api_keys)
                    logger.warning(
                        "Key index %d for provider '%s' rate-limited (%s); rotating to key index %d",
                        self._current_key_idx, self._name, e, next_idx,
                    )
                    self._rotate_key()
                    continue
                raise

        if last_exc is not None:
            raise last_exc
        return ""

    async def chat_stream(
        self,
        messages: list[dict[str, Any]],
        *,
        model: str,
        temperature: float = 0.0,
        max_tokens: int = 4096,
        usage: TokenUsage | None = None,
    ) -> AsyncGenerator[str, None]:
        await self._rate_limiter.acquire(self._name)
        kwargs: dict[str, Any] = {
            "model": model,
            "messages": messages,
            "temperature": temperature,
            "max_tokens": effective_max_tokens(model, max_tokens),
            "stream": True,
        }
        # Usage is not sent during a stream unless explicitly requested; it then
        # arrives in a final chunk whose `choices` list is empty.
        if usage is not None:
            kwargs["stream_options"] = {"include_usage": True}

        num_keys = max(len(self._api_keys), 1)
        last_exc: Exception | None = None
        for _ in range(num_keys):
            client = self._get_client()
            emitted = False
            try:
                response = await client.chat.completions.create(**kwargs)
                self._rotate_key()
                # Explicitly close the stream in a finally so a client disconnect /
                # stop-generation (which throws GeneratorExit in here) releases the HTTP
                # connection back to the shared pool instead of leaking it until GC.
                try:
                    async for chunk in response:
                        if chunk.choices and chunk.choices[0].delta.content:
                            emitted = True
                            yield chunk.choices[0].delta.content
                        if usage is not None and getattr(chunk, "usage", None):
                            _apply_openai_usage(usage, chunk.usage, provider=self._name, model=model)
                finally:
                    close = getattr(response, "close", None)
                    if close is not None:
                        try:
                            await close()
                        except Exception:
                            pass
                return
            except Exception as e:
                last_exc = e
                if not emitted and len(self._api_keys) > 1 and self._is_key_quota_error(e):
                    next_idx = (self._current_key_idx + 1) % len(self._api_keys)
                    logger.warning(
                        "Key index %d for provider '%s' stream rate-limited (%s); rotating to key index %d",
                        self._current_key_idx, self._name, e, next_idx,
                    )
                    self._rotate_key()
                    continue
                raise

        if last_exc is not None:
            raise last_exc

    async def vision(
        self,
        image_data: bytes,
        prompt: str,
        *,
        model: str,
        mime_type: str = "image/png",
        temperature: float = 0.0,
        max_tokens: int = 4096,
    ) -> str:
        import base64

        await self._rate_limiter.acquire(self._name)
        b64 = base64.b64encode(image_data).decode()
        messages = [
            {
                "role": "user",
                "content": [
                    {"type": "text", "text": prompt},
                    {
                        "type": "image_url",
                        "image_url": {"url": f"data:{mime_type};base64,{b64}"},
                    },
                ],
            }
        ]
        num_keys = max(len(self._api_keys), 1)
        last_exc: Exception | None = None
        for _ in range(num_keys):
            client = self._get_client()
            try:
                response = await client.chat.completions.create(
                    model=model,
                    messages=messages,
                    temperature=temperature,
                    max_tokens=effective_max_tokens(model, max_tokens),
                )
                self._rotate_key()
                return response.choices[0].message.content or ""
            except Exception as e:
                last_exc = e
                if len(self._api_keys) > 1 and self._is_key_quota_error(e):
                    next_idx = (self._current_key_idx + 1) % len(self._api_keys)
                    logger.warning(
                        "Key index %d for provider '%s' vision rate-limited (%s); rotating to key index %d",
                        self._current_key_idx, self._name, e, next_idx,
                    )
                    self._rotate_key()
                    continue
                raise

        if last_exc is not None:
            raise last_exc
        return ""


class GeminiProvider:
    """Provider for Google Gemini via the REST API (AI Studio free tier)."""

    BASE_URL = "https://generativelanguage.googleapis.com/v1beta"

    def __init__(self, rate_limiter: RateLimiter) -> None:
        # GEMINI_API_KEY may hold several comma-separated keys; calls rotate across them (a single key behaves as before).
        self._api_keys = [k.strip() for k in (settings.gemini_api_key or "").split(",") if k.strip()]
        self._key_idx = 0
        self._rate_limiter = rate_limiter
        self._http: httpx.AsyncClient | None = None

    @property
    def _api_key(self) -> str:
        """The key the next call uses (the first key when only one is configured)."""
        if not self._api_keys:
            return ""
        return self._api_keys[self._key_idx % len(self._api_keys)]

    @_api_key.setter
    def _api_key(self, value: str) -> None:
        self._api_keys = [k.strip() for k in (value or "").split(",") if k.strip()]
        self._key_idx = 0

    @property
    def name(self) -> str:
        return "gemini"

    @property
    def is_available(self) -> bool:
        return bool(self._api_keys)

    def _get_http(self) -> httpx.AsyncClient:
        # An injected/pre-set client (tests) always wins. Otherwise reuse a
        # process-wide httpx client so per-request routers don't each leak a
        # fresh connection pool.
        if self._http is not None and not getattr(self._http, "is_closed", False):
            return self._http
        global _shared_gemini_http
        if _shared_gemini_http is None or _shared_gemini_http.is_closed:
            _shared_gemini_http = httpx.AsyncClient(timeout=httpx.Timeout(60.0, connect=10.0))
        self._http = _shared_gemini_http
        return _shared_gemini_http

    @staticmethod
    def _thinking_config(model: str) -> dict[str, Any] | None:
        """Return model-appropriate thinkingConfig for Gemini models.

        Gemini 2.5 and 3.0/3.1 disable thinking via ``thinkingBudget: 0`` so
        reasoning tokens do not cut off visible output. Gemini 3.5 / 3.6+ and
        newer deprecated ``thinkingBudget`` and require ``thinkingLevel``.
        """
        m = (model or "").lower()
        match = re.search(r"gemini-(\d+)(?:\.(\d+))?", m)
        if not match:
            return None
        major = int(match.group(1))
        minor_raw = match.group(2)
        if major == 2 and int(minor_raw or 0) >= 5:
            return {"thinkingBudget": 0}
        if major == 3 and minor_raw in ("0", "1"):
            return {"thinkingBudget": 0}
        if major >= 3:
            return {"thinkingLevel": "minimal"}
        return None

    @classmethod
    def _build_generation_config(
        cls,
        *,
        model: str,
        temperature: float,
        max_tokens: int,
        response_format: dict[str, str] | None = None,
    ) -> dict[str, Any]:
        # Floor the output budget so short callers (e.g. max_tokens=10) still get
        # a usable answer without reasoning truncation.
        config: dict[str, Any] = {
            "temperature": temperature,
            "maxOutputTokens": max(max_tokens, 1024),
        }
        thinking_cfg = cls._thinking_config(model)
        if thinking_cfg is not None:
            config["thinkingConfig"] = thinking_cfg
        if response_format and response_format.get("type") == "json_object":
            config["responseMimeType"] = "application/json"
        return config

    def _rotate_key(self) -> None:
        if len(self._api_keys) > 1:
            self._key_idx = (self._key_idx + 1) % len(self._api_keys)

    async def chat(
        self,
        messages: list[dict[str, Any]],
        *,
        model: str,
        temperature: float = 0.0,
        max_tokens: int = 4096,
        response_format: dict[str, str] | None = None,
        usage: TokenUsage | None = None,
    ) -> str:
        await self._rate_limiter.acquire(self.name)
        http = self._get_http()

        # Convert OpenAI-style messages to Gemini format
        contents = []
        system_instruction = None
        for msg in messages:
            if msg["role"] == "system":
                system_instruction = msg["content"]
            else:
                role = "user" if msg["role"] == "user" else "model"
                contents.append({"role": role, "parts": [{"text": msg["content"]}]})

        body: dict[str, Any] = {
            "contents": contents,
            "generationConfig": self._build_generation_config(
                model=model,
                temperature=temperature,
                max_tokens=max_tokens,
                response_format=response_format,
            ),
        }
        if system_instruction:
            body["systemInstruction"] = {"parts": [{"text": system_instruction}]}

        num_keys = max(len(self._api_keys), 1)
        data: dict[str, Any] | None = None
        last_exc: Exception | None = None
        for _ in range(num_keys):
            key = self._api_key
            url = f"{self.BASE_URL}/models/{model}:generateContent"
            headers = {"x-goog-api-key": key}
            try:
                resp = await http.post(url, json=body, headers=headers)
                resp.raise_for_status()
                data = resp.json()
            except httpx.HTTPStatusError as exc:
                # Quota hit on this key: try the next one. Any other error (or a single key) behaves exactly as before.
                if len(self._api_keys) > 1 and exc.response.status_code == 429:
                    logger.warning(
                        "Gemini key index %d is rate-limited; rotating to key index %d",
                        self._key_idx % len(self._api_keys), (self._key_idx + 1) % len(self._api_keys),
                    )
                    self._rotate_key()
                    last_exc = exc
                    continue
                raise
            # Spread the load: the next call starts on the next key.
            self._rotate_key()
            break
        if data is None:
            assert last_exc is not None
            raise last_exc

        if usage is not None:
            _apply_gemini_usage(usage, data.get("usageMetadata"), provider=self.name, model=model)
        return self._extract_gemini_text(data)

    async def chat_stream(
        self,
        messages: list[dict[str, Any]],
        *,
        model: str,
        temperature: float = 0.0,
        max_tokens: int = 4096,
        usage: TokenUsage | None = None,
    ) -> AsyncGenerator[str, None]:
        import json
        await self._rate_limiter.acquire(self.name)
        http = self._get_http()

        contents = []
        system_instruction = None
        for msg in messages:
            if msg["role"] == "system":
                system_instruction = msg["content"]
            else:
                role = "user" if msg["role"] == "user" else "model"
                contents.append({"role": role, "parts": [{"text": msg["content"]}]})

        body: dict[str, Any] = {
            "contents": contents,
            "generationConfig": self._build_generation_config(
                model=model,
                temperature=temperature,
                max_tokens=max_tokens,
            ),
        }
        if system_instruction:
            body["systemInstruction"] = {"parts": [{"text": system_instruction}]}

        num_keys = max(len(self._api_keys), 1)
        last_exc: Exception | None = None
        for _ in range(num_keys):
            key = self._api_key
            url = f"{self.BASE_URL}/models/{model}:streamGenerateContent?alt=sse"
            headers = {"x-goog-api-key": key}
            emitted = False
            try:
                async with http.stream("POST", url, json=body, headers=headers) as resp:
                    resp.raise_for_status()
                    self._rotate_key()
                    async for line in resp.aiter_lines():
                        if line.startswith("data: "):
                            data_str = line[6:]
                            if data_str.strip() == "[DONE]":
                                continue
                            try:
                                data = json.loads(data_str)
                                text = self._extract_gemini_text(data)
                                if text:
                                    emitted = True
                                    yield text
                                # Gemini streams cumulative usage on each SSE frame; the
                                # last one carries the final totals, so overwriting as we
                                # go leaves the correct end state.
                                if usage is not None and "usageMetadata" in data:
                                    _apply_gemini_usage(usage, data["usageMetadata"], provider=self.name, model=model)
                            except json.JSONDecodeError:
                                pass
                return
            except httpx.HTTPStatusError as exc:
                if not emitted and len(self._api_keys) > 1 and exc.response.status_code == 429:
                    logger.warning(
                        "Gemini key index %d stream rate-limited; rotating to key index %d",
                        self._key_idx % len(self._api_keys), (self._key_idx + 1) % len(self._api_keys),
                    )
                    self._rotate_key()
                    last_exc = exc
                    continue
                raise
        if last_exc is not None:
            raise last_exc

    async def vision(
        self,
        image_data: bytes,
        prompt: str,
        *,
        model: str,
        mime_type: str = "image/png",
        temperature: float = 0.0,
        max_tokens: int = 4096,
    ) -> str:
        import base64

        await self._rate_limiter.acquire(self.name)
        http = self._get_http()
        b64 = base64.b64encode(image_data).decode()

        body: dict[str, Any] = {
            "contents": [
                {
                    "role": "user",
                    "parts": [
                        {"text": prompt},
                        {"inlineData": {"mimeType": mime_type, "data": b64}},
                    ],
                }
            ],
            "generationConfig": self._build_generation_config(
                model=model,
                temperature=temperature,
                max_tokens=max_tokens,
            ),
        }

        num_keys = max(len(self._api_keys), 1)
        data: dict[str, Any] | None = None
        last_exc: Exception | None = None
        for _ in range(num_keys):
            key = self._api_key
            url = f"{self.BASE_URL}/models/{model}:generateContent"
            headers = {"x-goog-api-key": key}
            try:
                resp = await http.post(url, json=body, headers=headers)
                resp.raise_for_status()
                data = resp.json()
            except httpx.HTTPStatusError as exc:
                if len(self._api_keys) > 1 and exc.response.status_code == 429:
                    logger.warning(
                        "Gemini key index %d vision rate-limited; rotating to key index %d",
                        self._key_idx % len(self._api_keys), (self._key_idx + 1) % len(self._api_keys),
                    )
                    self._rotate_key()
                    last_exc = exc
                    continue
                raise
            self._rotate_key()
            break
        if data is None:
            assert last_exc is not None
            raise last_exc

        return self._extract_gemini_text(data)

    @staticmethod
    def _extract_gemini_text(data: dict[str, Any]) -> str:
        """Extract text from a Gemini response, handling thinking-model multi-part output.

        Thinking models (2.5 Flash) return parts like:
          [{"thought": true, ...}, {"text": "actual response"}]
        We want the last part that has a 'text' key and is NOT a thought.
        """
        try:
            parts = data["candidates"][0]["content"]["parts"]
            # Find the last non-thought text part
            for part in reversed(parts):
                if "text" in part and not part.get("thought", False):
                    return part["text"]
            # Fallback: any part with text
            for part in parts:
                if "text" in part:
                    return part["text"]
            return ""
        except (KeyError, IndexError):
            logger.error("Unexpected Gemini response structure: %s", data)
            return ""


# ---------------------------------------------------------------------------
# Task-based routing configuration
# ---------------------------------------------------------------------------

@dataclass
class ProviderOption:
    """A single provider+model pair for a specific task."""
    provider_name: str
    model: str
    priority: int = 0


@dataclass
class TaskRoute:
    """Ordered fallback chain for a specific task type."""
    options: list[ProviderOption] = field(default_factory=list)


# Tasks that require a vision-capable model. When a user pins a provider that
# isn't already in one of these routes (e.g. OpenRouter), we must select a
# vision model, not a text model, or the call will fail.
_VISION_TASKS = frozenset({
    "ocr_vision",
    "layout_analysis",
    "table_extraction",
    "chart_analysis",
    "image_understanding",
})


# Default routing — the "Frankenstein pipeline" from Section 7 of the arch doc.
DEFAULT_ROUTES: dict[str, TaskRoute] = {
    "semantic_classification": TaskRoute([
        ProviderOption("openrouter", "google/gemma-4-31b-it:free", 1),
        ProviderOption("openrouter", "google/gemma-4-26b-a4b-it:free", 2),
        ProviderOption("groq", "openai/gpt-oss-120b", 3),
        ProviderOption("nvidia_nim", "nvidia/nemotron-3.5-lightning-30b-a3b", 4),
        ProviderOption("gemini", "gemini-3.1-flash-lite", 5),
    ]),
    "ocr_vision": TaskRoute([
        ProviderOption("openrouter", "nvidia/nemotron-3.5-super-vl:free", 1),
        ProviderOption("openrouter", "google/gemma-4-31b-it:free", 2),
        ProviderOption("openrouter", "google/gemma-4-26b-a4b-it:free", 3),
        ProviderOption("nvidia_nim", "nvidia/nemotron-3.5-super-vl-120b-a12b", 4),
        ProviderOption("gemini", "gemini-3.1-flash-lite", 5),
    ]),
    "layout_analysis": TaskRoute([
        ProviderOption("openrouter", "nvidia/nemotron-3.5-super-vl:free", 1),
        ProviderOption("openrouter", "google/gemma-4-31b-it:free", 2),
        ProviderOption("openrouter", "google/gemma-4-26b-a4b-it:free", 3),
        ProviderOption("nvidia_nim", "nvidia/nemotron-3.5-super-vl-120b-a12b", 4),
        ProviderOption("gemini", "gemini-3.1-flash-lite", 5),
    ]),
    "table_extraction": TaskRoute([
        ProviderOption("openrouter", "nvidia/nemotron-3.5-super-vl:free", 1),
        ProviderOption("openrouter", "google/gemma-4-31b-it:free", 2),
        ProviderOption("openrouter", "google/gemma-4-26b-a4b-it:free", 3),
        ProviderOption("nvidia_nim", "nvidia/nemotron-3.5-super-vl-120b-a12b", 4),
        ProviderOption("gemini", "gemini-3.1-flash-lite", 5),
    ]),
    "chart_analysis": TaskRoute([
        ProviderOption("openrouter", "nvidia/nemotron-3.5-super-vl:free", 1),
        ProviderOption("openrouter", "google/gemma-4-31b-it:free", 2),
        ProviderOption("openrouter", "google/gemma-4-26b-a4b-it:free", 3),
        ProviderOption("nvidia_nim", "nvidia/nemotron-3.5-super-vl-120b-a12b", 4),
        ProviderOption("gemini", "gemini-3.1-flash-lite", 5),
    ]),
    "image_understanding": TaskRoute([
        ProviderOption("openrouter", "nvidia/nemotron-3.5-super-vl:free", 1),
        ProviderOption("openrouter", "google/gemma-4-31b-it:free", 2),
        ProviderOption("openrouter", "google/gemma-4-26b-a4b-it:free", 3),
        ProviderOption("nvidia_nim", "nvidia/nemotron-3.5-super-vl-120b-a12b", 4),
        ProviderOption("gemini", "gemini-3.1-flash-lite", 5),
    ]),
    "general_qa": TaskRoute([
        ProviderOption("openrouter", "google/gemma-4-31b-it:free", 1),
        ProviderOption("openrouter", "google/gemma-4-26b-a4b-it:free", 2),
        ProviderOption("groq", "openai/gpt-oss-120b", 3),
        ProviderOption("nvidia_nim", "nvidia/nemotron-3.5-lightning-30b-a3b", 4),
        ProviderOption("gemini", "gemini-3.1-flash-lite", 5),
    ]),
    "reasoning": TaskRoute([
        ProviderOption("groq", "qwen/qwen3.8-27b", 1),
        ProviderOption("gemini", "gemini-3.6-flash", 2),
        ProviderOption("nvidia_nim", "nvidia/nemotron-3-ultra-550b-a55b", 3),
        ProviderOption("openrouter", "nvidia/nemotron-3-ultra-550b-a55b:free", 4),
        ProviderOption("openrouter", "google/gemma-4-31b-it:free", 5),
    ]),
    "repair": TaskRoute([
        ProviderOption("groq", "qwen/qwen3.8-27b", 1),
        ProviderOption("gemini", "gemini-3.6-flash", 2),
        ProviderOption("nvidia_nim", "nvidia/nemotron-3-ultra-550b-a55b", 3),
        ProviderOption("nvidia_nim", "nvidia/nemotron-3.5-lightning-30b-a3b", 4),
        ProviderOption("openrouter", "nvidia/nemotron-3-ultra-550b-a55b:free", 5),
        ProviderOption("openrouter", "google/gemma-4-31b-it:free", 6),
    ]),
    "synthesis": TaskRoute([
        ProviderOption("gemini", "gemini-3.1-flash-lite", 1),
        ProviderOption("nvidia_nim", "nvidia/nemotron-3.5-lightning-30b-a3b", 2),
        ProviderOption("nvidia_nim", "nvidia/nemotron-3-ultra-550b-a55b", 3),
        ProviderOption("openrouter", "google/gemma-4-31b-it:free", 4),
        ProviderOption("groq", "openai/gpt-oss-120b", 5),
    ]),
    "micro_synthesis": TaskRoute([
        ProviderOption("openrouter", "google/gemma-4-31b-it:free", 1),
        ProviderOption("openrouter", "google/gemma-4-26b-a4b-it:free", 2),
        ProviderOption("groq", "openai/gpt-oss-120b", 3),
        ProviderOption("nvidia_nim", "nvidia/nemotron-3.5-lightning-30b-a3b", 4),
        ProviderOption("gemini", "gemini-3.1-flash-lite", 5),
    ]),
    "extraction": TaskRoute([
        ProviderOption("openrouter", "google/gemma-4-31b-it:free", 1),
        ProviderOption("openrouter", "google/gemma-4-26b-a4b-it:free", 2),
        ProviderOption("groq", "openai/gpt-oss-120b", 3),
        ProviderOption("nvidia_nim", "nvidia/nemotron-3.5-lightning-30b-a3b", 4),
        ProviderOption("gemini", "gemini-3.1-flash-lite", 5),
    ]),
    "summarization": TaskRoute([
        ProviderOption("openrouter", "google/gemma-4-31b-it:free", 1),
        ProviderOption("openrouter", "google/gemma-4-26b-a4b-it:free", 2),
        ProviderOption("groq", "openai/gpt-oss-120b", 3),
        ProviderOption("nvidia_nim", "nvidia/nemotron-3.5-lightning-30b-a3b", 4),
        ProviderOption("gemini", "gemini-3.1-flash-lite", 5),
    ]),
    "fast_support": TaskRoute([
        ProviderOption("openrouter", "google/gemma-4-31b-it:free", 1),
        ProviderOption("openrouter", "google/gemma-4-26b-a4b-it:free", 2),
        ProviderOption("groq", "openai/gpt-oss-120b", 3),
        ProviderOption("nvidia_nim", "nvidia/nemotron-3.5-lightning-30b-a3b", 4),
        ProviderOption("gemini", "gemini-3.1-flash-lite", 5),
    ]),
    "chat_title": TaskRoute([
        ProviderOption("openrouter", "google/gemma-4-31b-it:free", 1),
        ProviderOption("openrouter", "google/gemma-4-26b-a4b-it:free", 2),
        ProviderOption("groq", "openai/gpt-oss-120b", 3),
        ProviderOption("nvidia_nim", "nvidia/nemotron-3.5-lightning-30b-a3b", 4),
        ProviderOption("gemini", "gemini-3.1-flash-lite", 5),
    ]),
}

DEFAULT_TASK_ROUTING: dict[str, dict[str, list[str]]] = {
    "reasoning": {
        "preferred": ["groq", "gemini"],
        "fallback": ["nvidia_nim", "openrouter"],
    },
    "repair": {
        "preferred": ["groq", "gemini"],
        "fallback": ["nvidia_nim", "openrouter"],
    },
    "synthesis": {
        "preferred": ["gemini", "nvidia_nim"],
        "fallback": ["openrouter", "groq"],
    },
    "micro_synthesis": {
        "preferred": ["openrouter", "groq"],
        "fallback": ["nvidia_nim", "gemini"],
    },
}

_shared_task_routing: dict[str, dict[str, list[str]]] | None = None


def get_task_routing_rules() -> dict[str, dict[str, list[str]]]:
    """Return task routing rules parsed from providers.yaml (or defaults)."""
    global _shared_task_routing
    if _shared_task_routing is None:
        try:
            from src.core.config import load_provider_config
            raw = load_provider_config()
            routes = raw.get("provider_routing")
            if routes and isinstance(routes, dict):
                _shared_task_routing = routes
            else:
                _shared_task_routing = DEFAULT_TASK_ROUTING
        except Exception:
            _shared_task_routing = DEFAULT_TASK_ROUTING
    return _shared_task_routing


# ---------------------------------------------------------------------------
# Process-wide shared infrastructure
# ---------------------------------------------------------------------------
# The rate limiter, the provider instances, and the parsed YAML routes are all
# process-scoped: they carry no per-request state and are expensive to rebuild
# (the routes require a YAML parse; the limiter's quota tracking is only
# meaningful when shared). A ProviderRouter is still constructed per request,
# but it is now a thin handle over this shared infrastructure — the only state
# it owns per request is token accounting (``usage``), ``last_used``, and the
# soft-pin preference. This is what makes 429 backoff and RPM/RPD limits span
# requests while keeping per-answer cost isolated.

_shared_providers: dict[str, "LLMProvider"] | None = None
_shared_routes: dict[str, TaskRoute] | None = None


def _build_providers(rate_limiter: RateLimiter) -> dict[str, "LLMProvider"]:
    """Construct every provider whose API key is configured."""
    providers: dict[str, LLMProvider] = {}
    if settings.gemini_api_key:
        providers["gemini"] = GeminiProvider(rate_limiter)
    if settings.nvidia_nim_api_key:
        providers["nvidia_nim"] = OpenAICompatibleProvider(
            name="nvidia_nim",
            base_url="https://integrate.api.nvidia.com/v1",
            api_key=settings.nvidia_nim_api_key,
            rate_limiter=rate_limiter,
        )
    if settings.groq_api_key:
        providers["groq"] = OpenAICompatibleProvider(
            name="groq",
            base_url="https://api.groq.com/openai/v1",
            api_key=settings.groq_api_key,
            rate_limiter=rate_limiter,
        )
    if settings.openrouter_api_key:
        providers["openrouter"] = OpenAICompatibleProvider(
            name="openrouter",
            base_url="https://openrouter.ai/api/v1",
            api_key=settings.openrouter_api_key,
            rate_limiter=rate_limiter,
        )
    return providers


def get_shared_providers() -> dict[str, "LLMProvider"]:
    """Return the process-wide provider instances, built once against the shared limiter."""
    global _shared_providers
    if _shared_providers is None:
        _shared_providers = _build_providers(get_shared_rate_limiter())
    return _shared_providers


def get_shared_routes() -> dict[str, TaskRoute]:
    """Return the task→fallback-chain routes, parsed once from YAML (or defaults)."""
    global _shared_routes
    if _shared_routes is None:
        _shared_routes = ProviderRouter._load_yaml_routes() or DEFAULT_ROUTES
    return _shared_routes


# ---------------------------------------------------------------------------
# Routing for document ingestion (online vision, Gemini first)
# ---------------------------------------------------------------------------

# Every LLM/vision call made while ingesting a document: OCR, layout, tables,
# charts, images, and the document-type classifier.
INGESTION_TASKS = frozenset(_VISION_TASKS | {"semantic_classification"})


def build_ingestion_router() -> "ProviderRouter":
    """Router for document ingestion (OCR, layout, tables, charts, images, classification).

    Embeddings are local, but these calls go to the online provider chain with Gemini
    preferred, falling back through the routes in config/providers.yaml.
    """
    routes = get_shared_routes()
    ingestion_routes = {
        task: routes[task]
        for task in INGESTION_TASKS
        if task in routes
    }
    return ProviderRouter(routes=ingestion_routes, preferred_provider="gemini")


async def stream_with_budget_limit(
    stream_iterable: AsyncGenerator[str, None],
    limit: int = 8000,
    model_name: str = "",
    provider_name: str = "",
    counter: StreamTokenCounter | None = None,
) -> AsyncGenerator[str, None]:
    """Wrap an async text stream with StreamTokenCounter real-time circuit breaking.

    Yields chunks as they arrive. If the token count exceeds hard_limit + safety_buffer,
    interrupts the stream immediately, logs the cutoff, and terminates cleanly.
    """
    if counter is None:
        counter = StreamTokenCounter(
            hard_limit=limit,
            model_name=model_name,
            provider_name=provider_name,
        )

    try:
        async for chunk in stream_iterable:
            if chunk:
                counter.add_chunk(chunk)
                yield chunk

                # Hard Interrupt Check
                if counter.check_limit():
                    logger.warning(
                        "Stream truncated at %d tokens (hard_limit=%d, model=%s/%s)",
                        counter.current_count,
                        counter.hard_limit,
                        provider_name,
                        model_name,
                    )
                    break
    except TokenBudgetExceededError:
        logger.warning(
            "Stream TokenBudgetExceededError at %d tokens (hard_limit=%d)",
            counter.current_count,
            counter.hard_limit,
        )
        return


# ---------------------------------------------------------------------------
# Router — the main entry point for all LLM/vision calls
# ---------------------------------------------------------------------------

class ProviderRouter:
    """Routes LLM/vision calls to the best available provider with auto-fallback.

    Usage:
        router = ProviderRouter()
        result = await router.chat("semantic_classification", messages=[...])
        result = await router.vision("chart_analysis", image_data=img, prompt="Describe this chart")
    """

    def __init__(
        self,
        routes: dict[str, TaskRoute] | None = None,
        preferred_provider: str | None = None,
    ) -> None:
        # Shared, process-scoped infrastructure. The limiter is the important
        # one: quota tracking and 429 backoff must span requests, so every
        # router points at the *same* limiter rather than minting a fresh one.
        # Providers and routes are shared too — they carry no per-request state
        # and rebuilding them (a YAML parse, provider construction) every request
        # was pure waste. Tests still override these instance attributes.
        self._rate_limiter = get_shared_rate_limiter()
        self._routes = dict(routes) if routes is not None else dict(get_shared_routes())
        self._providers: dict[str, LLMProvider] = get_shared_providers()
        # A soft pin: the caller's preferred provider is promoted to the front
        # of every task chain, but the rest of the chain stays intact as
        # fallback. "auto" (or empty) means no pin — use the routes as authored.
        pref = (preferred_provider or "").strip().lower()
        self._preferred_provider: str | None = pref if pref and pref != "auto" else None
        # The provider/model that served the most recent successful call, e.g.
        # "groq/qwen/qwen3.8-27b". Per-request state — callers read this to
        # report which model actually answered (after fallback).
        self.last_used: str = ""
        # Running token total for every LLM call made through this router. Held
        # per router instance (created fresh per request), so it scopes to one
        # query — contextualize + intent + generation all fold in here, giving
        # the true cost of producing the answer. Callers read it at the end.
        self.usage: TokenUsage = TokenUsage()

    @staticmethod
    def _load_yaml_routes() -> dict[str, TaskRoute] | None:
        """Load routing config from config/providers.yaml.

        Returns None if the file is missing or malformed, so the caller
        falls back to DEFAULT_ROUTES.
        """
        from src.core.config import load_provider_config

        try:
            raw = load_provider_config()
            tasks = raw.get("tasks")
            if not tasks:
                return None

            routes: dict[str, TaskRoute] = {}
            for task_name, task_cfg in tasks.items():
                providers = task_cfg.get("providers", [])
                options = [
                    ProviderOption(
                        provider_name=p["provider"],
                        model=p["model"],
                        priority=p.get("priority", 0),
                    )
                    for p in providers
                ]
                routes[task_name] = TaskRoute(options)

            logger.info("Loaded %d task routes from providers.yaml", len(routes))
            return routes
        except Exception as e:
            logger.warning("Failed to parse providers.yaml: %s — using defaults", e)
            return None

    def _get_route(self, task: str) -> TaskRoute:
        """Get the fallback chain for a task, applying task routing v2 and soft provider pin."""
        base = self._routes.get(task, self._routes.get("general_qa", TaskRoute()))
        routed = self._apply_task_routing(base, task)
        return self._apply_preference(routed, task)

    def _apply_task_routing(self, route: TaskRoute, task: str) -> TaskRoute:
        """Re-order provider options based on task-to-provider routing preferences (Phase 13)."""
        from src.utils.feature_flags import is_feature_enabled

        if not is_feature_enabled("provider_routing_v2_enabled"):
            return route

        task_rules = get_task_routing_rules().get(task)
        if not task_rules:
            return route

        preferred_providers = [p.lower() for p in task_rules.get("preferred", [])]
        fallback_providers = [p.lower() for p in task_rules.get("fallback", [])]

        options = list(route.options)
        pref_options = []
        fb_options = []
        other_options = []

        for p_name in preferred_providers:
            for opt in options:
                if opt.provider_name.lower() == p_name and opt not in pref_options:
                    pref_options.append(opt)

        for f_name in fallback_providers:
            for opt in options:
                if opt.provider_name.lower() == f_name and opt not in pref_options and opt not in fb_options:
                    fb_options.append(opt)

        for opt in options:
            if opt not in pref_options and opt not in fb_options:
                other_options.append(opt)

        reordered = pref_options + fb_options + other_options
        merged = [
            ProviderOption(opt.provider_name, opt.model, priority=i + 1)
            for i, opt in enumerate(reordered)
        ]
        return TaskRoute(merged)

    def _apply_preference(self, route: TaskRoute, task: str) -> TaskRoute:
        """Promote the pinned provider to the front of a task's fallback chain.

        Soft-pin semantics:
          * If the pinned provider already appears in the route, its option(s)
            move to the front and everything else stays as fallback.
          * If it doesn't appear but is OpenRouter (an aggregator with no fixed
            per-task model), inject a configurable OpenRouter model — a vision
            model for vision tasks, a text model otherwise.
          * If it can't serve this task at all, leave the route untouched so the
            task still succeeds via its normal chain.
        """
        pref = self._preferred_provider
        if not pref:
            return route

        options = list(route.options)
        existing = [o for o in options if o.provider_name == pref]
        others = [o for o in options if o.provider_name != pref]

        if existing:
            promoted = existing
        elif pref == "openrouter":
            model = (
                settings.openrouter_vision_model
                if task in _VISION_TASKS
                else settings.openrouter_text_model
            )
            if not model:
                return route
            promoted = [ProviderOption("openrouter", model)]
        else:
            # Pinned provider has no model for this task — keep the original
            # chain rather than break the task.
            return route

        # Renumber so promoted options sort ahead of the fallback chain while
        # each group keeps its relative order.
        merged = [
            ProviderOption(opt.provider_name, opt.model, priority=i)
            for i, opt in enumerate(promoted + others)
        ]
        return TaskRoute(merged)

    async def chat(
        self,
        task: str = "general_qa",
        messages: list[dict[str, Any]] | None = None,
        *,
        temperature: float = 0.0,
        max_tokens: int = 4096,
        response_format: dict[str, str] | None = None,
    ) -> str:
        """Route a chat completion through the provider fallback chain.

        A provider that fails *permanently* (dead/renamed model, auth, daily cap)
        is dropped for the rest of this call. If a full pass fails but a provider
        is only briefly throttled, the chain waits out the shortest backoff (up
        to _MAX_RETRY_WAIT_SECONDS) and retries — so a transient 429 no longer
        collapses the whole request.
        """
        if messages is None:
            messages = []
        options = sorted(self._get_route(task).options, key=lambda o: o.priority)
        errors: dict[str, str] = {}
        dead: set[str] = set()

        task_rules = get_task_routing_rules().get(task, {})
        preferred_list = task_rules.get("preferred", [])
        top_preferred = preferred_list[0] if preferred_list else (options[0].provider_name if options else "unknown")

        # Check Query Budget Controller before making calls
        budget_ctrl = get_current_budget_controller()
        is_repair = (task == "repair")
        if budget_ctrl is not None and not budget_ctrl.can_proceed(is_repair=is_repair, is_final=task in FINAL_ANSWER_TASKS):
            status = budget_ctrl.get_budget_status()
            logger.warning("Query budget exhausted before chat call for task '%s': %s", task, status)
            log_telemetry(
                query_id="",
                stage="sql_generation" if task == "reasoning" else ("synthesis" if task in ("general_qa", "summarization", "synthesis", "micro_synthesis") else "llm_call"),
                latency_ms=0.0,
                success=False,
                failure_type="budget_exceeded",
                extra={"task": task, "budget_status": status},
            )
            raise QueryBudgetExceededError(f"Query budget exhausted for query {budget_ctrl.query_id}: {status}")

        cb = get_shared_circuit_breaker()

        for _pass in range(_MAX_FALLBACK_PASSES):
            pending_cb: dict[str, Exception] = {}
            pending_429: dict[str, Exception] = {}
            for idx, option in enumerate(options):
                opt_key = f"{option.provider_name}/{option.model}"
                if opt_key in dead or option.provider_name in dead:
                    continue
                if cb.is_open(option.provider_name):
                    logger.debug(
                        "Circuit breaker is OPEN for provider '%s' — skipping without network call",
                        option.provider_name,
                    )
                    errors[opt_key] = "Circuit breaker open (cooling down)"
                    continue

                provider = self._providers.get(option.provider_name)
                if provider is None or not provider.is_available:
                    continue

                call_start_time = time.perf_counter()
                try:
                    call_usage = TokenUsage()
                    result = await provider.chat(
                        messages,
                        model=option.model,
                        temperature=temperature,
                        max_tokens=max_tokens,
                        response_format=response_format,
                        usage=call_usage,
                    )
                    call_latency = round((time.perf_counter() - call_start_time) * 1000.0, 2)
                    self.last_used = f"{option.provider_name}/{option.model}"
                    self.usage.add_call(call_usage)
                    pending_cb.pop(option.provider_name, None)
                    pending_429.pop(option.provider_name, None)
                    self._flush_provider_failures(pending_cb, pending_429, cb)
                    self._rate_limiter.clear_backoff(option.provider_name)
                    cb.record_success(option.provider_name)
                    if call_usage.total_tokens > 0:
                        self._rate_limiter.record_tokens(option.provider_name, call_usage.total_tokens)
                    if budget_ctrl is not None:
                        budget_ctrl.record_call(tokens_used=call_usage.total_tokens, is_repair=is_repair)
                    fell_back = (option.provider_name != top_preferred)
                    log_telemetry(
                        query_id="",
                        stage="sql_generation" if task == "reasoning" else ("synthesis" if task in ("general_qa", "summarization", "synthesis", "micro_synthesis") else "llm_call"),
                        input_tokens=call_usage.input_tokens,
                        output_tokens=call_usage.output_tokens,
                        latency_ms=call_latency,
                        success=True,
                        provider=option.provider_name,
                        model=option.model,
                        extra={
                            "task": task,
                            "task_hint": task,
                            "preferred_provider": top_preferred,
                            "actual_provider_used": option.provider_name,
                            "fell_back": fell_back,
                        },
                    )
                    logger.debug(
                        "Task '%s' completed via %s/%s", task, option.provider_name, option.model
                    )
                    return result
                except Exception as e:
                    call_latency = round((time.perf_counter() - call_start_time) * 1000.0, 2)
                    fell_back = (option.provider_name != top_preferred)
                    log_telemetry(
                        query_id="",
                        stage="sql_generation" if task == "reasoning" else ("synthesis" if task in ("general_qa", "summarization", "synthesis", "micro_synthesis") else "llm_call"),
                        latency_ms=call_latency,
                        success=False,
                        failure_type=classify_error(e),
                        provider=option.provider_name,
                        model=option.model,
                        extra={
                            "task": task,
                            "task_hint": task,
                            "preferred_provider": top_preferred,
                            "actual_provider_used": option.provider_name,
                            "fell_back": fell_back,
                            "error": str(e),
                        },
                    )
                    errors[opt_key] = str(e)
                    if not _is_transient_failure(e):
                        dead.add(opt_key)  # permanent model failure
                    pending_cb[option.provider_name] = e
                    if _rate_limit_retry_after(e) is not None:
                        pending_429[option.provider_name] = e
                    # Defer cooldown / circuit-breaker recording when another model on this
                    # same provider follows in the pass so a model-level 429 never locks out a
                    # healthy sibling model (e.g. gemma-4-26b -> gemma-4-31b on OpenRouter).
                    if not self._has_more_options_for_provider(options, idx, option.provider_name, dead):
                        self._flush_single_provider_failure(option.provider_name, pending_cb, pending_429, cb)
                    logger.warning(
                        "Provider failed for task '%s': %s/%s: %s",
                        task, option.provider_name, option.model, e,
                    )

            self._flush_provider_failures(pending_cb, pending_429, cb)
            wait = self._shortest_retry_wait(options, dead)
            if wait is None or _pass == _MAX_FALLBACK_PASSES - 1:
                break
            logger.info(
                "All providers failed for '%s'; waiting %.1fs for a throttled "
                "provider to recover, then retrying", task, wait,
            )
            await asyncio.sleep(wait)

        raise RuntimeError(
            f"All providers exhausted for task '{task}'. Errors: "
            f"{'; '.join(f'{k}: {v}' for k, v in errors.items())}"
        )

    @staticmethod
    def _has_more_options_for_provider(
        options: list["ProviderOption"],
        current_idx: int,
        provider_name: str,
        dead: set[str],
    ) -> bool:
        """True if another still-viable option for ``provider_name`` remains later in the pass."""
        return any(
            later.provider_name == provider_name
            and f"{later.provider_name}/{later.model}" not in dead
            and later.provider_name not in dead
            for later in options[current_idx + 1:]
        )

    def _flush_single_provider_failure(
        self,
        provider_name: str,
        pending_cb: dict[str, Exception],
        pending_429: dict[str, Exception],
        cb: Any,
    ) -> None:
        """Commit deferred circuit-breaker failure and 429 backoff for one provider."""
        cb_exc = pending_cb.pop(provider_name, None)
        if cb_exc is not None:
            cb.record_failure(provider_name, cb_exc)
        rate_exc = pending_429.pop(provider_name, None)
        if rate_exc is not None:
            self._note_rate_limit(provider_name, rate_exc)

    def _flush_provider_failures(
        self,
        pending_cb: dict[str, Exception],
        pending_429: dict[str, Exception],
        cb: Any,
    ) -> None:
        """Commit all remaining deferred provider failures at pass boundary or fallback exit."""
        for provider_name in list(set(pending_cb) | set(pending_429)):
            self._flush_single_provider_failure(provider_name, pending_cb, pending_429, cb)

    def _shortest_retry_wait(
        self, options: list["ProviderOption"], dead: set[str]
    ) -> float | None:
        """Shortest backoff worth waiting for among still-viable providers.

        Returns None when nothing is recoverable soon (all providers permanently
        dead, or their cooldowns exceed _MAX_RETRY_WAIT_SECONDS — e.g. a daily
        cap or long backoff). Otherwise returns the smallest positive wait.
        """
        waits = [
            self._rate_limiter.seconds_until_available(opt.provider_name)
            for opt in options
            if opt.provider_name not in dead
        ]
        positive = [w for w in waits if 0.0 < w <= _MAX_RETRY_WAIT_SECONDS]
        return min(positive) if positive else None

    def _note_rate_limit(self, provider_name: str, exc: Exception) -> None:
        """Record a provider cooldown when a call failed with HTTP 429.

        Without this, a provider that just returned 429 would be re-tried at the
        front of the chain on the *next* task in the same request — burning
        another doomed request (and free-tier quota) every time. Marking it
        rate-limited makes ``RateLimiter.acquire`` reject it for the backoff
        window, so the router falls straight through to the next provider.
        """
        retry_after = _rate_limit_retry_after(exc)
        if retry_after is not None:
            self._rate_limiter.report_429(provider_name, retry_after)

    async def chat_stream(
        self,
        task: str = "general_qa",
        messages: list[dict[str, Any]] | None = None,
        *,
        temperature: float = 0.0,
        max_tokens: int = 4096,
    ) -> AsyncGenerator[str, None]:
        """Stream a chat completion through the provider fallback chain.

        Yields text chunks as they arrive. If a provider fails *before* emitting
        any tokens, falls back to the next provider. If it fails *mid-stream*
        (after partial output has already reached the caller), raises
        immediately rather than appending a duplicate answer from another model.
        """
        if messages is None:
            messages = []
        options = sorted(self._get_route(task).options, key=lambda o: o.priority)
        errors: dict[str, str] = {}
        dead: set[str] = set()

        # Check Query Budget Controller before making calls
        budget_ctrl = get_current_budget_controller()
        is_repair = (task == "repair")
        if budget_ctrl is not None and not budget_ctrl.can_proceed(is_repair=is_repair, is_final=task in FINAL_ANSWER_TASKS):
            status = budget_ctrl.get_budget_status()
            logger.warning("Query budget exhausted before stream for task '%s': %s", task, status)
            log_telemetry(
                query_id="",
                stage="synthesis" if task in ("general_qa", "summarization") else "llm_call",
                latency_ms=0.0,
                success=False,
                failure_type="budget_exceeded",
                extra={"task": task, "stream": True, "budget_status": status},
            )
            raise QueryBudgetExceededError(f"Query budget exhausted for query {budget_ctrl.query_id}: {status}")

        cb = get_shared_circuit_breaker()

        for _pass in range(_MAX_FALLBACK_PASSES):
            pending_cb: dict[str, Exception] = {}
            pending_429: dict[str, Exception] = {}
            for idx, option in enumerate(options):
                opt_key = f"{option.provider_name}/{option.model}"
                if opt_key in dead or option.provider_name in dead:
                    continue
                if cb.is_open(option.provider_name):
                    logger.debug(
                        "Circuit breaker is OPEN for provider '%s' (stream) — skipping",
                        option.provider_name,
                    )
                    errors[opt_key] = "Circuit breaker open (cooling down)"
                    continue

                provider = self._providers.get(option.provider_name)
                if provider is None or not provider.is_available:
                    continue

                emitted = False
                call_start_time = time.perf_counter()
                try:
                    call_usage = TokenUsage()
                    stream_counter = StreamTokenCounter(
                        hard_limit=max_tokens if max_tokens and max_tokens < 8000 else 8000,
                        model_name=option.model,
                        provider_name=option.provider_name,
                    )
                    async for chunk in stream_with_budget_limit(
                        provider.chat_stream(
                            messages,
                            model=option.model,
                            temperature=temperature,
                            max_tokens=max_tokens,
                            usage=call_usage,
                        ),
                        limit=max_tokens if max_tokens and max_tokens < 8000 else 8000,
                        model_name=option.model,
                        provider_name=option.provider_name,
                        counter=stream_counter,
                    ):
                        emitted = True
                        yield chunk

                    call_latency = round((time.perf_counter() - call_start_time) * 1000.0, 2)
                    self.last_used = f"{option.provider_name}/{option.model}"
                    self.usage.add_call(call_usage)
                    pending_cb.pop(option.provider_name, None)
                    pending_429.pop(option.provider_name, None)
                    self._flush_provider_failures(pending_cb, pending_429, cb)
                    self._rate_limiter.clear_backoff(option.provider_name)
                    cb.record_success(option.provider_name)
                    if call_usage.total_tokens > 0:
                        self._rate_limiter.record_tokens(option.provider_name, call_usage.total_tokens)
                    if budget_ctrl is not None:
                        budget_ctrl.record_call(tokens_used=call_usage.total_tokens, is_repair=is_repair)
                    log_telemetry(
                        query_id="",
                        stage="synthesis" if task in ("general_qa", "summarization") else "llm_call",
                        input_tokens=call_usage.input_tokens,
                        output_tokens=call_usage.output_tokens,
                        latency_ms=call_latency,
                        success=True,
                        provider=option.provider_name,
                        model=option.model,
                        extra={"task": task, "stream": True},
                    )
                    logger.debug(
                        "Task stream '%s' completed via %s/%s", task, option.provider_name, option.model
                    )
                    return
                except Exception as e:
                    call_latency = round((time.perf_counter() - call_start_time) * 1000.0, 2)
                    log_telemetry(
                        query_id="",
                        stage="synthesis" if task in ("general_qa", "summarization") else "llm_call",
                        latency_ms=call_latency,
                        success=False,
                        failure_type=classify_error(e),
                        provider=option.provider_name,
                        model=option.model,
                        extra={"task": task, "stream": True, "error": str(e)},
                    )
                    errors[opt_key] = str(e)
                    if not _is_transient_failure(e):
                        dead.add(opt_key)
                    pending_cb[option.provider_name] = e
                    if _rate_limit_retry_after(e) is not None:
                        pending_429[option.provider_name] = e
                    if not self._has_more_options_for_provider(options, idx, option.provider_name, dead):
                        self._flush_single_provider_failure(option.provider_name, pending_cb, pending_429, cb)
                    logger.warning(
                        "Provider stream failed for task '%s': %s/%s: %s",
                        task, option.provider_name, option.model, e,
                    )
                    # Once partial text has reached the caller, falling back would
                    # append a second, duplicate answer — fail hard instead.
                    if emitted:
                        self._flush_provider_failures(pending_cb, pending_429, cb)
                        logger.error(
                            "Stream for task '%s' failed after emitting output — "
                            "not falling back to avoid duplication", task,
                        )
                        raise

            self._flush_provider_failures(pending_cb, pending_429, cb)
            wait = self._shortest_retry_wait(options, dead)
            if wait is None or _pass == _MAX_FALLBACK_PASSES - 1:
                break
            logger.info(
                "All providers failed for stream '%s'; waiting %.1fs then retrying", task, wait,
            )
            await asyncio.sleep(wait)

        raise RuntimeError(
            f"All providers exhausted for task '{task}'. Errors: "
            f"{'; '.join(f'{k}: {v}' for k, v in errors.items())}"
        )

    async def vision(
        self,
        task: str,
        image_data: bytes,
        prompt: str,
        *,
        mime_type: str = "image/png",
        temperature: float = 0.0,
        max_tokens: int = 4096,
    ) -> str:
        """Route a vision call through the provider fallback chain."""
        options = sorted(self._get_route(task).options, key=lambda o: o.priority)
        errors: list[str] = []
        dead: set[str] = set()
        cb = get_shared_circuit_breaker()

        pending_cb: dict[str, Exception] = {}
        pending_429: dict[str, Exception] = {}
        for idx, option in enumerate(options):
            opt_key = f"{option.provider_name}/{option.model}"
            if opt_key in dead or option.provider_name in dead:
                continue
            if cb.is_open(option.provider_name):
                errors.append(f"{opt_key}: Circuit breaker open (cooling down)")
                continue

            provider = self._providers.get(option.provider_name)
            if provider is None or not provider.is_available:
                continue

            try:
                result = await provider.vision(
                    image_data,
                    prompt,
                    model=option.model,
                    mime_type=mime_type,
                    temperature=temperature,
                    max_tokens=max_tokens,
                )
                self.last_used = opt_key
                pending_cb.pop(option.provider_name, None)
                pending_429.pop(option.provider_name, None)
                self._flush_provider_failures(pending_cb, pending_429, cb)
                self._rate_limiter.clear_backoff(option.provider_name)
                cb.record_success(option.provider_name)
                self._rate_limiter.record_tokens(option.provider_name, 1000)
                logger.debug(
                    "Vision task '%s' completed via %s/%s",
                    task,
                    option.provider_name,
                    option.model,
                )
                return result
            except Exception as e:
                if not _is_transient_failure(e):
                    dead.add(opt_key)
                pending_cb[option.provider_name] = e
                if _rate_limit_retry_after(e) is not None:
                    pending_429[option.provider_name] = e
                if not self._has_more_options_for_provider(options, idx, option.provider_name, dead):
                    self._flush_single_provider_failure(option.provider_name, pending_cb, pending_429, cb)
                error_msg = f"{opt_key}: {e}"
                errors.append(error_msg)
                logger.warning("Vision provider failed for task '%s': %s", task, error_msg)
                continue

        self._flush_provider_failures(pending_cb, pending_429, cb)
        raise RuntimeError(
            f"All vision providers exhausted for task '{task}'. Errors: {'; '.join(errors)}"
        )
