"""Language servers: checks files the agent has edited."""
import asyncio
import gzip
import json
import os
import platform
import re
import shutil
import sys
import tarfile
import time
import zipfile
from pathlib import Path
from urllib.parse import unquote

import httpx
from fastapi import APIRouter
from pydantic import BaseModel

import core
import files_api
import rea
from http_util import http_client
from procs import kill_tree, spawn, stream_output

router = APIRouter()

# What "Install the missing ones" fetches. The Docker image brings its own.
HOME = core.REPO_DIR / "vendor" / "language-servers"
NPM_PACKAGES = ("typescript-language-server@6.0.1", "typescript@6.0.3", "bash-language-server@5.8.1")
PIP_PACKAGES = {"clangd": "clangd==22.1.1", "shellcheck": "shellcheck-py==0.12.0.1"}
RUST_ANALYZER = "https://github.com/rust-lang/rust-analyzer/releases/download/2026-12-21/rust-analyzer-"
RUST_ANALYZER_BUILDS = {
    "windows-x64": ("x86_64-pc-windows-msvc.zip", "7017954a289487bf62a7d72a95f122ad70278a24bbbb8914b30492bb73ab7138"),
    "windows-arm64": ("aarch64-pc-windows-msvc.zip", "2ef63798abd7aa687d9db8a049c98f586855e393780ae67117e26878d2eedbac"),
    "linux-x64": ("x86_64-unknown-linux-gnu.gz", "bd94a6cf8f3487179a19b5d3f398670ea21054b0e27c75ca69fae6f2dbd6c84c"),
    "linux-arm64": ("aarch64-unknown-linux-gnu.gz", "4f541d0f7a0d2960bceb84429d4bf572ae50bc5aca9dc05034cb5529e3ab257d"),
    "mac-x64": ("x86_64-apple-darwin.gz", "fab6a5fbfcfd6acfd5367de920f25b2cc48a2be6fb20eb3e6a15afdd1db04bd1"),
    "mac-arm64": ("aarch64-apple-darwin.gz", "eb71f5344cb3ab3c91ebd392390388d829c82fe2629a421871cc7247534aad7d"),
}
# Shortens the output of commands before a model reads it, see agent_tools._shorter_output.
RTK = "https://github.com/rtk-ai/rtk/releases/download/v1.4.0/rtk-oss-"
RTK_BUILDS = {
    "windows-x64": ("x86_64-pc-windows-msvc.zip", "21b784caca5ade58b7db59ef91cd57d6ba453fe16f4416d47351526b0f65ae37"),
    "linux-x64": ("x86_64-unknown-linux-musl.tar.gz", "73a40ba6c7a1c4d2dc92f59976dfb043203e52d714d20efc906297a254a7a838"),
    "linux-arm64": ("aarch64-unknown-linux-musl.tar.gz", "0e36be83aaffe3e7d035547b5c7bd496c27c9b1d0956353ed47fcae39f9f3f08"),
    "mac-x64": ("x86_64-apple-darwin.tar.gz", "30c5fb9f9a72008fc0b66788035157cce4d8ff27e8d48bc52ce135fdcc5a615e"),
    "mac-arm64": ("aarch64-apple-darwin.tar.gz", "a8914701b8b7406924b48f2427e819c79fc6e0a56c7f4ef871301cf4fe1b56cc"),
}
WINDOWS = platform.system() == "Windows"
_installing = asyncio.Lock()

# pylsp sits next to the app's own Python, which nothing puts on the PATH.
# Last, so that whatever the person installed themselves is used first.
os.environ["PATH"] = os.pathsep.join([os.environ.get("PATH", ""), *map(str, (
    Path(sys.executable).parent, HOME / "bin", HOME / "node_modules" / ".bin", HOME / "node" / ("" if WINDOWS else "bin"),
    HOME / "clangd" / "clangd" / "data" / "bin", HOME / "shellcheck" / "bin"))])

# ── LSP integration (opencode-style) ─────────────────────────────────────────
# Language servers give the agent real compiler/type feedback on the files it
# edits: after edit_file/write_file runs, the touched file's LSP diagnostics
# are appended to the tool result so the model sees its own errors and
# self-corrects. Registry + config follow opencode's shape — built-in servers
# keyed by name, each with the command to run and the extensions it handles;
# config.json's "lsp" key toggles them (true/false) or carries per-server
# overrides ({"rust": {"disabled": true}, "custom": {"command": [...],
# "extensions": [".x"]}}). One deliberate difference: opencode ships LSP off
# by default; this app defaults it ON (set "lsp": false to disable).

