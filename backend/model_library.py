"""Local and cloud model lists, downloads, API key screens and rankings."""
import asyncio
import hashlib
import json
import os
import re
import shutil
import time
from pathlib import Path

import httpx
from fastapi import APIRouter, HTTPException
from fastapi.responses import StreamingResponse
from pydantic import BaseModel

import cloud
import code_runner
import core
import lsp
import ollama_model
from http_util import http_client, iter_lines, PROBE_TIMEOUT, raise_for_stream
from procs import kill_tree, spawn

router = APIRouter()

class PullRequest(BaseModel):
    model: str
    provider: str = "ollama"
    # Only meaningful when provider == "lmstudio": which upstream the model
    # came from, since Hugging Face and ModelScope need different download
    # mechanisms (see pull_model below). None/"huggingface" keeps the
    # original `lms get` behavior; "modelscope" downloads the GGUF directly.
    source: str | None = None


# ── Model Catalog ──────────────────────────────────────────────────────────────

CATALOG = [
    {"name": "dagbs/qwen2.5-coder-14b-instruct-abliterated", "desc": "14B abliterated coding model — best all-round coding model, 9GB, fast inference", "size_gb": 9.0, "category": "coding", "provider": "ollama", "source": "local"},
    {"name": "qwen2.5-coder:7b", "desc": "Fast coding assistant", "size_gb": 4.7, "category": "coding", "provider": "ollama", "source": "local"},
    {"name": "qwen2.5-coder:32b", "desc": "Most capable coder", "size_gb": 19.0, "category": "coding", "provider": "ollama", "source": "local"},
    {"name": "deepseek-coder-v2:16b", "desc": "Excellent reasoning + code generation", "size_gb": 10.0, "category": "coding", "provider": "ollama", "source": "local"},
    {"name": "qwen2.5-coder:14b", "desc": "Best all-round coding model", "size_gb": 9.0, "category": "coding", "provider": "ollama", "source": "local"},
    {"name": "codellama:13b", "desc": "Meta's code model", "size_gb": 7.4, "category": "coding", "provider": "ollama", "source": "local"},
    {"name": "qwen3-coder:30b-a3b", "desc": "Qwen3 Coder 30B-A3B — excellent agentic coding", "size_gb": 5.5, "category": "coding", "provider": "ollama", "source": "local"},
    {"name": "deepseek-coder:6.7b", "desc": "Compact coder", "size_gb": 3.8, "category": "coding", "provider": "ollama", "source": "local"},
    {"name": "deepseek-r1:14b", "desc": "DeepSeek R1 14B — strong reasoning", "size_gb": 9.0, "category": "reasoning", "provider": "ollama", "source": "local"},
    {"name": "deepseek-r1:7b", "desc": "DeepSeek R1 7B — distilled reasoning", "size_gb": 4.9, "category": "reasoning", "provider": "ollama", "source": "local"},
    {"name": "satyam03/opdx-alpha:latest", "desc": "opdx-alpha — 8.5GB general assistant model, fast and capable", "size_gb": 8.5, "category": "general", "provider": "ollama", "source": "local"},
    {"name": "llama3.3:70b", "desc": "Meta large model", "size_gb": 43.0, "category": "general", "provider": "ollama", "source": "local"},
    {"name": "qwen3:32b", "desc": "Qwen3 32B — powerful reasoning", "size_gb": 19.0, "category": "general", "provider": "ollama", "source": "local"},
    {"name": "phi4:14b", "desc": "Microsoft Phi-4", "size_gb": 9.1, "category": "general", "provider": "ollama", "source": "local"},
    {"name": "qwen3:14b", "desc": "Qwen3 14B — strong reasoning + coding", "size_gb": 9.0, "category": "general", "provider": "ollama", "source": "local"},
    {"name": "qwen3:8b", "desc": "Qwen3 8B — fast general assistant", "size_gb": 4.9, "category": "general", "provider": "ollama", "source": "local"},
    {"name": "llama3.1:8b", "desc": "Meta mid-range", "size_gb": 4.7, "category": "general", "provider": "ollama", "source": "local"},
    {"name": "mistral:7b", "desc": "Fast European model", "size_gb": 4.1, "category": "general", "provider": "ollama", "source": "local"},
    {"name": "gemma2:2b-it", "desc": "Google Gemma 2 2B — fast assistant", "size_gb": 2.4, "category": "general", "provider": "ollama", "source": "local"},
    {"name": "gemma3:1b-it", "desc": "Google Gemma 3 1B — lightweight assistant", "size_gb": 1.4, "category": "general", "provider": "ollama", "source": "local"},
    {"name": "gemma3:12b-it", "desc": "Google Gemma 3 12B — strong multimodal", "size_gb": 10.0, "category": "vision", "provider": "ollama", "source": "local"},
    {"name": "llava:13b", "desc": "Vision model, larger", "size_gb": 8.0, "category": "vision", "provider": "ollama", "source": "local"},
    {"name": "minicpm-v:8b", "desc": "Vision model", "size_gb": 5.5, "category": "vision", "provider": "ollama", "source": "local"},
    {"name": "llava:7b", "desc": "Vision model for image analysis/gen", "size_gb": 4.5, "category": "vision", "provider": "ollama", "source": "local"},
    {"name": "gemma3:4b-it", "desc": "Google Gemma 3 4B — multimodal assistant", "size_gb": 4.5, "category": "vision", "provider": "ollama", "source": "local"},
    {"name": "stable-diffusion-xl-base-1.0", "desc": "Stable Diffusion XL image generation", "size_gb": 6.5, "category": "image-gen", "provider": "ollama", "source": "local"},
    {"name": "flux-schnell", "desc": "Flux Schnell — fast image generation", "size_gb": 4.5, "category": "image-gen", "provider": "ollama", "source": "local"},
    {"name": "z-ai/glm-5.2:free", "desc": "Large-scale reasoning model from Z.ai. Supports text input/output with 1M-token context window. Best for long-horizon agent workflows, project-level software engineering, and complex reasoning tasks.", "size_gb": None, "category": "coding", "provider": "openrouter", "source": "online", "hf_id": "z-ai/glm-5.2", "rank": 1, "good_at": ["reasoning", "agentic workflows", "software engineering", "long-context tasks"], "context_length": 32768},
    {"name": "thinkingmachines/inkling:free", "desc": "Open-weight multimodal MoE model with 41B active parameters out of 975B total. Designed for general-purpose reasoning, coding, agentic and tool-use systems.", "size_gb": None, "category": "general", "provider": "openrouter", "source": "online", "hf_id": "thinkingmachines/inkling", "rank": 2, "good_at": ["coding", "reasoning", "agentic workflows", "multimodal", "general-purpose"], "context_length": 1048576},
    {"name": "openrouter/free", "desc": "Router that selects free models at random from available free models. Smartly filters for models supporting features needed (image understanding, tool calling, structured outputs).", "size_gb": None, "category": "general", "provider": "openrouter", "source": "online", "hf_id": "openrouter/free", "rank": 3, "good_at": ["general use", "multimodal"], "context_length": 200000},
    {"name": "poolside/laguna-xs-2.1:free", "desc": "Latest coding agent model in the 33B-A3B category. Combines speed and coding performance for agentic workflows.", "size_gb": None, "category": "coding", "provider": "openrouter", "source": "online", "hf_id": "poolside/laguna-xs-2.1", "rank": 4, "good_at": ["coding", "agentic workflows"], "context_length": 262144},
    {"name": "poolside/laguna-s-2.1:free", "desc": "Latest coding agent model from Poolside. 118B total parameters with 8B active, scoring 70.2% on Terminal-Bench 2.1.", "size_gb": None, "category": "coding", "provider": "openrouter", "source": "online", "hf_id": "poolside/laguna-s-2.1", "rank": 5, "good_at": ["coding", "agentic workflows", "terminal tasks"], "context_length": 262144},
    {"name": "cohere/north-mini-code:free", "desc": "Cohere's first agentic coding model and debut of the North family. Sparse MoE with 30B total parameters and 3B active, optimized for agentic coding.", "size_gb": None, "category": "coding", "provider": "openrouter", "source": "online", "hf_id": "cohere/north-mini-code", "rank": 6, "good_at": ["coding", "agentic workflows"], "context_length": 256000},
    {"name": "nvidia/nemotron-3.5-lightning:free", "desc": "Open MoE model from NVIDIA with 3B active parameters out of 30B total. Suited for high-throughput agentic workloads and specialized tasks.", "size_gb": None, "category": "coding", "provider": "openrouter", "source": "online", "hf_id": "nvidia/nemotron-3.5-lightning", "rank": 7, "good_at": ["agentic workflows", "high-throughput"], "context_length": 1000000},
    {"name": "nvidia/nemotron-3-super-120b-a12b:free", "desc": "120B-parameter open hybrid MoE model, activating just 12B parameters. Built on hybrid Mamba-Transformer architecture for complex multi-agent applications.", "size_gb": None, "category": "reasoning", "provider": "openrouter", "source": "online", "hf_id": "nvidia/nemotron-3-super-120b-a12b", "rank": 8, "good_at": ["agentic workflows", "multi-agent"], "context_length": 262144},
    {"name": "thinkingmachines/inkling-small:free", "desc": "Open-weight multimodal MoE model with 12B active parameters out of 276B total. Positioned as the smaller, more efficient member of the Inkling family.", "size_gb": None, "category": "general", "provider": "openrouter", "source": "online", "hf_id": "thinkingmachines/inkling-small", "rank": 9, "good_at": ["multimodal", "general-purpose"], "context_length": 1048576},
    {"name": "nvidia/nemotron-3-nano-omni-30b-a3b-reasoning:free", "desc": "30B-A3B open multimodal model designed as perception and context sub-agent in enterprise agent systems. Accepts text, image, video, and audio.", "size_gb": None, "category": "vision", "provider": "openrouter", "source": "online", "hf_id": "nvidia/nemotron-3-nano-omni-30b-a3b", "rank": 10, "good_at": ["agentic workflows", "multimodal/vision", "enterprise"], "context_length": 256000},
    {"name": "nvidia/nemotron-3-ultra-550b-a55b:free", "desc": "Open frontier-reasoning and orchestration model with 55B active parameters out of 550B total. Hybrid Transformer-Mamba MoE architecture.", "size_gb": None, "category": "reasoning", "provider": "openrouter", "source": "online", "hf_id": "nvidia/nemotron-3-ultra-550b-a55b", "rank": 11, "good_at": ["reasoning", "frontier tasks"], "context_length": 1000000},
    {"name": "liquid/lfm-2.5-2.6b:free", "desc": "Compact reasoning model from Liquid AI. Suited for agent workflows, data extraction, RAG, and long-context processing.", "size_gb": None, "category": "general", "provider": "openrouter", "source": "online", "hf_id": "liquid/lfm-2.5-2.6b", "rank": 12, "good_at": ["agentic workflows", "data extraction", "RAG"], "context_length": 65536},
    {"name": "nex-agi/nex-n2.5-mini:free", "desc": "Agentic model built to turn goals into working, verified outcomes. Core strength is agentic coding within a visual feedback loop.", "size_gb": None, "category": "coding", "provider": "openrouter", "source": "online", "hf_id": "nex-agi/nex-n2.5-mini", "rank": 13, "good_at": ["coding", "agentic workflows", "visual feedback"], "context_length": 262144},
    {"name": "nex-agi/nex-n2.5-pro:free", "desc": "Agentic model built to turn goals into working, verified outcomes. Core strength is agentic coding within a visual feedback loop.", "size_gb": None, "category": "coding", "provider": "openrouter", "source": "online", "hf_id": "nex-agi/nex-n2.5-pro", "rank": 14, "good_at": ["coding", "agentic workflows", "visual feedback"], "context_length": 262144},
    {"name": "inclusionai/ling-3.0-flash-vl:free", "desc": "Ling 3.0 Flash VL builds on Ling 3.0 Flash (124B total / 5.5B active MoE), strengthening language capabilities with native visual perception.", "size_gb": None, "category": "vision", "provider": "openrouter", "source": "online", "hf_id": "inclusionai/ling-3.0-flash-vl", "rank": 15, "good_at": ["general use", "multimodal", "vision"], "context_length": 262144},
    {"name": "inclusionai/ling-3.0-flash-fin:free", "desc": "Finance-focused MoE model from InclusionAI built on Ling 3.0 Flash. Designed for real-world investment analysis and financial tasks.", "size_gb": None, "category": "general", "provider": "openrouter", "source": "online", "hf_id": "inclusionai/ling-3.0-flash-fin", "rank": 16, "good_at": ["finance", "investment analysis"], "context_length": 262144},
    {"name": "inclusionai/ling-3.0-flash-sante:free", "desc": "Health and medicine-focused MoE model from InclusionAI built on Ling 3.0 Flash. Designed for medical and health analysis tasks.", "size_gb": None, "category": "general", "provider": "openrouter", "source": "online", "hf_id": "inclusionai/ling-3.0-flash-sante", "rank": 17, "good_at": ["health", "medicine", "medical analysis"], "context_length": 262144},
    {"name": "dots-studio/dots-3-note-preview:free", "desc": "Open-weight MoE model from Dots Studio with 16B active parameters out of 280B total. Lightest model in the Dots 3 family.", "size_gb": None, "category": "general", "provider": "openrouter", "source": "online", "hf_id": "dots-studio/dots-3-note-preview", "rank": 18, "good_at": ["general use", "long-context"], "context_length": 512000},
    {"name": "stealth/union-alpha", "desc": "Multimodal model built for research, coding, and agentic workflows, delivering frontier-level performance across general-purpose tasks.", "size_gb": None, "category": "coding", "provider": "openrouter", "source": "online", "hf_id": "stealth/union-alpha", "rank": 19, "good_at": ["coding", "research", "agentic workflows", "multimodal"], "context_length": 262144},
    {"name": "google/gemma-4-26b-a4b-it:free", "desc": "MoE model from Google DeepMind. Despite 25.2B total parameters, only 3.8B activate per token — delivering near-31B quality at half the compute.", "size_gb": None, "category": "general", "provider": "openrouter", "source": "online", "hf_id": "google/gemma-4-26b-a4b-it", "rank": 20, "good_at": ["general use", "reasoning"], "context_length": 262144},
    {"name": "google/gemma-4-31b-it:free", "desc": "30.7B dense multimodal model from Google DeepMind supporting text and image input with text output. Features 256K context window and configurable thinking.", "size_gb": None, "category": "general", "provider": "openrouter", "source": "online", "hf_id": "google/gemma-4-31b-it", "rank": 21, "good_at": ["reasoning", "multimodal", "vision"], "context_length": 262144},
    {"name": "google/lyria-3-pro-preview", "desc": "Full-length song generation model from Google's Lyria family. Generates high-quality 48kHz audio. Per-song pricing applies.", "size_gb": None, "category": "audio", "provider": "openrouter", "source": "online", "hf_id": "google/lyria-3-pro-preview", "rank": 22, "good_at": ["audio/music generation"], "context_length": 1048576},
    {"name": "google/lyria-3-clip-preview", "desc": "30-second music clip generation from Google's Lyria family. Generates high-quality 48kHz audio clips. Per-clip pricing applies.", "size_gb": None, "category": "audio", "provider": "openrouter", "source": "online", "hf_id": "google/lyria-3-clip-preview", "rank": 23, "good_at": ["audio/music generation"], "context_length": 1048576},
    {"name": "nvidia/nemotron-3.5-content-safety:free", "desc": "Compact 4B-parameter multimodal guardrail model from NVIDIA, fine-tuned from Google Gemma-3-4B. Moderates inputs and responses for LLMs and VLMs.", "size_gb": None, "category": "general", "provider": "openrouter", "source": "online", "hf_id": "nvidia/nemotron-3.5-content-safety", "rank": 24, "good_at": ["content safety", "moderation", "multimodal"], "context_length": 128000}
]

