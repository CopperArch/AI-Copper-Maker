"""Image generation: Ollama, OpenRouter and the local GPU."""
import asyncio
import base64
import json
import os
import platform
import re
import sys
import time
from pathlib import Path

import httpx
from fastapi import APIRouter, HTTPException
from fastapi.responses import StreamingResponse
from pydantic import BaseModel

import cloud
import core
import project_run
from http_util import http_client, PROBE_TIMEOUT

router = APIRouter()

class ImageGenRequest(BaseModel):
    prompt: str
    model: str = ""
    size: str = "1024x1024"


# ── Image Generation ───────────────────────────────────────────────────────────

@router.post("/api/generate-image")
async def generate_image(req: ImageGenRequest):
    if req.model:
        model = req.model
    else:
        async with http_client(timeout=PROBE_TIMEOUT) as client:
            try:
                r = await client.get(f"{core.OLLAMA}/api/tags")
                # Prefer models that actually generate images; vision-
                # describers (llava/minicpm/moondream) are a fallback — with
                # those, "generate" returns a text description, not an image.
                names = [m["name"] for m in r.json().get("models", [])]
                gen = [x for x in names if any(k in x.lower() for k in
                        ["flux", "sdxl", "stable-diffusion", "stablediffusion", "imagine"])]
                vision = [x for x in names if any(k in x.lower() for k in
                        ["llava", "minicpm", "moondream", "vision"])]
                model = (gen or vision or [""])[0]
            except Exception:
                model = ""

    if not model:
        return {"error": "No vision model found. Pull one (e.g. llava:7b) with Ollama first."}

    prompt = f"A high-quality image of {req.prompt}. Professional, detailed, vibrant."

    async def stream():
        try:
            async with http_client(timeout=120) as client:
                async with client.stream(
                    "POST", f"{core.OLLAMA}/api/generate",
                    json={"model": model, "prompt": prompt, "stream": True}
                ) as r:
                    async for chunk in r.aiter_bytes():
                        yield chunk
        except Exception as e:
            yield json.dumps({"error": str(e)}).encode()

    return StreamingResponse(stream(), media_type="application/x-ndjson")


# ── Image Generation: OpenRouter (real images, not a vision model's text
# description) — text-to-image when no source image is given, image-to-image
# editing when one is (drag-and-drop a photo, describe the change, get an
# edited image back) ─────────────────────────────────────────────────────────

class ImageEditRequest(BaseModel):
    prompt: str
    model: str = ""
    image_b64: str = ""  # data URL ("data:image/png;base64,...") of a source image to alter; empty = pure generation

OPENROUTER_IMAGE_GENERATE_MODEL = "google/gemini-2.5-flash-image"
OPENROUTER_IMAGE_EDIT_MODEL = "openai/gpt-image-1"

@router.post("/api/generate-image/openrouter")
async def generate_image_openrouter(req: ImageEditRequest):
    key = core._load_api_keys().get("openrouter")
    if not key:
        raise HTTPException(400, "No OpenRouter API key configured — add one under Models → Paid.")
    if not req.prompt.strip():
        raise HTTPException(400, "Prompt is required.")

    model = req.model or (OPENROUTER_IMAGE_EDIT_MODEL if req.image_b64 else OPENROUTER_IMAGE_GENERATE_MODEL)
    body = {"model": model, "prompt": req.prompt}
    if req.image_b64:
        body["input_references"] = [{"type": "image_url", "image_url": {"url": req.image_b64}}]

    try:
        async with http_client(timeout=120) as client:
            r = await client.post(
                "https://openrouter.ai/api/v1/images",
                headers={"Authorization": f"Bearer {key}", "Content-Type": "application/json"},
                json=body,
            )
    except httpx.HTTPError as e:
        raise HTTPException(502, f"Couldn't reach OpenRouter: {e}")
    if r.status_code != 200:
        raise HTTPException(r.status_code, f"OpenRouter image error: {r.text[:500]}")

    data = r.json()
    items = data.get("data") or []
    if not items:
        raise HTTPException(502, "OpenRouter returned no image data.")
    cost = (data.get("usage") or {}).get("cost", 0.0)
    cloud._record_spend(f"openrouter/{model}", cost)
    return {
        "b64_json": items[0].get("b64_json", ""),
        "media_type": items[0].get("media_type", "image/png"),
        "cost": cost,
    }


class ImageSaveRequest(BaseModel):
    b64_json: str
    filename: str = ""
    media_type: str = "image/png"

