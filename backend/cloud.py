"""Cloud model providers: their models, prices, spending and calls, and the shared way to ask any model for text."""
import asyncio
import contextlib
import json
import re
import time
from datetime import datetime
from pathlib import Path

import httpx
from fastapi import HTTPException

import agent
import core
import ollama_model
from http_util import http_client, iter_lines, normalize_usage, raise_for_stream
from storage import atomic_write, read_json

CLOUD_PROVIDERS = {
    "anthropic": {"label": "Claude (Anthropic)", "default_model": "claude-sonnet-5",
                  "key_url": "https://platform.claude.com/settings/keys"},
    "openai": {"label": "ChatGPT (OpenAI)", "default_model": "gpt-6-astra",
               "key_url": "https://platform.openai.com/api-keys"},
    "google": {"label": "Gemini (Google)", "default_model": "gemini-3.8-flash",
               "key_url": "https://aistudio.google.com/apikey"},
    "openrouter": {"label": "OpenRouter (any model)", "default_model": "anthropic/claude-sonnet-5",
                   "key_url": "https://openrouter.ai/settings/keys"},
    "nanogpt": {"label": "NanoGPT (any model)", "default_model": "anthropic/claude-sonnet-5",
                "key_url": "https://nano-gpt.com/api"},
    "haimaker": {"label": "haimaker.ai (any model)", "default_model": "anthropic/claude-sonnet-5",
                 "key_url": "https://app.haimaker.ai"},
    "perplexity": {"label": "Perplexity (Sonar)", "default_model": "sonar-pro",
                   "key_url": "https://www.perplexity.ai/account/api/keys"},
    "opencodezen": {"label": "OpenCode Zen (any model)", "default_model": "big-pickle",
                    "key_url": "https://opencode.ai/auth"},
    # llama-3.3-70b-versatile (the previous default) was deprecated by Groq
    # on 2026-08-16 and no longer appears in its live lineup — confirmed via
    # vendor/awesome-free-llm-apis's data (dated 2026-08-21, see its
    # footnote 2) while wiring in that vendored provider list.
    "groq": {"label": "Groq (fast open models)", "default_model": "openai/gpt-oss-120b",
             "key_url": "https://console.groq.com/keys"},
}

# These model ids (and the CLOUD_PROVIDERS defaults above) go stale — this
# session alone found the previous defaults were 1-2 full generations behind
# (gpt-4o vs. gpt-6-astra, claude-sonnet-4.6 vs. claude-sonnet-5, gemini-2.0
# vs. 3.8) with no mechanism to notice. _validate_cloud_defaults() below runs
# at startup and every 24h to at least catch a default silently vanishing
# from its provider's live model list; it can't invent the correct name of a
# brand-new release on its own; keeping this list current is still a manual
# edit when a provider ships something new. Bump `MODEL_LIST_LAST_CHECKED`
# below whenever this list itself is deliberately updated, so it's obvious at
# a glance how stale it might be.
MODEL_LIST_LAST_CHECKED = "2026-09-17"

# OpenRouter, NanoGPT, and haimaker.ai each proxy hundreds of models behind
# one key, unlike anthropic/openai/google which expose exactly one model per
# request. Perplexity isn't a multi-vendor gateway, but still offers several
# Sonar tiers with real price/capability tradeoffs — grouped in here too so
# it gets the same picker instead of being hardcoded to one tier. Each
# provider's Paid card lets the user choose from its list here rather than
# being stuck on the hardcoded default; the choice persists in config.json
# as "<provider>_model" (see _gateway_model) so it survives a reload/poll.
GATEWAY_MODEL_CHOICES = {
    "openrouter": [
        {"model": "anthropic/claude-sonnet-5", "label": "Claude Sonnet 5"},
        {"model": "anthropic/claude-opus-5", "label": "Claude Opus 5"},
        {"model": "openai/gpt-6-astra", "label": "GPT-6 Astra"},
        {"model": "google/gemini-3.8-flash", "label": "Gemini 3.8 Flash"},
        {"model": "deepseek/deepseek-v4-pro", "label": "DeepSeek V4 Pro"},
        {"model": "deepseek/deepseek-chat", "label": "DeepSeek V3 (deepseek-chat)"},
        {"model": "deepseek/deepseek-r1-0528", "label": "DeepSeek R1 (reasoning)"},
    ],
    "nanogpt": [
        {"model": "anthropic/claude-sonnet-5", "label": "Claude Sonnet 5"},
        {"model": "anthropic/claude-opus-5", "label": "Claude Opus 5"},
        {"model": "openai/gpt-6-astra", "label": "GPT-6 Astra"},
        {"model": "google/gemini-3.8-flash", "label": "Gemini 3.8 Flash"},
        {"model": "deepseek/deepseek-v4-pro-0813", "label": "DeepSeek V4 Pro"},
        {"model": "deepseek/deepseek-v4.1-flash", "label": "DeepSeek V4.1 Flash"},
    ],
    "haimaker": [
        {"model": "anthropic/claude-sonnet-5", "label": "Claude Sonnet 5"},
        {"model": "anthropic/claude-opus-5", "label": "Claude Opus 5"},
        {"model": "openai/gpt-6-astra", "label": "GPT-6 Astra"},
        {"model": "google/gemini-3.8-flash", "label": "Gemini 3.8 Flash"},
        {"model": "deepseek/deepseek-v4-pro", "label": "DeepSeek V4 Pro"},
        {"model": "deepseek/deepseek-flash", "label": "DeepSeek V4.1 Flash"},
    ],
    "perplexity": [
        {"model": "sonar", "label": "Sonar"},
        {"model": "sonar-pro", "label": "Sonar Pro"},
        {"model": "sonar-reasoning-pro", "label": "Sonar Reasoning Pro"},
        {"model": "sonar-deep-research", "label": "Sonar Deep Research"},
    ],
}

def _gateway_model(provider: str) -> str:
    return core.load_config().get(f"{provider}_model") or CLOUD_PROVIDERS[provider]["default_model"]