@router.get("/api/models/catalog")
async def model_catalog():
    unavailable = _catalog_unavailable_names()
    return {"catalog": [c for c in CATALOG if c["name"] not in unavailable]}

@router.post("/api/models/refresh")
async def refresh_models():
    """Manual trigger for the "Update Models" button — everything here
    otherwise only runs at boot or on its own 24h scheduler (see lifespan):
    re-validates the curated CATALOG against its live registries so a dead
    entry drops out, invalidates the rankings cache so every model's coding-
    ability tier gets recomputed against the current installed list instead
    of whatever was cached, and re-checks the Language Server versions."""
    await _validate_catalog()
    _invalidate_rankings_cache()
    await lsp._check_lsp_updates()
    return {"success": True}

@router.get("/api/models")
async def list_models():
    async with http_client(timeout=PROBE_TIMEOUT) as client:
        try:
            r = await client.get(f"{core.OLLAMA}/api/tags")
            data = r.json()
            models = [m["name"] for m in data.get("models", [])]
            return {"models": models}
        except Exception:
            return {"models": []}

@router.get("/api/models/details")
async def list_models_details():
    """Per-model context_length, used by the frontend to turn a raw token
    count into a percentage of the context window."""
    async with http_client(timeout=PROBE_TIMEOUT) as client:
        try:
            r = await client.get(f"{core.OLLAMA}/api/tags")
            data = r.json()
            models = [
                {"name": m.get("name"), "context_length": (m.get("details") or {}).get("context_length")}
                for m in data.get("models", [])
            ]
            return {"models": models}
        except Exception:
            return {"models": []}

