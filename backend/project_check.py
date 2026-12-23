"""Checks a generated project before it is run, and has the model repair what is broken."""
import ast
import asyncio
import json
import posixpath
import re
import shutil
import subprocess
import tempfile
import textwrap
from pathlib import Path

from fastapi import APIRouter
from fastapi.responses import StreamingResponse
from pydantic import BaseModel

import cloud
import core
import projects
import rea

router = APIRouter()

PATIENCE = 3  # rounds of repairs in a row that may solve nothing before giving up
MOST_CODE = 36_000  # characters of code sent along with one repair request
LONG_FILE = 6_000  # characters from which only the changed lines are asked for

_NODE_MODULES = set("assert async_hooks buffer child_process cluster console constants crypto dgram dns domain events fs http http2 https "
                    "inspector module net os path perf_hooks process punycode querystring readline repl stream string_decoder sys timers "
                    "tls trace_events tty url util v8 vm wasi worker_threads zlib electron".split())
_IMPORT = re.compile(r"""(?:\bfrom\s*|\bimport\s*\(?\s*|\brequire\s*\(\s*)(['"])([^'"\n]+)\1""")
_BESIDE = re.compile(r"""path\.join\(\s*__dirname\s*,\s*(['"])([^'"\n]+\.(?:js|html))\1\s*\)""")
_LINKED = re.compile(r"""<(?:script|link)\b[^>]*?\b(?:src|href)\s*=\s*(['"])([^'"]+\.(?:js|css|mjs))\1""", re.I)
_LEFT_OUT = re.compile(r"^[ \t]*(?://|#|/\*|<!--|\{/\*)[^\n]*?\b(?:rest of (?:the|your)|(?:existing|remaining|previous) code|your code (?:goes )?here|implementation (?:goes )?here|to be implemented|add (?:any|your|more)\b[^\n]* here)\b[^\n]*", re.I | re.M)
_SCRIPTS = (".js", ".mjs", ".cjs", ".jsx", ".ts", ".tsx")


# What every game is asked to have, and how its code shows it.
_GAME_NEEDS = {
    "keyboard control": r"keydown", "a loop with requestAnimationFrame": r"requestAnimationFrame",
    "a score": r"score", "a pause key": r"paus", "a title screen and a game over screen": r"(?s)(?=.*(?:title|menu|start))(?=.*(?:game.?over|winner|wins?\b))",
    "sound made with Web Audio": r"AudioContext", "a high score kept in localStorage": r"localStorage", "gamepad control": r"getGamepads",
}


class RepairRequest(BaseModel):
    model: str
    platform: str = ""
    app_name: str
    content: str
    game_rules: str = ""
    errors: list[str] = []  # what went wrong when the page was tried out


def _is_path(name: str) -> bool:
    """Whether a model meant this as a file: headings end up here as well."""
    return not name.startswith(("/", "../", "#")) and not re.search(r"[:`*<>|?\"]", name) and (
        "." in posixpath.basename(name) or posixpath.basename(name) in ("Dockerfile", "LICENSE", "Makefile", "Procfile"))


def read_files(content: str) -> tuple[dict[str, str], set[str]]:
    """The files in a model's answer, and which of them it did not finish."""
    files = {posixpath.normpath(name.strip().replace("\\", "/")): text.strip("\n") + "\n" for name, text in projects._parse_file_blocks(content)}
    unfinished = set()
    last = list(re.finditer(r"===\s*FILE:\s*(.+?)\s*===\n", content))[-1:]
    if last and not re.search(r"===\s*END FILE\s*===", content[last[0].end():]):
        name = posixpath.normpath(last[0].group(1).strip().replace("\\", "/"))
        files[name] = content[last[0].end():]
        unfinished.add(name)
    return {n: t for n, t in files.items() if _is_path(n)}, unfinished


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


def _page_scripts(files: dict[str, str]) -> list[str]:
    """Scripts that index.html loads the plain way, in which modules do not work."""
    tags = re.findall(r"<script\b([^>]*)>", files.get("index.html", ""), re.I)
    links = [re.search(r"""\bsrc\s*=\s*['"]([^'"]+)""", tag) for tag in tags if "module" not in tag]
    return [name for link in links if link and (name := posixpath.normpath(link[1])) in files]