# "requires" lists the FULL chain of executables that must exist before a
# server can be called available: for the npm-based servers that includes the
# node runtime itself. Nothing is downloaded behind the person's back: only
# the installer and the button in the Models tab do that (_install below).
LSP_BUILTINS = {
    "rust":       {"command": ["rust-analyzer"], "requires": ["rust-analyzer"],
                    "extensions": [".rs"]},
    "typescript": {"command": ["typescript-language-server", "--stdio"],
                    "requires": ["node", "typescript-language-server"],
                    "extensions": [".ts", ".tsx", ".js", ".jsx", ".mjs", ".cjs"]},
    "python":     {"command": ["pylsp"], "requires": ["pylsp"],
                    "extensions": [".py", ".pyi"]},
    "bash":       {"command": ["bash-language-server", "start"],
                    "requires": ["node", "bash-language-server", "shellcheck"],
                    "extensions": [".sh", ".bash", ".zsh"]},
    # clangd serves both C and C++ from the one binary — same as
    # typescript-language-server covering .js alongside .ts above, one
    # registry entry just lists every extension it should handle.
    "cpp":        {"command": ["clangd"], "requires": ["clangd"],
                    "extensions": [".c", ".h", ".cpp", ".cc", ".cxx", ".hpp", ".hh", ".hxx"]},
}

LSP_LANGUAGE_IDS = {".rs": "rust", ".ts": "typescript", ".tsx": "typescript", ".js": "javascript",
                    ".jsx": "javascript", ".mjs": "javascript", ".cjs": "javascript",
                    ".py": "python", ".pyi": "python",
                    ".sh": "shellscript", ".bash": "shellscript", ".zsh": "shellscript",
                    ".c": "c", ".h": "c",
                    ".cpp": "cpp", ".cc": "cpp", ".cxx": "cpp", ".hpp": "cpp", ".hh": "cpp", ".hxx": "cpp"}

def _lsp_registry():
    """Resolved registry (builtins + config overrides), or None when LSP is
    off. Absent "lsp" key = enabled (this app's default); explicit false = off."""
    cfg = core.load_config().get("lsp")
    if cfg is False:
        return None
    if cfg is True or cfg is None:
        return {name: dict(spec) for name, spec in LSP_BUILTINS.items()}
    merged = {name: dict(spec) for name, spec in LSP_BUILTINS.items()}
    for name, over in (cfg or {}).items():
        if not isinstance(over, dict):
            continue
        if over.get("disabled"):
            merged.pop(name, None)
            continue
        merged.setdefault(name, {}).update(over)
    return merged

def _resolved_command(command: list) -> list:
    """Windows starts npm's tools (.cmd files) only by their full name."""
    return [shutil.which(command[0]) or command[0], *command[1:]]