@router.get("/api/models/lmstudio")
async def list_lmstudio_models():
    async with http_client(timeout=PROBE_TIMEOUT) as client:
        try:
            r = await client.get(f"{core.LMSTUDIO}/v1/models")
            data = r.json()
            return {"models": [m["id"] for m in data.get("data", [])]}
        except Exception:
            return {"models": []}

@router.get("/api/models/llama-cpp")
async def list_llama_cpp_models():
    # llama-server's /v1/models entries carry the id under "model"/"name"
    # (OpenAI-compatible servers use "id") — fall back across all three,
    # otherwise the Models tab's llama-cpp list is always empty.
    async with http_client(timeout=PROBE_TIMEOUT) as client:
        try:
            r = await client.get(f"{core.LLAMA_CPP}/v1/models")
            data = r.json()
            return {"models": [m.get("id") or m.get("model") or m.get("name")
                               for m in data.get("data", [])]}
        except Exception:
            return {"models": []}

@router.get("/api/models/airllm")
async def list_airllm_models():
    """The one model currently loaded into the AirLLM server (empty list
    when the server is down or idle) — the Models tab's AirLLM section and
    the model dropdown both key off this."""
    async with http_client(timeout=PROBE_TIMEOUT) as client:
        try:
            r = await client.get(f"{core.AIRLLM}/v1/models")
            data = r.json()
            return {"models": [m["id"] for m in data.get("data", [])]}
        except Exception:
            return {"models": []}

class AirLLMLoadRequest(BaseModel):
    model: str
    max_seq_len: int = 8192
    compression: str | None = None

@router.post("/api/models/airllm/load")
async def load_airllm_model(req: AirLLMLoadRequest):
    """Load a model into the AirLLM server. A Hugging Face repo id (or a
    local checkpoint path) — the first load downloads and splits the
    weights into per-layer shards, which can take a while; poll
    /api/models/airllm/status until `loading` is null."""
    async with http_client(timeout=30) as client:
        try:
            r = await client.post(f"{core.AIRLLM}/v1/airllm/load",
                                  json={"model": req.model, "max_seq_len": req.max_seq_len,
                                        "compression": req.compression})
        except Exception:
            raise HTTPException(502, "AirLLM server not reachable — is setup/airllm-linux.sh installed and airllm.service running?")
    if r.status_code == 200:
        return {"loading": True, "model": req.model}
    raise HTTPException(r.status_code, r.json().get("detail", r.text[:300]))

@router.post("/api/models/airllm/unload")
async def unload_airllm_model():
    async with http_client(timeout=30) as client:
        try:
            r = await client.post(f"{core.AIRLLM}/v1/airllm/unload")
        except Exception:
            raise HTTPException(502, "AirLLM server not reachable — is airllm.service running?")
    return r.json()

@router.get("/api/models/airllm/status")
async def airllm_status():
    async with http_client(timeout=PROBE_TIMEOUT) as client:
        try:
            r = await client.get(f"{core.AIRLLM}/health")
            return r.json()
        except Exception:
            return {"ok": False, "model": None, "loading": None, "error": "AirLLM server not reachable"}

# Curated AirLLM catalog — models with a proven track record on the vendored
# AirLLM v4.0.0 (standard transformers architectures, no remote code) with an
# honest bf16 footprint. `size_gb` is only the fallback estimate used when the
# live Hugging Face size lookup is unreachable; the live value wins.
AIRLLM_RECOMMENDED_MODELS = [
    {"id": "meta-llama/Llama-3.1-8B-Instruct", "name": "Llama 3.1 8B Instruct",
     "blurb": "The safe 8B-class default — the setup script's own recommendation; fits in ~17 GB.", "size_gb": 17},
    {"id": "Qwen/Qwen3-30B-A3B", "name": "Qwen3 30B A3B",
     "blurb": "MoE with ~3B active parameters — AirLLM's speed/quality sweet spot; ~61 GB.", "size_gb": 61},
    {"id": "huihui_ai/meta-llama-3.1-8B-Instruct-abliterated", "name": "Llama 3.1 8B Instruct (uncensored)",
     "blurb": "Uncensored 8B variant of the safe default; ~17 GB.", "size_gb": 17},
    {"id": "Qwen/Qwen2.5-14B-Instruct", "name": "Qwen2.5 14B Instruct",
     "blurb": "Strong mid-size instruct model; ~29 GB, noticeably slower on CPU-only hosts.", "size_gb": 29},
    {"id": "meta-llama/Llama-3.3-70B-Instruct", "name": "Llama 3.3 70B Instruct",
     "blurb": "70B-class flagship — the reason AirLLM exists; ~145 GB, for big disks only.", "size_gb": 145},
]

_AIRLLM_SIZE_CACHE: dict = {}

async def _airllm_repo_size_bytes(model_id: str):
    """Best-known repo size in bytes: the live Hugging Face value when
    reachable (cached for the process lifetime), else the catalog's
    estimate, else None (unknown size → the download pre-check is skipped
    and AirLLM's own check_space still guards the split step)."""
    cached = _AIRLLM_SIZE_CACHE.get(model_id)
    if cached is not None:
        return cached
    try:
        async with http_client(timeout=10) as client:
            r = await client.get(f"https://huggingface.co/api/models/{model_id}")
            if r.status_code == 200:
                used = int(r.json().get("usedStorage") or 0)
                if used > 0:
                    _AIRLLM_SIZE_CACHE[model_id] = used
                    return used
    except Exception:
        pass
    entry = next((m for m in AIRLLM_RECOMMENDED_MODELS if m["id"] == model_id), None)
    # Not cached: the next call may well reach Hugging Face.
    return entry["size_gb"] * 1024 ** 3 if entry else None

class AirLLMDownloadRequest(BaseModel):
    model: str

@router.get("/api/models/airllm/catalog")
async def airllm_catalog():
    """Available AirLLM models: the curated catalog merged with what the
    sidecar has actually cached ('installed' = downloaded + split, ready to
    load without a download) and what is loaded right now, plus the free
    space on the model-cache volume. When the sidecar is down the catalog
    still renders and 'server' tells the UI to show the setup hint."""
    status = await airllm_status()
    installed = []
    if status.get("ok"):
        async with http_client(timeout=PROBE_TIMEOUT) as client:
            try:
                r = await client.get(f"{core.AIRLLM}/v1/airllm/installed")
                installed = r.json().get("installed", [])
            except Exception:
                installed = []
    known = {m["id"] for m in AIRLLM_RECOMMENDED_MODELS}
    models = []
    sizes = await asyncio.gather(*(_airllm_repo_size_bytes(m["id"]) for m in AIRLLM_RECOMMENDED_MODELS))
    for entry, size in zip(AIRLLM_RECOMMENDED_MODELS, sizes):
        models.append({
            "id": entry["id"], "name": entry["name"], "blurb": entry["blurb"],
            "size_gb": round(size / 1024 ** 3, 1) if size else None,
            "installed": entry["id"] in installed,
            "loaded": status.get("model") == entry["id"],
        })
    for extra in sorted(set(installed) - known):
        models.append({"id": extra, "name": extra,
                       "blurb": "Custom model (downloaded from a Hugging Face repo id)",
                       "size_gb": None, "installed": True,
                       "loaded": status.get("model") == extra})
    free_bytes = status.get("disk_free")
    return {
        "server": {"ok": bool(status.get("ok")), "device": status.get("device"),
                   "disk_free_gb": round(free_bytes / 1024 ** 3, 1) if free_bytes else None,
                   "cache_dir": status.get("cache_dir"), "loading": status.get("loading")},
        "models": models,
    }

@router.post("/api/models/airllm/download")
async def download_airllm_model(req: AirLLMDownloadRequest):
    """Download + split a model into the persistent AirLLM cache so a later
    load skips the download. Pre-checks free disk against the model's known
    size: both the original weights AND the split shards stay on disk."""
    status = await airllm_status()
    if not status.get("ok"):
        raise HTTPException(502, "AirLLM server not reachable — run setup/airllm-linux.sh first (builds the venv and starts the server).")
    size = await _airllm_repo_size_bytes(req.model)
    free = status.get("disk_free")
    if size and free and free < size * 1.35:
        raise HTTPException(400, f"Not enough disk space: '{req.model}' needs about "
                                 f"{size * 1.35 / 1024 ** 3:.0f} GB free (download + split shards) "
                                 f"but the model cache volume has {free / 1024 ** 3:.0f} GB free. "
                                 f"Free up space or pick a smaller model.")
    async with http_client(timeout=30) as client:
        try:
            r = await client.post(f"{core.AIRLLM}/v1/airllm/download", json={"model": req.model})
        except Exception:
            raise HTTPException(502, "AirLLM server not reachable — check airllm.service")
    if r.status_code == 200:
        return r.json()
    raise HTTPException(r.status_code, r.json().get("detail", r.text[:300]))

