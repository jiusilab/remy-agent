"""
Nebius Token Factory client for Remy (OpenAI-compatible chat completions).

Hard rules honoured here (TASK.md #6, #7):
- Base URL defaults to https://api.tokenfactory.nebius.com/v1, model from NEBIUS_MODEL_ID.
- Only Nebius traffic goes through the HTTP proxy in NEBIUS_PROXY; nothing else does.
- The returned dict carries the REAL usage numbers so the reply badge is not invented.

Hybrid reasoning models on Token Factory can burn the whole max_tokens budget on
hidden reasoning and return empty content, so thinking is disabled through
``chat_template_kwargs`` for the model families that support it.
"""

from __future__ import annotations

import json
import logging
import os
import re
import time
from typing import Any

import httpx

LOGGER = logging.getLogger("remy.llm")

DEFAULT_NEBIUS_BASE_URL = "https://api.tokenfactory.nebius.com/v1"

_PLACEHOLDERS = {
    "your-nebius-api-key",
    "your-active-nebius-model-id",
    "replace-me",
}

# Model families that accept chat_template_kwargs={"thinking": False}.
_THINKING_FAMILIES = (
    "deepseek-ai/DeepSeek-V4",
    "deepseek-ai/DeepSeek-V3",
    "zai-org/GLM-5",
    "zai-org/GLM-4",
    "nvidia/Nemotron-3",
    "Qwen/Qwen3",
    "moonshotai/Kimi",
    "openai/gpt-oss",
    "MiniMaxAI/",
)


def _clean_env(name: str) -> str:
    val = os.getenv(name, "").strip()
    if not val or val in _PLACEHOLDERS:
        return ""
    return val


def _float_env(name: str, default: float) -> float:
    raw = os.getenv(name, "").strip()
    if not raw:
        return default
    try:
        val = float(raw)
        return val if val > 0 else default
    except ValueError:
        return default


def resolve_llm_config() -> dict[str, str]:
    """Provider config. Proxy is only ever attached to the Nebius provider."""
    base_url = (_clean_env("NEBIUS_BASE_URL") or DEFAULT_NEBIUS_BASE_URL).rstrip("/")
    if not base_url.endswith("/v1"):
        base_url += "/v1"
    return {
        "provider": "nebius-token-factory",
        "api_key": _clean_env("NEBIUS_API_KEY"),
        "base_url": base_url,
        "model_id": _clean_env("NEBIUS_MODEL_ID"),
        "proxy": _clean_env("NEBIUS_PROXY") or None,
    }


def disable_thinking_for(model_id: str) -> bool:
    return any(model_id.lower().startswith(p.lower()) for p in _THINKING_FAMILIES)


def _cache_key(system_prompt: str, messages: list[dict[str, str]], max_tokens: int) -> str:
    return json.dumps([system_prompt, messages, max_tokens], ensure_ascii=False, sort_keys=True)


class LLMResult(dict):
    """dict access plus verdict helpers used by the reply builder."""

    @property
    def ok(self) -> bool:
        return bool(dict.get(self, "ok"))