def tidy(files: dict[str, str]) -> list[str]:
    """Puts right what is certain, without asking the model. Returns the files changed."""
    before = dict(files)
    main = re.search(r'"main"\s*:\s*"(?:\./)?([^"]+)"', files.get("package.json", ""))
    if main and "electron" in files["package.json"] and "index.html" in files and "require(" in files.get(main[1], ""):
        # Electron's own start script is not for the page
        files["index.html"] = re.sub(rf"""[ \t]*<script\b[^>]*\bsrc\s*=\s*['"](?:\./)?{re.escape(main[1])}['"][^>]*>\s*</script>\n?""", "", files["index.html"], flags=re.I)
    if main and "preload.js" not in files and re.search(r"""['"](?:\./)?preload\.js['"]""", files.get(main[1], "")):
        files["preload.js"] = "// The page needs nothing from Electron.\n"
    if "nodeIntegration: true" not in "".join(files.values()):
        for name in _page_scripts(files):
            files[name] = re.sub(r"^(?:module\.exports\s*=\s*(?:\w+|\{[\w\s,]*\})|export\s+default\s+\w+|export\s*\{[\w\s,]*\})\s*;?[ \t]*\n?", "", files[name], flags=re.M)
            files[name] = re.sub(r"^export\s+(?=(?:const|let|var|function|class|async)\b)", "", files[name], flags=re.M)
    _separate(files)
    return [name for name in files if files[name] != before.get(name)]


def _main_script(files: dict[str, str]) -> str:
    """The file with the game in it, which some models write into the page itself."""
    scripts = _page_scripts(files) or [n for n in files if n.endswith(_SCRIPTS)] or list(files)
    page = ["index.html"] if "index.html" in files else []
    return max(scripts + page, key=lambda n: (bool(re.search(r"requestAnimationFrame|getContext", files[n])), n in scripts, len(files[n])))


def _missing_pictures(files: dict[str, str]) -> list[tuple[str, str]]:
    """Pictures the game draws though nobody made them: the browser then draws nothing and says nothing."""
    problems = []
    for name in {*_page_scripts(files), "index.html"} & set(files):
        code = files[name]
        if "drawImage" not in code or "new Image" not in code or re.search(r"\.complete\b|naturalWidth|onerror", code):
            continue
        gone = sorted({f for f in re.findall(r"""['"`]([^'"`\n:]+\.(?:png|jpe?g|gif|webp|svg))['"`]""", code) if posixpath.normpath(f) not in files})
        if gone or not re.search(r"\.src\s*=", code):
            problems.append((name, f"draws pictures that do not exist ({', '.join(gone[:6]) or 'new Image() without a src'}), so nothing shows: "
                             "take out every Image and drawImage, and draw each thing with functions of its own that use fillRect, arc, paths and colours"))
    return problems


def _missing_in_game(files: dict[str, str]) -> list[str]:
    code = "\n".join(files[name] for name in [*_page_scripts(files), "index.html"] if name in files)
    code = re.sub(r"^\s*//.*$", "", code, flags=re.M)
    return [what for what, sign in _GAME_NEEDS.items() if not re.search(sign, code, re.I)]


def _separate(files: dict[str, str]) -> None:
    """Renames what two scripts of the page both declare in the second one, which
    would not run at all otherwise. Models asked to do it send the same code back."""
    seen = {}

    def own_names(name: str, code: str) -> str:
        for kind, what in re.findall(r"^(const|let|class|var|(?:async )?function)\s+([\w$]+)", textwrap.dedent(code), re.M):
            other, before = seen.setdefault(what, (name, kind))
            if other != name and {kind, before} & {"const", "let", "class"}:
                number = next(n for n in range(2, 99) if f"{what}{n}" not in code and f"{what}{n}" not in seen)
                # neither a property, a key nor text
                code = re.sub(rf"""(?:(?<=\.\.\.)|(?<![\w$.'"`-])){re.escape(what)}(?![\w$'"`-]|\s*:)""", f"{what}{number}", code)
                seen[f"{what}{number}"] = (name, kind)
        return code

    def script(tag: re.Match) -> str:
        link = re.search(r"""\bsrc\s*=\s*['"]([^'"]+)""", tag[1])
        if "module" in tag[1]:
            return tag[0]
        if not link:
            return f"<script{tag[1]}>{own_names(f'index.html {tag.start()}', tag[2])}</script>"
        name = posixpath.normpath(link[1])
        if name in files:
            files[name] = own_names(name, files[name])
        return tag[0]
    if "index.html" in files:
        files["index.html"] = re.sub(r"<script\b([^>]*)>(.*?)</script>", script, files["index.html"], flags=re.I | re.S)


def _pattern(phrase: str) -> re.Pattern:
    """Finds a name however it is written: "Pac Man", pac-man, PacMan. A single
    word can be an ordinary one, so there only the capitalised form counts."""
    words = re.findall(r"[^\W\d_]+|\d+", phrase)
    if len(words) < 2:
        return re.compile(re.escape(phrase.strip().capitalize()))
    return re.compile(r"[\s_-]*".join(map(re.escape, words)), re.I)


def _title(files: dict[str, str]) -> str:
    found = re.search(r"<title>\s*(.*?)\s*</title>", files.get("index.html", ""), re.I | re.S)
    return found[1] if found else ""