def _find_gguf_paths(obj) -> list:
    """Recursively hunt any JSON value for GGUF file paths, sidestepping the
    exact response-envelope shape (ModelScope's own hub client wraps its file
    listing under different keys across endpoints/API versions) — a string is
    treated as a GGUF path if it simply ends in .gguf, wherever it sits in
    the structure."""
    found = []
    if isinstance(obj, str):
        if obj.lower().endswith(".gguf"):
            found.append(obj)
    elif isinstance(obj, dict):
        for v in obj.values():
            found.extend(_find_gguf_paths(v))
    elif isinstance(obj, list):
        for v in obj:
            found.extend(_find_gguf_paths(v))
    return found

def _find_list_of_dicts(obj, key_hint=("Path", "Name", "path", "name")) -> list:
    """Recursively locate the first list of model-entry dicts inside an
    arbitrarily-wrapped API response (ModelScope's OpenAPI envelope shape
    isn't fully documented) — identified by the presence of one of the given
    identifying keys, rather than a hardcoded envelope path. Returns []
    (never raises) if nothing matches, so a schema surprise degrades to "no
    results" instead of a 500."""
    if isinstance(obj, list) and obj and all(isinstance(i, dict) for i in obj):
        if any(any(k in i for k in key_hint) for i in obj):
            return obj
    if isinstance(obj, dict):
        for v in obj.values():
            found = _find_list_of_dicts(v, key_hint)
            if found:
                return found
    return []

@router.get("/api/models/search")
async def search_models(q: str, provider: str = "all"):
    """Live search across every provider — the static CATALOG above is a
    small curated list; this is how the Models tab finds anything else,
    including uncensored/abliterated variants that show up long after this
    file was last edited. Ollama has no public search API of its own, so
    that side scrapes ollama.com's own search page (same technique as the
    existing web_search tool uses for DuckDuckGo). Hugging Face and
    ModelScope both host GGUF weights LM Studio can load without ever being
    "the LM Studio catalog" itself — `provider` in the *result* is still
    "lmstudio" for both (that's the local store they land in and get loaded
    from), while `source` says which upstream it actually came from, since
    that decides how pull_model() has to fetch it: `lms get <hf-id>` works
    for Hugging Face, but not ModelScope (see pull_model's own note)."""
    results = []

    if provider in ("all", "ollama"):
        try:
            async with http_client(timeout=10, follow_redirects=True) as client:
                r = await client.get("https://ollama.com/search", params={"q": q},
                                      headers={"User-Agent": "Mozilla/5.0"})
            # Each result is <li x-test-model>...<a href="/name">...</a></li>;
            # matching the anchor through to the closing </li> avoids needing
            # to balance the nested <li> tags icons/badges add inside it.
            anchors = list(re.finditer(r'<a href="/([a-zA-Z0-9_.\-/]+)" class="group w-full">(.*?)</a>\s*</li>',
                                        r.text, re.DOTALL))
            for m in anchors[:15]:
                name, body = m.group(1), m.group(2)
                size_m = re.search(r'x-test-size[^>]*>([^<]+)<', body)
                pulls_m = re.search(r'x-test-pull-count[^>]*>([^<]+)<', body)
                results.append({
                    "provider": "ollama",
                    "source": "ollama",
                    "name": name,
                    "desc": f"{pulls_m.group(1)} pulls" if pulls_m else "",
                    "size_label": size_m.group(1) if size_m else "",
                })
        except Exception:
            pass

    # "lmstudio" is kept as an accepted alias for "huggingface" — that's what
    # this branch always actually searched, before ModelScope existed as a
    # second GGUF source to distinguish it from.
    if provider in ("all", "huggingface", "lmstudio"):
        try:
            async with http_client(timeout=10) as client:
                r = await client.get("https://huggingface.co/api/models", params={
                    "search": q, "filter": "gguf", "limit": 15,
                    "sort": "downloads", "direction": "-1",
                })
                for m in r.json():
                    results.append({
                        "provider": "lmstudio",
                        "source": "huggingface",
                        "name": m.get("id", ""),
                        "desc": f"{m.get('downloads', 0)} downloads, {m.get('likes', 0)} likes",
                        "size_label": "",
                    })
        except Exception:
            pass

    if provider in ("all", "modelscope"):
        try:
            async with http_client(timeout=10) as client:
                r = await client.get("https://www.modelscope.cn/openapi/v1/models", params={
                    "search": q, "page_number": 1, "page_size": 15,
                })
                entries = _find_list_of_dicts(r.json())
                for m in entries[:15]:
                    repo_id = m.get("Path") or m.get("path") or m.get("Name") or m.get("name")
                    if not repo_id:
                        continue
                    downloads = m.get("Downloads") or m.get("downloads")
                    results.append({
                        "provider": "lmstudio",
                        "source": "modelscope",
                        "name": repo_id,
                        "desc": f"{downloads} downloads" if downloads else "ModelScope model",
                        "size_label": "",
                    })
        except Exception:
            pass

    return {"results": results}

@router.get("/api/models/check-update")
async def check_model_update(model: str):
    """Compares the installed build's digest against the Ollama registry's
    current manifest digest for the same name:tag. Ollama tags are mutable —
    publishers can republish a newer build under the same tag — so a digest
    difference means the registry has a newer build than what's on disk.
    Pulling the same name:tag again fetches the new build and replaces the
    old weights in place (that's how the frontend's Update button works)."""
    if not model:
        raise HTTPException(400, "Missing model")
    if "/" in model and model.split("/", 1)[0] in cloud.CLOUD_PROVIDERS:
        raise HTTPException(400, "Cloud models can't be checked against the Ollama registry")

    async with http_client(timeout=PROBE_TIMEOUT) as client:
        try:
            r = await client.get(f"{core.OLLAMA}/api/tags")
            local = next((m.get("digest") for m in r.json().get("models", [])
                          if m.get("name") == model), None)
        except Exception:
            local = None
    if not local:
        raise HTTPException(404, "Model not installed locally")

    # "ns/repo:tag" → registry path "ns/repo", tag; "repo:tag" → "library/repo"
    if ":" in model.split("/")[-1]:
        path, tag = model.rsplit(":", 1)
    else:
        path, tag = model, "latest"
    if "/" not in path:
        path = "library/" + path

    try:
        async with http_client(timeout=15) as client:
            rm = await client.get(
                f"https://registry.ollama.ai/v2/{path}/manifests/{tag}",
                headers={"Accept": "application/vnd.docker.distribution.manifest.v2+json, "
                                   "application/vnd.oci.image.manifest.v1+json"})
        if rm.status_code == 404:
            # third-party repo deleted / never existed in the registry
            return {"model": model, "update_available": False, "unknown": True}
        rm.raise_for_status()
        remote = hashlib.sha256(rm.content).hexdigest()
    except Exception as e:
        return {"model": model, "update_available": False, "error": str(e)[:200]}

    return {"model": model, "update_available": remote != local,
            "current_digest": local, "latest_digest": remote}

async def _modelscope_gguf_download(repo_id: str):
    """Download the first GGUF file found in a ModelScope model repo straight
    into LM Studio's local model store (~/.lmstudio/models/<repo_id>/<file>),
    the same folder layout LM Studio scans on its own — so once this
    finishes, the file shows up as "installed" exactly like a Hugging Face
    pull, with no LM Studio-side import step. Needed because `lms get` only
    resolves Hugging Face URLs (see pull_model's note above); ModelScope has
    no equivalent CLI hook, so this hits its REST API directly. Endpoints are
    the ones modelscope_hub itself calls (verified against its source, since
    ModelScope's REST API isn't fully documented publicly): file listing at
    GET /api/v1/models/{repo_id}/repo/files and raw download at
    GET /api/v1/models/{repo_id}/repo?Revision=...&FilePath=...— both public,
    no auth token required for a public repo."""
    async with http_client(timeout=20) as client:
        try:
            r = await client.get(
                f"https://www.modelscope.cn/api/v1/models/{repo_id}/repo/files",
                params={"Revision": "master", "Recursive": "True"})
            r.raise_for_status()
            paths = _find_gguf_paths(r.json())
        except Exception as e:
            yield json.dumps({"status": "error", "error": f"Could not list files for {repo_id} on ModelScope: {e}"}) + "\n"
            return
    if not paths:
        yield json.dumps({"status": "error", "error": f"No .gguf file found in {repo_id} on ModelScope."}) + "\n"
        return
    # Several quant sizes are often offered in one repo — prefer the common
    # "q4_k_m" middle ground over grabbing every file; otherwise take the
    # only/first one found.
    file_path = next((p for p in paths if "q4_k_m" in p.lower()), paths[0])

    dest_dir = Path.home() / ".lmstudio" / "models" / repo_id
    dest_dir.mkdir(parents=True, exist_ok=True)
    dest_file = dest_dir / Path(file_path).name
    tmp_file = dest_file.with_suffix(dest_file.suffix + ".part")

    try:
        async with http_client(timeout=None) as client:
            async with client.stream(
                "GET", f"https://www.modelscope.cn/api/v1/models/{repo_id}/repo",
                params={"Revision": "master", "FilePath": file_path},
                follow_redirects=True,
            ) as resp:
                resp.raise_for_status()
                total = int(resp.headers.get("content-length") or 0)
                done = 0
                with open(tmp_file, "wb") as f:
                    async for chunk in resp.aiter_bytes(1024 * 256):
                        f.write(chunk)
                        done += len(chunk)
                        yield json.dumps({"status": f"Downloading {dest_file.name}...",
                                           "completed": done, "total": total or done}) + "\n"
        tmp_file.rename(dest_file)
    except Exception as e:
        tmp_file.unlink(missing_ok=True)
        yield json.dumps({"status": "error", "error": f"Download failed: {e}"}) + "\n"
        return
    _invalidate_rankings_cache()
    yield json.dumps({"status": "success"}) + "\n"