class _LspClient:
    """Minimal async JSON-RPC/LSP client over stdio: enough protocol to
    initialize a server, push didOpen/didChange, and collect its
    publishDiagnostics pushes. The point is error feedback for the agent
    loop, not an IDE."""

    def __init__(self, name, command, initialization=None):
        self.name = name
        self.command = command
        self.initialization = initialization
        self.proc = None
        self._next_id = 0
        self._pending = {}
        self.diagnostics = {}
        self._events = {}
        self._opened = {}
        self.dead = False

    async def start(self, root_path: str | None = None):
        self.proc = await asyncio.create_subprocess_exec(
            *_resolved_command(self.command),
            stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
        )
        self._tasks = {asyncio.create_task(self._read_loop())}
        root = Path(root_path).resolve() if root_path else Path(files_api.BASE_PROJECTS).resolve()
        params = {
            "processId": os.getpid(),
            "rootUri": root.as_uri(),
            "workspaceFolders": [{"uri": root.as_uri(), "name": root.name}],
            "capabilities": {"textDocument": {"sync": {"dynamicRegistration": False},
                # typescript-language-server silently drops ALL diagnostics
                # unless the client advertises push diagnostics support —
                # without this key the TS server reports nothing at all.
                "publishDiagnostics": {"dynamicRegistration": False}}},
        }
        if self.initialization:
            params["initializationOptions"] = self.initialization
        # Long enough for a slow first spawn on a loaded machine.
        await self._request("initialize", params, timeout=60)
        self._notify("initialized", {})
        return self

    async def _send(self, payload):
        body = json.dumps(payload).encode()
        self.proc.stdin.write(b"Content-Length: %d\r\n\r\n" % len(body) + body)
        await self.proc.stdin.drain()

    async def _request(self, method, params, timeout=30):
        self._next_id += 1
        rid = self._next_id
        fut = asyncio.get_running_loop().create_future()
        self._pending[rid] = fut
        await self._send({"jsonrpc": "2.0", "id": rid, "method": method, "params": params})
        return await asyncio.wait_for(fut, timeout)

    def _notify(self, method, params):
        # asyncio only keeps weak references, so hold on to it until it's done.
        task = asyncio.create_task(self._send({"jsonrpc": "2.0", "method": method, "params": params}))
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    @staticmethod
    def _key(uri: str) -> str:
        """Servers write c%3A or c: where we write C:."""
        return unquote(uri).lower() if WINDOWS else unquote(uri)

    async def _read_loop(self):
        try:
            while True:
                headers = {}
                while True:
                    line = await self.proc.stdout.readline()
                    if not line:
                        raise ConnectionResetError("LSP server closed stdout")
                    line = line.strip()
                    if not line:
                        break
                    if b":" in line:
                        k, v = line.split(b":", 1)
                        headers[k.strip().lower()] = v.strip()
                length = int(headers.get(b"content-length", b"0"))
                msg = json.loads(await self.proc.stdout.readexactly(length))
                if "id" in msg and ("result" in msg or "error" in msg):
                    fut = self._pending.pop(msg["id"], None)
                    if fut and not fut.done():
                        fut.set_result(msg)
                elif msg.get("method") == "textDocument/publishDiagnostics":
                    params = msg.get("params") or {}
                    if params.get("uri"):
                        uri = self._key(params["uri"])
                        self.diagnostics[uri] = params.get("diagnostics") or []
                        ev = self._events.get(uri)
                        if ev is None:
                            ev = asyncio.Event()
                            self._events[uri] = ev
                        ev.set()
        except Exception:
            self.dead = True
            for fut in self._pending.values():
                if not fut.done():
                    fut.set_exception(ConnectionResetError("The language server stopped"))

    def push_text(self, uri, text, language_id):
        """didOpen the first time we touch a file, didChange with the full
        text afterwards (servers not told about incremental sync must accept
        full-document changes)."""
        if uri in self._opened:
            self._opened[uri] += 1
            self._notify("textDocument/didChange", {
                "textDocument": {"uri": uri, "version": self._opened[uri]},
                "contentChanges": [{"text": text}],
            })
        else:
            self._opened[uri] = 1
            self._notify("textDocument/didOpen", {
                "textDocument": {"uri": uri, "languageId": language_id, "version": 1, "text": text},
            })

    async def wait_diagnostics(self, uri, timeout=4.0):
        uri = self._key(uri)
        ev = self._events.get(uri)
        if ev is None:
            ev = asyncio.Event()
            self._events[uri] = ev
        ev.clear()
        try:
            await asyncio.wait_for(ev.wait(), timeout)
        except asyncio.TimeoutError:
            pass
        await asyncio.sleep(0.3)  # settle window for servers that publish in waves
        return self.diagnostics.get(uri) or []

_lsp_clients: dict = {}
_lsp_last_errors: dict = {}   # server name → last start failure, for /api/lsp/status
_lsp_verified: dict = {}      # server name → epoch of last successful real start


def _lsp_requires(spec: dict) -> list:
    """Every executable the LSP chain depends on. Builtins state the full
    chain explicitly (the npm-based servers need the node runtime too);
    config overrides without "requires" fall back to their own command[0]."""
    return spec.get("requires") or [spec["command"][0]]


def _lsp_missing(spec: dict) -> list:
    return [b for b in _lsp_requires(spec) if not shutil.which(b)]


