"""Shared HTTP plumbing for talking to model servers and web APIs."""
import json
from functools import lru_cache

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
