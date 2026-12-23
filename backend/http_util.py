"""Shared HTTP plumbing for talking to model servers and web APIs."""
import json
import os
from functools import lru_cache
from urllib.parse import urlsplit

import httpx


@lru_cache(maxsize=1)
def _ssl_context():
    # httpx loads the CA bundle again for every client, which costs far more
    # than a request to a local model server does.
    return httpx.create_ssl_context()


def http_client(**kwargs) -> httpx.AsyncClient:
    kwargs.setdefault("verify", _ssl_context())
    return httpx.AsyncClient(**kwargs)


async def iter_lines(response):
    """Decoded lines of a streamed body. Network reads can end anywhere,
    including inside a line or a multi-byte character, so bytes are buffered
    until a newline arrives. (httpx's aiter_lines also splits on characters
    such as U+0085, which are legal inside a JSON string.)"""
    pending = b""
    async for chunk in response.aiter_bytes():
        *lines, pending = (pending + chunk).split(b"\n")
        for line in lines:
            yield line.decode("utf-8", errors="replace").rstrip("\r")
    if pending:
        yield pending.decode("utf-8", errors="replace").rstrip("\r")


def error_text(body: str) -> str:
    """The human-readable part of an API error body."""
    try:
        data = json.loads(body)
        error = data.get("error", data.get("detail", data)) if isinstance(data, dict) else data
        if isinstance(error, dict):
            error = error.get("message") or error
        return str(error)[:500]
    except ValueError:
        return body.strip()[:500]


async def raise_for_stream(response):
    """Turn a failed streaming response into an error that says why."""
    status = getattr(response, "status_code", 200)
    if status >= 400:
        body = (await response.aread()).decode("utf-8", errors="replace")
        raise RuntimeError(f"Model server error (HTTP {status}): {error_text(body) or 'no details'}")


# For asking whether a model server is running. One that is accepts at once,
# but Windows spends two seconds on finding out that nothing is listening.
PROBE_TIMEOUT = httpx.Timeout(5, connect=0.5)


def server_url(env_name: str, default_port: int) -> str:
    """A local model server's address. The variable may hold what Ollama
    itself accepts, such as "0.0.0.0" or "127.0.0.1:11434", so fill in the
    missing parts and turn a listen-everywhere address into a usable one."""
    value = os.environ.get(env_name, "").strip().rstrip("/")
    if not value:
        # Not "localhost": Windows tries IPv6 first and waits two seconds for
        # it to fail whenever the server is off.
        return f"http://127.0.0.1:{default_port}"
    bare = "://" not in value
    parts = urlsplit(f"http://{value}" if bare else value)
    host = parts.hostname or "127.0.0.1"
    if host in ("0.0.0.0", "::"):
        host = "127.0.0.1"
    port = parts.port or (default_port if bare else None)
    if ":" in host:
        host = f"[{host}]"
    return f"{parts.scheme}://{host}{f':{port}' if port else ''}{parts.path}"


def normalize_usage(raw: dict) -> dict:
    """Normalize a provider's token-usage dict onto Ollama's
    prompt_eval_count/eval_count keys, whichever shape it arrived in:
    Ollama-native (already prompt_eval_count/eval_count), OpenAI-compatible
    (prompt_tokens/completion_tokens, used by LM Studio/llama.cpp/OpenAI),
    or Anthropic-style (input_tokens/output_tokens). Auto-compaction and the
    token-usage UI both key off prompt_eval_count/eval_count, so every
    provider path needs to land there regardless of what it's called
    upstream — previously each streaming branch computed this inline, with
    its own copy of the same two-key mapping."""
    if not raw:
        return {}
    prompt = raw.get("prompt_eval_count", raw.get("prompt_tokens", raw.get("input_tokens", 0)))
    completion = raw.get("eval_count", raw.get("completion_tokens", raw.get("output_tokens", 0)))
    return {**raw, "prompt_eval_count": prompt, "eval_count": completion}