async def _lsp_client_for(suffix: str):
    registry = _lsp_registry()
    if not registry:
        return None
    name = next((n for n, spec in registry.items() if suffix in spec.get("extensions", [])), None)
    if not name:
        return None
    spec = registry[name]
    client = _lsp_clients.get(name)
    if client and not client.dead:
        return client
    missing = _lsp_missing(spec)
    if missing:
        _lsp_last_errors[name] = f"not installed: {', '.join(missing)}"
        return None  # chain genuinely incomplete — don't try to spawn it every edit
    try:
        client = await _LspClient(name, spec["command"], spec.get("initialization")).start()
        _lsp_clients[name] = client
        _lsp_last_errors.pop(name, None)
        _lsp_verified[name] = time.time()  # a live initialize handshake just happened
        return client
    except Exception as e:
        _lsp_last_errors[name] = f"{type(e).__name__}: {str(e)[:200]}"
        return None

async def _lsp_feedback_for_path(path_str: str) -> str:
    """Diagnostics for the file the agent just touched, formatted for the
    tool result. Empty string when LSP is off, no server matches, the server
    can't start, or the file is clean — silence means success."""
    if not path_str:
        return ""
    try:
        base = Path(core._find_project_root(path_str)).resolve()
        target = (base / path_str).resolve()
        if not target.is_relative_to(base) or not target.is_file():
            return ""
        suffix = target.suffix.lower()
        client = await _lsp_client_for(suffix)
        if not client:
            return ""
        uri = target.as_uri()
        text = target.read_text(encoding="utf-8", errors="replace")
        client.push_text(uri, text, LSP_LANGUAGE_IDS.get(suffix, ""))
        diags = await client.wait_diagnostics(uri)
        problems = [d for d in diags if d.get("severity") in (1, 2)]  # errors + warnings
        if not problems:
            return ""
        lines = [f"\n\nLSP diagnostics ({client.name}) — fix these before finishing:"]
        for d in problems[:20]:
            pos = (d.get("range") or {}).get("start") or {}
            sev = {1: "error", 2: "warning"}.get(d.get("severity"), "info")
            lines.append(f"  [{sev}] line {pos.get('line', 0) + 1}: {str(d.get('message', ''))[:300]}")
        return "\n".join(lines)
    except Exception:
        return ""  # LSP feedback is best-effort — never break the agent turn

@router.get("/api/lsp/status")
async def lsp_status():
    """Authoritative LSP availability. "available" means every executable in
    the server's chain (node for the npm-based ones) exists where the
    app runs right now. A present chain that failed to start is "error" with the
    reason; a live client is "running". No state claims something that
    would still have to be downloaded or installed first."""
    registry = _lsp_registry()
    if not registry:
        return {"enabled": False, "servers": []}
    servers = []
    for name, spec in registry.items():
        client = _lsp_clients.get(name)
        requires = _lsp_requires(spec)
        missing = _lsp_missing(spec)
        error = _lsp_last_errors.get(name, "")
        state = ("running" if (client and not client.dead)
                 else "error" if (error and not missing)
                 else "available" if not missing else "missing")
        if state == "missing":
            reason = f"not installed: {', '.join(missing)}"
        elif state == "error":
            reason = error
        elif _lsp_verified.get(name):
            reason = "verified by live LSP handshake"
        else:
            reason = "all required executables present"
        servers.append({
            "name": name, "command": spec["command"], "extensions": spec.get("extensions", []),
            "requires": requires, "state": state, "reason": reason,
            "verified_at": _lsp_verified.get(name),
            "error": error if state == "error" else "",
        })
    return {"enabled": True, "servers": servers}


