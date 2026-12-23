"""The tools an agent can use."""
import asyncio
import difflib
import itertools
import json
import logging
import os
import re
import shutil
import sqlite3
import tempfile
import uuid
from fnmatch import fnmatch
from pathlib import Path

import agent
import code_runner
import core
import file_history
import files_api
import repo_map
import search_api
import skills
from http_util import http_client, PROBE_TIMEOUT
from procs import kill_tree, run_shell
from storage import read_document, write_document

logger = logging.getLogger(__name__)

# ── Tool definitions for function calling ──────────────────────────────────────

# grep_files skips these outright — reading them as text is useless (and for
# big ones, slow) even with errors="ignore".
BINARY_SUFFIXES = {
    ".png", ".jpg", ".jpeg", ".gif", ".bmp", ".webp", ".ico", ".svgz",
    ".pdf", ".zip", ".tar", ".gz", ".xz", ".bz2", ".7z", ".rar",
    ".exe", ".dll", ".so", ".dylib", ".bin", ".o", ".a", ".class",
    ".jar", ".apk", ".aab", ".wasm", ".pyc", ".pyo",
    ".mp3", ".mp4", ".wav", ".avi", ".mkv", ".mov", ".flac", ".ogg",
    ".woff", ".woff2", ".ttf", ".otf", ".eot", ".db", ".sqlite", ".sqlite3",
    ".iso", ".img", ".vdi", ".vmdk", ".qcow2", ".lock", ".DS_Store",
}