# ── Cloud-model pricing + spend tracking ──────────────────────────────────────
# USD per MILLION tokens, from each provider's published price page. "cache_read"
# is the discounted rate for tokens served from a prompt cache (Anthropic prompt
# caching / OpenAI automatic caching / Gemini implicit caching); "cache_write"
# (Anthropic only) is the surcharge for tokens written INTO the cache. These
# move over time, so every cost shown anywhere in the app is prefixed "≈" and
# unknown models fall back to their provider's default tier — an estimate for
# awareness, not a bill.
PRICING = {
    "anthropic": {
        "default": {"input": 2.0, "output": 10.0, "cache_read": 0.20, "cache_write": 2.50},
        "claude-sonnet-5": {"input": 2.0, "output": 10.0, "cache_read": 0.20, "cache_write": 2.50},
        "claude-opus-5": {"input": 5.0, "output": 25.0, "cache_read": 0.50, "cache_write": 6.25},
        "claude-sonnet-4-6": {"input": 3.0, "output": 15.0, "cache_read": 0.30, "cache_write": 3.75},
        "claude-sonnet-4-5": {"input": 3.0, "output": 15.0, "cache_read": 0.30, "cache_write": 3.75},
        "claude-opus-4-6": {"input": 15.0, "output": 75.0, "cache_read": 1.50, "cache_write": 18.75},
        "claude-opus-4-1": {"input": 10.0, "output": 50.0, "cache_read": 1.00, "cache_write": 12.50},
        "claude-3-5-haiku": {"input": 0.80, "output": 4.0, "cache_read": 0.08, "cache_write": 1.0},
        "claude-haiku-4-5": {"input": 1.0, "output": 5.0, "cache_read": 0.10, "cache_write": 1.25},
    },
    "openai": {
        "default": {"input": 10.0, "output": 50.0, "cache_read": 5.0},
        "gpt-6-astra": {"input": 10.0, "output": 50.0, "cache_read": 5.0},
        "gpt-4o": {"input": 2.50, "output": 10.0, "cache_read": 1.25},
        "gpt-4o-mini": {"input": 0.15, "output": 0.60, "cache_read": 0.075},
        "gpt-4.1": {"input": 2.0, "output": 8.0, "cache_read": 0.50},
        "gpt-4.1-mini": {"input": 0.40, "output": 1.60, "cache_read": 0.10},
        "gpt-4.1-nano": {"input": 0.10, "output": 0.40, "cache_read": 0.025},
    },
    "google": {
        "default": {"input": 0.75, "output": 3.75, "cache_read": 0.19},
        "gemini-3.8-flash": {"input": 0.75, "output": 3.75, "cache_read": 0.19},
        "gemini-2.0-flash": {"input": 0.10, "output": 0.40, "cache_read": 0.025},
        "gemini-2.5-flash": {"input": 0.30, "output": 2.50, "cache_read": 0.075},
        "gemini-2.5-pro": {"input": 1.25, "output": 10.0, "cache_read": 0.31},
},
    "openrouter": {
        "default": {"input": 2.0, "output": 10.0, "cache_read": 0.20, "cache_write": 2.50},
        "anthropic/claude-sonnet-5": {"input": 2.0, "output": 10.0, "cache_read": 0.20, "cache_write": 2.50},
        "anthropic/claude-opus-5": {"input": 5.0, "output": 25.0, "cache_read": 0.50, "cache_write": 6.25},
        "anthropic/claude-sonnet-4.5": {"input": 3.0, "output": 15.0, "cache_read": 0.30, "cache_write": 3.75},
        "anthropic/claude-opus-4": {"input": 15.0, "output": 75.0, "cache_read": 1.50, "cache_write": 18.75},
        "openai/gpt-6-astra": {"input": 10.0, "output": 50.0, "cache_read": 5.0},
        "openai/gpt-4o": {"input": 2.50, "output": 10.0, "cache_read": 1.25},
        "openai/gpt-4o-mini": {"input": 0.15, "output": 0.60, "cache_read": 0.075},
        "google/gemini-3.8-flash": {"input": 0.75, "output": 3.75},
        "deepseek/deepseek-v4-pro": {"input": 1.60, "output": 3.20},
        "deepseek/deepseek-chat": {"input": 0.2574, "output": 1.0287, "cache_read": 0.07},
        "deepseek/deepseek-r1": {"input": 0.70, "output": 2.50, "cache_read": 0.14},
    },
    "nanogpt": {
        "default": {"input": 2.0, "output": 10.0},
        "anthropic/claude-sonnet-5": {"input": 2.0, "output": 10.0},
        "anthropic/claude-opus-5": {"input": 5.0, "output": 25.0},
        "openai/gpt-6-astra": {"input": 10.0, "output": 50.0},
        "google/gemini-3.8-flash": {"input": 0.75, "output": 3.75},
        "deepseek/deepseek-v4-pro": {"input": 1.10, "output": 2.20},
        "deepseek/deepseek-v4.1-flash": {"input": 0.10, "output": 0.40},
    },
    "haimaker": {
        "default": {"input": 2.0, "output": 10.0},
        "anthropic/claude-sonnet-5": {"input": 2.0, "output": 10.0},
        "anthropic/claude-opus-5": {"input": 5.0, "output": 25.0},
        "openai/gpt-6-astra": {"input": 10.0, "output": 50.0},
        "google/gemini-3.8-flash": {"input": 0.75, "output": 3.75},
        "deepseek/deepseek-v4-pro": {"input": 0.66, "output": 1.98},
        "deepseek/deepseek-flash": {"input": 0.15, "output": 0.60},
    },
    # Published pricing page (docs.perplexity.ai/getting-started/pricing) —
    # no live endpoint available, see GATEWAY_LIVE_PRICING_FETCHERS. Sonar
    # (non-Deep-Research) also carries a $5-14 per 1,000-request search fee,
    # and Deep Research bills citation/reasoning tokens and search queries
    # separately — none of that fits this simple input/output shape, so
    # these are a floor, not the full bill.
    "perplexity": {
        "default": {"input": 1.0, "output": 1.0},
        "sonar": {"input": 1.0, "output": 1.0},
        "sonar-pro": {"input": 3.0, "output": 15.0},
        "sonar-reasoning-pro": {"input": 2.0, "output": 8.0},
        "sonar-deep-research": {"input": 2.0, "output": 8.0},
    },
}

def _pricing_for(provider: str, model: str) -> dict:
    table = PRICING.get(provider, {})
    return table.get(model) or table.get("default") or {"input": 0.0, "output": 0.0}

SPEND_FILE = Path(__file__).parent.parent / "usage_cost.json"

def _load_spend() -> dict:
    """Per-calendar-month spend ledger: {"period": "YYYY-MM", "spent": float,
    "by_model": {model: dollars}}. A new month rolls the ledger back to zero
    (previous months aren't archived — this is an awareness meter, not an
    invoice archive)."""
    data = read_json(SPEND_FILE, {})
    this_month = datetime.now().strftime("%Y-%m")
    if data.get("period") != this_month:
        data = {"period": this_month, "spent": 0.0, "by_model": {}}
    return data

def _record_spend(model: str, cost: float):
    if cost <= 0:
        return
    data = _load_spend()
    data["spent"] = round(data.get("spent", 0.0) + cost, 6)
    data["by_model"][model] = round(data["by_model"].get(model, 0.0) + cost, 6)
    try:
        atomic_write(SPEND_FILE, json.dumps(data, indent=2))
    except (OSError, IOError):
        pass  # ledger is best-effort; never let it break a real completion

def _cost_summary() -> dict:
    """Everything the UI needs to render "cost used + % of budget left" for
    paid models: the month's spend from the ledger, the budget ceiling from
    config.json (cloud_budget, default $20/month), and the derived
    percent-left. Local models spend nothing — the frontend only shows this
    row when a cloud model is selected."""
    data = _load_spend()
    budget = float(core.load_config().get("cloud_budget", 20.0) or 0)
    spent = data.get("spent", 0.0)
    pct_left = max(0.0, round(100.0 * (budget - spent) / budget, 1)) if budget > 0 else None
    return {
        "period": data.get("period"),
        "budget": budget,
        "spent": round(spent, 4),
        "remaining": round(max(0.0, budget - spent), 4) if budget > 0 else None,
        "percent_left": pct_left,
        "by_model": data.get("by_model", {}),
    }

# How long _ensure_airllm_model_loaded waits for a load/download to finish.
# CPU hosts load big models slowly; a big-model split + load can take well
# over ten minutes. Tests patch this down.
_AIRLLM_LOAD_WAIT_SECONDS = 900

async def _ensure_airllm_model_loaded(model_id: str):
    """Guarantee the AirLLM sidecar actually has `model_id` loaded before a
    chat request reaches it. A downloaded-but-not-loaded selection (the
    normal dropdown state after a fresh download) would otherwise 409 with
    'No AirLLM model loaded' on every send. Loads the requested model when
    nothing useful is loaded and polls /health until the sidecar is done.
    Sidecar errors surface as HTTPExceptions with the sidecar's own text."""
    deadline = time.monotonic() + _AIRLLM_LOAD_WAIT_SECONDS
    async with http_client(timeout=30) as client:
        while True:
            try:
                h = (await client.get(f"{core.AIRLLM}/health")).json()
            except Exception:
                raise HTTPException(502, "AirLLM server not reachable — run setup/airllm-linux.sh first.")
            if h.get("loading"):
                if time.monotonic() > deadline:
                    raise HTTPException(504, f"AirLLM is still busy: {h['loading']}")
                await asyncio.sleep(5)
                continue
            if h.get("model") == model_id:
                return
            if h.get("error"):
                raise HTTPException(500, f"AirLLM load failed: {h['error']}")
            try:
                r = await client.post(f"{core.AIRLLM}/v1/airllm/load", json={"model": model_id})
            except Exception:
                raise HTTPException(502, "AirLLM server not reachable")
            if r.status_code == 409:
                # The worker has not registered its loading state yet — the
                # next /health will show it; keep polling instead of
                # double-POSTing.
                await asyncio.sleep(3)
                continue
            if r.status_code != 200:
                raise HTTPException(r.status_code, r.json().get("detail", r.text[:300]))
            # Give the worker a beat to register STATE.loading, then the
            # loop above picks up the in-progress load or its result.
            await asyncio.sleep(3)