@router.post("/api/models/pull")
async def pull_model(req: PullRequest):
    if req.provider == "lmstudio" and req.source == "modelscope":
        return StreamingResponse(_modelscope_gguf_download(req.model), media_type="application/x-ndjson")

    if req.provider == "lmstudio":
        # `lms get <org>/<repo>` resolves against LM Studio's own curated
        # catalog and 404s on plenty of real HF repos that aren't in it (even
        # ones its own search surfaces) — confirmed live: the bare id from
        # our own /api/models/search failed with "artifact does not exist",
        # while the full HF URL for the exact same repo worked. `lms get`'s
        # own --help says as much ("If you wish to download from Hugging
        # Face directly, use the full URL"), so always build one here rather
        # than pass the bare id through.
        model_ref = req.model if req.model.startswith("http") else f"https://huggingface.co/{req.model}"
        async def stream_lmstudio():
            try:
                proc = await asyncio.create_subprocess_exec(
                    core.LMS_BIN, "get", model_ref, "-y",
                    stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT,
                )
            except (FileNotFoundError, PermissionError):
                # LM Studio's `lms` CLI isn't installed/on PATH — surface this
                # the same way any other failed pull is surfaced instead of
                # letting the subprocess-spawn exception crash the stream.
                yield json.dumps({"status": "error",
                                   "error": "LM Studio's `lms` CLI isn't installed. Run setup/lmstudio-linux.sh "
                                            "(or the macOS/Windows equivalent) to install and start it first."}) + "\n"
                return
            buf = b""
            while True:
                chunk = await proc.stdout.read(256)
                if not chunk:
                    break
                buf += chunk
                # lms prints a carriage-return-updated progress bar, not
                # newline-delimited NDJSON like Ollama's own /api/pull — parse
                # out a percentage and re-shape it into the same
                # {status, completed, total} the frontend's pull progress bar
                # already understands, so one UI works for both providers.
                for piece in buf.split(b"\r"):
                    text = piece.decode(errors="replace").strip()
                    pct_m = re.search(r'(\d+(?:\.\d+)?)\s*%', text)
                    if pct_m:
                        pct = float(pct_m.group(1))
                        yield json.dumps({"status": text, "completed": pct, "total": 100}) + "\n"
                buf = buf.split(b"\r")[-1]
            await proc.wait()
            if proc.returncode == 0:
                _invalidate_rankings_cache()
            yield json.dumps({"status": "success" if proc.returncode == 0 else "error"}) + "\n"
        return StreamingResponse(stream_lmstudio(), media_type="application/x-ndjson")

    async def stream():
        try:
            # No read limit: Ollama can be silent for minutes while it checks
            # a large download.
            async with http_client(timeout=httpx.Timeout(None, connect=10)) as client:
                async with client.stream("POST", f"{core.OLLAMA}/api/pull",
                                         json={"model": req.model, "name": req.model}) as r:
                    await raise_for_stream(r)
                    async for line in iter_lines(r):
                        if not line:
                            continue
                        if '"success"' in line:
                            _invalidate_rankings_cache()
                        yield line + "\n"
        except Exception as e:
            yield json.dumps({"status": "error", "error": f"Download failed: {e or type(e).__name__}"}) + "\n"
    return StreamingResponse(stream(), media_type="application/x-ndjson")

@router.delete("/api/models/{model_name:path}")
async def delete_model(model_name: str, provider: str = "ollama"):
    if provider == "lmstudio":
        # LM Studio has no delete API of its own to proxy — this removes the
        # actual file(s) from its local model store directly. Resolved and
        # bounds-checked against the store root before anything touches disk
        # (model_name is attacker-influenced: it's whatever LM Studio's own
        # /v1/models reported, which in turn came from a HF/ModelScope repo
        # id) so "../../something-important" can't escape ~/.lmstudio/models.
        base = (Path.home() / ".lmstudio" / "models").resolve()
        target = (base / model_name).resolve()
        if target == base or not target.is_relative_to(base) or not target.exists():
            return {"success": False}
        try:
            if target.is_dir():
                shutil.rmtree(target)
            else:
                target.unlink()
            # LM Studio's own layout is <publisher>/<repo>/<file>.gguf —
            # clean up now-empty parent dirs so a removed model doesn't leave
            # an empty publisher/repo folder behind.
            parent = target.parent
            while parent != base and parent.exists() and not any(parent.iterdir()):
                parent.rmdir()
                parent = parent.parent
        except Exception:
            return {"success": False}
        _invalidate_rankings_cache()
        return {"success": True}

    async with http_client(timeout=30) as client:
        try:
            r = await client.request("DELETE", f"{core.OLLAMA}/api/delete",
                                     json={"model": model_name, "name": model_name})
        except httpx.HTTPError as e:
            return {"success": False, "error": f"Ollama is not reachable: {e}"}
        if r.status_code == 200:
            _invalidate_rankings_cache()
        return {"success": r.status_code == 200}


class SelectRequest(BaseModel):
    model: str

@router.post("/api/models/select")
async def select_model(req: SelectRequest):
    """The model picked in the page: loaded now, and kept until another is picked."""
    error = await ollama_model.select(req.model)
    return {"ok": not error, "error": error}

@router.post("/api/models/release")
async def release_model():
    """Free the selected model's memory, for a launcher about to stop the app."""
    await ollama_model.release()
    return {"ok": True}


class ApiKeyRequest(BaseModel):
    provider: str
    key: str

@router.get("/api/keys")
async def list_api_keys():
    """Reports which cloud providers have a key configured — never the key
    values themselves, so this is safe to call from the frontend freely."""
    keys = core._load_api_keys()
    return {
        provider: {"label": meta["label"], "configured": bool(keys.get(provider))}
        for provider, meta in cloud.CLOUD_PROVIDERS.items()
    }

@router.post("/api/keys")
async def set_api_key(req: ApiKeyRequest):
    if req.provider not in cloud.CLOUD_PROVIDERS:
        raise HTTPException(400, f"Unknown provider '{req.provider}'. Valid: {', '.join(cloud.CLOUD_PROVIDERS)}")
    key = req.key.strip()
    if key:
        try:
            await cloud._test_cloud_key(req.provider, key)
        except Exception as e:
            raise HTTPException(400, f"That key was rejected by {cloud.CLOUD_PROVIDERS[req.provider]['label']} — {e}")
    keys = core._stored_api_keys()
    if key:
        keys[req.provider] = key
    else:
        keys.pop(req.provider, None)
    core._save_api_keys(keys)
    return {"ok": True}

class ExpoTokenRequest(BaseModel):
    token: str

@router.get("/api/keys/expo")
async def get_expo_key_status():
    keys = core._load_api_keys()
    return {"configured": bool(keys.get("expo_token"))}

@router.post("/api/keys/expo")
async def set_expo_key(req: ExpoTokenRequest):
    token = req.token.strip()
    if token:
        # Validated against the real eas-cli tool (confirmed live: `eas-cli
        # whoami` cleanly prints "Not logged in" and exits non-zero with a
        # bad/missing token, no auth needed to run the check itself) — same
        # "reject a bad key now, don't let it fail silently at build time"
        # reasoning as the LLM provider keys above.
        proc = await spawn(
            *code_runner._win_exec_args(["npx", "--yes", "eas-cli", "whoami"]),
            env={**os.environ, "EXPO_TOKEN": token},
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT,
        )
        try:
            out, _ = await asyncio.wait_for(proc.communicate(), timeout=120)
        except asyncio.TimeoutError:
            await kill_tree(proc)
            raise HTTPException(504, "Checking the token with Expo took too long. Try again.")
        lines = [l for l in out.decode(errors="replace").splitlines() if not l.strip().startswith("npm warn")]
        text = "\n".join(lines).strip()
        if proc.returncode != 0 or "not logged in" in text.lower():
            raise HTTPException(400, f"That token was rejected by Expo — {text or 'unknown error'}")
    keys = core._stored_api_keys()
    if token:
        keys["expo_token"] = token
    else:
        keys.pop("expo_token", None)
    core._save_api_keys(keys)
    return {"ok": True}