TOOLS = [
    {
        "type": "function",
        "function": {
            "name": "execute_code",
            "description": "Run a short script or program and return its output. SQL runs on a fresh in-memory SQLite database.",
            "parameters": {
                "type": "object",
                "properties": {
                    "language": {"type": "string", "enum": ["python", "javascript", "c", "cpp", "rust", "go", "csharp", "sql"]},
                    "code": {"type": "string", "description": "The code to execute"}
                },
                "required": ["language", "code"]
            }
        }
    },
    {
        "type": "function",
        "function": {
        "name": "web_search",
        "description": "Search the web. Returns snippets: if the exact fact is not in them, search again more precisely instead of answering from memory.",
            "parameters": {
                "type": "object",
                "properties": {
                    "query": {"type": "string", "description": "Search query"}
                },
                "required": ["query"]
            }
        }
    },
    {
        "type": "function",
        "function": {
            "name": "read_file",
            "description": "Read a file. Long files come in parts: pass start_line (and lines) to read on, or only the part you need.",
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {"type": "string", "description": "Relative file path within the user's home directory"},
                    "start_line": {"type": "integer", "description": "First line to read, from 1"},
                    "lines": {"type": "integer", "description": "How many lines to read"}
                },
                "required": ["path"]
            }
        }
    },
    {
        "type": "function",
        "function": {
            "name": "write_file",
            "description": "Create a file, or replace all of it.",
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {"type": "string", "description": "Relative file path within the user's home directory"},
                    "content": {"type": "string", "description": "File content to write"}
                },
                "required": ["path", "content"]
            }
        }
    },
    {
        "type": "function",
        "function": {
            "name": "list_files",
            "description": "List a folder.",
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {"type": "string", "description": "Relative directory path within the user's home directory (empty for the home directory root). Can also be an absolute path under a mounted drive (/media, /mnt, /run/media)."}
                },
                "required": []
            }
        }
    },
    {
        "type": "function",
        "function": {
            "name": "generate_image",
            "description": "Generate an image from a text description using a vision model",
            "parameters": {
                "type": "object",
                "properties": {
                    "prompt": {"type": "string", "description": "Description of the image to generate"}
                },
                "required": ["prompt"]
            }
        }
    },
    {
        "type": "function",
        "function": {
            "name": "search_files",
            "description": "Find files by name pattern (*.py, README*). Without a path: the whole home folder and all drives.",
            "parameters": {
                "type": "object",
                "properties": {
                    "pattern": {"type": "string", "description": "File name pattern with wildcards (e.g. *.md, README*, *.py)"},
                    "path": {"type": "string", "description": "Subdirectory to search in (empty to search everywhere: home + every mounted drive)"}
                },
                "required": ["pattern"]
            }
        }
    },
    {
        "type": "function",
        "function": {
            "name": "find_file",
            "description": "Find one file by its name anywhere in the home folder and on all drives.",
            "parameters": {
                "type": "object",
                "properties": {
                    "name": {"type": "string", "description": "Exact file name to find (e.g. README.md, package.json, config.js)"}
                },
                "required": ["name"]
            }
        }
    },
    {
        "type": "function",
        "function": {
            "name": "get_skill",
            "description": "Get the instructions of a saved skill by its exact name.",
            "parameters": {
                "type": "object",
                "properties": {
                    "name": {"type": "string", "description": "Exact skill name as listed in the system prompt's skill directory"}
                },
                "required": ["name"]
            }
        }
    },
    {
        "type": "function",
        "function": {
            "name": "semantic_search",
            "description": "Search the indexed files by meaning.",
            "parameters": {
                "type": "object",
                "properties": {
                    "query": {"type": "string", "description": "Natural-language description of what you're looking for"}
                },
                "required": ["query"]
            }
        }
    },
    {
        "type": "function",
        "function": {
            "name": "check_command",
            "description": "Check whether a program (dotnet, npm, docker...) is installed.",
            "parameters": {
                "type": "object",
                "properties": {
                    "command": {"type": "string", "description": "The command name to check, e.g. 'dotnet', 'npm', 'cargo'"}
                },
                "required": ["command"]
            }
        }
    },
    {
        "type": "function",
        "function": {
            "name": "run_command",
            "description": "Run a shell command and return its output and exit code. It runs for real, as the user. Start it with sudo only when it needs administrator rights: the user is then asked.",
            "parameters": {
                "type": "object",
                "properties": {
                    "command": {"type": "string", "description": "The full shell command to run, e.g. 'npm install' or 'pip install -r requirements.txt'"},
                    "path": {"type": "string", "description": "Working directory to run it in, relative to the user's home directory (optional, defaults to home)"}
                },
                "required": ["command"]
            }
        }
    },
    {
        "type": "function",
        "function": {
            "name": "edit_file",
            "description": "Replace an exact, unique old_string in a file with new_string; returns the diff. Include 2-3 lines around it. Use this, not write_file, for files that exist.",
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {"type": "string", "description": "Relative file path within the user's home directory"},
                    "old_string": {"type": "string", "description": "Exact text to find and replace. For a new file, pass the empty string."},
                    "new_string": {"type": "string", "description": "Replacement text."},
                    "replace_all": {"type": "boolean", "description": "Replace every occurrence instead of requiring a unique match (default false)."}
                },
                "required": ["path", "old_string", "new_string"]
            }
        }
    },
    {
        "type": "function",
        "function": {
            "name": "code_map",
            "description": "Overview of a code base: its most important files and what each defines, with line numbers. Start here in a project you do not know.",
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {"type": "string", "description": "The project's folder, relative to home"},
                    "focus": {"type": "string", "description": "Optional words about the task, e.g. 'login token', to bring related files to the top"}
                },
                "required": ["path"]
            }
        }
    },
    {
        "type": "function",
        "function": {
            "name": "grep_files",
            "description": "Search inside files for a regex; returns file:line. Without a path: the whole home folder and all drives.",
            "parameters": {
                "type": "object",
                "properties": {
                    "pattern": {"type": "string", "description": "Regular expression to search for in file contents (Python re syntax)"},
                    "path": {"type": "string", "description": "Subdirectory to search in, relative to home (optional — empty searches everywhere: home + every mounted drive)"},
                    "include": {"type": "string", "description": "Optional filename filter with wildcards, e.g. '*.py' or '*.ts'"},
                    "max_results": {"type": "integer", "description": "Max matching lines to return (default 50)"}
                },
                "required": ["pattern"]
            }
        }
    },
    {
        "type": "function",
        "function": {
            "name": "todo_write",
            "description": "Set the task list the user sees. Always send the whole list, with statuses pending, in_progress or completed.",
            "parameters": {
                "type": "object",
                "properties": {
                    "todos": {
                        "type": "array",
                        "items": {
                            "type": "object",
                            "properties": {
                                "content": {"type": "string", "description": "Short task description"},
                                "status": {"type": "string", "enum": ["pending", "in_progress", "completed"], "description": "Current status"}
                            },
                            "required": ["content", "status"]
                        }
                    }
                },
                "required": ["todos"]
            }
        }
    },
    {
        "type": "function",
        "function": {
            "name": "task",
            "description": "Give a self-contained job, such as reading many files, to a subagent with its own context; only its report comes back. Say which folder and what to report. agent = exact name of a specialist from the list.",
            "parameters": {
                "type": "object",
                "properties": {
                    "description": {"type": "string", "description": "Complete, self-contained description of the sub-task — the subagent sees ONLY this, with no other conversation context."},
                    "max_turns": {"type": "integer", "description": "Optional cap on the subagent's tool-use turns (default 12, max 20)"},
                    "agent": {"type": "string", "description": "Optional exact name of a specialist agent (from the system prompt's agent directory) whose persona/instructions should drive the subagent."}
                },
                "required": ["description"]
            }
        }
    }
]