async def _test_cloud_key(provider: str, key: str) -> None:
    """Hits each provider's cheap models-list endpoint (no token cost) purely
    to confirm the key actually authenticates — same reasoning as the email/
    calendar checks: a bad key should fail loudly here, not silently save and
    only surface as a confusing error the next time someone tries to chat."""
    async with http_client(timeout=10) as client:
        if provider == "anthropic":
            r = await client.get("https://api.anthropic.com/v1/models",
                                  headers={"x-api-key": key, "anthropic-version": "2023-06-01"})
        elif provider == "openai":
            r = await client.get("https://api.openai.com/v1/models",
                                  headers={"Authorization": f"Bearer {key}"})
        elif provider == "google":
            r = await client.get("https://generativelanguage.googleapis.com/v1beta/models", params={"key": key})
        elif provider == "openrouter":
            # /models answers any key, even a made-up one
            r = await client.get("https://openrouter.ai/api/v1/key",
                                  headers={"Authorization": f"Bearer {key}"})
        elif provider == "nanogpt":
            # NanoGPT's /v1/models is public/unauthenticated (returns 200 for
            # any key, even a bogus one) — confirmed live, not useful for
            # validation. check-balance requires auth and rejects a bad key
            # with a clean 401 before touching a real balance.
            r = await client.post("https://nano-gpt.com/api/check-balance",
                                   headers={"Authorization": f"Bearer {key}"})
        elif provider == "haimaker":
            r = await client.get("https://api.haimaker.ai/v1/models",
                                  headers={"Authorization": f"Bearer {key}"})
        elif provider == "perplexity":
            # No models-list endpoint on Perplexity's public (non-preview)
            # API — auth is checked before any tokens are billed, so a 1-
            # token completion request validates the key at effectively zero
            # cost, confirmed live: a bogus key 401s immediately.
            r = await client.post("https://api.perplexity.ai/chat/completions",
                                   headers={"Authorization": f"Bearer {key}", "content-type": "application/json"},
                                   json={"model": "sonar", "messages": [{"role": "user", "content": "hi"}], "max_tokens": 1})
        elif provider == "opencodezen":
            # Zen's /v1/models is public/unauthenticated (confirmed live, same
            # trap as NanoGPT's) so it can't validate a key — a 1-token
            # completion against the free big-pickle model costs nothing and
            # still 401s on a bad key.
            r = await client.post("https://opencode.ai/zen/v1/chat/completions",
                                   headers={"Authorization": f"Bearer {key}", "content-type": "application/json"},
                                   json={"model": "big-pickle", "messages": [{"role": "user", "content": "hi"}], "max_tokens": 1})
        elif provider == "groq":
            r = await client.get("https://api.groq.com/openai/v1/models",
                                  headers={"Authorization": f"Bearer {key}"})
        elif provider in OPENAI_COMPATIBLE_BASE_URLS:
            # Generic fallback for any OPENAI_COMPATIBLE_BASE_URLS entry not
            # already special-cased above (namely the providers registered
            # from vendor/awesome-free-llm-apis) — hits the same /models
            # endpoint each provider's live-pricing fetcher already uses.
            # Some gateways serve /models unauthenticated (confirmed for
            # nanogpt/opencodezen above) so this can't catch every possible
            # bad key, but it's strictly better than the previous behavior
            # for unlisted providers, which was to skip validation entirely.
            r = await client.get(f"{OPENAI_COMPATIBLE_BASE_URLS[provider]}/models",
                                  headers={"Authorization": f"Bearer {key}"})
        else:
            return
    # 429 is a used-up allowance: the key itself was accepted (a wrong one gets 401).
    if r.status_code not in (200, 429):
        raise ValueError(f"{r.status_code}: {r.text[:300]}")


async def _fetch_openrouter_models_with_pricing() -> dict:
    """Fetch all OpenRouter models with pricing, returns {model_id: {"input_per_mtok": float, "output_per_mtok": float, "is_free": bool, "label": str}}."""
    try:
        async with http_client(timeout=10) as client:
            r = await client.get("https://openrouter.ai/api/v1/models")
            if r.status_code == 200:
                data = r.json().get("data", [])
                prices = {}
                for m in data:
                    mid = m.get("id", "")
                    pricing = m.get("pricing", {})
                    input_ppm = float(pricing.get("prompt", "0")) * 1_000_000
                    output_ppm = float(pricing.get("completion", "0")) * 1_000_000
                    prices[mid] = {
                        "model": mid,
                        "input_per_mtok": round(input_ppm, 4),
                        "output_per_mtok": round(output_ppm, 4),
                        "is_free": input_ppm == 0 and output_ppm == 0,
                        "label": m.get("name", mid),
                    }
                return prices
    except Exception:
        return {}


GATEWAY_PRICING_CACHE_TTL = 86400  # 24h — matches the rankings cache below

async def _cached_gateway_pricing(cache_file: Path, fetcher) -> dict:
    """Generic disk-cache-then-fetch wrapper shared by every gateway
    provider's live-pricing function below — same 24h-cache shape (hand-typed
    prices drift: the DeepSeek entries in PRICING were off by 8-27% against
    live data before this existed), only the fetch-and-parse logic differs
    per provider's response format. Returns {model_id: {"input_per_mtok":
    $/Mtok, "output_per_mtok": $/Mtok, "is_free": bool}}."""
    try:
        if cache_file.exists():
            cached = json.loads(cache_file.read_text(encoding="utf-8"))
            if time.time() - cached.get("fetched_at", 0) < GATEWAY_PRICING_CACHE_TTL:
                return cached["prices"]
    except Exception:
        pass
    prices = await fetcher() or {}
    if prices:  # don't overwrite a good cache with an empty one from a failed fetch
        try:
            cache_file.write_text(json.dumps({"fetched_at": time.time(), "prices": prices}), encoding="utf-8", newline="\n")
        except Exception:
            pass
    return prices

OPENROUTER_PRICING_CACHE_FILE = Path(__file__).parent.parent / "openrouter_pricing_cache.json"

async def _fetch_openrouter_models() -> list:
    """Fetch public OpenRouter models API — returns model list with pricing/context."""
    try:
        async with http_client(timeout=10) as client:
            r = await client.get("https://openrouter.ai/api/v1/models")
            if r.status_code == 200:
                return r.json().get("data", [])
    except Exception:
        pass
    return []


NANOGPT_PRICING_CACHE_FILE = Path(__file__).parent.parent / "nanogpt_pricing_cache.json"

async def _fetch_nanogpt_models_with_pricing() -> dict:
    """Fetch all NanoGPT models with pricing, returns {model_id: {"input_per_mtok": float, "output_per_mtok": float, "is_free": bool, "label": str}}."""
    try:
        async with http_client(timeout=10) as client:
            r = await client.get("https://nano-gpt.com/api/models")
            if r.status_code != 200:
                return {}
            data = r.json()
    except Exception:
        return {}
    prices = {}
    for mid, m in (data.get("models", {}).get("text") or {}).items():
        input_ppm, output_ppm = m.get("input_price_per_million"), m.get("output_price_per_million")
        if input_ppm is None or output_ppm is None:
            continue
        try:
            input_ppm, output_ppm = float(input_ppm), float(output_ppm)
        except (TypeError, ValueError):
            continue
        # Build a display label from the model ID
        label = mid.replace("/", " ")
        prices[mid] = {
            "model": mid,
            "input_per_mtok": round(input_ppm, 4),
            "output_per_mtok": round(output_ppm, 4),
            "is_free": input_ppm == 0 and output_ppm == 0,
            "label": label,
        }
    return prices


HAIMAKER_PRICING_CACHE_FILE = Path(__file__).parent.parent / "haimaker_pricing_cache.json"

async def _fetch_haimaker_models_with_pricing() -> dict:
    """Fetch all Haimaker models with pricing, returns {model_group: {"input_per_mtok": float, "output_per_mtok": float, "is_free": bool, "label": str}}."""
    try:
        async with http_client(timeout=10) as client:
            r = await client.get("https://api.haimaker.ai/public/model_hub")
            if r.status_code != 200:
                return {}
            data = r.json()
    except Exception:
        return {}
    prices = {}
    for m in data:
        mid = m.get("model_group")
        try:
            input_ppm = float(m.get("input_cost_per_token", 0)) * 1_000_000
            output_ppm = float(m.get("output_cost_per_token", 0)) * 1_000_000
        except (TypeError, ValueError):
            continue
        if mid:
            label = mid.replace("/", " ")
            prices[mid] = {
                "model": mid,
                "input_per_mtok": round(input_ppm, 4),
                "output_per_mtok": round(output_ppm, 4),
                "is_free": input_ppm == 0 and output_ppm == 0,
                "label": label,
            }
    return prices


PERPLEXITY_MODEL_CHOICES = [
    {"model": "sonar", "label": "Sonar"},
    {"model": "sonar-pro", "label": "Sonar Pro"},
    {"model": "sonar-reasoning-pro", "label": "Sonar Reasoning Pro"},
    {"model": "sonar-deep-research", "label": "Sonar Deep Research"},
]


async def _fetch_perplexity_models_with_pricing() -> list:
    """Return the fixed Perplexity Sonar tier list with pricing from PRICING."""
    return [
        {
            "model": choice["model"],
            "label": choice["label"],
            "input_per_mtok": PRICING["perplexity"].get(choice["model"], {}).get("input"),
            "output_per_mtok": PRICING["perplexity"].get(choice["model"], {}).get("output"),
            "is_free": PRICING["perplexity"].get(choice["model"], {}).get("input") == 0,
        }
        for choice in PERPLEXITY_MODEL_CHOICES
    ]


async def _openrouter_live_pricing() -> dict:
    return await _cached_gateway_pricing(OPENROUTER_PRICING_CACHE_FILE, _fetch_openrouter_models_with_pricing)


async def _nanogpt_live_pricing() -> dict:
    return await _cached_gateway_pricing(NANOGPT_PRICING_CACHE_FILE, _fetch_nanogpt_models_with_pricing)


async def _haimaker_live_pricing() -> dict:
    return await _cached_gateway_pricing(HAIMAKER_PRICING_CACHE_FILE, _fetch_haimaker_models_with_pricing)


