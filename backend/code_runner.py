"""Runs code snippets in many languages."""
import asyncio
import functools
import json
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

from fastapi import APIRouter, HTTPException
from fastapi.responses import StreamingResponse
from pydantic import BaseModel

import core
from procs import spawn, stream_output

router = APIRouter()

class ExecuteRequest(BaseModel):
    language: str = "javascript"
    code: str


# ── Sandboxed Code Runner ──────────────────────────────────────────────────────

def _win_exec_args(args: list) -> list:
    """npm/npx/flutter/eas-cli all ship as a .cmd (or .bat) wrapper on Windows,
    never a real .exe — Windows' CreateProcess can't launch those directly
    (no shebang support, not a PE binary), so create_subprocess_exec raises
    "WinError 193: %1 is not a valid Win32 application" if you pass the bare
    name the way the Linux/macOS code path does. Routing through cmd.exe /c
    is the standard fix (same trick used for gradlew.bat). No-op elsewhere."""
    args = list(args)
    if core.HOST_ENV["system"] == "Windows" and args and args[0] in ("npm", "npx", "flutter"):
        return ["cmd", "/c"] + args
    return args


_PYTHON_CMD_CACHE = None

def _python_cmd() -> str:
    """The python.org Windows installer (and the Microsoft Store one) ships
    `python.exe`/`py.exe`, never `python3.exe` — a bare 'python3' hardcode
    that works on every Linux/macOS box fails outright on Windows even when
    Python is installed. Prefer python3 where it exists (keeps python2
    ambiguity off the table on Linux/macOS), else fall back to python."""
    global _PYTHON_CMD_CACHE
    if _PYTHON_CMD_CACHE is None:
        if core.HOST_ENV["system"] == "Windows":
            # Without a real install, `python` and `python3` still resolve on
            # Windows — to Microsoft Store placeholders that run nothing. The
            # Python running this app is always a working one.
            _PYTHON_CMD_CACHE = sys.executable
        else:
            _PYTHON_CMD_CACHE = "python3" if shutil.which("python3") else "python"
    return _PYTHON_CMD_CACHE

@router.get("/api/runtimes")
def check_runtimes():
    available = []
    for cmds, label in [
        (["node", "--version"], "node"),
        (["python3", "--version"], "python3"),
        ([ "python", "--version"], "python"),
        (["gcc", "--version"], "gcc"),
        (["g++", "--version"], "g++"),
        (["rustc", "--version"], "rustc"),
        (["go", "version"], "go"),
        (["dotnet", "--version"], "dotnet"),
    ]:
        try:
            r = subprocess.run(cmds, capture_output=True, text=True, timeout=5)
            if r.returncode == 0:
                available.append({"name": label, "version": r.stdout.strip()})
        except (OSError, subprocess.TimeoutExpired):
            pass
    return {"runtimes": available}


# A minimal SDK-style .csproj so `dotnet run --project <tmp>` builds+runs a
# single Program.cs with no other setup — dotnet has no bare "run one file"
# mode the way node/python do, so this is the smallest project that gets us
# the same one-shot experience for C#.
_CSPROJ_TEMPLATE = """<Project Sdk="Microsoft.NET.Sdk">
  <PropertyGroup>
    <OutputType>Exe</OutputType>
    <TargetFramework>{framework}</TargetFramework>
    <RollForward>Major</RollForward>
    <ImplicitUsings>enable</ImplicitUsings>
    <Nullable>enable</Nullable>
    <InvariantGlobalization>true</InvariantGlobalization>
  </PropertyGroup>
</Project>
"""

# Runs arbitrary SQL against a scratch in-memory SQLite database and prints
# SELECT results as tab-separated rows — sqlite3 ships in the Python stdlib,
# so "run some SQL" works with no extra system package regardless of platform.
# sqlite3.complete_statement() (the same statement-splitting logic sqlite3's
# own CLI uses) finds statement boundaries so multi-statement scripts with
# semicolons inside string literals still split correctly.
_SQL_HARNESS = """import sqlite3, sys
sql = open(sys.argv[1], encoding="utf-8").read()
conn = sqlite3.connect(":memory:")
cur = conn.cursor()
buf = ""
had_error = False
for line in sql.splitlines(keepends=True):
    buf += line
    if not sqlite3.complete_statement(buf):
        continue
    stmt, buf = buf.strip(), ""
    if not stmt:
        continue
    try:
        cur.execute(stmt)
        if cur.description:
            cols = [d[0] for d in cur.description]
            print("\\t".join(cols))
            for row in cur.fetchall():
                print("\\t".join("" if v is None else str(v) for v in row))
        else:
            print(f"OK ({cur.rowcount} row(s) affected)" if cur.rowcount != -1 else "OK")
    except sqlite3.Error as e:
        print(f"SQL error: {e}", file=sys.stderr)
        had_error = True
conn.commit()
sys.exit(1 if had_error else 0)
"""


@functools.lru_cache(maxsize=1)
def _dotnet_framework() -> str:
    """Target the installed SDK's own version: any other one has to be
    downloaded first, or fails to start."""
    try:
        r = subprocess.run(["dotnet", "--version"], capture_output=True, text=True, timeout=20)
        major = r.stdout.strip().split(".")[0]
        if major.isdigit():
            return f"net{major}.0"
    except (OSError, subprocess.TimeoutExpired):
        pass
    return "net8.0"