IMAGE_SAVE_DIR = Path(os.path.expanduser("~")) / "Downloads" / "LLM-CODER" / "generated-images"

@router.post("/api/generate-image/save")
async def save_generated_image(req: ImageSaveRequest):
    ext = "jpg" if "jpeg" in req.media_type else "png"
    name = re.sub(r"[^\w\-.]", "_", req.filename.strip()) or f"generated-{int(time.time())}"
    if not name.lower().endswith(f".{ext}"):
        name = f"{name}.{ext}"
    try:
        raw = base64.b64decode(req.b64_json)
    except Exception:
        raise HTTPException(400, "Invalid image data.")
    IMAGE_SAVE_DIR.mkdir(parents=True, exist_ok=True)
    target = IMAGE_SAVE_DIR / name
    try:
        target.write_bytes(raw)
    except OSError as e:
        raise HTTPException(500, f"Couldn't save image: {e}")
    return {"saved": True, "path": str(target)}


# ── Image Generation: local GPU (opt-in — torch/diffusers live in their own
# venv, never in the main app's requirements.txt) ──────────────────────────

IMAGEGEN_VENV_DIR = Path(__file__).parent / "venv-imagegen"
IMAGEGEN_VENV_PYTHON = IMAGEGEN_VENV_DIR / ("Scripts/python.exe" if platform.system() == "Windows" else "bin/python")
IMAGEGEN_SCRIPT = Path(__file__).parent / "imagegen_local.py"
IMAGEGEN_STATE_FILE = Path(__file__).parent.parent / "imagegen_local_state.json"

# Ordered fallback candidates per backend — PyTorch's ROCm/CUDA wheel index
# tags change over time and lag behind new Python releases (confirmed: as of
# 2026 CUDA/ROCm wheels have trailed cp314 support, silently falling back to
# CPU-only if `pip install torch` is run bare) — so several tags are tried in
# order and the install is verified afterward rather than trusted blindly.
# `None` means "plain PyPI, no special index" (CPU and Apple/MPS both ship
# their accelerated build through plain `torch` already).
TORCH_INDEX_CANDIDATES = {
    "cuda": ["https://download.pytorch.org/whl/cu124", "https://download.pytorch.org/whl/cu121"],
    "rocm": ["https://download.pytorch.org/whl/rocm6.2", "https://download.pytorch.org/whl/nightly/rocm7.2"],
    "mps": [None],
    "cpu": [None],
}

@router.get("/api/image-local/status")
async def image_local_status():
    gpu = core._detect_gpu_backend()
    installed = IMAGEGEN_VENV_PYTHON.exists()
    verified = None
    if installed:
        try:
            proc = await asyncio.create_subprocess_exec(
                str(IMAGEGEN_VENV_PYTHON), "-c",
                "import torch,json;print(json.dumps({'ok':True,'cuda':torch.cuda.is_available(),"
                "'mps':getattr(torch.backends,'mps',None) and torch.backends.mps.is_available()}))",
                stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL,
            )
            out, _ = await asyncio.wait_for(proc.communicate(), timeout=15)
            verified = json.loads(out.decode()) if proc.returncode == 0 else {"ok": False}
        except (OSError, asyncio.TimeoutError, json.JSONDecodeError):
            verified = {"ok": False}
    gpu_active = bool(verified and verified.get("ok") and (verified.get("cuda") or verified.get("mps")))
    return {
        "detected_backend": gpu["backend"], "gpu_name": gpu["gpu_name"], "vram_gb": gpu["vram_gb"],
        "installed": installed, "gpu_active": gpu_active,
        "cpu_only_fallback": installed and verified is not None and verified.get("ok") and not gpu_active,
    }