async def _run_privileged_windows(cmd: str, cwd: Path, timeout: int) -> str:
    """Windows elevation is consent-based (UAC), not password-based — Windows
    renders that prompt on a secure desktop no process can read input from
    (by design, so nothing can script-feed it a credential), so unlike the
    POSIX path below there is no password to pipe in here. We can only launch
    the elevated process and wait for it; the human approves it (or, on a
    standard account, types an admin password) directly into Windows' own
    dialog, never into us. UNVERIFIED: written without a Windows machine to
    test against — confirm this actually works before relying on it."""
    out_path = Path(tempfile.gettempdir()) / f"llmcoder-elev-{uuid.uuid4().hex}.log"
    bat_path = Path(tempfile.gettempdir()) / f"llmcoder-elev-{uuid.uuid4().hex}.bat"
    bat_path.write_bytes(f'@echo off\r\nchcp 65001 >nul\r\ncd /d "{cwd}"\r\n({cmd}) > "{out_path}" 2>&1\r\n'.encode("utf-8"))
    ps_script = (
        f'try {{ Start-Process -FilePath "{bat_path}" -Verb RunAs -Wait -WindowStyle Hidden }} '
        f'catch {{ $_.Exception.Message | Out-File -FilePath "{out_path}" -Append -Encoding utf8 }}'
    )
    proc = await asyncio.create_subprocess_exec(
        "powershell", "-NoProfile", "-NonInteractive", "-Command", ps_script,
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT,
    )
    try:
        await asyncio.wait_for(proc.wait(), timeout=timeout)
    except asyncio.TimeoutError:
        proc.kill()
        return f"Elevated command timed out after {timeout}s and was killed: {cmd}"
    output = out_path.read_text(encoding="utf-8", errors="replace") if out_path.exists() else \
        "(no output captured — the user may have denied the UAC prompt)"
    for p in (bat_path, out_path):
        try:
            p.unlink()
        except OSError:
            pass
    if len(output) > 1600:
        output = "...[truncated]...\n" + output[-1600:]
    return f"$ (elevated) {cmd}\n{output or '(no output)'}"


_KILL_CMD_RE = re.compile(r'\b(?:kill|pkill|killall|fuser\s+-k|taskkill|stop-process|spps)\b', re.I)
_KILL_PYTHON_RE = re.compile(r'\b(?:pkill|killall|taskkill|stop-process|spps)\b[^|;&]*\b(?:python|uvicorn)', re.I)

def _would_kill_own_server(command: str) -> bool:
    """Guards against the agent "fixing" a port collision by killing whatever
    process holds the port — confirmed live: asked to run a React Native app
    (which defaults to port 8081, same as this app's own backend), the agent
    ran `lsof -i :8081`, found this app's own PID listening there, and ran
    `sudo kill -9 <pid>` on it — killing the very server it was running
    inside of, mid-task, with no result ever recorded. Refuse any kill-like
    command that names either our own PID or the port we always bind (8081 —
    see launch.sh / the coppermaker systemd unit) so this can't repeat itself,
    whether or not it goes through sudo."""
    if not _KILL_CMD_RE.search(command):
        return False
    if re.search(rf'(?<!\d){os.getpid()}(?!\d)', command):
        return True
    if re.search(r'\b8081\b', command):
        return True
    return bool(_KILL_PYTHON_RE.search(command))