async def _lsp_handshake(spec: dict, timeout: float = 20.0, spawn=None):
    """Actually start the server and run the LSP lifecycle — initialize →
    initialized → shutdown → exit — with Content-Length framing. Returns
    (ok, detail, elapsed_ms). `spawn` is injectable so tests can feed it a
    fake process instead of forking a real binary. (Same protocol shape the
    live _LspClient uses, but one-shot: no state kept, no stdin writer left
    running — this is a probe, not a session.)"""
    spawn = spawn or asyncio.create_subprocess_exec
    t0 = time.monotonic()

    def frame(obj):
        b = json.dumps(obj).encode()
        return b"Content-Length: %d\r\n\r\n" % len(b) + b

    async def next_message(expect_id, to):
        while True:
            headers = {}
            while True:
                line = await asyncio.wait_for(proc.stdout.readline(), to)
                if not line:
                    raise ConnectionError("server closed the connection")
                text = line.decode("latin-1").strip()
                if not text:
                    break
                key, _, val = text.partition(":")
                headers[key.strip().lower()] = val.strip()
            body = await asyncio.wait_for(proc.stdout.readexactly(int(headers["content-length"])), to)
            msg = json.loads(body)
            if msg.get("id") == expect_id:
                return msg

    try:
        proc = await spawn(*_resolved_command(spec["command"]), stdin=asyncio.subprocess.PIPE,
                           stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL)
    except Exception as e:
        return False, f"spawn failed: {type(e).__name__}: {str(e)[:150]}", int((time.monotonic() - t0) * 1000)
    try:
        proc.stdin.write(frame({"jsonrpc": "2.0", "id": 1, "method": "initialize",
                                "params": {"processId": None, "rootUri": None,
                                           "capabilities": {}}}))
        await proc.stdin.drain()
        resp = await next_message(1, timeout)
        if "error" in resp:
            return False, f"initialize error: {str(resp['error'])[:150]}", \
                int((time.monotonic() - t0) * 1000)
        if "capabilities" not in resp.get("result", {}):
            return False, f"malformed initialize result: {str(resp)[:150]}", \
                int((time.monotonic() - t0) * 1000)
        proc.stdin.write(frame({"jsonrpc": "2.0", "method": "initialized", "params": {}}))
        await proc.stdin.drain()
        proc.stdin.write(frame({"jsonrpc": "2.0", "id": 2, "method": "shutdown", "params": None}))
        await proc.stdin.drain()
        await next_message(2, 10)
        proc.stdin.write(frame({"jsonrpc": "2.0", "method": "exit"}))
        await proc.stdin.drain()
        try:
            rc = await asyncio.wait_for(proc.wait(), 10)
        except asyncio.TimeoutError:
            proc.kill()
            await proc.wait()
            return False, "server did not exit after 'exit'", \
                int((time.monotonic() - t0) * 1000)
        if rc not in (0, 1):
            return False, f"server exited with code {rc}", int((time.monotonic() - t0) * 1000)
        return True, "initialize/initialized/shutdown/exit OK", \
            int((time.monotonic() - t0) * 1000)
    except (asyncio.TimeoutError, TimeoutError):
        return False, "no LSP response within the timeout", int((time.monotonic() - t0) * 1000)
    except Exception as e:
        return False, f"{type(e).__name__}: {str(e)[:150]}", int((time.monotonic() - t0) * 1000)
    finally:
        if proc.returncode is None:
            proc.kill()
            try:
                await proc.wait()
            except Exception:
                pass


class LspCheckRequest(BaseModel):
    servers: list | None = None   # omit/empty = check every configured server


@router.post("/api/lsp/check")
async def lsp_check(req: LspCheckRequest):
    """On-demand PROOF that a server really starts: spawns it, runs the full
    initialize→shutdown→exit handshake, reports per-server ok/error. This is
    deliberately not part of the status poll (spawning five LSP servers on
    every page load would be wasteful) — the UI offers it as an explicit
    'test' action."""
    registry = _lsp_registry()
    if not registry:
        return {"ok": False, "servers": [],
                "error": "LSP is disabled — set \"lsp\": true in config.json"}
    names = req.servers or list(registry)

    async def check(name: str) -> dict:
        spec = registry.get(name)
        if not spec:
            return {"name": name, "ok": False, "error": "unknown server"}
        missing = _lsp_missing(spec)
        if missing:
            return {"name": name, "ok": False, "error": f"not installed: {', '.join(missing)}"}
        ok, detail, ms = await _lsp_handshake(spec)
        return {"name": name, "ok": ok, "detail": detail, "ms": ms, "error": "" if ok else detail}

    results = await asyncio.gather(*(check(name) for name in names))
    return {"ok": all(r["ok"] for r in results), "servers": results}


