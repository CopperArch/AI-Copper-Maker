"""Recreating a game: finds its open-source remakes and its written rules.

The remakes come from Open Source Game Clones (github.com/opengaming/osgameclones,
CC BY 4.0) and GitHub's search, the rules from Wikipedia (CC BY-SA 4.0).
"""
import asyncio
import io
import json
import re
import tarfile
import time
from pathlib import Path
from urllib.parse import quote, unquote

import httpx
import yaml
from fastapi import APIRouter, HTTPException
from pydantic import BaseModel

import core
import http_util
import rea

router = APIRouter()

LIST_URL = "https://codeload.github.com/opengaming/osgameclones/tar.gz/refs/heads/master"
LIST_FILE = Path(__file__).parent.parent / "vendor" / "osgameclones.json"
LIST_DAYS = 30
RULES_CHARS = 6000
MAX_DOWNLOAD = 1 << 30
HEADERS = {"User-Agent": "AI-Copper-Maker"}


def _key(name: str) -> str:
    return re.sub(r"[\W_]+", "", name.lower())


def _read_list(archive: bytes) -> dict:
    """The parts of the list that are used here, from the project's own archive."""
    found = {"games": [], "originals": []}
    with tarfile.open(fileobj=io.BytesIO(archive)) as t:
        for member in t:
            kind = member.name.split("/")[1:2]
            if member.isfile() and member.name.endswith(".yaml") and kind and kind[0] in found:
                found[kind[0]] += yaml.load(t.extractfile(member), getattr(yaml, "CSafeLoader", yaml.SafeLoader)) or []
    return {
        "originals": [{"names": [o["name"], *(o.get("names") or [])],
                       "wikipedia": (o.get("external") or {}).get("wikipedia") or ""} for o in found["originals"]],
        "games": [{key: g.get(key) or "" for key in ("name", "originals", "type", "status", "content", "repo", "url", "langs", "licenses")}
                  for g in found["games"] if g.get("type") != "tool"],
    }


async def _game_list(client) -> dict:
    try:
        fresh = time.time() - LIST_FILE.stat().st_mtime < LIST_DAYS * 86400
        saved = json.loads(LIST_FILE.read_text(encoding="utf-8"))
        if fresh:
            return saved
    except (OSError, ValueError):
        saved = None
    try:
        response = await client.get(LIST_URL)
        response.raise_for_status()
        listed = await asyncio.to_thread(_read_list, response.content)
    except (httpx.HTTPError, tarfile.TarError, yaml.YAMLError):
        if saved:
            return saved
        raise
    LIST_FILE.parent.mkdir(exist_ok=True)
    LIST_FILE.write_text(json.dumps(listed), encoding="utf-8")
    return listed


def _match(listed: dict, name: str) -> tuple[dict | None, list[dict]]:
    """The original game and its remakes, the closest and most finished first."""
    key = _key(name)
    original = next((o for o in listed["originals"] if key in map(_key, o["names"])), None)
    names = set(map(_key, original["names"])) if original else {key}
    remakes = [g for g in listed["games"] if _key(g["name"]) in names or names & set(map(_key, g["originals"]))]

    def rank(game, order=("remake", "official", "clone", "similar"), states=("playable", "semi-playable")):
        return (states.index(game["status"]) if game["status"] in states else 9,
                order.index(game["type"]) if game["type"] in order else 9, not game["repo"], game["name"])
    return original, sorted(remakes, key=rank)


async def _github(client, name: str) -> list[dict]:
    response = await client.get("https://api.github.com/search/repositories", params={
        "q": f"{name} game in:name,description", "sort": "stars", "per_page": 6})
    response.raise_for_status()
    return [{"name": r["full_name"], "url": r["html_url"], "about": r["description"] or "", "stars": r["stargazers_count"],
             "langs": r["language"] or "", "license": (r["license"] or {}).get("spdx_id") or "no licence given"}
            for r in response.json()["items"]]


