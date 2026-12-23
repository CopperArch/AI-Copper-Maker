"""Checks a generated project before it is run, and has the model repair what is broken."""
import ast
import asyncio
import json
import posixpath
import re
import shutil
import subprocess
import tempfile
from pathlib import Path

from fastapi import APIRouter
from fastapi.responses import StreamingResponse
from pydantic import BaseModel

import cloud
import core
import projects
import rea

router = APIRouter()

ROUNDS = 3
MOST_CODE = 36_000  # characters of code sent along with one repair request

_NODE_MODULES = set("assert async_hooks buffer child_process cluster console constants crypto dgram dns domain events fs http http2 https "
                    "inspector module net os path perf_hooks process punycode querystring readline repl stream string_decoder sys timers "
                    "tls trace_events tty url util v8 vm wasi worker_threads zlib electron".split())
_IMPORT = re.compile(r"""(?:\bfrom\s*|\bimport\s*\(?\s*|\brequire\s*\(\s*)(['"])([^'"\n]+)\1""")
_BESIDE = re.compile(r"""path\.join\(\s*__dirname\s*,\s*(['"])([^'"\n]+\.(?:js|html))\1\s*\)""")
_LINKED = re.compile(r"""<(?:script|link)\b[^>]*?\b(?:src|href)\s*=\s*(['"])([^'"]+\.(?:js|css|mjs))\1""", re.I)
_LEFT_OUT = re.compile(r"^[ \t]*(?://|#|/\*|<!--|\{/\*)[^\n]*?\b(?:rest of (?:the|your)|(?:existing|remaining|previous) code|your code (?:goes )?here|implementation (?:goes )?here|to be implemented)\b[^\n]*", re.I | re.M)
_SCRIPTS = (".js", ".mjs", ".cjs", ".jsx", ".ts", ".tsx")


class RepairRequest(BaseModel):
    model: str
    app_name: str
    content: str
    errors: list[str] = []  # what went wrong when the page was tried out


def read_files(content: str) -> tuple[dict[str, str], set[str]]:
    """The files in a model's answer, and which of them it did not finish."""
    files = {posixpath.normpath(name.strip().replace("\\", "/")): text.strip("\n") + "\n" for name, text in projects._parse_file_blocks(content)}
    unfinished = set()
    last = list(re.finditer(r"===\s*FILE:\s*(.+?)\s*===\n", content))[-1:]
    if last and not re.search(r"===\s*END FILE\s*===", content[last[0].end():]):
        name = posixpath.normpath(last[0].group(1).strip().replace("\\", "/"))
        files[name] = content[last[0].end():]
        unfinished.add(name)
    return {n: t for n, t in files.items() if not n.startswith(("/", "../")) and ":" not in n}, unfinished


def write_files(files: dict[str, str]) -> str:
    return "\n".join(f"=== FILE: {name} ===\n{text.rstrip()}\n=== END FILE ===\n" for name, text in files.items())


def _exists(files: dict, name: str) -> bool:
    return any(name + end in files for end in ("", *_SCRIPTS, ".json", *(f"/index{s}" for s in _SCRIPTS)))


def _references(files: dict[str, str]) -> list[tuple[str, str]]:
    """Files and packages that are used but not there."""
    problems = []
    try:
        package = json.loads(files["package.json"]) if "package.json" in files else None
        known = {n for part in ("dependencies", "devDependencies", "peerDependencies") for n in package.get(part) or {}} if package else set()
    except (ValueError, AttributeError, TypeError):
        package, known = None, set()  # reported as broken JSON
    if package and isinstance(main := package.get("main"), str) and "node_modules" not in main and "expo" not in main and not _exists(files, posixpath.normpath(main)):
        problems.append(("package.json", f'"main" is {main}, but there is no such file'))
    for name, text in files.items():
        folder = posixpath.dirname(name)
        used = set()
        if name.endswith(_SCRIPTS):
            used = {m[2] for m in _IMPORT.finditer(text)}
            used |= {"./" + m[2] for m in _BESIDE.finditer(text)}
        elif name.endswith((".html", ".htm")):
            used = {"./" + m[2].split("?")[0].lstrip("/") for m in _LINKED.finditer(text) if not re.match(r"(?:\w+:)?//|data:", m[2])}
        for target in sorted(used):
            if target.startswith("."):
                path = posixpath.normpath(posixpath.join(folder, target))
                if not _exists(files, path):
                    problems.append((name, f"uses {path}, but there is no such file"))
            elif package and name.endswith(_SCRIPTS) and not target.startswith(("node:", "@/", "~", "#")):
                wanted = "/".join(target.split("/")[:2 if target.startswith("@") else 1])
                if wanted not in known and wanted not in _NODE_MODULES and not (wanted.startswith("@expo/") and "expo" in known):
                    problems.append((name, f"uses the package {wanted}, which package.json does not list"))
    return problems


def _node() -> str | None:
    installed = shutil.which("node")
    own = rea._node()
    return installed or (str(own) if own.is_file() else None)


def _script_error(node: str, folder: Path, number: int, text: str) -> str:
    """What Node says about a script's syntax; "" when it is fine."""
    module = re.search(r"^\s*(?:import\b(?!\s*\()|export\b)", text, re.M)
    path = folder / f"{number}.{'mjs' if module else 'cjs'}"
    path.write_text(text, encoding="utf-8")
    try:
        done = subprocess.run([node, "--check", str(path)], capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=20)
    except (OSError, subprocess.TimeoutExpired):
        return ""
    found = re.search(r":(\d+)\n(.*)\n.*\n\n?(\w*Error: .*)", done.stderr)
    return f"line {found[1]}: {found[3]} ({found[2].strip()[:120]})" if done.returncode and found else ""


