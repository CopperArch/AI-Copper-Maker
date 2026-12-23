"""The Ollama model that stays in memory, and how every request asks for one."""
import asyncio
import logging

import httpx

import cloud
import core
from http_util import http_client

logger = logging.getLogger(__name__)

# Ollama loads a model again whenever a request asks for another window size,
# so chat, titles, summaries and drafts all have to ask for the same one.
NUM_CTX = 16384

_switching = asyncio.Lock()
_to_free: set[str] = set()


def selected() -> str:
    """The model picked in the app, whatever it runs on; "" for none."""
    return core.load_config().get("selected_model") or ""


def is_ollama(model: str) -> bool:
    return bool(model) and not cloud._is_cloud_model(model) and not cloud._local_openai_compatible_backend(model)


def chat_request(model: str, messages: list, stream: bool, **options) -> dict:
    """The body for /api/chat. The selected model stays loaded; any other
    leaves memory after Ollama's own delay."""
    body = {"model": model, "messages": messages, "stream": stream, "options": {"num_ctx": NUM_CTX, **options}}
    if model == selected():
        body["keep_alive"] = -1
    return body


async def _keep(model: str, keep_alive: int, timeout: float) -> str:
    """Load a model (-1) or free its memory (0). Returns what went wrong, or ""."""
    try:
        async with http_client(timeout=timeout) as client:
            r = await client.post(f"{core.OLLAMA}/api/generate",
                                  json={"model": model, "keep_alive": keep_alive, "options": {"num_ctx": NUM_CTX}})
        return "" if r.status_code == 200 else (r.json().get("error") or f"HTTP {r.status_code}")
    except (httpx.HTTPError, ValueError) as e:
        return str(e) or type(e).__name__


async def select(model: str) -> str:
    """Keep this model loaded from now on and free the one before it."""
    previous = selected()
    if model != previous:
        _to_free.add(previous)
        core.write_config({**core.load_config(), "selected_model": model})
    async with _switching:
        if model != selected():
            return ""  # another choice was made while waiting; it does the work
        _to_free.discard(model)
        while _to_free:
            old = _to_free.pop()
            if is_ollama(old):
                await _keep(old, 0, timeout=30)
        return await _keep(model, -1, timeout=600) if is_ollama(model) else ""


async def release() -> None:
    """The app is closing: give the memory back, but remember the choice."""
    model = selected()
    if is_ollama(model):
        error = await _keep(model, 0, timeout=5)
        if error:
            logger.info("Could not unload %s: %s", model, error)
