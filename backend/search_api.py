"""Web search and semantic search in files."""
import asyncio
import heapq
import html
import itertools
import math
import operator
import re
import urllib.parse
from pathlib import Path

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel

import core
import files_api
from http_util import http_client

router = APIRouter()

class SearchRequest(BaseModel):
    # 10, not 5: factual answers to compound questions frequently sit past
    # rank 5 in a relevance list (confirmed live: "Saturn has the most
    # moons" was rank 10 for the sentence query while ranks 1-5 were generic
    # pages that actively misdirected a 14B model). One extra result in the
    # same API call costs ~200 tokens of tool result, no extra latency.
    query: str
    max_results: int = 10


# ── Web Search ─────────────────────────────────────────────────────────────────
# DuckDuckGo's html/lite scraped surfaces share ONE anomaly/bot-detection
# block per source machine — confirmed live: both were rate-limited at the
# same time, so falling back from one DDG scrape endpoint to another buys
# nothing. The two fallbacks below are genuinely independent, official,
# non-scraped APIs (DDG's own Instant Answer API, then Wikipedia's search
# API) that stayed live while the scraped endpoints were blocked.

async def _ddg_html_search(query: str, max_results: int) -> list[dict] | None:
    """Returns None specifically on DDG's anomaly/bot-detection interstitial
    (caller should fall back), otherwise a (possibly empty) results list."""
    encoded = urllib.parse.quote(query)
    url = f"https://html.duckduckgo.com/html/?q={encoded}"
    async with http_client(timeout=15, follow_redirects=True) as client:
        client.headers.update({"User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36"})
        r = await client.get(url)
    results = []
    for match in re.finditer(
        r'<a rel="nofollow" class="result__a" href="(.*?)".*?>(.*?)</a>.*?'
        r'<a class="result__snippet".*?>(.*?)</a>',
        r.text, re.DOTALL
    ):
        link = html.unescape(match.group(1))
        # Links go through a tracking redirect that carries the real address.
        target = urllib.parse.parse_qs(urllib.parse.urlsplit(link).query).get("uddg")
        if target and "duckduckgo.com/l/" in link:
            link = target[0]
        title = html.unescape(re.sub(r'<[^>]+>', '', match.group(2))).strip()
        snippet = html.unescape(re.sub(r'<[^>]+>', '', match.group(3))).strip()
        results.append({"title": title, "url": link, "snippet": snippet})
        if len(results) >= max_results:
            break
    if not results and "anomaly" in r.text.lower():
        return None
    return results

async def _ddg_instant_answer_search(query: str, max_results: int) -> list[dict]:
    """DDG's official Instant Answer JSON API — a real API, not scraped HTML,
    confirmed live to keep working while html/lite were both blocked.
    Narrower coverage (abstracts/related topics, not full web results)."""
    try:
        async with http_client(timeout=10) as client:
            r = await client.get("https://api.duckduckgo.com/",
                                  params={"q": query, "format": "json", "no_html": 1, "skip_disambig": 1})
            # Confirmed live: this API returns 202 Accepted (not 200) even
            # with a fully valid JSON body — only reject on an actual error
            # range, not on that specific quirk.
            if r.status_code >= 400:
                return []
            data = r.json()
    except Exception:
        return []
    results = []
    if data.get("AbstractText"):
        results.append({"title": data.get("Heading") or query,
                         "url": data.get("AbstractURL", ""), "snippet": data["AbstractText"]})
    for topic in data.get("RelatedTopics", []):
        if len(results) >= max_results:
            break
        text, url = topic.get("Text"), topic.get("FirstURL")
        if text and url:
            results.append({"title": text.split(" - ")[0][:80], "url": url, "snippet": text})
    return results[:max_results]