def _lang_plan(language: str, tmp: str) -> dict | None:
    """Maps a Code Runner / execute_code language to a concrete build+run
    plan: the source filename to write `code` into, an optional compile argv
    (None for languages that need no separate build step), the argv that
    actually runs the program, and any extra scaffold files it needs
    alongside the source (e.g. C#'s .csproj). Shared by the streaming
    /api/execute endpoint and the agent's execute_code tool so compiled-
    language handling only has to be right in one place. Returns None for an
    unrecognized language."""
    bin_path = os.path.join(tmp, "prog.exe" if core.HOST_ENV["system"] == "Windows" else "prog")
    if language == "javascript":
        f = os.path.join(tmp, "code.js")
        return {"file": f, "compile": None, "run": ["node", f]}
    if language == "python":
        f = os.path.join(tmp, "code.py")
        return {"file": f, "compile": None, "run": [_python_cmd(), f]}
    if language == "c":
        f = os.path.join(tmp, "code.c")
        return {"file": f, "compile": ["gcc", f, "-O2", "-o", bin_path, "-lm"], "run": [bin_path]}
    if language == "cpp":
        f = os.path.join(tmp, "code.cpp")
        return {"file": f, "compile": ["g++", f, "-O2", "-std=c++17", "-o", bin_path], "run": [bin_path]}
    if language == "rust":
        f = os.path.join(tmp, "code.rs")
        return {"file": f, "compile": ["rustc", "-O", f, "-o", bin_path], "run": [bin_path]}
    if language == "go":
        f = os.path.join(tmp, "code.go")
        return {"file": f, "compile": ["go", "build", "-o", bin_path, f], "run": [bin_path]}
    if language == "csharp":
        f = os.path.join(tmp, "Program.cs")
        return {
            "file": f,
            "compile": ["dotnet", "build", os.path.join(tmp, "code.csproj"), "-o", os.path.join(tmp, "out"),
                        "--nologo", "-v", "quiet", "-clp:ErrorsOnly"],
            "run": ["dotnet", os.path.join(tmp, "out", "code.dll")],
            "extra_files": {os.path.join(tmp, "code.csproj"):
                            _CSPROJ_TEMPLATE.format(framework=_dotnet_framework())},
        }
    if language == "sql":
        f = os.path.join(tmp, "code.sql")
        harness = os.path.join(tmp, "_sql_harness.py")
        return {
            "file": f, "compile": None, "run": [_python_cmd(), harness, f],
            "extra_files": {harness: _SQL_HARNESS},
        }
    return None


async def _execute_code_stream(language: str, code: str, timeout: int = 30):
    """Writes `code` per _lang_plan, compiles it if the language needs a
    build step, then runs it — yielding (kind, text) tuples ("stdout",
    "stderr", or "error") as output arrives, always ending with exactly one
    ("exit", returncode). A missing compiler/runtime ends the same way the
    old single-command version did: one "error" event naming the missing
    command, then an exit."""
    tmp = tempfile.mkdtemp(prefix="llm-coder-")
    try:
        plan = await asyncio.to_thread(_lang_plan, language, tmp)
        if plan is None:
            yield ("error", f"Unsupported language: {language}\n")
            yield ("exit", 1)
            return

        for path, content in {plan["file"]: code, **plan.get("extra_files", {})}.items():
            Path(path).write_text(content, encoding="utf-8", newline="\n")

        # Compilers get longer than programs do: the first Go or C# build on
        # a machine also builds their caches.
        steps = [(plan["run"], timeout, "Execution")]
        if plan.get("compile"):
            steps.insert(0, (plan["compile"], max(timeout, 120), "Compilation"))
        for argv, limit, step in steps:
            command = shutil.which(argv[0])
            if command is None:
                yield ("error", f"Runtime '{argv[0]}' not found on this system\n")
                yield ("exit", 1)
                return
            proc = await spawn(command, *argv[1:], stdin=asyncio.subprocess.DEVNULL,
                               stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
                               cwd=tmp, env=_code_env())
            try:
                async for item in stream_output(proc, limit):
                    yield item
            except asyncio.TimeoutError:
                yield ("error", f"{step} timed out ({limit}s)\n")
                yield ("exit", 1)
                return
            if proc.returncode != 0:
                break
        yield ("exit", proc.returncode)
    except Exception as e:
        yield ("error", f"{e}\n")
        yield ("exit", 1)
    finally:
        await asyncio.to_thread(shutil.rmtree, tmp, ignore_errors=True)


def _code_env() -> dict:
    """The environment for code written by a model: what programs need to
    start, and none of the API keys this process may hold."""
    keep = ("PATH", "HOME", "LANG", "LC_ALL", "JAVA_HOME", "GOPATH", "GOCACHE", "DOTNET_ROOT",
            "SYSTEMROOT", "SYSTEMDRIVE", "WINDIR", "COMSPEC", "PATHEXT", "TEMP", "TMP", "USERPROFILE",
            "APPDATA", "LOCALAPPDATA", "PROGRAMDATA", "PROGRAMFILES", "PROGRAMFILES(X86)",
            "NUMBER_OF_PROCESSORS", "PROCESSOR_ARCHITECTURE")
    env = {k: v for k, v in os.environ.items() if k.upper() in keep}
    env.setdefault("PATH", "/usr/local/bin:/usr/bin:/bin")
    env.setdefault("HOME", str(Path.home()))
    return {**env, "TMPDIR": tempfile.gettempdir(), "PYTHONUTF8": "1", "DOTNET_NOLOGO": "1",
            "DOTNET_CLI_TELEMETRY_OPTOUT": "1"}

@router.post("/api/execute")
async def execute_code(req: ExecuteRequest):
    code = req.code.strip()
    if not code:
        raise HTTPException(422, "No code provided")

    async def stream():
        async for kind, text in _execute_code_stream(req.language, code, timeout=30):
            if kind == "exit":
                yield json.dumps({"type": "exit", "code": text}) + "\n"
            else:
                yield json.dumps({"type": kind, "text": text}) + "\n"

    return StreamingResponse(stream(), media_type="application/x-ndjson")
