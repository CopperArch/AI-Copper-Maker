"""Reading an Android app's real code with REA (github.com/morluto/rea, MIT).

REA and what it runs on (Node.js, Java and the JADX decompiler) are about
900 MB, so they are fetched into vendor/rea only when somebody asks for them.
"""
import asyncio
import hashlib
import json
import os
import platform
import re
import shutil
import tarfile
import time
import zipfile
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import APIRouter, HTTPException
from fastapi.responses import StreamingResponse
from pydantic import BaseModel

import core
import files_api
import http_util
from procs import kill_tree, spawn, stream_output

router = APIRouter()

HOME = Path(__file__).parent.parent / "vendor" / "rea"
REA_VERSION = "7.2.0"
NODE_VERSION = "24.24.0"
JADX_URL = "https://github.com/1013503897/jadx-headless-mcp/releases/download/v0.8.0/jadx-headless-mcp-0.8.0-all.jar"
JADX_SHA256 = "4b9a01c23845c123c217840182d2b5f2c26a7ca20dec3d08810b310fc80a2372"
WINDOWS = platform.system() == "Windows"

SECONDS_TO_READ = 150
PROMPT_CHARS = 20_000
# Written by build tools, not by the people who made the app.
GENERATED = re.compile(r"(^|[.$])(R|BuildConfig|BR|DataBinderMapperImpl)([.$]|$)|ExternalSynthetic|databinding|_Factory|_Impl|Hilt_|Dagger")

_installing = asyncio.Lock()


def _platform() -> tuple[str, str] | None:
    """(system, processor) of the builds to download, or None if there are none."""
    system = {"Windows": "windows", "Linux": "linux", "Darwin": "mac"}.get(platform.system())
    arch = {"amd64": "x64", "x86_64": "x64", "arm64": "arm64", "aarch64": "arm64"}.get(platform.machine().lower())
    if not system or not arch:
        return None
    # REA has no build for Windows on ARM, which runs the x64 one instead.
    return system, "x64" if system == "windows" else arch


def _java_home() -> Path:
    mac = HOME / "jdk" / "Contents" / "Home"
    return mac if mac.is_dir() else HOME / "jdk"


def _node() -> Path:
    return HOME / "node" / ("node.exe" if WINDOWS else "bin/node")


def _script() -> Path:
    return HOME / "node_modules" / "rea-agents" / "scripts" / "rea.mjs"


def _env() -> dict:
    java = _java_home()
    return {**os.environ, "JAVA_HOME": str(java), "REA_JADX_MCP_JAR": str(HOME / "jadx.jar"),
            "PATH": os.pathsep.join([str(_node().parent), str(java / "bin"), os.environ.get("PATH", "")])}


def installed() -> bool:
    try:
        return (HOME / "installed").read_text(encoding="utf-8") == REA_VERSION
    except OSError:
        return False


@router.get("/api/rea/status")
async def rea_status():
    return {"installed": installed(), "supported": _platform() is not None, "version": REA_VERSION}


# ── Setting it up ──────────────────────────────────────────────────────────────

async def _download(client, url: str, sha256: str, dest: Path):
    """Yields the share done; the file only stays if its checksum is right."""
    digest, size = hashlib.sha256(), 0
    async with client.stream("GET", url) as response:
        response.raise_for_status()
        total = int(response.headers.get("content-length") or 0)
        with dest.open("wb") as out:
            async for chunk in response.aiter_bytes(1 << 20):
                out.write(chunk)
                digest.update(chunk)
                size += len(chunk)
                yield size / total if total else 0
    if digest.hexdigest() != sha256:
        dest.unlink()
        raise RuntimeError(f"{dest.name} arrived damaged. Please try again.")


def _unpack(archive: Path, target: Path):
    """Unpack an archive that holds one folder, and call that folder target."""
    work = target.with_name(target.name + "-new")
    for old in (work, target):
        shutil.rmtree(old, ignore_errors=True)
    if zipfile.is_zipfile(archive):
        with zipfile.ZipFile(archive) as z:
            z.extractall(work)
    else:
        with tarfile.open(archive) as t:
            t.extractall(work, filter="tar")
    next(p for p in work.iterdir() if p.is_dir()).rename(target)
    shutil.rmtree(work)
    archive.unlink()


async def _node_download(client, system: str, arch: str) -> tuple[str, str]:
    base = f"https://nodejs.org/dist/v{NODE_VERSION}/"
    build = {"windows": f"win-{arch}.zip", "mac": f"darwin-{arch}.tar.gz", "linux": f"linux-{arch}.tar.gz"}[system]
    name = f"node-v{NODE_VERSION}-{build}"
    sums = await client.get(base + "SHASUMS256.txt")
    sums.raise_for_status()
    return base + name, next(line.split()[0] for line in sums.text.splitlines() if line.endswith("  " + name))