# The versions are pinned, here and in the Dockerfile. _check_lsp_updates compares the installed version against
# each upstream's published latest, so the UI can flag "a newer version
# exists". The version-source per server:
LSP_UPDATE_SOURCES = {
    # rust-analyzer's own releases are date-tagged on GitHub (e.g. "2026-09-14"),
    # not semver — `rust-analyzer --version` prints
    # "rust-analyzer 1.98.1 (48a229c 2026-09-01)", where "1.98.1" is the
    # bundled rustc-compatible edition, not rust-analyzer's own version.
    # Comparing that against a GitHub release date always mismatches; the
    # build date in the parens is the actual comparable value.
    "rust": {"kind": "github", "repo": "rust-lang/rust-analyzer", "version_cmd": ["rust-analyzer", "--version"],
             "version_re": r'\((?:\S+\s+)?(\d{4}-\d{2}-\d{2})\)'},
    "python": {"kind": "pypi", "package": "python-lsp-server", "version_cmd": ["pylsp", "--version"],
               "version_re": r'(\d+\.\d+\.\d+[\w.\-]*)'},
    "typescript": {"kind": "npm", "package": "typescript-language-server",
                   "version_cmd": ["typescript-language-server", "--version"],
                   "version_re": r'(\d+\.\d+\.\d+[\w.\-]*)'},
    "bash": {"kind": "npm", "package": "bash-language-server",
             "version_cmd": ["bash-language-server", "--version"],
             "version_re": r'(\d+\.\d+\.\d+[\w.\-]*)'},
}
LSP_STALENESS_FILE = core.REPO_DIR / "lsp_staleness_cache.json"

async def _installed_lsp_version(cmd: list | None, version_re: str) -> str | None:
    if not cmd or not shutil.which(cmd[0]):
        return None
    try:
        proc = await asyncio.create_subprocess_exec(
            *_resolved_command(cmd), stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT)
        try:
            out, _ = await asyncio.wait_for(proc.communicate(), timeout=10)
        finally:
            await kill_tree(proc)
        text = out.decode(errors="replace").strip()
        m = re.search(version_re, text)
        return m.group(1) if m else (text.splitlines()[0] if text else None)
    except Exception:
        return None

async def _check_lsp_updates() -> list:
    """Checked at startup and every 24h (mirrors _validate_cloud_defaults and
    _validate_catalog above) — surfaces it via /api/lsp/staleness for the
    Models tab's Language Servers panel. Version comparison is a plain
    string inequality, not real semver parsing — good enough to flag
    "something changed upstream" without needing a version-scheme parser per
    ecosystem (cargo crate versions, PyPI versions, and npm versions don't
    all follow the same rules anyway)."""
    def published_at(src: dict) -> str:
        return {"github": f"https://api.github.com/repos/{src.get('repo')}/releases/latest",
                "pypi": f"https://pypi.org/pypi/{src.get('package')}/json",
                "npm": f"https://registry.npmjs.org/{src.get('package')}/latest"}[src["kind"]]

    async def check(client, name: str, src: dict) -> dict:
        async def latest_version():
            try:
                r = await client.get(published_at(src))
                r.raise_for_status()
                data = r.json()
            except (httpx.HTTPError, ValueError):
                return None
            if src["kind"] == "github":
                return data.get("tag_name", "").lstrip("v")
            return data.get("info", {}).get("version") if src["kind"] == "pypi" else data.get("version")

        installed, latest = await asyncio.gather(
            _installed_lsp_version(src["version_cmd"], src["version_re"]), latest_version())
        return {"name": name, "installed": installed, "latest": latest,
                "update_available": bool(installed and latest and installed != latest)}

    async with http_client(timeout=10) as client:
        results = await asyncio.gather(*(check(client, n, s) for n, s in LSP_UPDATE_SOURCES.items()))
    try:
        LSP_STALENESS_FILE.write_text(json.dumps({"checked_at": time.time(), "servers": results}), encoding="utf-8", newline="\n")
    except Exception:
        pass
    return results

@router.get("/api/lsp/staleness")
async def lsp_staleness():
    if LSP_STALENESS_FILE.exists():
        try:
            return json.loads(LSP_STALENESS_FILE.read_text(encoding="utf-8"))
        except Exception:
            pass
    return {"checked_at": None, "servers": []}


# ── Installing them ───────────────────────────────────────────────────────────

async def _run(*argv):
    HOME.mkdir(parents=True, exist_ok=True)
    proc = await spawn(*_resolved_command(list(argv)), cwd=str(HOME), stdin=asyncio.subprocess.DEVNULL,
                       stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT)
    output = ""
    async for _, text in stream_output(proc, 900):
        output = (output + text)[-600:]
    if proc.returncode:
        raise RuntimeError(output.strip() or f"{Path(argv[0]).name} gave no reason")