OPENCODEZEN_PRICING_CACHE_FILE = Path(__file__).parent.parent / "opencodezen_pricing_cache.json"

async def _fetch_opencodezen_models_with_pricing() -> dict:
    """OpenCode Zen's /v1/models is public (no auth) but returns bare ids
    with no pricing field. Zen's own free models follow a "-free" id suffix
    convention (deepseek-v4-flash-free, mimo-v2.5-free, etc.) — confirmed
    live against https://opencode.ai/zen/v1/models — except "big-pickle",
    a stealth/beta model Zen has published as free without that suffix
    (see https://opencode.ai/docs/zen/). Re-check this rule if Big Pickle's
    free period ends or Zen changes its naming."""
    try:
        async with http_client(timeout=10) as client:
            r = await client.get("https://opencode.ai/zen/v1/models")
            if r.status_code != 200:
                return {}
            data = r.json()
    except Exception:
        return {}
    prices = {}
    for m in data.get("data", []):
        mid = m.get("id")
        if not mid:
            continue
        is_free = mid == "big-pickle" or mid.endswith("-free")
        prices[mid] = {
            "model": mid,
            "input_per_mtok": 0.0 if is_free else None,
            "output_per_mtok": 0.0 if is_free else None,
            "is_free": is_free,
            "label": mid,
        }
    return prices

async def _opencodezen_live_pricing() -> dict:
    return await _cached_gateway_pricing(OPENCODEZEN_PRICING_CACHE_FILE, _fetch_opencodezen_models_with_pricing)


GROQ_PRICING_CACHE_FILE = Path(__file__).parent.parent / "groq_pricing_cache.json"

async def _fetch_groq_models_with_pricing() -> dict:
    """Groq's free tier is account-wide — every model, rate-limited, no card
    required — rather than per-model like OpenRouter/Zen, so every model
    Groq currently lists is free. Its /v1/models 401s unauthenticated
    (confirmed live), so this needs the user's own configured key just to
    enumerate models; returns {} until one is saved."""
    api_key = core._load_api_keys().get("groq")
    if not api_key:
        return {}
    try:
        async with http_client(timeout=10) as client:
            r = await client.get("https://api.groq.com/openai/v1/models",
                                  headers={"Authorization": f"Bearer {api_key}"})
            if r.status_code != 200:
                return {}
            data = r.json()
    except Exception:
        return {}
    return {
        m["id"]: {"model": m["id"], "input_per_mtok": 0.0, "output_per_mtok": 0.0, "is_free": True, "label": m["id"]}
        for m in data.get("data", []) if m.get("id")
    }

async def _groq_live_pricing() -> dict:
    return await _cached_gateway_pricing(GROQ_PRICING_CACHE_FILE, _fetch_groq_models_with_pricing)


GATEWAY_LIVE_PRICING_FETCHERS = {
    "openrouter": _openrouter_live_pricing,
    "nanogpt": _nanogpt_live_pricing,
    "haimaker": _haimaker_live_pricing,
    "opencodezen": _opencodezen_live_pricing,
    "groq": _groq_live_pricing,
}