def _cloud_model_for(provider: str, meta: dict) -> str:
    # All providers now have dynamic model lists; use the default model from metadata
    return meta["default_model"]

@router.get("/api/models/cloud")
async def list_cloud_models():
    """Only lists a provider's model as usable once a key is actually
    configured for it — no point offering a model the app can't call."""
    keys = core._load_api_keys()
    return {"models": [f"{p}/{_cloud_model_for(p, meta)}" for p, meta in cloud.CLOUD_PROVIDERS.items() if keys.get(p)]}

@router.get("/api/models/cloud/details")
async def cloud_model_details():
    """Cards for the Models tab's Paid section: per-provider default model
    (the user's persisted pick for gateway providers — OpenRouter, NanoGPT,
    haimaker.ai, Perplexity — since those aren't fixed to one model like
    Anthropic/OpenAI/Google are), key status, month-to-date spend against the
    shared budget (_cost_summary — same figure Chat's cost line shows), and
    the estimated per-million-token rates. Each provider's picker lists
    all currently-available models with live pricing where available."""
    keys = core._load_api_keys()
    cost = cloud._cost_summary()

    # ── Fetch live pricing from gateway providers ────────────────────────
    try:
        provider_names = list(cloud.GATEWAY_LIVE_PRICING_FETCHERS.keys())
        pricing_results = await asyncio.gather(*(fetcher() for fetcher in cloud.GATEWAY_LIVE_PRICING_FETCHERS.values()))
        live_prices_by_provider = dict(zip(provider_names, pricing_results))
    except Exception:
        live_prices_by_provider = {}

    # ── Fetch full model lists from each provider ─────────────────────────
    provider_models = {}  # provider -> {model_id: {"model", "input_per_mtok", "output_per_mtok", "is_free", "label"}}

    # OpenRouter/NanoGPT/haimaker/OpenCode Zen/Groq: each already has a
    # GATEWAY_LIVE_PRICING_FETCHERS entry returning exactly this shape (see
    # _fetch_*_models_with_pricing above) — this used to re-fetch and
    # re-parse each provider's raw endpoint again from scratch right here,
    # in a second copy of the same logic that (independently) never set a
    # "model" field on each entry, so every gateway-model <option> in the
    # Paid tab's picker silently rendered value="undefined" and any pick
    # sent literally the string "undefined" as the model id. Just reuse
    # what was already fetched above instead of duplicating (and
    # re-diverging from) the parsing logic.
    for gw_provider in cloud.GATEWAY_LIVE_PRICING_FETCHERS:
        if gw_provider in live_prices_by_provider:
            provider_models[gw_provider] = live_prices_by_provider[gw_provider]

    # Perplexity: fixed Sonar tiers
    perplexity_tiers = [
        {"model": "sonar", "label": "Sonar"},
        {"model": "sonar-pro", "label": "Sonar Pro"},
        {"model": "sonar-reasoning-pro", "label": "Sonar Reasoning Pro"},
        {"model": "sonar-deep-research", "label": "Sonar Deep Research"},
    ]
    pp_models = []
    for tier in perplexity_tiers:
        pp_models.append({
            "model": tier["model"],
            "label": tier["label"],
            "input_per_mtok": cloud.PRICING["perplexity"].get(tier["model"], {}).get("input"),
            "output_per_mtok": cloud.PRICING["perplexity"].get(tier["model"], {}).get("output"),
            "is_free": cloud.PRICING["perplexity"].get(tier["model"], {}).get("input") == 0,
        })
    provider_models["perplexity"] = {tier["model"]: tier for tier in pp_models}

    # Anthropic, OpenAI and Google list their models but not their prices.
    async def listed(provider: str, url: str, field: str, id_key: str, **request) -> None:
        if not keys.get(provider):
            return
        try:
            async with http_client(timeout=10) as client:
                r = await client.get(url, **request)
            r.raise_for_status()
            entries = r.json().get(field, [])
        except (httpx.HTTPError, ValueError):
            return
        models = {}
        for entry in entries:
            model_id = entry.get(id_key, "").removeprefix("models/")
            rates = cloud.PRICING.get(provider, {}).get(model_id, {})
            models[model_id] = {"model": model_id, "label": model_id,
                                "input_per_mtok": rates.get("input"), "output_per_mtok": rates.get("output"),
                                "is_free": rates.get("input") == 0}
        provider_models[provider] = models

    await asyncio.gather(
        listed("anthropic", "https://api.anthropic.com/v1/models", "data", "id",
               headers={"x-api-key": keys.get("anthropic", ""), "anthropic-version": "2023-06-01"}),
        listed("openai", "https://api.openai.com/v1/models", "data", "id",
               headers={"Authorization": f"Bearer {keys.get('openai', '')}"}),
        listed("google", "https://generativelanguage.googleapis.com/v1beta/models", "models", "name",
               headers={"x-goog-api-key": keys.get("google", "")}))

    # ── Build output entries ─────────────────────────────────────────────
    out = []
    for p, meta in cloud.CLOUD_PROVIDERS.items():
        model = _cloud_model_for(p, meta)
        rates = await cloud._live_rates(p, model) or cloud.PRICING.get(p, {}).get(model) or cloud.PRICING.get(p, {}).get("default", {})

        entry = {
            "provider": p, "label": meta["label"], "model": model,
            "configured": bool(keys.get(p)),
            "input_per_mtok": rates.get("input"), "output_per_mtok": rates.get("output"),
        }
        if keys.get(p):
            entry["budget"] = cost  # {period, budget, spent, remaining, percent_left, by_model}

        # Add all available models for this provider
        models_list = provider_models.get(p, [])
        # Convert dict to list if we have a dict
        if isinstance(models_list, dict):
            models_list = list(models_list.values())
        entry["models"] = models_list

        out.append(entry)

    return {"models": out}

@router.get("/api/models/staleness")
async def get_model_staleness():
    """Result of the startup/24h check (_validate_cloud_defaults) — any
    configured provider default that no longer appears in that provider's
    own live model list. The frontend surfaces this as a warning banner so
    it doesn't take a broken chat request to notice."""
    if CLOUD_MODEL_STALENESS_FILE.exists():
        try:
            return json.loads(CLOUD_MODEL_STALENESS_FILE.read_text(encoding="utf-8"))
        except Exception:
            pass
    return {"checked_at": None, "stale": []}


async def _fetch_ollama_pulls(model_name: str) -> int:
    """Scrape ollama.com search results for pull count of a model name."""
    try:
        async with http_client(timeout=8) as client:
            r = await client.get("https://ollama.com/search", params={"q": model_name})
            txt = r.text
            # look for patterns like "1.2k downloads" or "1,234 downloads"
            import re
            m = re.search(r'([\d,]+(?:\.\d+)?k?\s*download)', txt, re.I)
            if m:
                num_str = m.group(1).replace(",", "").replace("k", "000").replace("download", "").strip()
                return int(float(num_str))
    except Exception:
        pass
    return 0


async def _fetch_hf_model_meta(model_id: str) -> dict:
    """Fetch Hugging Face model metadata: downloads and likes."""
    try:
        async with http_client(timeout=8) as client:
            r = await client.get(f"https://huggingface.co/api/models/{model_id}")
            if r.status_code == 200:
                j = r.json()
                return {
                    "downloads": j.get("downloads", 0),
                    "likes": j.get("likes", 0),
                    "tags": j.get("tags", []),
                }
    except Exception:
        pass
    return {"downloads": 0, "likes": 0, "tags": []}


CLOUD_MODEL_STALENESS_FILE = Path(__file__).parent.parent / "model_staleness_cache.json"

async def _provider_live_model_ids(provider: str, key: str) -> set | None:
    """Query a provider's OWN models-list endpoint for the ids it currently
    serves. Returns None (not an empty set) when the check itself couldn't
    complete — network error, bad key, unrecognized provider — so callers
    can tell "couldn't verify" apart from "verified, and it's genuinely
    gone", and never flag a false staleness warning from a fetch failure."""
    try:
        async with http_client(timeout=10) as client:
            if provider == "anthropic":
                r = await client.get("https://api.anthropic.com/v1/models",
                                      headers={"x-api-key": key, "anthropic-version": "2023-06-01"})
                if r.status_code != 200:
                    return None
                return {m["id"] for m in r.json().get("data", [])}
            if provider == "openai":
                r = await client.get("https://api.openai.com/v1/models",
                                      headers={"Authorization": f"Bearer {key}"})
                if r.status_code != 200:
                    return None
                return {m["id"] for m in r.json().get("data", [])}
            if provider == "google":
                r = await client.get("https://generativelanguage.googleapis.com/v1beta/models",
                                      params={"key": key})
                if r.status_code != 200:
                    return None
                # Google's ids come back prefixed "models/gemini-3.8-flash".
                return {m["name"].split("/", 1)[-1] for m in r.json().get("models", [])}
    except Exception:
        return None
    return None