async def complete(
    messages: list[dict[str, str]],
    *,
    system_prompt: str,
    max_tokens: int = 350,
    temperature: float = 0.3,
    timeout_seconds: float | None = None,
    thinking: bool | None = None,
) -> LLMResult:
    """
    One Nebius chat completion. Never raises.

    Returns dict with keys: ok, text, model, latency_ms, prompt_tokens,
    completion_tokens, total_tokens, tok_per_s, error.
    """
    cfg = resolve_llm_config()
    timeout = timeout_seconds if timeout_seconds is not None else _float_env("LLM_TIMEOUT_SECONDS", 8.0)
    model_id = cfg["model_id"]
    started = time.perf_counter()

    def _fail(error: str) -> LLMResult:
        return LLMResult(
            ok=False,
            error=error,
            text="",
            model=model_id or "unconfigured",
            latency_ms=int((time.perf_counter() - started) * 1000),
            prompt_tokens=0,
            completion_tokens=0,
            total_tokens=0,
            tok_per_s=0.0,
        )

    if not cfg["api_key"] or not model_id:
        LOGGER.warning("LLM not configured (api_key=%s, model=%s)",
                       bool(cfg["api_key"]), bool(model_id))
        return _fail("llm_not_configured")

    body: dict[str, Any] = {
        "model": model_id,
        "messages": [{"role": "system", "content": system_prompt}, *messages],
        "temperature": temperature,
        "max_tokens": max_tokens,
    }
    use_thinking_off = (not thinking) if thinking is None else (not thinking)
    if use_thinking_off and disable_thinking_for(model_id):
        body["chat_template_kwargs"] = {"thinking": False}

    try:
        async with httpx.AsyncClient(
            timeout=timeout,
            proxy=cfg["proxy"],   # Nebius only; tools.py stays direct
            trust_env=False,
        ) as client:
            resp = await client.post(
                f"{cfg['base_url']}/chat/completions",
                headers={
                    "Authorization": f"Bearer {cfg['api_key']}",
                    "Content-Type": "application/json",
                },
                json=body,
            )
    except httpx.TimeoutException:
        LOGGER.warning("LLM timeout after %d ms", int((time.perf_counter() - started) * 1000))
        return _fail("timeout")
    except Exception as exc:  # noqa: BLE001
        LOGGER.warning("LLM transport error: %s", type(exc).__name__)
        return _fail(type(exc).__name__)

    latency_ms = max(1, int((time.perf_counter() - started) * 1000))
    if resp.status_code != 200:
        LOGGER.warning("LLM HTTP %d (%d ms)", resp.status_code, latency_ms)
        return _fail(f"http_{resp.status_code}")

    try:
        data = resp.json()
    except Exception:  # noqa: BLE001
        return _fail("bad_json")

    usage = data.get("usage") or {}
    choice = (data.get("choices") or [{}])[0] or {}
    text = ((choice.get("message") or {}).get("content") or "").strip()
    prompt_tokens = int(usage.get("prompt_tokens") or 0)
    completion_tokens = int(usage.get("completion_tokens") or 0)
    total_tokens = int(usage.get("total_tokens") or (prompt_tokens + completion_tokens))
    elapsed_s = latency_ms / 1000.0

    if not text:
        LOGGER.warning("LLM returned empty content (finish=%s, %d tokens)",
                       choice.get("finish_reason"), completion_tokens)
        result = _fail("empty_content")
        result.update(
            model=data.get("model") or model_id,
            latency_ms=latency_ms,
            prompt_tokens=prompt_tokens,
            completion_tokens=completion_tokens,
            total_tokens=total_tokens,
            tok_per_s=round(completion_tokens / elapsed_s, 1) if elapsed_s else 0.0,
        )
        return result

    return LLMResult(
        ok=True,
        error="",
        text=text,
        model=data.get("model") or model_id,
        latency_ms=latency_ms,
        prompt_tokens=prompt_tokens,
        completion_tokens=completion_tokens,
        total_tokens=total_tokens,
        tok_per_s=round(completion_tokens / elapsed_s, 1) if elapsed_s else 0.0,
        truncated=choice.get("finish_reason") == "length",
    )


def short_model_name(model: str) -> str:
    """
    The model name as one short, readable token: 'deepseek-ai/DeepSeek-V4.1-Flash-1017-fast'
    -> 'DeepSeek-V4.1-Flash-1017-fast' (provider prefix and a trailing date stamp
    dropped). The full id still goes into the request, the logs and the return dict,
    so the real model is never hidden - only shortened for the visible footer.
    """
    clean = (model or "").strip()
    if not clean:
        return "model"
    name = clean.split("/")[-1]
    name = re.sub(r"[-_.](?:20\d{6}|20\d{2}-\d{2}-\d{2})$", "", name)
    return name or clean


def format_badge(result: dict[str, Any] | None, *, fallback_note: str = "") -> str:
    """
    Real-numbers badge (TASK.md #6) as ONE quiet, compact last line:

        _Nebius · <short model> · 1.9 s · 42 tok/s_

    All numbers come from the real Nebius response for that reply: latency in
    seconds (one decimal) and output tokens/sec. Total token counts stay in the
    logs / the returned ``llm`` dict for telemetry, not on the visible line.
    When no LLM response backed the reply it reads 'fallback' instead.
    """
    if not result or not result.get("ok"):
        model = (result or {}).get("model") or "unconfigured"
        return f"\n\n_Nebius · {short_model_name(model)} · fallback · no live model response_"
    latency_ms = int(result.get("latency_ms") or 0)
    seconds = max(0.1, latency_ms / 1000.0)
    tok_per_s = float(result.get("tok_per_s") or 0.0)
    badge = f"Nebius · {short_model_name(result.get('model') or '')} · {seconds:.1f} s · {tok_per_s:.0f} tok/s"
    if fallback_note:
        badge += f" · {fallback_note}"
    return f"\n\n_{badge}_"