async def _run_privileged_command(command: str, cwd: Path, password: str, timeout: int = 180) -> str:
    """Runs a `sudo ...` command the agent asked for. On Linux/macOS, uses a
    password the human just typed into a browser prompt (see PENDING_SUDO /
    /api/sudo) — piped straight to sudo's stdin and never touched by a return
    value, log line, or the conversation the model sees. On Windows there is
    no password to pipe (see _run_privileged_windows) — `password` is unused
    there."""
    cmd = re.sub(r'^\s*sudo\s+', '', command, count=1)

    if core.HOST_ENV["system"] == "Windows":
        return await _run_privileged_windows(cmd, cwd, timeout)

    proc = await asyncio.create_subprocess_exec(
        "sudo", "-S", "-p", "", "--", "bash", "-c", cmd,
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.STDOUT,
        cwd=str(cwd),
    )
    try:
        stdout, _ = await asyncio.wait_for(
            proc.communicate(input=(password + "\n").encode()), timeout=timeout
        )
    except asyncio.TimeoutError:
        proc.kill()
        return (f"Privileged command timed out after {timeout}s and was killed: {cmd}\n"
                f"Note: some daemons (rpm-ostree, apt, dnf) keep working in the background after "
                f"their client is killed — re-check real state before assuming this failed.")
    output = stdout.decode(errors="replace") if stdout else ""
    if "incorrect password" in output.lower() or proc.returncode == 1 and "sudo:" in output.lower():
        return f"sudo authentication failed (wrong password or access denied) for: {cmd}"
    if len(output) > 1600:
        output = "...[truncated]...\n" + output[-1600:]
    return f"$ sudo {cmd}\n(exit code {proc.returncode})\n{output or '(no output)'}"


READ_CHARS = 7000  # what fits into one tool result, see agent._clip_for_model


def _part_of_file(content: str, start: int | None, count: int | None) -> str:
    """The lines asked for, as many as fit, and how to read on."""
    all_lines = content.splitlines(keepends=True)
    first = max(1, int(start or 1))
    wanted = all_lines[first - 1:first - 1 + int(count)] if count else all_lines[first - 1:]
    text, taken = "", 0
    for line in wanted:
        if text and len(text) + len(line) > READ_CHARS:
            break
        text += line[:READ_CHARS]
        taken += 1
    last = first + taken - 1
    if taken == len(all_lines):
        return text
    if not taken:
        return f"The file has only {len(all_lines)} lines."
    more = f"; read on with start_line={last + 1}" if last < len(all_lines) else ""
    return f"[lines {first}-{last} of {len(all_lines)}{more}]\n{text}"


async def _shorter_output(command: str) -> str:
    """The same command through RTK (github.com/rtk-ai/rtk), which leaves out
    of its output what a model does not need. Unchanged if RTK is not installed
    or has nothing for it."""
    rtk = shutil.which("rtk")
    # RTK would run another Python's pytest, and shows files differently from what they are.
    if not rtk or re.search(r"\bpython|\bpytest|\bcat\b|\btype\b|\bhead\b|\btail\b|\brtk\b", command):
        return command
    try:
        proc = await asyncio.create_subprocess_exec(
            rtk, "rewrite", command, stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL)
        try:
            out, _ = await asyncio.wait_for(proc.communicate(), 5)
        finally:
            await kill_tree(proc)
    except (OSError, asyncio.TimeoutError):
        return command
    return out.decode(errors="replace").strip() or command


def _unified_diff(before: str, after: str, path: str) -> str:
    """Unified diff in a ```diff fence so the chat UI colors it red/green.
    Capped hard: a whole-file rewrite of a big file produces a wall of diff
    the model doesn't need verbatim in history (it has both versions
    conceptually already — the diff exists for the human watching)."""
    diff_lines = list(difflib.unified_diff(
        before.splitlines(keepends=True), after.splitlines(keepends=True),
        fromfile=f"a/{path}", tofile=f"b/{path}", n=3,
    ))
    if not diff_lines:
        return "(no textual change)"
    # Files without trailing newlines produce diff lines without them too,
    # which renders as "-old+new" run together — normalize every line to be
    # newline-terminated before joining.
    text = "".join(l if l.endswith("\n") else l + "\n" for l in diff_lines)
    if len(text) > 4000:
        text = text[:4000] + "\n...[diff truncated]"
    return f"```diff\n{text.strip()}\n```"


# Searches walk whole drives, so execute_tool runs these in a worker thread;
# on the event loop they would freeze every other request until done.

def _tool_search_files(args: dict) -> str:
    pattern = args.get("pattern", "*")
    base = Path(files_api.BASE_PROJECTS).resolve()
    roots = files_api._search_roots(args.get("path", ""), base)
    if not all(files_api._is_path_under_wide_roots(root) for root in roots):
        return "Error: Access denied"

    def matches():
        for root in roots:
            for entry in files_api._safe_rglob(root):
                rel = files_api._rel_display(entry, base)
                if (fnmatch(entry.name, pattern) or fnmatch(rel, pattern)) and entry.is_file():
                    st = files_api._safe_stat(entry)
                    yield f"{rel} ({st.st_size if st else 0} bytes)"

    results = list(itertools.islice(matches(), 50))
    return "Found files:\n" + "\n".join(results) if results else f"No files matching '{pattern}' found."