async def _validate_cloud_defaults() -> list:
    """Checked at startup and every 24h (see lifespan() and the scheduled
    job below it) — confirms each configured provider's default_model still
    exists in THAT PROVIDER'S OWN live model list, so a default going stale
    gets noticed automatically instead of silently sitting there for months.
    (This session found gpt-4o, claude-sonnet-4-6, and gemini-2.0-flash all
    stale at once, with nothing having ever flagged it — the direct reason
    this check exists.) It can only detect drift, not fix it: there's no
    reliable way to auto-pick "the correct new flagship" from a bare model
    list, so a hit here just surfaces what needs a manual look, via a
    desktop notification and /api/models/staleness for the UI to show.
    The gateway providers (OpenRouter, NanoGPT, haimaker.ai, Perplexity)
    aren't checked here — OpenRouter/NanoGPT/haimaker are already
    re-validated live on every /api/models/cloud/details call via
    GATEWAY_LIVE_PRICING_FETCHERS, and Perplexity's tiny fixed Sonar lineup
    has no live endpoint to check against anyway (see PRICING["perplexity"]'s
    comment)."""
    keys = core._load_api_keys()
    stale = []
    for p, meta in cloud.CLOUD_PROVIDERS.items():
        key = keys.get(p)
        if not key:
            continue  # can't check without a key — unverifiable, not an error
        live_ids = await _provider_live_model_ids(p, key)
        if live_ids is None:
            continue  # the check itself failed — never flag a false positive from that
        if meta["default_model"] not in live_ids:
            stale.append({"provider": p, "label": meta["label"], "configured_model": meta["default_model"]})
    try:
        CLOUD_MODEL_STALENESS_FILE.write_text(json.dumps({"checked_at": time.time(), "stale": stale}), encoding="utf-8", newline="\n")
    except Exception:
        pass
    if stale:
        names = ", ".join(f"{s['label']} ({s['configured_model']})" for s in stale)
        core._notify("AI Copper Maker — model check", f"No longer listed by the provider: {names}")
    return stale


CATALOG_STALENESS_FILE = core.REPO_DIR / "model_catalog_staleness_cache.json"

async def _ollama_manifest_exists(model: str, client: httpx.AsyncClient) -> bool | None:
    """GET the manifest for `model` from the public Ollama registry — same
    path/tag parsing check_model_update() uses, but only caring whether it
    resolves, not its digest. Returns False only on a confirmed 404 (the
    manifest is genuinely gone); None on any other failure (network error,
    rate limit, non-404 error) so a transient blip never gets mistaken for
    "model removed"."""
    if ":" in model.split("/")[-1]:
        path, tag = model.rsplit(":", 1)
    else:
        path, tag = model, "latest"
    if "/" not in path:
        path = "library/" + path
    try:
        r = await client.get(
            f"https://registry.ollama.ai/v2/{path}/manifests/{tag}",
            headers={"Accept": "application/vnd.docker.distribution.manifest.v2+json, "
                               "application/vnd.oci.image.manifest.v1+json"})
        if r.status_code == 404:
            return False
        r.raise_for_status()
        return True
    except Exception:
        return None

async def _validate_catalog() -> list:
    """Checked at startup and every 24h (see lifespan()) — the curated
    CATALOG above is hand-edited and goes stale the same way CLOUD_PROVIDERS'
    defaults do (see _validate_cloud_defaults' own note): an Ollama entry can
    be renamed or pulled from the registry, or an OpenRouter free entry can
    lose its free tier, and nothing re-checks either until a user hits a
    "pull model manifest: file does not exist" error mid-download. This
    confirms every CATALOG entry still resolves against its own provider and
    writes the ones that don't to CATALOG_STALENESS_FILE; /api/models/catalog
    filters them out of what it returns, so a dead entry stops showing up in
    the Models tab instead of sitting there until someone tries it."""
    ollama_entries = [c for c in CATALOG if c["provider"] == "ollama"]
    openrouter_entries = [c for c in CATALOG if c["provider"] == "openrouter"]

    unavailable = []
    async with http_client(timeout=10) as client:
        results = await asyncio.gather(
            *(_ollama_manifest_exists(c["name"], client) for c in ollama_entries)
        )
    for entry, ok in zip(ollama_entries, results):
        if ok is False:
            unavailable.append(entry["name"])

    live_openrouter = await cloud._fetch_openrouter_models_with_pricing()
    if live_openrouter:  # empty dict means the fetch itself failed — never flag from that
        for entry in openrouter_entries:
            if entry["name"] not in live_openrouter:
                unavailable.append(entry["name"])

    try:
        CATALOG_STALENESS_FILE.write_text(json.dumps({"checked_at": time.time(), "unavailable": unavailable}), encoding="utf-8", newline="\n")
    except Exception:
        pass
    return unavailable

def _catalog_unavailable_names() -> set:
    try:
        if CATALOG_STALENESS_FILE.exists():
            return set(json.loads(CATALOG_STALENESS_FILE.read_text(encoding="utf-8")).get("unavailable", []))
    except Exception:
        pass
    return set()


# Public, stable domain knowledge about which model FAMILIES are strongest at
# code generation — used as a fallback signal for models the curated CATALOG
# entry doesn't label "coding" (paid frontier models have no CATALOG entry at
# all; a custom/unlisted Ollama pull won't match one either). Matched by
# substring against the lowercased model name, first match wins, ordered
# most-specific first. These are relative tiers (0-1), not literal benchmark
# scores — SWE-bench/HumanEval standings shift with every release, this only
# needs to stay roughly right and be easy to extend as new families ship.
_CODING_FAMILY_TIERS = [
    ("coder", 1.0), ("codestral", 1.0), ("starcoder", 1.0), ("deepseek-coder", 1.0),
    ("qwen2.5-coder", 1.0), ("qwen3-coder", 1.0), ("codegemma", 0.95), ("codellama", 0.9),
    ("opus", 0.95), ("sonnet", 0.9), ("claude", 0.85),
    ("deepseek-v4", 0.85), ("deepseek-r1", 0.85), ("deepseek-v3", 0.8), ("deepseek", 0.75),
    ("astra", 0.95), ("gpt-6", 0.92), ("gpt-5", 0.9), ("gpt-4.1", 0.85), ("gpt-4o", 0.75),
    ("o1", 0.85), ("o3", 0.88),
    ("qwen3", 0.65), ("qwen2.5", 0.6),
    ("gemini-3.8-flash", 0.8), ("gemini-2.5-pro", 0.75), ("gemini-3", 0.75), ("gemini", 0.6),
    ("llama-3.3", 0.55), ("llama", 0.45),
]
_CODING_KEYWORDS = {"coding", "programming", "software engineering", "agentic coding",
                     "agentic workflows", "terminal tasks", "code generation"}

def _coding_score(name: str, catalog_entry: dict | None = None) -> float:
    """0-1 estimate of how strong a model is at writing code — the primary
    signal every /api/models/rankings section is now weighted on. Prefers the
    curated CATALOG's own category/good_at (more specific than a name guess)
    and falls back to the family-tier table above for anything not in it."""
    if catalog_entry:
        if catalog_entry.get("category") == "coding":
            return 1.0
        good_at = " ".join(catalog_entry.get("good_at", [])).lower()
        if any(kw in good_at for kw in _CODING_KEYWORDS):
            return 0.75
        if catalog_entry.get("category") == "reasoning":
            return 0.5
    lname = name.lower()
    for keyword, tier in _CODING_FAMILY_TIERS:
        if keyword in lname:
            return tier
    return 0.2  # unknown model — small non-zero baseline, not a hard zero

def _catalog_entry_for(name: str) -> dict | None:
    """Same name/family matching the frontend already does for installed-vs-
    catalog cross-referencing (renderModelsTab's `card()`), mirrored here so
    an installed model like "qwen2.5-coder:14b" still finds the catalog's
    "qwen2.5-coder:7b" entry and inherits its category/good_at."""
    for c in CATALOG:
        if c["name"] == name:
            return c
    base = name.split(":")[0]
    for c in CATALOG:
        if c["name"].split(":")[0] == base:
            return c
    return None

RANKINGS_CACHE_VERSION = 4  # bump whenever the scoring formula (or _CODING_FAMILY_TIERS) changes, so a stale on-disk cache from before that change doesn't keep serving old ranks for up to 24h
MODEL_RANKINGS_CACHE_FILE = Path(__file__).parent.parent / "model_rankings_cache.json"