async def _java_download(client, system: str, arch: str) -> tuple[str, str]:
    answer = await client.get("https://api.adoptium.net/v3/assets/latest/21/hotspot", params={
        "architecture": "aarch64" if arch == "arm64" else arch, "image_type": "jdk", "os": system, "vendor": "eclipse"})
    answer.raise_for_status()
    package = answer.json()[0]["binary"]["package"]
    return package["link"], package["checksum"]


async def _install(system: str, arch: str):
    """Yields what it is doing, as text."""
    HOME.mkdir(parents=True, exist_ok=True)
    async with http_util.http_client(timeout=60, follow_redirects=True) as client:
        for label, target, source in (("Node.js", "node", _node_download), ("Java", "jdk", _java_download)):
            yield f"Downloading {label}..."
            url, sha256 = await source(client, system, arch)
            archive = HOME / f"{target}.download"
            shown = 0.0
            async for share in _download(client, url, sha256, archive):
                if share >= shown + 0.1:
                    shown = share
                    yield f"Downloading {label}... {share:.0%}"
            await asyncio.to_thread(_unpack, archive, HOME / target)
        yield "Downloading the JADX decompiler..."
        async for _ in _download(client, JADX_URL, JADX_SHA256, HOME / "jadx.jar"):
            pass

    yield "Installing REA..."
    (HOME / "package.json").write_text('{"private": true}\n', encoding="utf-8")
    npm = HOME / "node" / ("node_modules/npm/bin/npm-cli.js" if WINDOWS else "lib/node_modules/npm/bin/npm-cli.js")
    proc = await spawn(str(_node()), str(npm), "install", "--no-audit", "--no-fund", f"rea-agents@{REA_VERSION}",
                       cwd=str(HOME), env=_env(), stdin=asyncio.subprocess.DEVNULL,
                       stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT)
    output = ""
    async for _, text in stream_output(proc, 600):
        output = (output + text)[-2000:]
    if proc.returncode or not _script().is_file():
        raise RuntimeError(f"REA could not be installed: {output.strip() or 'npm gave no reason'}")
    (HOME / "installed").write_text(REA_VERSION, encoding="utf-8")


def _ndjson(events) -> StreamingResponse:
    async def lines():
        try:
            async for event in events:
                yield json.dumps(event) + "\n"
        except Exception as e:
            yield json.dumps({"error": str(e) or type(e).__name__}) + "\n"
    return StreamingResponse(lines(), media_type="application/x-ndjson")


@router.post("/api/rea/install")
async def install_rea():
    builds = _platform()
    if not builds:
        raise HTTPException(400, "REA has no build for this kind of computer")
    if _installing.locked():
        raise HTTPException(409, "REA is already being installed")

    async def events():
        async with _installing:
            if not installed():
                async for text in _install(*builds):
                    yield {"status": text}
        yield {"done": True}
    return _ndjson(events())


# ── Talking to it ──────────────────────────────────────────────────────────────

class Session:
    """One running REA. It speaks MCP: a JSON message a line, both ways."""

    def __init__(self, proc):
        self.proc = proc
        self.count = 0

    async def _send(self, message: dict):
        self.proc.stdin.write((json.dumps({"jsonrpc": "2.0", **message}) + "\n").encode())
        await self.proc.stdin.drain()

    async def request(self, method: str, params: dict) -> dict:
        self.count += 1
        await self._send({"id": self.count, "method": method, "params": params})
        while line := await self.proc.stdout.readline():
            try:
                answer = json.loads(line)
            except ValueError:
                continue
            if answer.get("id") == self.count:
                if "error" in answer:
                    raise RuntimeError(f"REA: {answer['error'].get('message')}")
                return answer["result"]
        raise RuntimeError("REA stopped unexpectedly")

    async def call(self, tool: str, **arguments) -> dict:
        result = await asyncio.wait_for(self.request("tools/call", {"name": tool, "arguments": arguments}), 180)
        if result.get("isError"):
            text = " ".join(part.get("text", "") for part in result.get("content", []))
            raise ValueError(http_util.error_text(text))
        content = result["structuredContent"]
        return content.get("normalized_result", content)


@asynccontextmanager
async def _session():
    proc = await spawn(str(_node()), str(_script()), "mcp", cwd=str(HOME), env=_env(), limit=64 << 20,
                       stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL)
    try:
        session = Session(proc)
        await asyncio.wait_for(session.request("initialize", {
            "protocolVersion": "2025-06-18", "capabilities": {},
            "clientInfo": {"name": "ai-copper-maker", "version": "1"}}), 60)
        await session._send({"method": "notifications/initialized"})
        yield session
    finally:
        await kill_tree(proc)