def _borrowed(title: str, app_name: str, rules: str) -> list[str]:
    """The names in a title that belong to the game it was made after."""
    words = re.findall(r"[\w'’]+", title)
    pairs = [f"{a} {b}" for a, b in zip(words, words[1:]) if a[0].isupper() and b[0].isupper() and re.search(rf"\b{re.escape(a)} {re.escape(b)}\b", rules)]
    return ([title] if pairs or _pattern(app_name).search(title) else []) + pairs


def rename_game(files: dict[str, str], names: list[str], title: str) -> None:
    words = re.findall(r"\w+", title)

    def new(found: re.Match) -> str:
        old = found[0]
        if re.search(r"\s", old):
            return title.upper() if old.isupper() else title
        for mark in "-_":
            if mark in old:
                return mark.join(words).lower()
        joined = "".join(w[0].upper() + w[1:] for w in words)
        return joined if old[0].isupper() else joined[0].lower() + joined[1:]
    for old in sorted(names, key=len, reverse=True):
        for name in files:
            files[name] = _pattern(old).sub(new, files[name])


def _game_problems(files: dict[str, str]) -> list[tuple[str, str]]:
    scripts = _page_scripts(files)
    if not scripts:
        return []
    problems = [(name, "is loaded in a plain <script> tag, where require and import do not work") for name in scripts
                if re.search(r"^\s*import\b(?!\s*\()|\brequire\s*\(", files[name], re.M)]
    problems += _missing_pictures(files)
    missing = _missing_in_game(files)
    return problems + ([(_main_script(files), "the game still has to get " + ", ".join(missing))] if missing else [])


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


def find_problems(files: dict[str, str], unfinished: set[str] = frozenset(), platform: str = "") -> list[tuple[str, str]]:
    problems = [(name, "stops before its end") for name in sorted(unfinished)]
    problems += [(name, f"leaves code out: {m[0].strip()[:100]}") for name, text in files.items() if not name.endswith((".md", "preload.js")) for m in _LEFT_OUT.finditer(text)]
    return problems + [p for p in _syntax(files) if p[0] not in unfinished] + _references(files) \
        + (_game_problems(files) if platform == "game" else [])


def _target(files: dict[str, str], name: str, what: str) -> str:
    """The file to write in order to solve a problem."""
    if missing := re.match(r"uses (\S+), but there is no such file", what):
        path = missing[1]
        return path if posixpath.splitext(path)[1] else path + posixpath.splitext(name)[1]
    return "package.json" if "which package.json does not list" in what else name


def _repair_prompt(app_name: str, files: dict[str, str], target: str, problems: list[str], rules: str, changes: bool = False) -> str:
    """Asks for one file, or for the changes to it. Small models lose the thread, and the format, when they have to write several.
    What stays the same comes first, so that a local model need not read it again for the next file."""
    shown, size = [], 0
    for name in sorted(files, key=lambda n: (n != target, n.endswith(".md"), len(files[n]))):
        if name == target or size + len(files[name]) <= MOST_CODE:
            shown.append(name)
            size += len(files[name])
    code = "\n\n".join(f"{name}:\n```\n{files[name].rstrip()}\n```" for name in files if name in shown)
    wanted = f"""Write {target} from its first line to its last, with all of that solved and everything that works kept. It has to work together with the other files as they are.
Answer with one code block that holds {target}, and nothing else: no explanation and no other files."""
    if changes:
        wanted = f"""Change as few lines as you can: often one or two are enough. Do not repeat code that stays the same.
Answer only with the changes to {target}, each one in this form, and nothing else:
<<<<<<< SEARCH
one to five lines of {target}, copied exactly, that occur only once in it
=======
the lines to put in their place
>>>>>>> REPLACE"""
    return f"""These are the files of the project "{app_name}":

{code}
{rules}
{target} has to be {"changed" if changes else "written again" if target in files else "added"}, because:
{chr(10).join("- " + p for p in problems)}

{wanted}"""


def _changed(answer: str, old: str) -> str | None:
    """The file with the changes in the answer made; None when one of them does not fit."""
    changes = re.findall(r"^<{5,} ?SEARCH[^\n]*\n(.*?)^={5,}[ \t]*\n(.*?)^>{5,} ?REPLACE", answer, re.S | re.M)
    for search, new in changes:
        # Models get the spaces around lines wrong
        lines = [r"[ \t]*" + re.escape(line.strip()) + r"[ \t]*" for line in search.strip("\n").split("\n")]
        found = list(re.finditer("^" + r"\n".join(lines) + "$", old, re.M)) if search.strip() else []
        if len(found) != 1:
            return None
        old = old[:found[0].start()] + new.rstrip("\n") + old[found[0].end():]
    return old if changes else None