async def _rules(client, name: str, title: str) -> dict | None:
    """How the game is played, as Wikipedia describes it."""
    async def ask(**params) -> dict:
        response = await client.get("https://en.wikipedia.org/w/api.php", params={"action": "query", "format": "json", **params})
        response.raise_for_status()
        return response.json()["query"]

    titles = [unquote(title.rsplit("/wiki/", 1)[-1])] if title else []
    if not titles:
        hits = (await ask(list="search", srlimit=5, srsearch=f"{name} video game"))["search"]
        titles = [hit["title"] for hit in hits if _key(name) in _key(hit["title"])]
    for title in titles:
        pages = (await ask(prop="extracts", explaintext=1, redirects=1, titles=title))["pages"]
        text = next(iter(pages.values())).get("extract") or ""
        if not text or re.search(r"\bmay (?:also )?refer to:", text[:400]):
            continue
        section = re.search(r"^== *(?:Gameplay|Rules|Game ?play and .*?) *==\n(.*?)(?=^== |\Z)", text, re.S | re.M | re.I)
        return {"title": title, "url": "https://en.wikipedia.org/wiki/" + quote(title.replace(" ", "_")),
                "text": (section.group(1) if section else text).strip()[:RULES_CHARS]}
    return None


@router.get("/api/games/find")
async def find_game(name: str):
    if not _key(name):
        raise HTTPException(422, "Enter the name of a game")
    async with http_util.http_client(timeout=30, follow_redirects=True, headers=HEADERS) as client:
        # Each source can fail without taking the others with it, but not unseen.
        problems = []

        async def attempt(source, work, otherwise):
            try:
                return await work
            except (httpx.HTTPError, tarfile.TarError, yaml.YAMLError, ValueError, KeyError) as e:
                status = e.response.status_code if isinstance(e, httpx.HTTPStatusError) else 0
                problems.append(f"{source} is busy, try again in a minute" if status in (403, 429) else
                                f"{source} could not be reached ({type(e).__name__})")
                return otherwise

        github = asyncio.create_task(attempt("GitHub", _github(client, name), []))
        listed = await attempt("The list of remakes", _game_list(client), {"games": [], "originals": []})
        original, remakes = _match(listed, name)
        rules = await attempt("Wikipedia", _rules(client, name, original["wikipedia"] if original else ""), None)
        return {"remakes": remakes[:15], "total": len(remakes), "github": await github, "rules": rules, "problems": problems}


class DownloadGameRequest(BaseModel):
    repo: str


@router.post("/api/games/download")
async def download_game(req: DownloadGameRequest):
    """Puts the source of a remake on GitHub among the saved projects."""
    found = re.fullmatch(r"https://github\.com/([\w.-]+)/([\w.-]+?)(?:\.git)?/?", req.repo)
    if not found or found[2].strip(".") == "":
        raise HTTPException(422, "Only projects on GitHub can be downloaded here")
    owner, name = found.groups()
    base = Path(core.load_config().get("save_dir", core.DEFAULT_SAVE_DIR)).expanduser()
    target = base / name
    if target.exists():
        raise HTTPException(409, f"There already is a project called {name}")
    base.mkdir(parents=True, exist_ok=True)
    archive = base / f"{name}.download"
    try:
        async with http_util.http_client(timeout=60, follow_redirects=True, headers=HEADERS) as client, \
                client.stream("GET", f"https://codeload.github.com/{owner}/{name}/tar.gz/HEAD") as response:
            response.raise_for_status()
            size = 0
            with archive.open("wb") as out:
                async for chunk in response.aiter_bytes(1 << 20):
                    size += len(chunk)
                    if size > MAX_DOWNLOAD:
                        raise HTTPException(413, "This project is larger than 1 GB")
                    out.write(chunk)
        await asyncio.to_thread(rea._unpack, archive, target)
    except httpx.HTTPError as e:
        raise HTTPException(502, f"GitHub did not send the project: {e}")
    finally:
        archive.unlink(missing_ok=True)
    return {"name": name, "folder": str(target)}