async def _wikipedia_search(query: str, max_results: int) -> list[dict]:
    """Wikipedia's own public search API — second independent fallback,
    particularly useful for factual/encyclopedic queries. Uses `list=search`
    (full-text relevance search), NOT `opensearch`: opensearch is a
    title-prefix matcher that returns zero rows for sentence-shaped queries
    ("current count of moons for each planet…"), which silently disabled this
    fallback precisely when a factual question needed it — confirmed live."""
    try:
        async with http_client(timeout=10) as client:
            # Wikipedia's API rejects requests with no identifying User-Agent
            # (confirmed live: 403 "Please set a user-agent and respect our
            # robot policy" against httpx's default UA) — required by their
            # API etiquette, not optional.
            r = await client.get("https://en.wikipedia.org/w/api.php", params={
                "action": "query", "list": "search", "srsearch": query,
                "srlimit": max_results, "format": "json",
            }, headers={"User-Agent": "AI-Copper-Maker/1.3 (local personal-use coding assistant; "
                                       "https://github.com/CopperArch/AI-Copper-Maker)"})
            if r.status_code != 200:
                return []
            hits = (r.json().get("query") or {}).get("search") or []
    except Exception:
        return []
    results = []
    for hit in hits:
        title = hit.get("title", "")
        snippet = re.sub(r"<[^>]+>", "", hit.get("snippet", "")).replace("&#039;", "'")
        results.append({"title": title,
                        "url": "https://en.wikipedia.org/wiki/" + title.replace(" ", "_"),
                        "snippet": snippet})
    return results

async def _web_search_with_fallback(query: str, max_results: int) -> tuple[list[dict], str]:
    """Tries DuckDuckGo's full web results first; on its shared rate-limit
    block, tries two independent unblocked APIs before giving up. Returns
    (results, note) — note is "" on a normal DDG hit, a short caveat when a
    fallback source answered instead, or the literal string "RATE_LIMITED"
    if every source failed."""
    ddg_results = await _ddg_html_search(query, max_results)
    if ddg_results is not None:
        return ddg_results, ""
    ia_results = await _ddg_instant_answer_search(query, max_results)
    if ia_results:
        return ia_results, ("DuckDuckGo's web search is temporarily rate-limited on this machine — "
                             "these results came from its Instant Answer API instead, so coverage may "
                             "be narrower than a full web search.")
    wiki_results = await _wikipedia_search(query, max_results)
    if wiki_results:
        return wiki_results, ("DuckDuckGo is temporarily rate-limited on this machine — these results "
                               "came from Wikipedia's search instead.")
    return [], "RATE_LIMITED"

@router.post("/api/search")
async def web_search(req: SearchRequest):
    try:
        results, note = await _web_search_with_fallback(req.query, req.max_results)
        if note == "RATE_LIMITED":
            return {"results": [], "error": "DuckDuckGo is temporarily rate-limiting automated requests from this machine, and the Instant Answer/Wikipedia fallbacks found nothing for this query either — wait a minute and try again."}
        out = {"results": results}
        if note:
            out["note"] = note
        return out
    except Exception as e:
        return {"results": [], "error": str(e)}


# ── Semantic Search ─────────────────────────────────────────────────────────────
# Chunks text files under BASE_PROJECTS, embeds each chunk via Ollama's
# embeddings API, and stores {path, chunk_index, text, embedding} for
# cosine-similarity search. Needs an embedding model pulled first, e.g.:
#   ollama pull nomic-embed-text

SEARCH_INDEX_FILE = Path(__file__).parent.parent / "search_index.json"
DEFAULT_EMBED_MODEL = "nomic-embed-text"
CHUNK_SIZE = 1000
CHUNK_OVERLAP = 150

class IndexRequest(BaseModel):
    path: str = ""
    model: str = DEFAULT_EMBED_MODEL

class SemanticSearchRequest(BaseModel):
    query: str
    model: str = DEFAULT_EMBED_MODEL
    top_k: int = 8

def _chunk_text(text: str, size: int = CHUNK_SIZE, overlap: int = CHUNK_OVERLAP) -> list:
    chunks = []
    start = 0
    while start < len(text):
        end = start + size
        chunks.append(text[start:end])
        if end >= len(text):
            break
        start = end - overlap
    return [c for c in chunks if c.strip()]

def _rank_chunks(query: list, index: list, top_k: int) -> list:
    """(score, entry) for the entries closest to the query, best first."""
    query_norm = math.hypot(*query)
    scored = []
    for entry in index:
        vector = entry["embedding"]
        norm = query_norm * math.hypot(*vector)
        # Entries made with another embedding model can't be compared.
        if norm and len(vector) == len(query):
            scored.append((sum(map(operator.mul, query, vector)) / norm, entry))
    return heapq.nlargest(top_k, scored, key=lambda pair: pair[0])