def _one_file(answer: str, target: str) -> str | None:
    """The file in the answer; None when it is cut off or not there."""
    marked, unfinished = read_files(answer)
    if target in marked and not unfinished:
        return marked[target]
    blocks = re.findall(r"^(`{3,})[^\n`]*\n(.*?)^\1[ \t]*$", answer, re.S | re.M)
    return max((text for _, text in blocks), key=len, default=None)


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


def _better(files: dict[str, str], name: str, text: str | None) -> bool:
    """Whether to take over a repaired file. One much shorter is an excerpt,
    unless it gives a game more of what it needs."""
    if not text or not text.strip() or text == files.get(name):
        return False
    old = files.get(name, "")
    whole = len(text) > len(old) / 2 or len(old) < 1000 or len(_missing_in_game({**files, name: text})) < len(_missing_in_game(files))
    return whole and len(_syntax({name: text})) <= (len(_syntax({name: old})) if old else 0)


@router.post("/api/project/repair")
async def repair_project(req: RepairRequest):
    """Checks the files in a generated project and lets the model fix them, for as long as that helps.
    Ends with a `checked` event: the files, and the problems that are left."""
    async def stream():
        files, unfinished = read_files(req.content)
        fixed = set(tidy(files))
        errors, failure = list(req.errors), []
        rules = f"\nAbout the genre:\n{req.game_rules}\n" if req.game_rules else ""

        if req.platform == "game" and files:
            names = _borrowed(_title(files), req.app_name, req.game_rules)
            # "GTA 6" can only mean the game; "snake" is also just a snake
            if len(re.findall(r"[^\W\d_]+|\d+", req.app_name)) > 1 and any(_pattern(req.app_name).search(text) for text in files.values()):
                names.append(req.app_name)
            title = ""
            for _ in range(3 if names else 0):
                yield {"type": "file", "name": "the title"}
                answer = ""
                async for event in _ask(req.model, f"Invent a title of two words for an original game in the genre of {req.app_name}. It must not be or contain "
                                        f"a title, place or character of an existing game, so not {' or '.join(names)}. Answer with the title only."):
                    answer += event.get("text", "") if event["type"] == "text" else ""
                    if event["type"] == "usage":
                        yield event
                title = re.sub(r"[^\w ]", "", (answer.strip().splitlines() or [""])[-1]).strip()
                if re.fullmatch(r"[^\W\d]\w*( \w+){1,3}", title) and not _borrowed(title, req.app_name, req.game_rules):
                    before = dict(files)
                    rename_game(files, names, title)
                    fixed |= {name for name in files if files[name] != before[name]}
                    yield {"type": "saved", "content": write_files(files)}
                    break

        async def check():
            found = await asyncio.to_thread(find_problems, files, unfinished, req.platform) if files else []
            if req.platform == "game" and (names := _borrowed(_title(files), req.app_name, req.game_rules)):
                found.append(("index.html", f"is still called {names[0]}, a name from another game: give it a title of its own"))
            return found
        problems = await check()
        fewest, in_vain = len(problems) + len(errors), 0
        while in_vain < PATIENCE:
            work: dict[str, list[str]] = {}
            for name, what in problems:
                work.setdefault(_target(files, name, what), []).append(f"{name} {what}")
            for error in errors if files else []:
                named = next((n for n in files if n in error), None) or _main_script(files)
                work.setdefault(named, []).append(f"while running: {error}")
            if not work:
                break
            yield {"type": "problems", "problems": [f"{name}: {what}" for name, what in problems] + errors}
            changed = False
            for target, reasons in work.items():
                if failure:
                    break
                answer = ""
                yield {"type": "file", "name": target}
                # the whole file after all, when changes did not help
                changes = len(files.get(target, "")) > LONG_FILE and target not in unfinished and in_vain < PATIENCE - 1
                async for event in _ask(req.model, _repair_prompt(req.app_name, files, target, reasons, rules, changes)):
                    if event["type"] == "error":
                        failure = [("The model", event["text"])]
                        break
                    yield event
                    answer += event.get("text", "")
                text = (_changed(answer, files[target]) if changes else None) or _one_file(answer, target)
                if await asyncio.to_thread(_better, files, target, text):
                    files[target] = text
                    unfinished.discard(target)
                    fixed |= {target, *tidy(files)}
                    changed = True
                    yield {"type": "saved", "content": write_files(files)}
            if failure:
                break
            if changed:
                errors = []  # only trying the page again can tell
            problems = await check()
            left = len(problems) + len(errors)
            in_vain = 0 if left < fewest else in_vain + 1
            fewest = min(fewest, left)
        if not files:
            problems = [("The answer", "no files in it")]
        yield {"type": "checked", "content": write_files(files) if fixed else req.content, "files": files,
               "fixed": sorted(fixed), "problems": [f"{name}: {what}" for name, what in failure + problems] + errors}

    async def body():
        async for event in stream():
            yield json.dumps(event) + "\n"
    return StreamingResponse(body(), media_type="application/x-ndjson")