def _invalidate_rankings_cache():
    """Called after any successful pull (see pull_model) — a newly-installed
    model otherwise wouldn't get assessed/placed in its Local coding-ability
    tier until the 24h rankings cache below happened to expire on its own."""
    try:
        MODEL_RANKINGS_CACHE_FILE.unlink(missing_ok=True)
    except Exception:
        pass

async def _gather_limited(coroutines, limit: int = 8) -> list:
    """asyncio.gather, but polite to the server being asked."""
    gate = asyncio.Semaphore(limit)

    async def run(coroutine):
        async with gate:
            return await coroutine

    return await asyncio.gather(*(run(c) for c in coroutines))

@router.get("/api/models/rankings")
async def list_model_rankings():
    """Return ranked positions for models in each section (Local / Free / Paid).
    Coding ability (_coding_score) is the dominant weight in every section —
    everything else here (Ollama pull counts, HuggingFace downloads/likes,
    OpenRouter price/recency/context signals) is a smaller tie-breaker on top
    of it. Includes rank #, score, and source list per model so the UI can
    sort and display badges."""
    import json, time

    cache_file = MODEL_RANKINGS_CACHE_FILE
    cached = None
    if cache_file.exists():
        try:
            data = json.loads(cache_file.read_text(encoding="utf-8"))
            if data.get("cache_version") == RANKINGS_CACHE_VERSION and time.time() - data.get("fetched_at", 0) < 86400:
                cached = data
        except Exception:
            pass

    if cached:
        return {"rankings": cached["rankings"], "fetched_hours_ago": int((time.time() - cached["fetched_at"]) / 3600)}

    rankings = {"local": [], "free": [], "paid": []}

    # ── 1. Local models: use Ollama installed models + pull counts ──
    try:
        async with http_client(timeout=PROBE_TIMEOUT) as client:
            r = await client.get(f"{core.OLLAMA}/api/tags")
            ollama_data = r.json().get("models", [])
    except Exception:
        ollama_data = []

    # Also check config.json for installed models; the existing list_models already
    # handles the /api/models call, but we read directly here for pull counts.
    # Pull count per model from ollama.com search:
    local_models = []
    all_pulls = await _gather_limited(_fetch_ollama_pulls(m.get("name", "")) for m in ollama_data)
    for m, pulls in zip(ollama_data, all_pulls):
        name = m.get("name", "")
        # context_length from details
        ctx = (m.get("details") or {}).get("context_length") or 0
        popularity = min(pulls / 10000, 1.0) if pulls else 0.0
        coding = _coding_score(name, _catalog_entry_for(name))
        local_models.append({
            "name": name,
            "score": round(0.7 * coding + 0.3 * popularity, 3),
            "coding_score": round(coding, 3),
            "pulls": pulls,
            "sources": ["ollama"],
            "context_length": ctx,
        })

    # ── 1b. Local models installed in LM Studio (Hugging Face / ModelScope
    # pulls) — these are real, usable models now that _agent_turns() can talk
    # to LM Studio's own /v1/chat/completions, so they get scored/ranked the
    # same as an Ollama install. No pull-count signal exists for an arbitrary
    # loaded GGUF filename the way it does for Ollama's registry, so this is
    # coding_score alone (no popularity term) — still enough to place it
    # correctly relative to everything else in the Local section.
    try:
        async with http_client(timeout=PROBE_TIMEOUT) as client:
            r = await client.get(f"{core.LMSTUDIO}/v1/models")
            lmstudio_ids = [m["id"] for m in r.json().get("data", [])]
    except Exception:
        lmstudio_ids = []
    for name in lmstudio_ids:
        coding = _coding_score(name, _catalog_entry_for(name))
        local_models.append({
            "name": f"lmstudio/{name}",
            "score": round(coding, 3),
            "coding_score": round(coding, 3),
            "pulls": 0,
            "sources": ["lmstudio"],
            "context_length": 0,
        })

    # ── 2. Free/open-weight models: Ollama catalog + HuggingFace metadata ──
    # The static CATALOG is in the backend; we augment each with HF data.
    free_models = []
    rankable = [c for c in CATALOG if c.get("category") not in ("uncensored", "paid")]
    all_meta = await _gather_limited(_fetch_hf_model_meta(c.get("hf_id", c["name"])) for c in rankable)
    for c, hf in zip(rankable, all_meta):
        popularity = 0.0
        if hf["downloads"] > 0:
            popularity += 0.4 * min(hf["downloads"] / 500000, 1.0)
        if hf["likes"] > 0:
            popularity += 0.2 * min(hf["likes"] / 5000, 1.0)
        # also add a small ollama-pull boost if the model appears in Ollama
        ollama_boost = next((m["score"] for m in local_models if m["name"] == c["name"]), 0)
        popularity += 0.4 * ollama_boost
        popularity = min(popularity, 1.0)
        coding = _coding_score(c["name"], c)
        score = round(0.6 * coding + 0.4 * popularity, 3)
        free_models.append({
            "name": c["name"],
            "desc": c.get("desc", ""),
            "score": score,
            "coding_score": round(coding, 3),
            "sources": ["hf"] + (["ollama"] if ollama_boost > 0 else []),
            "hf_downloads": hf["downloads"],
            "hf_likes": hf["likes"],
            "size_gb": c.get("size_gb"),
        })

    # ── 3. Paid/cloud models: OpenRouter signals + PRICING tier ──
    keys = core._load_api_keys()
    paid_models = []
    or_data = await cloud._fetch_openrouter_models()
    # Build a lookup: model id → {provider, pricing, etc}
    or_by_id = {m.get("id"): m for m in or_data}
    for p, meta in cloud.CLOUD_PROVIDERS.items():
        configured = bool(keys.get(p))
        default_model = _cloud_model_for(p, meta)
        # OpenRouter provides per-model data; use default model's tier signals
        or_model = or_by_id.get(default_model)
        if or_model:
            # Signals: context length, pricing tier, recency (created)
            ctx = or_model.get("context_length", 0)
            pricing = or_model.get("pricing", {})
            # input_r/output_r assigned here too (previously only in the else
            # branch) — Python locals are function-scoped, so leaving them
            # unset here meant this branch silently reused whatever the
            # PREVIOUS provider in the loop had last set them to. Confirmed
            # live: openrouter's cached entry was showing google's $0.10/$0.40
            # rate (the provider immediately before it in CLOUD_PROVIDERS).
            try:
                input_r = float(pricing.get("prompt", 0)) * 1_000_000
                output_r = float(pricing.get("completion", 0)) * 1_000_000
            except (TypeError, ValueError):
                input_r = output_r = 0
            # Simple scoring: newer + cheaper + larger context = higher rank
            recency = 0
            if "created" in or_model:
                try:
                    created = int(or_model["created"])
                    recency = max(0, 1 - (time.time() - created) / (365 * 86400))
                except Exception:
                    recency = 0.5
            # Normalize: inverse price (cheaper higher), recency, context size
            price_score = max(0, 1 - output_r / 100)  # $ per million output tokens; cheaper = higher
            ctx_score = min(ctx / 100_000, 1.0) if ctx else 0.0  # context up to 100k tokens
            secondary_score = 0.4 * price_score + 0.3 * recency + 0.3 * ctx_score
        else:
            # No OpenRouter data; fallback to PRICING-only estimate
            rates = cloud.PRICING.get(p, {}).get(default_model) or cloud.PRICING.get(p, {}).get("default", {})
            input_r = rates.get("input", 0)
            output_r = rates.get("output", 0)
            # Cheaper models rank higher: normalize by inverse cost
            price_score = max(0, 1 - (input_r + output_r) / 50)  # $50 threshold
            secondary_score = 0.7 * price_score + 0.3 * (1 if configured else 0)
        coding = _coding_score(default_model)
        score = round(0.7 * coding + 0.3 * secondary_score, 3)
        paid_models.append({
            "name": default_model,
            "provider": p,
            "label": meta["label"],
            "score": score,
            "coding_score": round(coding, 3),
            "sources": ["openrouter"] if or_model else ["pricing"],
            "configured": configured,
            "input_per_mtok": input_r,
            "output_per_mtok": output_r,
        })

    # ── Sort each section by score descending, assign rank numbers ──
    for section_key, section_models in [("local", local_models), ("free", free_models), ("paid", paid_models)]:
        section_models.sort(key=lambda m: m["score"], reverse=True)
        for rank, m in enumerate(section_models, start=1):
            m["rank"] = rank
        rankings[section_key] = section_models

    # Cache for 24h
    try:
        cached_json = {"rankings": rankings, "fetched_at": time.time(), "cache_version": RANKINGS_CACHE_VERSION}
        cache_file.write_text(json.dumps(cached_json), encoding="utf-8", newline="\n")
    except Exception:
        pass

    return {"rankings": rankings, "fetched_hours_ago": 0}