async def _get_node():
    system, arch = rea._platform()
    async with http_client(timeout=60, follow_redirects=True) as client:
        url, sha256 = await rea._node_download(client, system, "arm64" if platform.machine().lower() in ("arm64", "aarch64") else arch)
        async for _ in rea._download(client, url, sha256, HOME / "node.download"):
            pass
    await asyncio.to_thread(rea._unpack, HOME / "node.download", HOME / "node")


async def _get_npm_packages():
    await _run("npm", "install", "--prefix", str(HOME), "--ignore-scripts", "--no-audit", "--no-fund", *NPM_PACKAGES)


async def _get_pip_package(name: str):
    # There is no ShellCheck for Windows on ARM, which runs the x64 one.
    x64 = ["--platform", "win_amd64", "--only-binary=:all:"] if (
        name == "shellcheck" and WINDOWS and platform.machine().lower() == "arm64") else []
    await _run(sys.executable, "-m", "pip", "install", "--quiet", "--disable-pip-version-check", "--no-deps", "--upgrade",
               "--target", str(HOME / name), *x64, PIP_PACKAGES[name])


async def _get_rust_analyzer():
    system, arch = rea._platform()
    build, sha256 = RUST_ANALYZER_BUILDS[f"{system}-{'arm64' if platform.machine().lower() in ('arm64', 'aarch64') else arch}"]
    archive, folder = HOME / "rust-analyzer.download", HOME / "bin"
    async with http_client(timeout=60, follow_redirects=True) as client:
        async for _ in rea._download(client, RUST_ANALYZER + build, sha256, archive):
            pass
    folder.mkdir(exist_ok=True)
    if build.endswith(".zip"):
        with zipfile.ZipFile(archive) as z:
            z.extract("rust-analyzer.exe", folder)
    else:
        program = folder / "rust-analyzer"
        with gzip.open(archive) as packed, program.open("wb") as out:
            shutil.copyfileobj(packed, out)
        program.chmod(0o755)
    archive.unlink()


async def _get_rtk():
    build, sha256 = RTK_BUILDS["-".join(rea._platform())]
    archive, folder = HOME / "rtk.download", HOME / "bin"
    async with http_client(timeout=60, follow_redirects=True) as client:
        async for _ in rea._download(client, RTK + build, sha256, archive):
            pass
    folder.mkdir(exist_ok=True)
    if build.endswith(".zip"):
        with zipfile.ZipFile(archive) as z:
            z.extract("rtk.exe", folder)
    else:
        with tarfile.open(archive) as t:
            program = next(m for m in t if m.isfile() and Path(m.name).name == "rtk")
            (folder / "rtk").write_bytes(t.extractfile(program).read())
        (folder / "rtk").chmod(0o755)
    archive.unlink()


async def _install():
    """Fetches what is missing, one after another. One that fails does not stop the rest."""
    HOME.mkdir(parents=True, exist_ok=True)
    steps = [("Node.js", ("node", "npm"), _get_node),
             ("TypeScript, JavaScript and Bash", ("typescript-language-server", "bash-language-server"), _get_npm_packages),
             ("ShellCheck", ("shellcheck",), lambda: _get_pip_package("shellcheck")),
             ("C and C++", ("clangd",), lambda: _get_pip_package("clangd")),
             ("Rust", ("rust-analyzer",), _get_rust_analyzer),
             ("RTK, which saves tokens", ("rtk",), _get_rtk)]
    failed = []
    for label, programs, get in steps:
        if all(shutil.which(p) for p in programs):
            continue
        yield {"text": f"Installing {label}..."}
        try:
            if rea._platform() is None:
                raise RuntimeError("there is no build for this computer")
            await get()
        except Exception as e:
            failed.append(f"{label}: {str(e) or type(e).__name__}")
    _lsp_last_errors.clear()
    if failed:
        yield {"error": "Could not install " + "; ".join(failed)}
    else:
        yield {"text": "Everything is installed."}


@router.post("/api/lsp/install")
async def lsp_install():
    async def events():
        async with _installing:
            async for event in _install():
                yield event
    return rea._ndjson(events())


if __name__ == "__main__":  # the installers run this
    async def main():
        async for event in _install():
            print(event.get("text") or event["error"], flush=True)
    asyncio.run(main())