def _messages_for_cloud(messages: list, slim: bool = False) -> list:
    """None of the three cloud calls below use that provider's native
    tool-calling schema — like the Ollama/local path, tool calls and results
    here are just plain-text turns the model itself parses out of its own
    reply (see _extract_tool_call) — so a {"role": "tool", ...} entry (see
    _agent_turns, which appends one after every tool result) is remapped to
    "user" instead of being dropped. Dropping it (the previous behavior)
    silently erased every tool result from what a cloud model saw on its
    next turn — it would still be told "Continue with the result above" with
    the actual result missing, breaking anything past a single tool call.

    `slim=True` (used only by the agent loop, where multi-turn tool sessions
    balloon fastest) stubs out every tool result except the last 4 to 9 — paying
    for a 40k-token npm log AGAIN on every subsequent turn is pure waste
    once the model has already reacted to it; the recent ones it may still
    be reasoning over stay verbatim. This is the same history-squashing
    trick the top-tier agents use to keep paid-model context lean. The
    border moves six results at a time: moving it every turn would change the
    start of the conversation every turn, and providers charge a fraction for
    a start they have seen before."""
    out = []
    tool_indices = [i for i, m in enumerate(messages) if m["role"] == "tool"]
    keep = set(tool_indices[max(0, len(tool_indices) - 4) // 6 * 6:]) if slim else set()
    for i, m in enumerate(messages):
        if m["role"] not in ("user", "assistant", "tool"):
            continue
        content = m["content"]
        if slim and m["role"] == "tool" and i not in keep:
            content = "(older tool output elided to save context — the model already used it)"
        out.append({"role": "user" if m["role"] == "tool" else m["role"], "content": content})
    return out


def _usage_with_cost(provider: str, model: str, input_tokens: int, output_tokens: int,
                     cached_tokens: int = 0, cache_write_tokens: int = 0,
                     rates: dict | None = None) -> dict:
    """Normalizes each provider's usage fields into one shape and attaches the
    estimated USD cost, computed with that provider's cached-token rates.
    Semantics differ subtly per provider and each caller below passes numbers
    already adjusted for its own convention:
      - Anthropic: input_tokens EXCLUDES cache tokens; cache read/write are
        separate fields, each with its own rate.
      - OpenAI/Gemini: prompt tokens INCLUDE the cached subset; cached tokens
        bill at the (much cheaper) cache_read rate, the rest at full input."""
    p = rates or _pricing_for(provider, model)
    input_rate = p.get("input", 0.0)
    cost = 0.0
    if provider == "anthropic":
        cost = (input_tokens * input_rate
                + cached_tokens * p.get("cache_read", 0.0)
                + cache_write_tokens * p.get("cache_write", 0.0)
                + output_tokens * p.get("output", 0.0)) / 1_000_000
    else:
        uncached = max(0, input_tokens - cached_tokens)
        cost = (uncached * input_rate
                # A price list without a cached rate means no known discount.
                + cached_tokens * p.get("cache_read", input_rate if rates else 0.0)
                + output_tokens * p.get("output", 0.0)) / 1_000_000
    return {
        "input_tokens": input_tokens,
        "output_tokens": output_tokens,
        "cached_tokens": cached_tokens,
        "cost": round(cost, 6),
    }


ANTHROPIC_URL = "https://api.anthropic.com"
ANSWER_TIMEOUT = 600  # a whole project in one answer takes minutes
_anthropic_limits: dict[str, int] = {}


async def _anthropic_max_tokens(client, model: str, headers: dict) -> int:
    """The longest answer to ask for. Claude needs to be told one, refuses
    more than the model can give, and cuts the answer off at less."""
    if model not in _anthropic_limits:
        try:
            r = await client.get(f"{ANTHROPIC_URL}/v1/models/{model}", headers=headers, timeout=10)
            limit = r.json().get("max_tokens") if r.status_code == 200 else None
        except (httpx.HTTPError, ValueError):
            limit = None
        if not limit:
            return 4096  # every model allows this
        _anthropic_limits[model] = min(limit, 64_000)
    return _anthropic_limits[model]


async def _call_anthropic(model: str, messages: list, system: str, api_key: str) -> tuple[str, dict]:
    # Prompt caching (the single biggest paid-model saver): the system prompt
    # (which here includes the whole tool instruction sheet — thousands of
    # stable tokens) is sent as a cached block, and a second cache breakpoint
    # sits on the second-to-last message so the entire conversation prefix is
    # read from cache on every turn after the first. Cached reads bill at a
    # ~90% discount; the one-time write surcharge pays for itself immediately
    # in an agent loop that re-sends the whole history every turn.
    system_blocks = [{"type": "text", "text": system, "cache_control": {"type": "ephemeral"}}]
    cloud_msgs = _messages_for_cloud(messages, slim=len(messages) > 8)
    if len(cloud_msgs) > 2:
        # Content must be block-form to carry cache_control; string content
        # is fine for the rest and stays that way.
        prefix = cloud_msgs[:-2]
        breakpoint_idx = len(prefix) - 1
        for i, m in enumerate(cloud_msgs):
            if i == breakpoint_idx:
                cloud_msgs[i] = {"role": m["role"], "content": [
                    {"type": "text", "text": m["content"], "cache_control": {"type": "ephemeral"}}
                ]}
    headers = {"x-api-key": api_key, "anthropic-version": "2023-06-01"}
    text, u, why = [], {}, ""
    async with http_client(timeout=ANSWER_TIMEOUT) as client:
        body = {"model": model, "max_tokens": await _anthropic_max_tokens(client, model, headers),
                "system": system_blocks, "messages": cloud_msgs, "stream": True}
        # Streamed, because a long answer would outlast an idle connection.
        for wait in (3, 10, None):
            request = client.build_request("POST", f"{ANTHROPIC_URL}/v1/messages", headers=headers, json=body)
            r = await client.send(request, stream=True)
            if r.status_code not in (429, 500, 503, 529) or wait is None:
                break
            await r.aclose()
            await asyncio.sleep(wait)
        async with contextlib.aclosing(r):
            if r.status_code != 200:
                reason = _reason((await r.aread()).decode(errors="replace"))
                return f"Claude (Anthropic) couldn't complete this request (HTTP {r.status_code}): {reason}", {}
            async for line in iter_lines(r):
                if not line.startswith("data:"):
                    continue
                event = json.loads(line[5:])
                if event["type"] == "error":
                    raise RuntimeError(f"Anthropic API error: {event['error'].get('message')}")
                if event["type"] == "content_block_delta":
                    text.append(event["delta"].get("text", ""))
                # message_start has the counts so far, message_delta the final ones
                u.update({k: v for k, v in (event.get("usage") or (event.get("message") or {}).get("usage") or {}).items() if v is not None})
                why = (event.get("delta") or {}).get("stop_reason") or why
    if not any(text):
        raise RuntimeError(f"Claude returned no answer ({why or 'no reason given'})")
    return "".join(text), _usage_with_cost(
        "anthropic", model,
        input_tokens=u.get("input_tokens", 0),
        output_tokens=u.get("output_tokens", 0),
        cached_tokens=u.get("cache_read_input_tokens", 0),
        cache_write_tokens=u.get("cache_creation_input_tokens", 0),
    )


async def _call_openai(model: str, messages: list, system: str, api_key: str) -> tuple[str, dict]:
    # OpenAI prompt caching is automatic for prompts over 1024 tokens with a
    # stable prefix (system first — which is already how we send it), so there
    # is nothing to opt into; the response reports how many tokens hit the
    # cache and they bill at the discounted rate automatically.
    async with http_client(timeout=ANSWER_TIMEOUT) as client:
        r = await client.post(
            "https://api.openai.com/v1/chat/completions",
            headers={"Authorization": f"Bearer {api_key}", "content-type": "application/json"},
            json={
                "model": model,
                "messages": [{"role": "system", "content": system}] + _messages_for_cloud(messages, slim=len(messages) > 8),
            },
        )
        if r.status_code != 200:
            return f"OpenAI API error ({r.status_code}): {r.text[:500]}", {}
        data = r.json()
        u = data.get("usage", {}) or {}
        cached = (u.get("prompt_tokens_details") or {}).get("cached_tokens", 0)
        usage = _usage_with_cost(
            "openai", model,
            input_tokens=u.get("prompt_tokens", 0),
            output_tokens=u.get("completion_tokens", 0),
            cached_tokens=cached,
        )
        return data["choices"][0]["message"]["content"] or "", usage


async def _call_gemini(model: str, messages: list, system: str, api_key: str) -> tuple[str, dict]:
    # Gemini 2.x does implicit context caching server-side on stable prefixes
    # — nothing to configure; the response reports cachedContentTokenCount and
    # those tokens bill at the discounted rate.
    async with http_client(timeout=ANSWER_TIMEOUT) as client:
        r = await client.post(
            f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent",
            params={"key": api_key},
            json={
                "systemInstruction": {"parts": [{"text": system}]},
                "contents": [
                    {"role": "model" if m["role"] == "assistant" else "user", "parts": [{"text": m["content"]}]}
                    for m in _messages_for_cloud(messages, slim=len(messages) > 8)
                ],
            },
        )
        if r.status_code != 200:
            return f"Gemini API error ({r.status_code}): {r.text[:500]}", {}
        data = r.json()
        u = data.get("usageMetadata", {}) or {}
        usage = _usage_with_cost(
            "google", model,
            input_tokens=u.get("promptTokenCount", 0),
            output_tokens=u.get("candidatesTokenCount", 0),
            cached_tokens=u.get("cachedContentTokenCount", 0),
        )
        candidate = (data.get("candidates") or [{}])[0]
        parts = (candidate.get("content") or {}).get("parts", [])
        if not parts:
            reason = (data.get("promptFeedback") or {}).get("blockReason") or candidate.get("finishReason")
            raise RuntimeError(f"Gemini returned no answer ({reason or 'no reason given'})")
        return "".join(p.get("text", "") for p in parts), usage


# base URL (no trailing slash, no /chat/completions) for every cloud provider
# whose API is OpenAI-compatible — OpenRouter, NanoGPT, and haimaker.ai are
# all multi-model gateways proxying hundreds of underlying models behind one
# key; Perplexity is single-vendor but happens to share the same request/
# response shape on its long-standing public Sonar endpoint. Anthropic/OpenAI/
# Google keep their own native call functions above (different auth headers,
# response shapes) rather than going through this table.
OPENAI_COMPATIBLE_BASE_URLS = {
    "openrouter": "https://openrouter.ai/api/v1",
    "nanogpt": "https://nano-gpt.com/api/v1",
    "haimaker": "https://api.haimaker.ai/v1",
    "perplexity": "https://api.perplexity.ai",
    "opencodezen": "https://opencode.ai/zen/v1",
    "groq": "https://api.groq.com/openai/v1",
}

# ── Providers vendored from awesome-free-llm-apis ─────────────────────────
# Optional companion clone tracking permanently-free LLM API gateways:
#   git clone --depth=1 https://github.com/mnfst/awesome-free-llm-apis.git \
#       vendor/awesome-free-llm-apis
# Refreshed with a `git pull` in that directory rather than hand-copying
# providers into this file — same reasoning as skills/vendor/ below, and the
# same staleness problem MODEL_LIST_LAST_CHECKED calls out above: a
# hand-typed provider/model list goes stale the moment a gateway changes its
# lineup. If the clone isn't present, _register_free_llm_api_providers() is
# a silent no-op and only the hand-curated providers above are available.
_FREE_LLM_APIS_DATA = Path(__file__).parent.parent / "vendor" / "awesome-free-llm-apis" / "data.json"

# Already integrated above under their own (hand-tuned) entries — skip so
# this loader can't clobber a curated CLOUD_PROVIDERS entry with the
# vendored list's generic one.
_FREE_LLM_API_SKIP = {"google gemini", "groq", "openrouter"}

# category=="inference_provider" entries this app's per-key
# OPENAI_COMPATIBLE_BASE_URLS dispatch can't take as-is: Cloudflare Workers
# AI's baseUrl is templated with {account_id} (no single fixed endpoint to
# store per provider), and Kilo Code needs no API key at all and its
# vendored data only documents its /models catalog path, not a confirmed
# /chat/completions path — both would need bespoke handling this generic
# loader doesn't do, so they're skipped rather than wired in half-verified.
_FREE_LLM_API_UNSUPPORTED = {"cloudflare workers ai", "kilo code"}

# Ollama Cloud's own listed baseUrl (https://ollama.com/api) is its native
# API, a different request/response shape than the OpenAI-compatible one
# _call_openai_compatible_cloud() needs — the vendored data's own footnote
# confirms the OpenAI-compatible endpoint instead lives at /v1.
_FREE_LLM_API_BASE_URL_OVERRIDES = {"ollama cloud": "https://ollama.com/v1"}


def _slugify_provider_name(name: str) -> str:
    """'NVIDIA NIM' -> 'nvidianim' — matches the existing no-space,
    no-punctuation provider-key convention (openrouter, nanogpt, opencodezen)."""
    return re.sub(r"[^a-z0-9]", "", name.lower())


def _free_llm_api_live_pricing_fetcher(provider: str, base_url: str):
    """Builds a GATEWAY_LIVE_PRICING_FETCHERS entry for one vendored gateway,
    same cached-fetch shape as _groq_live_pricing above. Every model these
    permanently-free gateways list is free by definition — the whole reason
    they're in awesome-free-llm-apis — so this only needs to confirm the key
    works and echo back $0 pricing for whatever /models currently returns;
    the model list itself is never hand-copied, which is exactly the
    staleness problem the vendor/ approach exists to avoid."""
    cache_file = Path(__file__).parent.parent / f"{provider}_pricing_cache.json"

    async def _fetch() -> dict:
        api_key = core._load_api_keys().get(provider)
        if not api_key:
            return {}
        try:
            async with http_client(timeout=10) as client:
                r = await client.get(f"{base_url}/models", headers={"Authorization": f"Bearer {api_key}"})
                if r.status_code != 200:
                    return {}
                data = r.json()
        except Exception:
            return {}
        return {
            m["id"]: {"model": m["id"], "input_per_mtok": 0.0, "output_per_mtok": 0.0, "is_free": True, "label": m["id"]}
            for m in data.get("data", []) if m.get("id")
        }

    async def _live_pricing() -> dict:
        return await _cached_gateway_pricing(cache_file, _fetch)

    return _live_pricing


def _register_free_llm_api_providers() -> None:
    """Registers each still-supported 'inference_provider' gateway from
    vendor/awesome-free-llm-apis/data.json into the same four tables a
    hand-added provider goes into: CLOUD_PROVIDERS (key management + label),
    OPENAI_COMPATIBLE_BASE_URLS (dispatch — these are all OpenAI-compatible
    /chat/completions gateways, so _call_cloud_model's existing `elif
    provider in OPENAI_COMPATIBLE_BASE_URLS` branch picks them up with no
    dispatch changes), GATEWAY_MODEL_CHOICES (the Paid-card model picker),
    and GATEWAY_LIVE_PRICING_FETCHERS (drives the Models tab's Free/Paid
    split and the 429 same-cost-fallback in _call_openai_compatible_cloud).
    data.json's 'provider_api' entries (Cohere, Mistral AI, Z AI, Aion Labs)
    use bespoke, non-OpenAI-compatible request/response shapes — wiring
    those in would mean a dedicated call function per provider, the same
    scale of work anthropic/openai/google's native functions already are,
    and hasn't been done here; this loader only handles the generic-gateway
    half of the vendored list."""
    if not _FREE_LLM_APIS_DATA.exists():
        return
    try:
        data = json.loads(_FREE_LLM_APIS_DATA.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError):
        return
    for entry in data.get("providers", []):
        name = entry.get("name", "")
        key_lower = name.lower()
        if entry.get("category") != "inference_provider":
            continue
        if key_lower in _FREE_LLM_API_SKIP or key_lower in _FREE_LLM_API_UNSUPPORTED:
            continue
        base_url = _FREE_LLM_API_BASE_URL_OVERRIDES.get(key_lower, entry.get("baseUrl", ""))
        if not base_url or "{" in base_url:  # templated URL (e.g. {account_id}) — no single endpoint to store
            continue
        model_ids = [m["id"] for m in entry.get("models", []) if m.get("id")]
        if not model_ids:
            continue
        slug = _slugify_provider_name(name)
        if slug in CLOUD_PROVIDERS:
            continue  # already hand-curated (or already registered) — first-registered wins
        CLOUD_PROVIDERS[slug] = {"label": f"{name} (free)", "default_model": model_ids[0], "key_url": entry.get("url")}
        OPENAI_COMPATIBLE_BASE_URLS[slug] = base_url
        GATEWAY_MODEL_CHOICES[slug] = [{"model": mid, "label": mid} for mid in model_ids]
        GATEWAY_LIVE_PRICING_FETCHERS[slug] = _free_llm_api_live_pricing_fetcher(slug, base_url)
        core._API_KEY_ENV[slug] = f"{re.sub(r'[^A-Z0-9]', '_', name.upper())}_API_KEY"


_register_free_llm_api_providers()


async def _live_rates(provider: str, model: str) -> dict | None:
    """What this gateway currently charges for the model, in PRICING's shape,
    or None when it doesn't publish that."""
    fetcher = GATEWAY_LIVE_PRICING_FETCHERS.get(provider)
    if not fetcher:
        return None
    try:
        info = (await fetcher()).get(model) or {}
    except Exception:
        return None
    if info.get("input_per_mtok") is None or info.get("output_per_mtok") is None:
        return None
    return {"input": info["input_per_mtok"], "output": info["output_per_mtok"]}


async def _free_models_for_provider(provider: str) -> list[str]:
    """Model ids currently priced at $0 on this gateway, via the same cached
    live-pricing fetchers the Models tab's Free/Paid split already uses —
    used to pick a same-cost fallback when a free model hits a shared-pool
    capacity 429."""
    fetcher = GATEWAY_LIVE_PRICING_FETCHERS.get(provider)
    if not fetcher:
        return []
    try:
        pricing = await fetcher()
    except Exception:
        return []
    return [mid for mid, info in pricing.items() if info.get("is_free")]


async def _call_openai_compatible_cloud(provider: str, model: str, messages: list, system: str, api_key: str) -> tuple[str, dict]:
    """Shared call path for every OPENAI_COMPATIBLE_BASE_URLS entry — same
    request/response shape, only the base URL (and provider name, for the
    cost ledger) differ."""
    base_url = OPENAI_COMPATIBLE_BASE_URLS[provider]
    label = CLOUD_PROVIDERS.get(provider, {}).get("label", provider)

    async def _post(target_model: str, max_attempts: int = 2):
        payload = {
            "model": target_model,
            "messages": [{"role": "system", "content": system}] + _messages_for_cloud(messages, slim=len(messages) > 8),
        }
        # Free-tier models (OpenRouter's ":free" suffix and similar) share an
        # oversubscribed upstream pool and 429 under load fairly routinely —
        # that's almost always transient congestion, not this account's own
        # rate limit, so retry with backoff before giving up on this model.
        async with http_client(timeout=ANSWER_TIMEOUT) as client:
            for attempt in range(max_attempts):
                r = await client.post(
                    f"{base_url}/chat/completions",
                    headers={"Authorization": f"Bearer {api_key}", "content-type": "application/json"},
                    json=payload,
                )
                if r.status_code == 200 or r.status_code != 429 or attempt == max_attempts - 1:
                    return r
                await asyncio.sleep(2 * (attempt + 1))
        return r  # unreachable, satisfies static analysis

    def _worked(r) -> bool:
        # OpenRouter also reports a failing model inside an answer that says
        # 200, and some free models answer with nothing at all.
        try:
            return r.status_code == 200 and bool((r.json()["choices"][0]["message"]["content"] or "").strip())
        except (ValueError, KeyError, IndexError, TypeError, AttributeError):
            return False

    r = await _post(model)
    fallback_note = ""
    served_model = model
    # The account's own allowance covers all free models: another one would not help.
    allowance_used = "free-models-per-" in r.text
    if not _worked(r) and not allowance_used and (r.status_code in (200, 404, 408, 429) or r.status_code >= 500):
        # Another free model on the same gateway costs nothing extra, so one
        # overloaded model need not end the request.
        free_models = await _free_models_for_provider(provider)
        if model in free_models:
            for other in _stand_ins(model, free_models)[:MOST_STAND_INS]:
                r2 = await _post(other, max_attempts=1)
                if _worked(r2):
                    r, served_model = r2, other
                    fallback_note = f"_(**{model}** gave no answer, so **{r2.json().get('model') or other}** answered instead.)_\n\n"
                    break
                if "free-models-per-" in r2.text:
                    r, allowance_used = r2, True
                    break
    if _worked(r):
        data = r.json()
        u = data.get("usage", {}) or {}
        usage = _usage_with_cost(
            provider, served_model,
            input_tokens=u.get("prompt_tokens", 0),
            output_tokens=u.get("completion_tokens", 0),
            cached_tokens=(u.get("prompt_tokens_details") or {}).get("cached_tokens", 0),
            rates=await _live_rates(provider, served_model),
        )
        if isinstance(u.get("cost"), (int, float)):
            usage["cost"] = round(u["cost"], 6)  # the gateway's own figure
        return fallback_note + (data["choices"][0]["message"]["content"] or ""), usage
    reason = _reason(r.text)
    if allowance_used:
        reason = ("You have used up your free messages for now. " + ("They start again at midnight UTC. " if "per-day" in reason else "Wait a minute. ")
                  + "Until then, choose a model on this computer or a paid one.")
    elif r.status_code == 200 and '"choices"' in r.text:
        reason = "The model gave an empty answer. Try again, or choose another model."
    elif r.status_code == 429 and model in await _free_models_for_provider(provider):
        reason = "This free model and the others that were tried are busy. Try again in a minute, or choose another model."
    return f"{label} couldn't complete this request (HTTP {r.status_code}): {reason}", {}


MOST_STAND_INS = 5
# Free models that make music, or only ever pick a tool.
_NO_CHAT = re.compile(r"/lyria|/toolcall")


def _stand_ins(model: str, free_models: list[str]) -> list[str]:
    """Other free models to ask when this one is busy, OpenRouter's own choice
    of whichever is free first and very small ones last. Its list also holds
    second names ("~")."""
    usable = [m for m in free_models if m != model and not m.startswith("~") and not _NO_CHAT.search(m)]
    return sorted(usable, key=lambda m: (m != "openrouter/free", bool(re.search(r"-\d(\.\d+)?b\b", m))))


def _reason(body: str) -> str:
    """The provider's own words, out of the JSON they come in."""
    try:
        err = json.loads(body)["error"]
        return (err.get("metadata") or {}).get("raw") or err.get("message") or body[:500]
    except (ValueError, KeyError, TypeError, AttributeError):
        return body[:500]


async def _call_cloud_model(model_ref: str, messages: list, system: str, slim_history: bool = False) -> tuple[str, dict]:
    """model_ref is "<provider>/<model>", e.g. "anthropic/claude-sonnet-4-6" —
    the same slash convention Ollama itself uses for community model tags
    (e.g. huihui_ai/qwen2.5-coder-abliterate), so cloud models sit naturally
    in the same model-name space instead of needing a different UI concept.
    Returns (text, usage); usage carries token counts, cached tokens, and the
    estimated USD cost, and every dollar spent is recorded into the monthly
    ledger so the budget meter in the UI reflects ALL cloud usage — agent
    runs, drafting, analyzer, everything."""
    provider, _, model = model_ref.partition("/")
    keys = core._load_api_keys()
    api_key = keys.get(provider)
    if not api_key:
        return f"No API key configured for '{provider}' — add one in the Models tab first.", {}
    if slim_history:
        messages = _messages_for_cloud(messages, slim=True)
    if provider == "anthropic":
        text, usage = await _call_anthropic(model, messages, system, api_key)
    elif provider == "openai":
        text, usage = await _call_openai(model, messages, system, api_key)
    elif provider == "google":
        text, usage = await _call_gemini(model, messages, system, api_key)
    elif provider in OPENAI_COMPATIBLE_BASE_URLS:
        text, usage = await _call_openai_compatible_cloud(provider, model, messages, system, api_key)
    else:
        return f"Unknown cloud provider '{provider}'.", {}
    _record_spend(model_ref, usage.get("cost", 0.0))
    return text, usage


def _is_cloud_model(model: str) -> bool:
    return "/" in model and model.split("/", 1)[0] in CLOUD_PROVIDERS

def _is_lmstudio_model(model: str) -> bool:
    """The model-select dropdown prefixes every LM Studio-store entry with
    "lmstudio/" (see loadModels() in the frontend) — the same "<namespace>/
    <rest>" shape _is_cloud_model checks, just against a namespace that isn't
    in CLOUD_PROVIDERS, so this can't collide with it."""
    return model.startswith("lmstudio/")

def _is_llama_cpp_model(model: str) -> bool:
    return model.startswith("llama-cpp/")

def _is_airllm_model(model: str) -> bool:
    """Same namespace trick as the two above: the frontend prefixes every
    AirLLM-loaded model with "airllm/" so it can't be mistaken for an Ollama
    name (which _agent_turns would otherwise send straight to Ollama, and
    Ollama would 404 on)."""
    return model.startswith("airllm/")


def _local_openai_compatible_backend(model: str) -> tuple[str, str] | None:
    """(base_url, model_id) for the three local OpenAI-compatible servers
    (LM Studio, llama.cpp, AirLLM) when `model` names one of them, else
    None. All three expose the same /v1/chat/completions SSE shape, so the
    agent loop's streaming path for all of them is one shared generator
    instead of three hand-kept copies — the previous two-copy arrangement
    meant a tool-call fix had to be applied to each copy by hand (the
    dropped-native-tool-calls bug #28 shipped in exactly that shape)."""
    if _is_lmstudio_model(model):
        return core.LMSTUDIO, model.split("/", 1)[1]
    if _is_llama_cpp_model(model):
        return core.LLAMA_CPP, model.split("/", 1)[1]
    if _is_airllm_model(model):
        return core.AIRLLM, model.split("/", 1)[1]
    return None

async def _stream_openai_compatible_chat(base_url: str, model_id: str, messages: list, timeout: int = 600):
    """One streaming /v1/chat/completions call against any local
    OpenAI-compatible server. `timeout` is httpx's per-read (inter-byte)
    timeout: the first streamed byte only arrives after the server finishes
    prefilling the whole prompt, so the value must cover the slowest
    prefill we expect to survive — a 120 s default used to kill turns on
    long system prompts (and on CPU backends reliably). Yields events in
    the agent-loop's shape:
      {"type": "token", "content": ...}
      {"type": "tool_use_start"|"tool_use_delta"|"tool_use_stop", ...}
    and finally {"type": "usage", "usage": {...}} (or nothing, when the
    server didn't report usage). The caller accumulates response_text from
    the token events and rebuilds the internal ```tool fence from the final
    tool_use_stop event (name + full input are both carried on it).

    .. note::
        Streams directly against the server the caller selected — never
        reroutes through the BackendRouter: this path is reached with an
        explicit base_url (LM Studio / llama.cpp / AirLLM) and a router
        re-selection could silently send the request to a different server.
        OpenAI-style incremental delta.tool_calls are accumulated per index
        and surfaced as tool_use_start / tool_use_delta events, with the
        completed call emitted as tool_use_stop after the stream ends.
    """
    _pending_tool_calls = {}  # tool_call index -> {"id", "name", "input"}
    async with http_client(timeout=timeout) as client:
        async with client.stream(
            "POST", f"{base_url}/v1/chat/completions",
            json={"model": model_id, "messages": messages, "stream": True,
                  "temperature": 0.2, "stream_options": {"include_usage": True}}
        ) as r:
            await raise_for_stream(r)
            async for line in iter_lines(r):
                line = line.strip()
                if not line.startswith("data:"):
                    continue
                payload = line[len("data:"):].strip()
                if payload == "[DONE]" or not payload:
                    continue
                try:
                    data = json.loads(payload)
                except json.JSONDecodeError:
                    continue
                choices = data.get("choices")
                # OpenAI-compatible servers can answer HTTP 200 with
                # a stream whose terminal chunk carries an engine/API
                # error instead of choices (LM Studio's llama.cpp
                # engine does this when the prompt exceeds the
                # server's context size). Raising stops the reply
                # coming back silently empty.
                if isinstance(data, dict) and data.get("error"):
                    raise RuntimeError(str(data["error"]))
                if not isinstance(choices, list):
                    choices = [choices] if choices else []
                for choice in choices:
                    if not isinstance(choice, dict):
                        continue
                    delta = choice.get("delta") or {}
                    content = delta.get("content")
                    if content:
                        yield {"type": "token", "content": content}
                    # OpenAI-compatible servers stream tool calls with
                    # incremental function.arguments fragments keyed by
                    # the tool_call's index — accumulate them per index.
                    for tc in delta.get("tool_calls") or []:
                        if not isinstance(tc, dict):
                            continue
                        tc_index = tc.get("index", 0)
                        fn = tc.get("function") or {}
                        state = _pending_tool_calls.setdefault(
                            tc_index, {"id": "", "name": "", "input": ""})
                        if tc.get("id"):
                            state["id"] = tc["id"]
                        # OpenAI carries the name in function.name; some
                        # servers (and this repo's test fixtures) put it
                        # on the tool_call object itself.
                        tc_name = fn.get("name") or tc.get("name")
                        if tc_name:
                            state["name"] = tc_name
                            yield {"type": "tool_use_start",
                                   "name": state["name"],
                                   "id": state["id"] or state["name"]}
                        args_frag = fn.get("arguments")
                        if args_frag:
                            state["input"] += args_frag
                            yield {"type": "tool_use_delta",
                                   "id": state["id"] or state["name"],
                                   "input": args_frag}
                usage_field = data.get("usage")
                if usage_field:
                    yield {"type": "usage", "usage": normalize_usage(usage_field)}
    for state in _pending_tool_calls.values():
        yield {"type": "tool_use_stop",
               "id": state["id"] or state["name"],
               "name": state["name"],
               "input": state["input"]}


async def _llm_complete(model: str, messages: list, timeout: int = 120) -> str:
    """One-shot (non-streaming) chat completion, routed to whichever provider
    `model` actually names — a cloud provider (via _call_cloud_model) when
    it's a "<provider>/<model>" ref, LM Studio when it's "lmstudio/<id>",
    local Ollama, llama.cpp, AirLLM, or KTransformers.

    Backend selection is handled by the BackendRouter, which automatically
    selects the best compatible backend based on model architecture, hardware,
    and installed backends. The router respects explicit user configuration
    (--backend airllm / --backend ktransformers) and never silently switches
    backends without user consent.

    Several endpoints below (draft replies, calendar event scanning, skill
    learning, routine interpretation) used to always POST straight to Ollama
    regardless of what the caller had selected in the model dropdown — which
    also lists configured cloud models and (once LM Studio models became
    selectable there too) LM Studio ones — so picking one of those there
    silently failed (Ollama 404s on the unknown name, but still returns
    valid-looking JSON with no "message" key, so content quietly became "").
    Also raises on a real backend-side error instead of swallowing it into
    an empty string, so callers' existing try/except surfaces the actual problem.
    """
    if _is_cloud_model(model):
        system = next((m["content"] for m in messages if m["role"] == "system"), "")
        convo = [m for m in messages if m["role"] != "system"]
        text, _usage = await _call_cloud_model(model, convo, system)
        return text
    if _is_lmstudio_model(model):
        async with http_client(timeout=timeout) as client:
            r = await client.post(f"{core.LMSTUDIO}/v1/chat/completions",
                                   json={"model": model.split("/", 1)[1], "messages": messages, "stream": False})
            r.raise_for_status()
            choices = r.json().get("choices") or [{}]
            return (choices[0].get("message") or {}).get("content", "")
    if _is_llama_cpp_model(model):
        async with http_client(timeout=timeout) as client:
            r = await client.post(f"{core.LLAMA_CPP}/v1/chat/completions",
                                   json={"model": model.split("/", 1)[1], "messages": messages, "stream": False})
            r.raise_for_status()
            choices = r.json().get("choices") or [{}]
            return (choices[0].get("message") or {}).get("content", "")
    if _is_airllm_model(model):
        await _ensure_airllm_model_loaded(model.split("/", 1)[1])
        async with http_client(timeout=timeout) as client:
            r = await client.post(f"{core.AIRLLM}/v1/chat/completions",
                                   json={"model": model.split("/", 1)[1], "messages": messages, "stream": False})
            r.raise_for_status()
            choices = r.json().get("choices") or [{}]
            return (choices[0].get("message") or {}).get("content", "")
    async with http_client(timeout=timeout) as client:
        r = await client.post(f"{core.OLLAMA}/api/chat", json=ollama_model.chat_request(model, messages, stream=False))
        r.raise_for_status()
        return r.json().get("message", {}).get("content", "")


FIRST_WORD_TIMEOUT = 90  # seconds a free model gets to start writing
NEXT_WORD_TIMEOUT = 60  # and to go on; what it wrote by then is kept


BUSY_WAIT = 20  # seconds until all free models are asked again
MOST_WAITS = 30  # in a row, with nobody writing anything
_GO_ON = ("Your answer was cut off. Go on from the exact character where it stops, so that both parts can be joined. "
          "Repeat nothing, add no introduction and no new code fence.")


async def _draft_with_openrouter(model: str, messages: list, api_key: str):
    """Streams a long piece of writing, such as a whole project. Free models
    can think for minutes before the first word, so they are asked not to; the
    next one gets its turn when one is busy or silent. An answer that is cut
    off, by the model's own maximum too, is continued by the next model, for as
    long as it takes.
    Yields pieces of text, and the usage as a dict. Raises RuntimeError if
    nobody answers."""
    free_models = await _free_models_for_provider("openrouter")
    free = model in free_models
    reason, asked, written, usage = "", 0, "", {}
    others = _stand_ins(model, free_models)[:MOST_STAND_INS] if free else []
    order, waits, busy = [model, *others], 0, False
    todo = [(m, free) for m in order]
    async with http_client(timeout=ANSWER_TIMEOUT) as client:
        while todo or (free and busy and waits < MOST_WAITS):
            if not todo:
                await asyncio.sleep(BUSY_WAIT)
                waits, busy, todo = waits + 1, False, [(m, True) for m in order]
            target, quick = todo.pop(0)
            so_far = [{"role": "assistant", "content": written}, {"role": "user", "content": _GO_ON}] if written else []
            body = {"model": target, "messages": messages + so_far, "stream": True, **({"reasoning": {"enabled": False}} if quick else {})}
            asked += 1
            wrote = cut = False
            try:
                async with asyncio.timeout(FIRST_WORD_TIMEOUT if free else None) as limit, client.stream(
                        "POST", f"{OPENAI_COMPATIBLE_BASE_URLS['openrouter']}/chat/completions",
                        headers={"Authorization": f"Bearer {api_key}"}, json=body) as r:
                    if r.status_code != 200:
                        reason = _reason((await r.aread()).decode(errors="replace"))
                        if r.status_code == 400 and quick and "reasoning" in reason.lower():
                            todo.insert(0, (target, False))  # this one cannot do without
                        if "free-models-per-" in reason:
                            reason = "you have used up your free messages for now. Choose a model on this computer or a paid one, or go on later."
                            busy = False
                            break
                        busy = busy or r.status_code == 429 or r.status_code >= 500
                        continue
                    async for line in iter_lines(r):
                        if not line.startswith("data: {"):
                            continue
                        data = json.loads(line[6:])
                        if data.get("error"):
                            reason, cut = str(data["error"].get("message")), True
                            break
                        for choice in data.get("choices") or []:
                            if text := (choice.get("delta") or {}).get("content"):
                                wrote = wrote or bool(text.strip())
                                if wrote and free:
                                    limit.reschedule(asyncio.get_running_loop().time() + NEXT_WORD_TIMEOUT)
                                written += text
                                yield text
                            cut = cut or choice.get("finish_reason") == "length"
                        for name in ("prompt_tokens", "completion_tokens"):
                            usage[name] = usage.get(name, 0) + ((data.get("usage") or {}).get(name) or 0)
            except TimeoutError:
                reason, cut = "it did not start writing", True
            except httpx.HTTPError as e:
                reason, cut = str(e) or type(e).__name__, True
            if wrote:
                if not cut or written.count(written[-200:]) > 3:  # done, or going round in circles
                    break
                at = order.index(target) + 1
                order, waits, busy = order[at:] + order[:at], 0, False
                todo = [(m, free) for m in order]
    if written.strip():
        yield usage
        return
    raise RuntimeError(f"OpenRouter couldn't complete this request ({asked} model(s) asked): {reason or 'empty answer'}")


async def _stream_chat_ndjson(model: str, messages: list, timeout: int = 600):
    """Shared streaming body for the token-by-token drafting endpoints below
    (App Analyzer, Project Generator, etc). For local Ollama this proxies
    its own /api/chat stream through unchanged. Local OpenAI-compatible
    servers (LM Studio / llama.cpp / AirLLM) stream token-by-token through
    the shared OpenAI-compatible generator. OpenRouter streams through
    _draft_with_openrouter. The other cloud providers are still
    called non-streaming via _call_cloud_model and yield the whole result
    as a single chunk. All cases use the {"message": {"content": ...}}
    shape Ollama's stream uses line-by-line — the frontend's parser just
    accumulates that field either way."""
    if _is_cloud_model(model):
        system = next((m["content"] for m in messages if m["role"] == "system"), "")
        convo = [m for m in messages if m["role"] != "system"]
        provider, name = model.split("/", 1)
        if provider == "openrouter" and (api_key := core._load_api_keys().get(provider)):
            usage = {}
            try:
                async for piece in _draft_with_openrouter(name, messages, api_key):
                    if isinstance(piece, dict):
                        usage = piece
                    else:
                        yield (json.dumps({"message": {"content": piece}}) + "\n").encode()
            except RuntimeError as e:
                yield (json.dumps({"error": str(e)}) + "\n").encode()
                return
            yield (json.dumps({"message": {"content": ""}, "done": True, "prompt_eval_count": usage.get("prompt_tokens", 0),
                               "eval_count": usage.get("completion_tokens", 0)}) + "\n").encode()
            return
        text, _usage = await _call_cloud_model(model, convo, system)
        yield (json.dumps({"message": {"content": text}, "done": True}) + "\n").encode()
        return
    if _local_openai_compatible_backend(model):
        # LM Studio / llama.cpp / AirLLM: stream token-by-token through the
        # shared OpenAI-compatible generator, translated into Ollama's NDJSON
        # shape line-by-line so the frontend renders incrementally instead of
        # waiting for the whole generation (the old single-chunk behaviour
        # made these look hung during long prefills).
        base_url, backend_model_id = _local_openai_compatible_backend(model)
        try:
            async for event in _stream_openai_compatible_chat(
                    base_url, backend_model_id, messages, timeout=timeout):
                if event["type"] == "token":
                    yield (json.dumps({"message": {"content": event["content"]}}) + "\n").encode()
                elif event["type"] == "tool_use_stop":
                    # This endpoint never executes tools — surface the call as
                    # the same fence text the non-streaming path would have carried.
                    fence = agent._native_tool_call_to_fence(
                        {"name": event["name"], "id": event["id"], "input": event["input"]})
                    yield (json.dumps({"message": {"content": fence}}) + "\n").encode()
            # Ollama's native stream ends with a done:true chunk whose
            # message.content is empty; match that so the frontend's
            # content-accumulation adds nothing on the final line.
            yield (json.dumps({"message": {"role": "assistant", "content": ""}, "done": True}) + "\n").encode()
        except Exception as e:
            yield json.dumps({"error": "Local model server error: " + str(e)}).encode()
        return
    try:
        async with http_client(timeout=timeout) as client:
            async with client.stream("POST", f"{core.OLLAMA}/api/chat",
                                      json=ollama_model.chat_request(model, messages, stream=True)) as r:
                async for chunk in r.aiter_bytes():
                    yield chunk
    except Exception as e:
        yield json.dumps({"error": f"Ollama error: {str(e)}"}).encode()


def _get_teacher_model(tier: str = "free") -> str:
    """Return the teacher model slug for the given tier from config.
    Falls back to the default_model if no teacher_tiers config exists."""
    cfg = core.load_config()
    tiers = cfg.get("teacher_tiers", {})
    model = tiers.get(tier, "") or cfg.get("teacher_model", "")
    if not model:
        model = cfg.get("default_model", "")
    return model