async def _embed_texts(model: str, texts: list) -> list:
    async with http_client(timeout=120) as client:
        r = await client.post(f"{core.OLLAMA}/api/embed", json={"model": model, "input": texts})
        r.raise_for_status()
        return r.json().get("embeddings", [])

@router.post("/api/search/index")
async def build_search_index(req: IndexRequest):
    base = Path(files_api.BASE_PROJECTS).resolve()
    target = (base / req.path).resolve() if req.path else base
    if not target.is_relative_to(base):
        raise HTTPException(403, "Path outside allowed directory")
    if not target.exists():
        return {"indexed_files": 0, "chunks": 0}

    index = await asyncio.to_thread(core._load_json_list, SEARCH_INDEX_FILE)
    # Drop any existing entries under this path so re-indexing replaces stale chunks
    prefix = target.relative_to(base).as_posix() if target != base else ""
    index = [e for e in index if not (e["path"] == prefix or e["path"].startswith(prefix + "/"))] if prefix else []

    MAX_INDEX_FILE_BYTES = 512_000  # a stray multi-GB log/dump matching a text extension used to synchronously read()
    # the whole thing in this async function, freezing the entire single-threaded event loop — every other request
    # (even in a different tab) for however long that read took. Skipping oversized files avoids that outright.
    MAX_INDEX_FILES = 3000  # a home-directory-wide scan can otherwise mean hours of one-file-at-a-time embedding calls

    files_indexed = 0
    total_chunks = 0
    skipped_large = 0
    def find_candidates() -> list[Path]:
        files = files_api._safe_rglob(target) if target.is_dir() else [target]
        matching = (f for f in files if f.suffix.lower() in files_api.TEXT_FILE_EXTS and f.is_file())
        return list(itertools.islice(matching, MAX_INDEX_FILES * 5))

    for entry in await asyncio.to_thread(find_candidates):
        if files_indexed >= MAX_INDEX_FILES:
            break
        st = files_api._safe_stat(entry)
        if st and st.st_size > MAX_INDEX_FILE_BYTES:
            skipped_large += 1
            continue
        try:
            # Off the event loop — even under the size cap, reading is still
            # a blocking syscall, and thousands of these back-to-back is the
            # other half of why this used to make the whole app unresponsive.
            text = await asyncio.to_thread(entry.read_text, encoding="utf-8", errors="replace")
        except Exception:
            continue
        if not text.strip():
            continue
        rel = entry.relative_to(base).as_posix()
        chunks = _chunk_text(text)
        if not chunks:
            continue
        try:
            embeddings = await _embed_texts(req.model, chunks)
        except Exception as e:
            raise HTTPException(502, f"Embedding error (is '{req.model}' pulled? try: ollama pull {req.model}): {e}")
        for i, (chunk, emb) in enumerate(zip(chunks, embeddings)):
            index.append({"path": rel, "chunk_index": i, "text": chunk, "embedding": emb})
        files_indexed += 1
        total_chunks += len(chunks)

    await asyncio.to_thread(core._save_json_list, SEARCH_INDEX_FILE, index)
    return {"indexed_files": files_indexed, "chunks": total_chunks, "skipped_large_files": skipped_large}

@router.get("/api/search/index/status")
async def search_index_status():
    index = core._load_json_list(SEARCH_INDEX_FILE)
    files = sorted({e["path"] for e in index})
    return {"chunks": len(index), "files": files}

@router.post("/api/search/semantic")
async def semantic_search_endpoint(req: SemanticSearchRequest):
    index = core._load_json_list(SEARCH_INDEX_FILE)
    if not index:
        return {"results": [], "note": "No index yet — build one first."}
    try:
        query_emb = (await _embed_texts(req.model, [req.query]))[0]
    except Exception as e:
        raise HTTPException(502, f"Embedding error (is '{req.model}' pulled? try: ollama pull {req.model}): {e}")

    top = await asyncio.to_thread(_rank_chunks, query_emb, index, req.top_k)
    return {"results": [
        {"path": e["path"], "chunk_index": e["chunk_index"], "text": e["text"][:500], "score": round(score, 4)}
        for score, e in top
    ]}