@router.post("/api/image-local/install")
async def image_local_install():
    gpu = core._detect_gpu_backend()

    vram_note = f", {gpu['vram_gb']} GB VRAM" if gpu["vram_gb"] else ""

    async def stream():
        yield json.dumps({"type": "status", "text": f"Detected: {gpu['gpu_name'] or 'no dedicated GPU'} "
                                                      f"({gpu['backend']}{vram_note})"}) + "\n"
        if not IMAGEGEN_VENV_PYTHON.exists():
            yield json.dumps({"type": "log", "text": "Creating a dedicated venv (venv-imagegen)...\n"}) + "\n"
            proc = await asyncio.create_subprocess_exec(
                sys.executable, "-m", "venv", str(IMAGEGEN_VENV_DIR),
                stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT,
            )
            async for line in project_run._iter_lines(proc.stdout):
                yield json.dumps({"type": "log", "text": line}) + "\n"
            if await proc.wait() != 0:
                yield json.dumps({"type": "error", "text": "Couldn't create the venv.\n"}) + "\n"
                return

        torch_ok = False
        for index_url in TORCH_INDEX_CANDIDATES.get(gpu["backend"], [None]):
            cmd = [str(IMAGEGEN_VENV_PYTHON), "-m", "pip", "install", "--upgrade", "torch", "torchvision"]
            if index_url:
                cmd += ["--index-url", index_url]
            yield json.dumps({"type": "log", "text": f"Installing torch{f' ({index_url})' if index_url else ''}...\n"}) + "\n"
            proc = await asyncio.create_subprocess_exec(*cmd, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT)
            async for line in project_run._iter_lines(proc.stdout):
                yield json.dumps({"type": "log", "text": line}) + "\n"
            if await proc.wait() == 0:
                torch_ok = True
                break
            yield json.dumps({"type": "log", "text": "That index didn't work, trying the next fallback...\n"}) + "\n"
        if not torch_ok:
            yield json.dumps({"type": "error", "text": "Couldn't install torch from any known index for this hardware.\n"}) + "\n"
            return

        yield json.dumps({"type": "log", "text": "Installing diffusers, transformers, accelerate, safetensors, pillow...\n"}) + "\n"
        proc = await asyncio.create_subprocess_exec(
            str(IMAGEGEN_VENV_PYTHON), "-m", "pip", "install",
            "diffusers", "transformers", "accelerate", "safetensors", "pillow",
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT,
        )
        async for line in project_run._iter_lines(proc.stdout):
            yield json.dumps({"type": "log", "text": line}) + "\n"
        if await proc.wait() != 0:
            yield json.dumps({"type": "error", "text": "Couldn't install diffusers/transformers.\n"}) + "\n"
            return

        yield json.dumps({"type": "log", "text": "Verifying GPU acceleration actually came through...\n"}) + "\n"
        verify = await asyncio.create_subprocess_exec(
            str(IMAGEGEN_VENV_PYTHON), "-c",
            "import torch;print('cuda' if torch.cuda.is_available() else "
            "'mps' if getattr(torch.backends,'mps',None) and torch.backends.mps.is_available() else 'cpu')",
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL,
        )
        out, _ = await verify.communicate()
        active = out.decode().strip() or "cpu"
        gpu_active = active in ("cuda", "mps")
        try:
            IMAGEGEN_STATE_FILE.write_text(json.dumps({
                "backend": gpu["backend"], "gpu_name": gpu["gpu_name"], "vram_gb": gpu["vram_gb"],
                "gpu_active": gpu_active, "installed_at": time.time(),
            }), encoding="utf-8", newline="\n")
        except OSError:
            pass
        if gpu_active:
            yield json.dumps({"type": "done", "text": f"Done — GPU acceleration confirmed working ({active}).\n"}) + "\n"
        else:
            yield json.dumps({"type": "done", "text": "Installed, but only CPU support came through for this "
                               f"Python version (no {gpu['backend']} wheel available yet) — generation will work "
                               "but be slow (minutes per image, not seconds).\n"}) + "\n"

    return StreamingResponse(stream(), media_type="application/x-ndjson")

@router.post("/api/generate-image/local")
async def generate_image_local(req: ImageEditRequest):
    if not IMAGEGEN_VENV_PYTHON.exists():
        raise HTTPException(400, "Local image generation isn't set up yet — install it first.")
    if not req.prompt.strip():
        raise HTTPException(400, "Prompt is required.")
    try:
        proc = await asyncio.create_subprocess_exec(
            str(IMAGEGEN_VENV_PYTHON), str(IMAGEGEN_SCRIPT),
            stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
        )
        out, err = await asyncio.wait_for(
            proc.communicate(json.dumps({"prompt": req.prompt, "image_b64": req.image_b64}).encode()),
            timeout=600,  # first run downloads ~7GB of model weights; CPU-only inference is also slow
        )
    except asyncio.TimeoutError:
        proc.kill()
        raise HTTPException(504, "Local generation timed out after 10 minutes.")
    try:
        result = json.loads(out.decode().strip().splitlines()[-1]) if out.strip() else {}
    except (json.JSONDecodeError, IndexError):
        result = {}
    if "error" in result or proc.returncode != 0:
        raise HTTPException(500, result.get("error") or err.decode()[-500:] or "Local generation failed.")
    return result