def _tool_find_file(args: dict) -> str:
    fname = args.get("name", "")
    base = Path(files_api.BASE_PROJECTS).resolve()
    found = (files_api._rel_display(entry, base) for root in files_api._wide_scan_roots() for entry in files_api._safe_rglob(root)
             if entry.name == fname and entry.is_file())
    results = list(itertools.islice(found, 20))
    return "Found:\n" + "\n".join(results) if results else f"File '{fname}' not found."


def _tool_grep_files(args: dict) -> str:
    pattern = args.get("pattern", "")
    try:
        rx = re.compile(pattern)
    except re.error as e:
        return f"Error: invalid regex: {e}"
    spath = args.get("path", "") or ""
    base = Path(files_api.BASE_PROJECTS).resolve()
    search_roots = files_api._search_roots(spath, base)
    for root in search_roots:
        if not files_api._is_path_under_wide_roots(root):
            return "Error: Access denied"
    if spath and not search_roots[0].exists():
        return f"Directory not found: {spath}"
    include = args.get("include", "") or None
    max_results = int(args.get("max_results", 50))
    junk = {"node_modules", ".git", ".venv", "venv", "__pycache__",
            ".cache", "dist", "build", "target", ".gradle", ".idea", ".vscode"}
    results = []
    for search_path in search_roots:
        for entry in files_api._safe_rglob(search_path):
            if not entry.is_file() or entry.suffix.lower() in BINARY_SUFFIXES:
                continue
            if junk.intersection(entry.relative_to(search_path).parts):
                continue
            if include and not fnmatch(entry.name, include):
                continue
            rel = files_api._rel_display(entry, base)
            try:
                if (st := files_api._safe_stat(entry)) and st.st_size > 2_000_000:
                    continue
                text = entry.read_text(encoding="utf-8", errors="ignore")
            except Exception:
                continue
            for lineno, line in enumerate(text.splitlines(), 1):
                if rx.search(line):
                    results.append(f"{rel}:{lineno}: {line.strip()[:240]}")
                    if len(results) >= max_results:
                        return (f"Found {len(results)} matching line(s) "
                                f"(hit the cap — narrow the pattern/path/include):\n" + "\n".join(results))
    if not results:
        return f"No matches for /{pattern}/ in {spath or 'the whole system'}"
    return f"Found {len(results)} matching line(s):\n" + "\n".join(results)


async def _save_agent_file(target: Path, text: str, newline: str, model: str) -> tuple[str, str]:
    """Write a file for the agent, remembering the old version for /undo.
    Returns the text as saved and a note about it for the model."""
    old = target.read_bytes() if target.is_file() else None
    note = ""
    write_document(target, text, newline)
    try:
        # humanizer_academic pass (see _humanize_text): prose files get
        # AI-writing patterns stripped. Saved first, so that a slow or failing
        # model cannot lose the text.
        if skills._humanize_enabled() and target.suffix.lower() in skills.PROSE_EXTS:
            humanized = await skills._humanize_text(model, text)
            if humanized != text:
                write_document(target, humanized, newline)
                text = humanized
                note = "\n\n[humanizer_academic skill applied before save — AI-writing patterns removed from the saved text]"
    finally:
        try:
            file_history.record(target, old)
        except (OSError, sqlite3.Error) as e:
            logger.warning("Undo will not cover %s: %s", target.name, e)
    return text, note