# ── Reading an app ─────────────────────────────────────────────────────────────

def _made_with(names: list[str]) -> str:
    """The tool an app was made with, if that keeps the app's code out of JADX's reach."""
    for pattern, tool in ((r"libflutter\.so$", "Flutter"), (r"libil2cpp\.so$|assets/bin/Data/", "Unity"),
                          (r"libgodot", "Godot"), (r"libUE4\.so$|libUnreal\.so$", "Unreal Engine"),
                          (r"assets/index\.android\.bundle$", "React Native")):
        if any(re.search(pattern, name) for name in names):
            return tool
    return ""


def _in_order(classes: list[str]) -> list[str]:
    """Screens first, then the rest of the app's own classes."""
    own = [c for c in classes if not GENERATED.search(c)]
    return sorted(own, key=lambda c: (not re.search(r"Activity|Fragment|Screen|ViewModel|Game", c), c))


async def _class_source(rea: Session, apk: str, name: str, deadline: float) -> str:
    about = await rea.call("inspect_android_class", path=apk, class_name=name, detail="complete")
    lines = [f"class {name} {{"]
    lines += [f"    {f['reported_type']} {f['name']};" for f in about["fields"] if not f["name"].startswith("$")]
    for method in about["methods"]:
        if method["name"].startswith(("$", "access$", "-$")):
            continue
        if time.monotonic() > deadline:
            lines.append("    // The time limit was reached here.")
            break
        try:
            found = await rea.call("inspect_android_method", path=apk, class_name=name,
                                   method_name=method["name"], overload_index=method["overload_index"])
            text = found["source"]["text"]
        except (ValueError, KeyError, TypeError):
            text = f"    // {method['reported_signature']}: could not be read"
        lines += ["", re.sub(r"\r\n?", "\n", text).rstrip()]
    return "\n".join([*lines, "}", ""])


class DecompileRequest(BaseModel):
    path: str
    package: str


@router.post("/api/rea/decompile")
async def decompile_apk(req: DecompileRequest):
    apk = Path(req.path).expanduser().resolve()
    if not files_api._is_path_under_wide_roots(apk):
        raise HTTPException(403, "Path outside allowed directories")
    if not apk.is_file() or apk.suffix.lower() != ".apk":
        raise HTTPException(404, "Not an existing .apk file")
    if not re.fullmatch(r"\w+(\.\w+)+", req.package):
        raise HTTPException(422, "Not a package name")
    if not installed():
        raise HTTPException(409, "REA is not installed yet")
    try:
        with zipfile.ZipFile(apk) as z:
            tool = _made_with(z.namelist())
    except zipfile.BadZipFile:
        raise HTTPException(422, "This APK is damaged")

    save_dir = Path(core.load_config().get("save_dir", core.DEFAULT_SAVE_DIR)).expanduser()
    folder = save_dir / "decompiled" / req.package

    async def events():
        yield {"status": "Opening the app..."}
        async with _session() as rea:
            search = {"path": str(apk), "limit": 2000}
            classes = (await rea.call("search_android_classes", query=req.package, **search))["matches"]
            if not _in_order(classes):
                # The code can live under the maker's name rather than the app's.
                maker = ".".join(req.package.split(".")[:2])
                classes = (await rea.call("search_android_classes", query=maker, **search))["matches"]
            classes = _in_order(classes)
            deadline = time.monotonic() + SECONDS_TO_READ
            sources, written = [], set()
            for name in classes:
                if time.monotonic() > deadline:
                    break
                yield {"status": f"Reading {name.rsplit('.', 1)[-1]} ({len(sources) + 1} of {len(classes)})..."}
                try:
                    source = await _class_source(rea, str(apk), name, deadline)
                except ValueError:
                    continue
                # The names come from the app, so nothing in them may lead out of the folder.
                target = folder.joinpath(*re.sub(r"[^\w$.]", "_", name).split(".")).with_suffix(".java")
                # Shortened names such as a.a and a.A are one file to Windows and macOS.
                if str(target).lower() in written:
                    target = target.with_stem(f"{target.stem}~{len(written)}")
                written.add(str(target).lower())
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_text(source, encoding="utf-8", newline="\n")
                sources.append(source)
        yield {"done": True, "folder": str(folder) if sources else "", "read": len(sources),
               "total": len(classes), "made_with": tool, "context": "\n".join(sources)[:PROMPT_CHARS]}
    return _ndjson(events())