def _syntax(files: dict[str, str]) -> list[tuple[str, str]]:
    problems, scripts = [], []
    for name, text in files.items():
        try:
            if name.endswith(".json"):
                json.loads(text)
            elif name.endswith(".py"):
                ast.parse(text)
        except (ValueError, SyntaxError) as e:
            problems.append((name, f"is not valid: {e}"))
        # Node cannot read JSX or TypeScript
        if name.endswith((".js", ".mjs", ".cjs")) and not re.search(r"""['"]react(?:-native)?['"]""", text):
            scripts.append((name, text))
    node = _node() if scripts else None
    if node:
        with tempfile.TemporaryDirectory(prefix="copper_check_") as tmp:
            for number, (name, text) in enumerate(scripts):
                if error := _script_error(node, Path(tmp), number, text):
                    problems.append((name, error))
    return problems


def find_problems(files: dict[str, str], unfinished: set[str] = frozenset()) -> list[tuple[str, str]]:
    problems = [(name, "stops before its end") for name in sorted(unfinished)]
    problems += [(name, f"leaves code out: {m[0].strip()[:100]}") for name, text in files.items() if not name.endswith(".md") for m in _LEFT_OUT.finditer(text)]
    return problems + [p for p in _syntax(files) if p[0] not in unfinished] + _references(files)


def _repair_prompt(app_name: str, files: dict[str, str], problems: list[tuple[str, str]], errors: list[str]) -> str:
    broken = [name for name in files if any(name == p[0] for p in problems)]
    named = [name for name in files if any(name in e for e in errors)]
    # an error while running can come from any script
    order = dict.fromkeys(broken + named + ([n for n in files if n.endswith((*_SCRIPTS, ".html"))] if errors else ["package.json"]))
    shown, size = [], 0
    for name in order:
        if name in files and (not shown or size + len(files[name]) <= MOST_CODE):
            shown.append(f"=== FILE: {name} ===\n{files[name]}\n=== END FILE ===")
            size += len(files[name])
    listed = "\n".join([f"- {name}: {what}" for name, what in problems] + [f"- while running: {e}" for e in errors])
    return f"""The project "{app_name}" does not work yet. Problems found:
{listed}

All its files: {", ".join(files)}

The files concerned:
{chr(10).join(shown)}

Fix every problem. Write out in full each file that has to change, and any file that is missing, and no others.
Never shorten a file or leave a part out with a comment. Use this format for each:
=== FILE: path/to/filename.ext ===
[complete file content]
=== END FILE ==="""


async def _ask(model: str, prompt: str):
    """The model's answer in pieces, as events for the page."""
    messages = [{"role": "system", "content": core.UNCENSORED_SYSTEM}, {"role": "user", "content": prompt}]
    rest = b""

    async def lines():
        nonlocal rest
        async for chunk in cloud._stream_chat_ndjson(model, messages, timeout=600):
            *whole, rest = (rest + chunk).split(b"\n")
            for line in whole:
                yield line
        yield rest
    async for line in lines():
        if not line.strip():
            continue
        data = json.loads(line)
        if data.get("error"):
            yield {"type": "error", "text": data["error"]}
            return
        if text := (data.get("message") or {}).get("content"):
            yield {"type": "text", "text": text}
        if data.get("done"):
            yield {"type": "usage", "tokens": (data.get("prompt_eval_count") or 0) + (data.get("eval_count") or 0)}


def _merge(files: dict, unfinished: set, answer: str) -> tuple[dict, set, list[str]]:
    """Take over the repaired files, except those that came back worse."""
    new, cut = read_files(answer)
    merged, still, changed = dict(files), set(unfinished), []
    for name, text in new.items():
        worse = name in cut or len(_syntax({name: text})) > len(_syntax({name: files[name]}) if name in files else [])
        if worse or text == files.get(name):
            continue
        merged[name] = text
        still.discard(name)
        changed.append(name)
    return merged, still, changed


@router.post("/api/project/repair")
async def repair_project(req: RepairRequest):
    """Checks the files in a generated project and lets the model fix them, a few times at most.
    Ends with a `checked` event: the files, and the problems that are left."""
    async def stream():
        files, unfinished = read_files(req.content)
        errors, fixed = list(req.errors), []
        problems = await asyncio.to_thread(find_problems, files, unfinished) if files else []
        for _ in range(ROUNDS):
            if not problems and not errors:
                break
            yield {"type": "problems", "problems": [f"{name}: {what}" for name, what in problems] + errors}
            answer = ""
            async for event in _ask(req.model, _repair_prompt(req.app_name, files, problems, errors)):
                if event["type"] == "error":
                    yield event
                    break
                answer += event.get("text", "")
                yield event
            files, unfinished, changed = await asyncio.to_thread(_merge, files, unfinished, answer)
            if not changed:
                break
            fixed += changed
            errors = []  # only trying the page again can tell
            problems = await asyncio.to_thread(find_problems, files, unfinished)
        if not files:
            problems = [("The answer", "no files in it")]
        yield {"type": "checked", "content": write_files(files) if fixed else req.content, "files": files,
               "fixed": sorted(set(fixed)), "problems": [f"{name}: {what}" for name, what in problems] + errors}

    async def body():
        async for event in stream():
            yield json.dumps(event) + "\n"
    return StreamingResponse(body(), media_type="application/x-ndjson")