async def execute_tool(name: str, args: dict, model: str = "", allow_subagents: bool = True) -> str:
    try:
        if name == "execute_code":
            req = code_runner.ExecuteRequest(**args)
            # Unrestricted by design (see run_command — the agent has full
            # shell access on this machine anyway); the 30s timeout and
            # temp-dir cleanup stay: those are robustness, not restrictions.
            # _execute_code_stream handles compiled languages (C/C++/Rust/
            # C#/Go need a build step; SQL runs through a stdlib sqlite3
            # harness) the same way the streaming /api/execute endpoint does.
            output = ""
            async for kind, text in code_runner._execute_code_stream(req.language, req.code, timeout=30):
                if kind == "stdout":
                    output += text
                elif kind == "stderr":
                    output += "\n[STDERR]\n" + text
                elif kind == "error":
                    output += "\n[ERROR]\n" + text
            return output or "(no output)"

        elif name == "web_search":
            req = search_api.SearchRequest(**args)
            results, note = await search_api._web_search_with_fallback(req.query, req.max_results)
            if note == "RATE_LIMITED":
                return ("DuckDuckGo is temporarily rate-limited on this machine, and the Instant "
                        "Answer/Wikipedia fallbacks found nothing for this query either. Tell the "
                        "user to wait a minute and try again, rather than reporting this as 'no "
                        "results found'.")
            lines = [f"- [{r['title']}]({r['url']}): {r['snippet']}" for r in results]
            body = "\n".join(lines) if lines else "No results found."
            # Right here, not in the system prompt: at the moment the model
            # is about to answer, a 14B-scale model reliably follows a
            # same-context nudge far better than a buried instruction —
            # confirmed live, it answered stale facts from memory after a
            # single broad query even with re-search guidance up top.
            hint = ("[If the exact current fact you need (a count, date, or "
                    "version) is not stated in these snippets, run one more "
                    "web_search focused on the specific entity in the user's "
                    "question before answering from memory.]")
            return f"{body}\n\n[Note: {note}]\n\n{hint}" if note else f"{body}\n\n{hint}"

        elif name == "read_file":
            req = files_api.FileReadRequest(**args)
            base = Path(files_api.BASE_PROJECTS).resolve()
            target = files_api._resolve_in_base(req.path, base)
            if not files_api._is_path_under_wide_roots(target):
                return "Error: Access denied"
            if not target.is_file():
                return f"File not found: {req.path}"
            content = target.read_text(encoding="utf-8", errors="replace")
            return _part_of_file(content, args.get("start_line"), args.get("lines"))

        elif name == "write_file":
            req = files_api.FileWriteRequest(**args)
            base = Path(files_api.BASE_PROJECTS).resolve()
            target = files_api._resolve_in_base(req.path, base)
            if not files_api._is_path_under_wide_roots(target):
                return "Error: Access denied"
            target.parent.mkdir(parents=True, exist_ok=True)
            before, newline = (target.read_bytes().decode("utf-8", errors="replace"), "\n") \
                if target.is_file() else (None, "\n")
            if before is not None and before.count("\r\n") == before.count("\n") > 0:
                before, newline = before.replace("\r\n", "\n"), "\r\n"
            content, note = await _save_agent_file(target, req.content, newline, model)
            if before is None:
                return f"Created {req.path} ({len(content)} bytes){note}"
            return f"Wrote {req.path} ({len(content)} bytes)\n\n{_unified_diff(before, content, req.path)}{note}"

        elif name == "edit_file":
            req = files_api.FileEditRequest(**args)
            base = Path(files_api.BASE_PROJECTS).resolve()
            target = files_api._resolve_in_base(req.path, base)
            if not files_api._is_path_under_wide_roots(target):
                return "Error: Access denied"
            target.parent.mkdir(parents=True, exist_ok=True)
            if not target.is_file():
                if req.old_string:
                    return f"Error: {req.path} doesn't exist yet. To create it, call edit_file with old_string=\"\" and new_string set to the full file content."
                content, note = await _save_agent_file(target, req.new_string, "\n", model)
                return f"Created {req.path} ({len(content)} bytes){note}"
            try:
                before, newline = read_document(target)
            except ValueError as e:
                return f"Error: {e}"
            if newline == "\r\n":
                req.old_string = req.old_string.replace("\r\n", "\n")
                req.new_string = req.new_string.replace("\r\n", "\n")
            if req.old_string == "":
                return (f"Error: {req.path} already exists — pass the exact text to replace in old_string "
                        f"(prefer this over rewriting the whole file).")
            occurrences = before.count(req.old_string)
            if occurrences == 0:
                # Give the model a fighting chance to recover on the next
                # turn: show what IS around the closest match instead of a
                # bare "not found" (the usual cause is off-by-a-bit
                # whitespace/indentation, which difflib can point at).
                closest = difflib.get_close_matches(req.old_string, before.splitlines(), n=1, cutoff=0.6)
                hint = f"\nClosest similar line in the file:\n{closest[0]}" if closest else ""
                return (f"Error: old_string not found in {req.path}. It must match the file exactly, "
                        f"including whitespace and indentation. Read the file (or the relevant section) "
                        f"and copy the text precisely.{hint}")
            if occurrences > 1 and not req.replace_all:
                first_line = req.old_string.strip().splitlines()[0] if req.old_string.strip() else "(whitespace)"
                return (f"Error: old_string appears {occurrences} times in {req.path} — it must be unique "
                        f"so the edit is unambiguous. Include 2-3 surrounding lines of context to make it "
                        f"unique, or set replace_all=true if you really want all {occurrences} replaced. "
                        f"First line of the match: {first_line}")
            after = before.replace(req.old_string, req.new_string) if req.replace_all else \
                before.replace(req.old_string, req.new_string, 1)
            after, note = await _save_agent_file(target, after, newline, model)
            return f"Edited {req.path} ({occurrences if req.replace_all else 1} replacement(s))\n\n{_unified_diff(before, after, req.path)}{note}"

        elif name == "list_files":
            path = args.get("path", "")
            base = Path(files_api.BASE_PROJECTS).resolve()
            target = files_api._resolve_in_base(path, base)
            if not files_api._is_path_under_wide_roots(target):
                return "Error: Access denied"
            if not target.exists():
                return "Directory not found"
            items = []
            for entry in files_api._safe_iterdir(target):
                tag = "📁" if entry.is_dir() else "📄"
                st = files_api._safe_stat(entry) if entry.is_file() else None
                size = f" ({st.st_size} bytes)" if st else ""
                items.append(f"{tag} {entry.name}{size}")
            return "\n".join(items) if items else "(empty directory)"

        elif name == "generate_image":
            prompt = args.get("prompt", "")
            async with http_client(timeout=PROBE_TIMEOUT) as client:
                try:
                    r = await client.get(f"{core.OLLAMA}/api/tags")
                    # Same preference as /api/generate-image: generation-
                    # capable models first, vision-describers as fallback.
                    names = [m["name"] for m in r.json().get("models", [])]
                    gen = [x for x in names if any(k in x.lower() for k in
                            ["flux", "sdxl", "stable-diffusion", "stablediffusion", "imagine"])]
                    vision = [x for x in names if any(k in x.lower() for k in
                            ["llava", "minicpm", "moondream", "vision"])]
                    model = (gen or vision or [""])[0]
                except Exception:
                    model = ""
            if not model:
                return "No vision model available. Pull one (e.g. llava:7b) with: ollama pull llava:7b"
            async with http_client(timeout=120) as client:
                async with client.stream(
                    "POST", f"{core.OLLAMA}/api/generate",
                    json={"model": model, "prompt": f"Create an image of: {prompt}", "stream": False}
                ) as r:
                    data = await r.aread()
                    result = json.loads(data)
            return f"Image generated. Response: {result.get('response', 'done')[:500]}"

        elif name == "search_files":
            return await asyncio.to_thread(_tool_search_files, args)

        elif name == "find_file":
            return await asyncio.to_thread(_tool_find_file, args)

        elif name == "get_skill":
            skill_name = args.get("name", "").strip().lower()
            for s in core._load_json_list(core.SKILLS_FILE):
                if s.get("name", "").strip().lower() == skill_name:
                    return f"Skill '{s['name']}': {s.get('instructions', '')}"
            return f"No skill named '{args.get('name', '')}' found."

        elif name == "code_map":
            base = Path(files_api.BASE_PROJECTS).resolve()
            target = files_api._resolve_in_base(args.get("path", ""), base)
            if not files_api._is_path_under_wide_roots(target):
                return "Error: Access denied"
            if not target.is_dir():
                return f"Directory not found: {args.get('path', '')}"
            return await asyncio.to_thread(repo_map.code_map, target, str(args.get("focus") or ""))

        elif name == "grep_files":
            return await asyncio.to_thread(_tool_grep_files, args)

        elif name == "todo_write":
            todos = args.get("todos", [])
            if not isinstance(todos, list) or not todos:
                return "Error: todos must be a non-empty array of {content, status}."
            clean = []
            for t in todos:
                if isinstance(t, dict) and t.get("content"):
                    clean.append({
                        "content": str(t["content"])[:200],
                        "status": t.get("status", "pending"),
                    })
            if not clean:
                return "Error: no usable todo items in the list."
            done = sum(1 for t in clean if t["status"] == "completed")
            active = next((t["content"] for t in clean if t["status"] == "in_progress"), None)
            status_line = f"Task list updated: {done}/{len(clean)} done"
            if active:
                status_line += f" — currently: {active}"
            return status_line + ". Keep going."

        elif name == "task":
            if not model:
                return "Error: subagents need a model; run this from the Agent/Chat loop."
            if not allow_subagents:
                return ("Error: subagents cannot spawn further subagents (one level of delegation only). "
                        "Do the work yourself with your own tools instead.")
            description = str(args.get("description", "")).strip()
            if not description:
                return "Error: no task description given."
            # Optional specialist persona: the agent= param names an entry
            # in the library with kind="agent" (imported agent collections)
            # — its full instructions become the subagent's driving prompt.
            persona = ""
            agent_name = str(args.get("agent", "")).strip()
            if agent_name:
                lib = core._load_json_list(core.SKILLS_FILE)
                ag = next((s for s in lib if s.get("kind") == "agent"
                           and str(s.get("name", "")).lower() == agent_name.lower()), None)
                if not ag:
                    names = [s.get("name", "") for s in lib if s.get("kind") == "agent"]
                    return (f"Error: no agent named '{agent_name}'. "
                            f"Available agents: {', '.join(names[:40]) or '(none)'}")
                persona = str(ag.get("instructions", "")) + "\n\n---\n\n"
            try:
                max_turns = min(int(args.get("max_turns", 12)), 20)
            except (TypeError, ValueError):
                max_turns = 12
            # Fresh context, same tool loop, but no sudo (a password prompt
            # from a nested agent the user can't attribute to a step is a bad
            # experience) and a tighter turn budget. The subagent sees ONLY
            # the persona + description — that isolation is the entire point
            # (top agents call this "subagents": heavy reads happen in its
            # context and only the distilled findings come back).
            sub_conv = [{"role": "user", "content":
                persona + description + "\n\n(You are a subagent: no conversation history beyond this message. "
                "You cannot ask the user questions or use sudo — make reasonable autonomous decisions "
                "and return a complete, self-contained final report.)"}]
            report = ""
            async for ev in agent._agent_turns(
                model, sub_conv, max_turns=max_turns,
                allow_sudo=False, allow_subagents=False,
            ):
                if ev["type"] in ("done", "error"):
                    report = ev.get("content", "")
            if not report:
                return "Subagent finished without a final report."
            return agent._clip_for_model(report, limit=6000)

        elif name == "semantic_search":
            query = args.get("query", "")
            index = core._load_json_list(search_api.SEARCH_INDEX_FILE)
            if not index:
                return "No search index found. Ask the user to build one from the Search tab first."
            query_emb = (await search_api._embed_texts(search_api.DEFAULT_EMBED_MODEL, [query]))[0]
            scored = await asyncio.to_thread(search_api._rank_chunks, query_emb, index, 5)
            if not scored:
                return "No results."
            return "\n\n".join(f"{e['path']} (score {score:.2f}):\n{e['text'][:300]}" for score, e in scored)

        elif name == "check_command":
            cmd = args.get("command", "").strip()
            if not cmd or not re.match(r'^[a-zA-Z0-9_.+-]+$', cmd):
                return "Invalid command name."
            path = shutil.which(cmd)
            return f"'{cmd}' is installed at: {path}" if path else f"'{cmd}' is NOT installed / not found in PATH."

        elif name == "run_command":
            command = args.get("command", "").strip()
            if not command:
                return "Error: no command given"
            if _would_kill_own_server(command):
                return (
                    "Refused: this command would kill AI Copper Maker's own backend "
                    "process (this app always listens on port 8081) — that crashes the "
                    "app you're running inside of instead of fixing anything. If another "
                    "tool also wants port 8081, don't kill anything — just start it on a "
                    "different port instead, e.g. `npx expo start --port 8082` or "
                    "`--web-port 8082`."
                )
            base = Path(files_api.BASE_PROJECTS).resolve()
            cwd_arg = args.get("path", "") or ""
            target = files_api._resolve_in_base(cwd_arg, base)
            if not files_api._is_path_under_wide_roots(target):
                return "Error: Access denied"
            if not target.exists():
                target = base
            try:
                code, output = await run_shell(await _shorter_output(command), str(target), timeout=180)
                if code is None:
                    return (f"Command timed out after 180s and was killed: {command}\n"
                             f"For long-running processes, run them in the background (e.g. append `&`) "
                             f"or break the task into smaller steps.")
                # Keep only the tail — install/build logs are often long and the
                # actual error (what the agent needs to react to) is usually at
                # the end, not the start.
                if len(output) > 4000:
                    output = "...[truncated]...\n" + output[-4000:]
                return f"$ {command}\n(exit code {code})\n{output or '(no output)'}"
            except Exception as e:
                return f"Error running command: {e}"

        valid_names = ", ".join(t["function"]["name"] for t in TOOLS)
        return f"Unknown tool: '{name}'. This tool does not exist — do not invent tool names. The only real tools are: {valid_names}. Pick one of those, or if none fit, answer directly without a tool call."
    except Exception as e:
        return f"Tool error ({name}): {str(e)}"
