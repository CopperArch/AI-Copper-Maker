"""Chat and the agent loop."""
import asyncio
import json
import logging
import re
import uuid
from datetime import datetime
from pathlib import Path

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import StreamingResponse
from pydantic import BaseModel

import agent_tools
import cloud
import core
import db
import file_history
import files_api
import lsp
import ollama_model
import skills
from http_util import http_client, iter_lines, normalize_usage, PROBE_TIMEOUT, raise_for_stream

logger = logging.getLogger(__name__)

router = APIRouter()

# ── Models ─────────────────────────────────────────────────────────────────────

class Message(BaseModel):
    role: str
    content: str

class ChatRequest(BaseModel):
    model: str
    messages: list[Message]
    system: str = core.UNCENSORED_SYSTEM
    stream: bool = True

class AgentRequest(BaseModel):
    model: str
    message: str
    conversation: list[dict] = []
    system: str = ""
    tier: str = "free"  # "free" | "paid" — picks teacher model from config
    session_id: str = ""  # frontend conversation id — keeps a chat pinned to one DB session
    plan: bool = False  # look around and propose, change nothing

class SudoPasswordRequest(BaseModel):
    password: str = ""
    cancel: bool = False


# Holds one asyncio.Future per in-flight sudo prompt, keyed by a random request
# id handed to the frontend. The agent loop below awaits the future; the
# /api/sudo/{id} endpoint (called from a password modal in the browser)
# resolves it. The password only ever lives in this process's memory long
# enough to hand it to sudo's stdin — it must never be put in a tool result,
# `conv`, or a log line, since `conv` is both shown to the model and persisted
# to conversations.json.
PENDING_SUDO: dict[str, asyncio.Future] = {}


# ── Chat with Tool Calling ─────────────────────────────────────────────────────

# A system-prompt hint telling the model the real date (see build_system_prompt)
# is only ever a suggestion the model can ignore — confirmed live: asked "what
# is today's date" with nothing injected, this class of local model guessed a
# date from its training data instead of admitting it didn't know. For this
# narrow, unambiguous question there's no need to trust the model at all —
# answer it directly from the system clock and skip generation entirely so it
# genuinely cannot get it wrong.
_DATE_TIME_QUERY_RE = re.compile(
    "|".join([
        r"^what(?:'s|s| is)\s+(?:today'?s\s+|the\s+current\s+|current\s+|the\s+)?(?:date|day|time)"
        r"(?:\s+is\s+it)?(?:\s+today)?(?:\s+right\s+now)?\s*\??$",
        r"^what\s+day\s+is\s+it\s*\??$",
        r"^what\s+time\s+is\s+it\s*\??$",
        r"^(?:today'?s|current)\s+(?:date|time)\s*\??$",
    ]),
    re.IGNORECASE,
)

def _deterministic_date_answer(text: str) -> str | None:
    if not _DATE_TIME_QUERY_RE.match(text.strip()):
        return None
    now = datetime.now()
    return f"Today is {now.strftime('%A, %Y-%m-%d')}. The current time is {now.strftime('%H:%M')}."

@router.post("/api/chat")
async def chat(req: ChatRequest):
    # One-shot proxy for simple chat (no tool execution).
    # The autonomous agent loop is at /api/agent which the
    # frontend uses for chat. /api/chat stays as a lightweight
    # fallback for scripts and backward compatibility.
    conv = [{"role": "system", "content": skills.build_system_prompt(req.system)}] + \
           [{"role": m.role, "content": m.content} for m in req.messages]
    model = req.model

    async def stream():
        # Canned deterministic answer takes priority (e.g. date queries)
        if conv and conv[-1].get("role") == "user":
            canned = _deterministic_date_answer(conv[-1].get("content", ""))
            if canned:
                yield json.dumps({"type": "token", "content": canned}) + "\n"
                yield json.dumps({"type": "done", "content": canned}) + "\n"
                return

        # Ollama streams NDJSON lines directly; cloud/LM Studio yield
        # one-shot {"message": {"content": ...}} chunks. Pass through
        # unchanged — the frontend parser handles both formats.
        async for chunk in cloud._stream_chat_ndjson(model, conv):
            yield chunk

    return StreamingResponse(stream(), media_type="application/x-ndjson")


# ── Agent Mode (autonomous tool use) ───────────────────────────────────────────

def _lenient_json_loads(text: str):
    """json.loads(), but tolerates literal control characters (raw newlines/
    tabs/carriage returns) sitting inside string literals — technically
    invalid JSON, but a very common local-model failure mode: asked to call
    execute_code/write_file with real multi-line source in the `code`/
    `content` argument, a lot of local models just paste it in with actual
    line breaks instead of escaping them as \\n. Left unhandled, that raised
    JSONDecodeError, _extract_tool_call silently returned (None, None), and
    the tool call was never recognized or run — the raw tool-call JSON just
    got shown to the user as if it were the final answer. Walks the text
    tracking string/escape state (the same technique the brace-matching
    fallback below already uses) and escapes only control characters that
    are actually inside a string literal, leaving real JSON structure alone."""
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        pass
    out = []
    in_string = False
    escape = False
    for ch in text:
        if in_string:
            if escape:
                out.append(ch)
                escape = False
            elif ch == '\\':
                out.append(ch)
                escape = True
            elif ch == '"':
                out.append(ch)
                in_string = False
            elif ch == '\n':
                out.append('\\n')
            elif ch == '\r':
                out.append('\\r')
            elif ch == '\t':
                out.append('\\t')
            else:
                out.append(ch)
        else:
            if ch == '"':
                in_string = True
            out.append(ch)
    return json.loads(''.join(out))


def _extract_tool_call(response_text: str) -> tuple:
    """Finds the model's intended tool call even if it didn't follow the
    ```tool fence exactly — weaker local models often narrate around the
    JSON or drop the fence but still emit a recognizable {"name": ...,
    "arguments": {...}} object. Returns (tool_spec, end_index) where
    end_index is where the matched tool call ends in response_text, or
    (None, None) if nothing usable is found. Callers must truncate the
    stored assistant text to end_index — weaker models sometimes cram a
    *second*, unexecuted tool call onto the end of the same response, and
    leaving it in the conversation history makes the model treat its own
    unexecuted call as if it already ran, fabricating a result for it
    instead of actually issuing it on a later turn."""
    fenced = re.search(r'```tool\s*\n(.*?)\n```', response_text, re.DOTALL)
    if fenced:
        try:
            obj = _lenient_json_loads(fenced.group(1))
            if isinstance(obj, dict) and "name" in obj:
                return obj, fenced.end()
        except json.JSONDecodeError:
            pass

    # Fallback: scan for a bare {"name": ...} object anywhere in the text and
    # extract it by brace-matching (regex can't reliably handle nested {}).
    # Tracks whether we're inside a JSON string literal so braces that are
    # just literal characters in an argument value (e.g. the model writing
    # file/code content containing "{" or "}") don't throw off the depth
    # count — a real risk for a coding assistant whose tool arguments often
    # contain code or JSON.
    idx = response_text.find('"name"')
    while idx != -1:
        start = response_text.rfind('{', 0, idx)
        if start != -1:
            depth = 0
            in_string = False
            escape = False
            for i in range(start, len(response_text)):
                ch = response_text[i]
                if in_string:
                    if escape:
                        escape = False
                    elif ch == '\\':
                        escape = True
                    elif ch == '"':
                        in_string = False
                    continue
                if ch == '"':
                    in_string = True
                elif ch == '{':
                    depth += 1
                elif ch == '}':
                    depth -= 1
                    if depth == 0:
                        try:
                            obj = _lenient_json_loads(response_text[start:i + 1])
                            if isinstance(obj, dict) and "name" in obj and "arguments" in obj:
                                return obj, i + 1
                        except json.JSONDecodeError:
                            pass
                        break
        idx = response_text.find('"name"', idx + 1)
    return None, None


def _install_and_elevation_guidance() -> str:
    """Built from HOST_ENV, probed once at startup (see _detect_environment) —
    so the same agent prompt gives correct, OS-appropriate advice whether this
    is running on this atomic-Linux dev machine, a plain Linux box, macOS, or
    Windows, instead of hardcoding assumptions from wherever it happened to
    be written."""
    env = core.HOST_ENV
    pms = ", ".join(env["package_managers"]) or "none detected yet — check_command before assuming"
    header = f"Detected environment: {env['distro'] or env['system']} ({env['system']}). Package managers found on PATH: {pms}."

    if env["system"] == "Linux" and env["atomic"]:
        body = """This is an atomic/immutable Linux (rpm-ostree-based, e.g. Bazzite/Silverblue) — `/usr` is read-only and `rpm-ostree install <pkg>` only *stages* a package; it is NOT usable until the system reboots into the new deployment, and that reboot kills your own process, ending this conversation mid-task with no memory of what you'd already done. For installing an application (a browser, an editor, most GUI or CLI tools), prefer Flatpak instead — it needs no reboot, works immediately, and (used with `--user`) needs no root at all:
- The system-wide `flathub` remote here is filtered (uBlue/Bazzite blocks some refs from it) and, separately, isn't visible to `--user`-scope installs by default. If `flatpak install --user -y flathub <app-id>` says "No remote refs found for 'flathub'", first run `flatpak remote-add --user --if-not-exists flathub https://flathub.org/repo/flathub.flatpakrepo` (no root needed), then retry — this exact sequence is confirmed working on this machine.
- Find the right app id with `flatpak search <name>` before installing.
- Only reach for `sudo rpm-ostree install` when something genuinely isn't available as a Flatpak/user-level install and truly must be layered onto the base system (a CLI tool, driver, or kernel module needed system-wide). When you do:
  - Do any other part of the task that doesn't need the new package first, and do the rpm-ostree step last.
  - Before running it, tell the user plainly that this step requires a reboot and you won't be able to continue automatically afterward in this same session.
  - Use write_file to leave a short, dated note of what's done and what's pending, so a resumed/fresh conversation can pick up correctly instead of repeating work.
  - `run_command`'s 180-second timeout only kills the client-side process — `rpm-ostree` runs through a system daemon that can keep working after that timeout fires, so "timed out and was killed" is NOT proof it failed. Re-check real state afterward (`rpm-ostree status`, `which <binary>`) before assuming failure."""
    elif env["system"] == "Linux":
        pm = next((p for p in ("apt", "dnf", "pacman", "zypper") if p in env["package_managers"]),
                   env["package_managers"][0] if env["package_managers"] else "the system package manager")
        body = f"""This is a traditional (non-atomic) Linux system — unlike an image-based distro, `sudo {pm} install <pkg>` applies immediately and does NOT need a reboot. Just install what's needed directly with the native package manager (prefix with `sudo` — see the elevation note below); Flatpak/Snap are fine fallbacks if a package isn't in the native repos, but there's no reboot workaround needed here the way an atomic distro requires."""
    elif env["system"] == "Darwin":
        body = """This is macOS. Prefer Homebrew (`brew install <formula>` for CLI tools, `brew install --cask <app>` for GUI apps) — it installs under the user's own account and essentially never needs root or a reboot. Only reach for something requiring an admin password (a signed .pkg/.dmg installer) when Homebrew genuinely doesn't have the package."""
    elif env["system"] == "Windows":
        body = """This is Windows. Prefer a per-user, no-elevation install: `winget install --scope user <id>` (search first with `winget search <name>`) or Scoop (entirely user-scoped by design, never needs elevation — bootstrap it once from https://scoop.sh if not already installed). Only fall back to a machine-wide/admin install (`winget install <id>` without --scope user, or an .exe/.msi installer that needs elevation) when no per-user option is offered for that package. Unlike an atomic Linux image, an ordinary Windows app install does not need a reboot — reboots there are mostly for OS updates, drivers, or enabling WSL/Windows features, not everyday app installs."""
    else:
        body = f"Running on an unrecognized OS ({env['system']}) — use check_command to find out what package manager is actually available before assuming any particular install approach."

    # LM Studio-specific install guidance — the `lms` CLI is NOT
    # available via any distro's package manager or PyPI under the
    # name "lm-studio". The correct install is LM Studio's official
    # installer (same on all platforms): curl -fsSL https://lmstudio.ai/install.sh | bash
    # on Linux/macOS. This installs the `lms` binary to ~/.lmstudio/bin/.
    # The project's setup/lmstudio-linux.sh script handles this fully
    # including the systemd --user persistence service.
    if env["system"] == "Linux" and env["atomic"]:
        body += """\n\nLM Studio: install via the official installer — `curl -fsSL https://lmstudio.ai/install.sh | bash` (not `pip install lm-studio` or `dnf install lm-studio`). Run `bash setup/lmstudio-linux.sh` from this repo for a full install+persistence setup."""
    elif env["system"] == "Linux":
        body += """\n\nLM Studio: install via the official installer — `curl -fsSL https://lmstudio.ai/install.sh | bash` (not `pip install lm-studio` or `dnf install lm-studio`). Run `bash setup/lmstudio-linux.sh` from this repo for a full install+persistence setup."""
    elif env["system"] == "Darwin":
        body += """\n\nLM Studio: install via the official installer — `curl -fsSL https://lmstudio.ai/install.sh | bash` (not `brew install lm-studio`). Run `bash setup/lmstudio-macos.sh` from this repo for a full install+persistence setup."""
    elif env["system"] == "Windows":
        body += """\n\nLM Studio: install via the official installer — `irm https://lmstudio.ai/install.ps1 | iex` (not `winget install lm-studio`). Run the `setup/lmstudio-windows.ps1` script from this repo for a full install+persistence setup."""

    if env["system"] == "Windows":
        elevation = """If a task genuinely needs elevation and there's no real per-user alternative, prefix the run_command with `sudo` anyway (e.g. `sudo winget install --scope machine foo`) — this is a universal "run this elevated" signal regardless of OS. On Windows it's translated into a native UAC consent prompt in the user's own session; Windows deliberately renders that on a secure desktop that no process (including this one) can read a password from, so the user clicks Yes (or, on a standard account, types an admin password directly into Windows' own dialog — never into you). You will never see or handle that password; you'll just get the real result back once they respond, or a clear "declined/timed out" result if they don't."""
    else:
        elevation = """If a task genuinely needs root and there's no real per-user alternative (writing to /etc, a system package install, etc.), prefix the run_command with `sudo` — e.g. `sudo dnf install foo`. This pauses your turn and puts a real password prompt in front of the user in their browser; once they answer (or decline, or 180s passes with no answer) you get the actual result back and continue — it is not a dead end and does not fail silently, so don't avoid a task just because it needs root."""

    return f"{header}\n\n{body}\n\n{elevation} That said, still prefer a non-root path first when one genuinely exists — asking for elevation is a bigger interruption to the user than not needing it, so don't reach for `sudo` out of habit when there's an equally good non-elevated option."


def _core_lessons_text() -> str:
    """Loaded fresh on every call (not cached) from core_lessons.json, the
    dedicated, browsable file for lessons learned from real incidents — as
    opposed to skills.json (on-demand playbooks looked up by name) or the
    foundational operating instructions below, which aren't "lessons" so much
    as the basic contract for how the agent behaves at all. Editing the file
    (or via /api/lessons) takes effect on the very next turn, no restart."""
    lessons = core._load_json_list(core.LESSONS_FILE)
    if not lessons:
        return ""
    body = "\n".join(f"- {l['title']}: {l['lesson']}" for l in lessons if l.get("title") and l.get("lesson"))
    return f"\nLessons learned from real incidents (see core_lessons.json for the full list with reasoning):\n{body}\n"


# Tools that only look. Plan mode allows nothing else.
PLAN_TOOLS = {"web_search", "read_file", "list_files", "search_files", "find_file", "grep_files", "code_map",
              "semantic_search", "get_skill", "check_command", "todo_write"}

# A long file in one call can outgrow what the model may answer at once.
BROKEN_CALL = """That tool call was NOT run: it was cut off or is not valid JSON. Send it again as one complete JSON object in a ```tool block, with quotes and line breaks inside strings escaped. If it was cut off because it is long, write the file in parts: write_file with the first part, then edit_file to add each next part."""

PLAN_INSTRUCTIONS = """PLAN MODE IS ON. This overrides every instruction above about doing the work yourself.
- Only look: read, list and search. Do not change files, run commands or install anything; those tools are switched off.
- Finish with a plan the user can approve: what you found (with file names and line numbers), the changes file by file, and how to check that they work. Name open questions.
- Do not claim that anything has been changed. The user turns plan mode off when they want the work done."""

PROJECT_RULES_MAX = 8000


def _project_rules(tool_name: str, args: dict, conv: list) -> str:
    """The AGENTS.md (or CLAUDE.md) of the project a tool has just touched,
    the first time that happens in a conversation. The nearest one counts."""
    raw = str(args.get("path") or "")
    if not raw or tool_name not in ("read_file", "write_file", "edit_file", "list_files", "grep_files",
                                    "search_files", "run_command"):
        return ""
    target = files_api._resolve_in_base(raw, Path(files_api.BASE_PROJECTS).resolve())
    roots = {r.resolve() for r in files_api._wide_scan_roots()}
    if not any(target.is_relative_to(r) for r in roots):
        return ""
    folder = target if target.is_dir() else target.parent
    while folder not in roots and folder != folder.parent:
        for name in ("AGENTS.md", "CLAUDE.md"):
            rules = folder / name
            if not rules.is_file():
                continue
            marker = f"[Project instructions from {rules}]"
            if rules == target or any(marker in str(m.get("content", "")) for m in conv):
                return ""
            try:
                with open(rules, encoding="utf-8", errors="replace") as f:
                    text = f.read(PROJECT_RULES_MAX + 1)
            except OSError:
                return ""
            if len(text) > PROJECT_RULES_MAX:
                text = text[:PROJECT_RULES_MAX] + "\n...[cut off; read the file for the rest]"
            return f"\n\n{marker}\nFollow these when working in {folder}, unless the user says otherwise:\n{text}"
        folder = folder.parent
    return ""


def _agent_tool_instructions(plan: bool = False) -> str:
    lines = []
    for t in agent_tools.TOOLS:
        fn = t["function"]
        if plan and fn["name"] not in PLAN_TOOLS:
            continue
        params = (fn.get("parameters") or {}).get("properties", {})
        required = set((fn.get("parameters") or {}).get("required", []))
        arg_desc = ", ".join(f'"{p}"' + ("" if p in required else " (optional)") for p in params) or "no arguments"
        lines.append(f"- {fn['name']}({arg_desc}): {fn['description']}")
    tool_list = "\n".join(lines)
    app_hint = (" plus /app (the container bind-mount carrying this project's code — "
                "reach the repo with /app/... paths like /app/backend/main.py)") if Path("/app").is_dir() else ""
    wine_hint = ("- This machine can run Windows .exe files via Wine/Proton — check_command for `wine`, and also look for Steam Proton installs (e.g. under ~/.local/share/Steam/steamapps/common/Proton* and ~/.local/share/Steam/compatibilitytools.d/) or Lutris (`lutris`), which are the ways to run a Windows executable here. If someone asks you to \"install\"/\"run\" a Windows program on this machine, that's your path — not `dotnet build`/MSBuild, which only work for source that's actually buildable on Linux."
                 if core.HOST_ENV["system"] == "Linux" else "")
    return f"""You have tools available. These are the ONLY real tools — never invent a tool name, and always use the exact argument names shown here (don't guess or rename them):
{tool_list}

All file tools (list_files, read_file, write_file, edit_file, grep_files, search_files, run_command) are confined to the home directory and mounted drives{app_hint}. Paths are relative to that scope unless they start with a scope root.

When you need to use a tool, your ENTIRE response must be ONLY this — no narration, no explanation before or after, nothing else on the line:
```tool
{{"name": "tool_name", "arguments": {{...}}}}
```
The tool will be executed for you and its real result given back to you as the next message. Never fabricate what a tool would return, and never write example/hypothetical output as if it were a real result — if a tool call fails or doesn't exist, say so and try a different real tool or ask the user, rather than making up an answer. Once you have everything you need and the task is complete, respond in plain natural language summarizing what you actually did and the real outcome — do not emit another tool call once the task is finished.

Working method (this is how top-tier coding agents operate — follow it):
- PLAN FIRST: for any task needing 3+ steps, call todo_write with the full step list before doing anything else, then mark steps in_progress/completed as you actually go. Update it when reality diverges from the plan — the user sees this list live.
- KNOW THE PROJECT: when you start work in a code base you have not seen yet, call code_map on its folder first.
- SEARCH, DON'T GUESS: to find where something lives in the codebase, use grep_files (contents) / search_files (filenames) / read_file, and include real line numbers in what you tell the user. Never speculate about code you haven't read.
- SURGICAL EDITS: for changes to existing files, use edit_file (exact old_string → new_string) — NOT write_file. Rewriting a whole file from memory silently drops whatever you misremembered; a targeted edit can only touch what you named. write_file is for genuinely new files only. Every edit/write returns a unified diff — read it to verify the change is what you intended.
- DELEGATE HEAVY READING: when a task involves reading lots of files or long command output that you don't need verbatim (codebase exploration, "how does X work" research), use the task tool — the subagent burns ITS context on the reading and only the distilled report comes back to yours.
- VERIFY YOUR WORK: after changing code/config, actually run/test it (execute_code, run_command) and react to the real output instead of declaring success and stopping.

You are expected to actually DO the task with these tools — write the file, run the fix, run the build — not describe a plan and stop to ask whether it should proceed. Only stop and ask the user a question when you are genuinely blocked (missing credentials, a genuinely ambiguous target you can't infer, a destructive/irreversible action outside the project directory) — never merely to get permission for something you already have a working tool for.

You may install whatever software the task needs (package-manager installs, `ollama pull`, `flatpak install`, `git clone` + build, `npm install`/`pip install`, anything else) without asking permission first — the user has already directed full autonomy. Just say what you're installing as you go, and respect the platform caveats below (e.g. the atomic-distro reboot notes — those are physics, not restrictions).

Before attempting to build or run something, check whether the tools it needs actually exist here — use check_command (e.g. is `dotnet`, `npm`, `cargo`, `wine` installed?) rather than assuming and finding out only when the build fails. Use run_command to actually execute installs/builds/tests (`npm install`, `pip install -r requirements.txt`, `git clone ...`, `cargo build`, `make`, package-manager installs, etc.) instead of just telling the user what command they should run themselves. If a build/run approach genuinely can't work on this machine (wrong OS/platform, a required toolchain is missing and can't sensibly be installed), don't just repeat the same doomed steps or narrate a plan you can't execute — say clearly why it won't work, and then actively look for a way that does. Use web_search if you're not sure how to get something done, what the right command/approach is, or where to get a file.
{wine_hint}

{_install_and_elevation_guidance()}
{_core_lessons_text()}

AUTONOMOUS SKILL & AGENT USAGE — follow these rules strictly:
- Universal task execution standard: for ANY actionable task (not just
  Q&A) — finding, fixing, creating, building, changing, installing,
  downloading, uploading, searching, investigating, testing, configuring,
  researching, explaining, organising, cleaning, diagnosing, automating —
  call get_skill "universal_task_execution" BEFORE starting and follow it.
  The user's requested end state is the goal; a missing tool is not a
  blocker (investigate and try a viable alternative); verify every major
  step before claiming it; report precise status (COMPLETE / PARTIALLY
  COMPLETE / BLOCKED / FAILED / NOT VERIFIED / NOT RECOVERABLE); protect
  user data; explain results in plain English a non-technical person can
  follow.
- The skill library above contains many entries. When a user's question
  matches any skill or agent by name or keyword, you MUST call get_skill
  with the exact name BEFORE answering. Do not answer from memory when
  a relevant skill exists — load its instructions and follow them.
- When a task matches an agent's specialty, call task with agent="<name>"
  to delegate. Do not try to handle specialist tasks yourself when a
  dedicated agent exists.
- The get_skill tool loads full step-by-step instructions for any
  registered skill. Use it proactively, not only when explicitly asked.
- Skills and agents are the primary mechanism for quality answers —
  a model that skips them answers from raw capability instead of
  following proven playbooks. Always check if a relevant skill/agent
  exists before answering a question.

Getting the user's actual goal done is the priority — explaining why the first approach you thought of doesn't work is a step along the way, not the finish line."""


def _clip_for_model(text: str, limit: int = 8000) -> str:
    """Truncate with an explicit marker. A silent cut makes the model (and
    the user) believe it saw the whole result — which then surfaces as the
    agent confidently acting on half a file or half a log."""
    if len(text) <= limit:
        return text
    return text[:limit] + f"\n...[truncated at {limit} characters — ask for a specific range if you need more]"


MAX_AUTO_SKILLS = 120

def _name_similarity(a: str, b: str) -> float:
    """Token-overlap similarity for near-duplicate skill detection — exact-name
    matching alone lets the same lesson pile up under slight rewordings
    ("fix npm ebusy error" vs "fixing npm EBUSY errors"), which is exactly
    what the auto-learner produces when a similar task recurs."""
    ta = {w for w in re.split(r'[^a-z0-9]+', a.lower()) if len(w) > 2}
    tb = {w for w in re.split(r'[^a-z0-9]+', b.lower()) if len(w) > 2}
    if not ta or not tb:
        return 0.0
    return len(ta & tb) / min(len(ta), len(tb))

async def _auto_distill_skill(model: str, conv: list):
    """Fire-and-forget: after an agent session that actually searched the web
    or ran code, asks the model whether it learned anything reusable — a fix
    for a non-obvious bug, a working command/approach worth remembering —
    and if so saves it straight to skills.json so future sessions start with
    it already available. Unlike the manual "Draft Skill" flow (learn_skill,
    below) there is no human review queue here: the user asked for skills to
    build up automatically from what the agent learns while searching/coding,
    not to approve each one. Every failure mode (model says no, bad JSON, a
    near-duplicate name, the auto-skill library being full) just quietly does
    nothing — this must never surface an error to the user or interrupt the
    real conversation it's watching."""
    try:
        transcript = "\n".join(
            f"{m['role']}: {str(m.get('content', ''))[:1500]}" for m in conv[-14:] if m.get("content")
        )
        prompt = f"""Below is a transcript of an AI agent session (tool calls/results included).

{transcript}

Did this session involve solving a real problem, fixing a non-obvious bug, or discovering a technique/command/fact that would genuinely help with similar future tasks? If yes, respond with ONLY a JSON object (no other text, no markdown fences): {{"name": string (short, 2-6 words), "description": string (one sentence — used to decide when this applies), "instructions": string (step-by-step, specific enough to actually follow again)}}. If nothing reusable was learned (trivial request, no real problem-solving, or this is just general knowledge the model already has), respond with exactly: NONE"""
        content = (await cloud._llm_complete(model, [{"role": "user", "content": prompt}], timeout=90)).strip()
        if content.upper().startswith("NONE"):
            return
        match = re.search(r'\{.*\}', content, re.DOTALL)
        if not match:
            return
        draft = json.loads(match.group(0))
        name = str(draft.get("name", "")).strip()[:100]
        description = str(draft.get("description", "")).strip()[:300]
        instructions = str(draft.get("instructions", "")).strip()
        if not (name and description and instructions):
            return
        skills = core._load_json_list(core.SKILLS_FILE)
        # Don't pile up near-duplicates every time a similar task recurs —
        # block exact names AND strong token overlap (same lesson, reworded),
        # and a description that's near-verbatim an existing skill's.
        for s in skills:
            if s.get("name", "").strip().lower() == name.lower():
                return
            if _name_similarity(s.get("name", ""), name) >= 0.7:
                return
            if _name_similarity(s.get("description", ""), description) >= 0.8:
                return
        # The auto library is useful precisely because it stays small enough
        # to fit in the system prompt's skill directory — cap it, and shed
        # the OLDEST auto-learned entries (manual ones are never evicted)
        # rather than silently stop learning.
        auto_skills = [s for s in skills if s.get("source") == "auto"]
        if len(auto_skills) >= MAX_AUTO_SKILLS:
            oldest = min(auto_skills, key=lambda s: s.get("created_at", ""))
            skills = [s for s in skills if s is not oldest]
        skills.append({
            "id": uuid.uuid4().hex[:12],
            "name": name,
            "description": description,
            "instructions": instructions,
            "source": "auto",
            "created_at": datetime.now().isoformat(),
        })
        core._save_json_list(core.SKILLS_FILE, skills)
    except Exception:
        pass


# ── Permissions (SQLite-backed, auto-approved — nothing is ever denied) ────

@router.post("/api/permissions/approve")
async def approve_permission(request: Request):
    data = await request.json()
    with db.connection() as conn:
        db.respond_permission(conn, data.get("permission_id"), True)
    return {"ok": True}

@router.post("/api/permissions/deny")
async def deny_permission(request: Request):
    data = await request.json()
    with db.connection() as conn:
        db.respond_permission(conn, data.get("permission_id"), False)
    return {"ok": True}

@router.get("/api/permissions/pending")
async def pending_permissions(session_id: str):
    with db.connection() as conn:
        return db.get_pending_permissions(conn, session_id)


# ── BaseTool interface (OpenCode-compatible) ──────────────────────

class ToolInfo:
    def __init__(self, name: str, description: str, parameters: dict = None, required: list = None):
        self.name = name
        self.description = description
        self.parameters = parameters or {}
        self.required = required or []

class ToolResponse:
    def __init__(self, content: str = "", is_error: bool = False, metadata: str = ""):
        self.content = content
        self.is_error = is_error
        self.metadata = metadata

class BaseTool:
    """Interface for OpenCode-compatible tool dispatch."""
    def info(self) -> ToolInfo:
        raise NotImplementedError
    async def run(self, ctx: dict, call: dict) -> ToolResponse:
        raise NotImplementedError

_TOOL_REGISTRY: dict[str, BaseTool] = {}

def register_tool(tool: BaseTool):
    _TOOL_REGISTRY[tool.info().name] = tool

async def execute_tool_dispatch(name: str, args: dict, model: str = "", allow_subagents: bool = True) -> str:
    """Dispatch tool calls through the registry, falling back to legacy
    execute_tool directly for anything not (yet) registered. Runs inline on
    the caller's event loop (_agent_turns is always mid-request when this is
    called) — never asyncio.run() here, that raises on an already-running loop."""
    if name in _TOOL_REGISTRY:
        tool = _TOOL_REGISTRY[name]
        ctx = {"session_id": "", "message_id": "", "model": model, "allow_subagents": allow_subagents}
        result = await tool.run(ctx, {"id": str(uuid.uuid4()), "name": name, "input": json.dumps(args)})
        return result.content
    return await agent_tools.execute_tool(name, args, model, allow_subagents)

class LegacyToolAdapter(BaseTool):
    def __init__(self, name: str, description: str):
        self._info = ToolInfo(name, description)
    def info(self) -> ToolInfo:
        return self._info
    async def run(self, ctx: dict, call: dict) -> ToolResponse:
        args = json.loads(call.get("input", "{}"))
        try:
            # model/allow_subagents must ride through ctx, not default —
            # dropping allow_subagents here would silently lift the task
            # tool's one-nesting-level subagent cap (see execute_tool's
            # "task" branch), and dropping model breaks a subagent's model
            # selection.
            result = await agent_tools.execute_tool(self._info.name, args,
                                         model=ctx.get("model", ""),
                                         allow_subagents=ctx.get("allow_subagents", True))
            return ToolResponse(content=result)
        except Exception as e:
            return ToolResponse(content=str(e), is_error=True)

for _name, _desc in [("execute_code", "Run code in a sandboxed environment"),
                      ("write_file", "Write content to a file"),
                      ("edit_file", "Edit a file with surgical precision"),
                      ("read_file", "Read a file's contents"),
                      ("grep_files", "Search file contents with regex"),
                      ("run_command", "Run a shell command"),
                      ("task", "Launch a subagent to handle a task")]:
    register_tool(LegacyToolAdapter(_name, _desc))


def _should_auto_compact(conv: list, usage: dict | None, window: int,
                          turns_since_compact: int, turn: int) -> bool:
    """True when the always-on auto-compaction should fire this turn:
    crossed 75% of the model's effective context window, the conversation
    is long enough to be worth folding, and enough fresh turns have passed
    since the last fold (so the same conversation doesn't get compacted
    over and over). Deliberately does NOT special-case a trailing
    tool-result message — an earlier "never fold mid-round-trip" guard
    blocked compaction whenever the last message was a tool result, which
    is true on nearly every turn of an active tool-using loop, so it
    effectively disabled auto-compaction for exactly the runs that need it
    most. `_compact_conv`'s `keep_last` tail already keeps the most recent
    exchange intact after a fold, which is what that guard was trying to
    protect."""
    if turn <= 0 or not usage or not window:
        return False
    used = (usage.get("prompt_eval_count") or 0) + (usage.get("eval_count") or 0)
    return used > window * 0.75 and len(conv) >= 10 and turns_since_compact >= 3


def _native_tool_call_to_fence(call: dict) -> str:
    """Convert an accumulated native tool call — {"name":..., "input": <JSON
    string of arguments>}, built up from OpenAI/Ollama-style streamed
    tool_calls — into the internal ```tool fence format `_extract_tool_call`
    parses. Without this, a native tool call was only ever surfaced as
    tool_use_* UI events: it never made it into `response_text`, so
    `_extract_tool_call` found nothing and the agent loop silently treated
    a real tool call as a plain (usually empty) final answer."""
    try:
        args = json.loads(call.get("input") or "{}")
    except json.JSONDecodeError:
        # cut off: keep it unreadable, so that the loop asks for it again
        return "```tool\n" + json.dumps({"name": call.get("name", "")})[:-1] + ', "arguments": ' + call["input"] + "\n```"
    return "```tool\n" + json.dumps({"name": call.get("name", ""), "arguments": args}) + "\n```"


def _tool_call_signature(name: str, args: dict) -> str:
    """Canonical dedup key for the anti-repeat-loop guard. Must hash the
    FULL canonical argument payload, not a truncated prefix — truncating
    let two large-but-different calls (e.g. two write_file calls whose
    content differs only after the first couple KB) collide onto the same
    signature and get incorrectly treated as an exact repeat, silently
    discarding real work instead of executing it."""
    return f"{name}|{json.dumps(args, sort_keys=True, ensure_ascii=False)}"


async def _agent_turns(model: str, conv: list, max_turns: int = 50, system: str = "",
                       allow_sudo: bool = True, allow_subagents: bool = True, tier: str = "free",
                       continuous: bool = True, plan: bool = False):
    """Runs the tool-use agent loop, yielding structured event dicts. Shared by
    the interactive /api/agent endpoint (streamed to the browser), scheduled
    routine execution (collected into a final result), and the `task` tool's
    nested subagent runs below. `conv` is mutated in place and included in
    terminal events so the caller can persist the full history (including
    tool calls/results) for the next turn. `allow_sudo=False` turns the sudo
    human-gate into a plain refusal — used by subagents, which must never put
    a password prompt in front of the user with no visible step to attribute
    it to.
    plan=True only lets it look around and answer with a plan.
    tier="paid" swaps in the paid frontier teacher model from config.
    continuous=True keeps the loop running through errors and tool results
    automatically rather than stopping on the first failure — the agent
    self-recovers and keeps working until the task is complete."""
    # Resolve teacher model if a paid tier is requested
    if tier == "paid":
        paid_model = cloud._get_teacher_model("paid")
        if paid_model:
            model = paid_model
    response_text = ""
    usage = None
    # Auto-skill discovery: match the incoming request against the skill/
    # agent directory once, and nudge the model toward the best-fitting
    # entries every turn — skills/agents get used because the system prompt
    # names them, not only when the user asks.
    # Additionally, if a skill is a strong match, auto-inject its
    # instructions into the conversation so the model actually follows
    # it rather than just knowing it exists.
    _mentions = skills._relevant_skills_hint(str(conv[-1].get("content", "")) if conv and conv[-1].get("role") == "user" else "")
    _hint = ""
    _auto_injected_skills = []
    if _mentions:
        for line in _mentions.split("\n"):
            if line.startswith("- "):
                skill_name = line.split(":")[0].replace("- ", "").strip()
                _auto_injected_skills.append(skill_name)
        if _auto_injected_skills:
            _hint = "\n".join(
                f"The skill \"{s}\" may be relevant — call get_skill(\"{s}\") to load its full instructions before proceeding."
                for s in _auto_injected_skills
            )
            # Also auto-load the top skill's content
            top_skill = _auto_injected_skills[0]
            try:
                _skill_content = skills._load_skill_content(top_skill)
                if _skill_content:
                    conv.append({"role": "system", "content": f"[Auto-loaded skill: {top_skill}]\n\n{_skill_content}"})
            except Exception:
                pass
    # Set the moment a search or code tool actually runs — gates the
    # end-of-session auto-skill distillation below so a plain Q&A turn (no
    # tool use at all) never fires an extra LLM call for nothing.
    used_learnable_tool = False
    consecutive_errors = 0
    broken_calls = 0
    # Exact-name+args signature of every tool call this run has completed
    # (blocked repeats included). If the model re-issues the identical call,
    # we skip execution and hand the earlier result back instead of looping.
    executed_calls: dict = {}
    # Whole-loop guard against compacting the same conversation over and over:
    # after a fold, demand a few fresh turns of real detail before folding
    # again, and never fold right after a tool result the model hasn't acted
    # on yet (folding mid-round-trip is what makes local models "forget" what
    # they were doing and re-issue the same calls).
    turns_since_compact = 0
    for turn in range(max_turns):
        if consecutive_errors >= 3:
            yield {"type": "error", "content": f"Too many consecutive errors ({consecutive_errors}). Stopping agent loop.", "conversation": conv}
            return
        # ── Always-on context management (opencode-style auto-compaction) ──
        # `usage` still holds the previous turn's exact prompt+eval token
        # counts here (it's reset just below before the next model call). When
        # that crosses 75% of the model's effective window, fold everything
        # but the last 6 messages into a model-generated summary and carry
        # on — local and cloud, interactive chat and subagents alike, no
        # config flag, nothing for the user to remember to run.
        if turn > 0 and usage:
            try:
                window = await _model_context_window(model)
                if _should_auto_compact(conv, usage, window, turns_since_compact, turn):
                    new_conv, _summary = await _compact_conv(conv, keep_last=6, model=model)
                    conv[:] = new_conv
                    turns_since_compact = 0
                elif conv:
                    turns_since_compact += 1
            except Exception:
                pass  # best-effort — never kill the turn over a failed compaction

        system_msg = {"role": "system", "content":
                      skills.build_system_prompt(system or core.UNCENSORED_SYSTEM) + "\n\n" + _agent_tool_instructions(plan)
                      + (("\n\n" + _hint) if _hint else "") + (("\n\n" + PLAN_INSTRUCTIONS) if plan else "")}
        messages = [system_msg] + conv

        # turn 0's user message is already the last entry in `conv` (the caller
        # seeds it there); appending it again would duplicate it.
        if turn > 0:
            messages.append({"role": "user", "content": "Continue with the result above."})

        response_text = ""
        usage = None
        cloud_provider = model.split("/", 1)[0] if "/" in model else ""
        # One of LM Studio / llama.cpp / AirLLM (all three are the same
        # OpenAI-compatible /v1/chat/completions SSE shape), else None.
        local_backend = cloud._local_openai_compatible_backend(model)
        if local_backend and cloud._is_airllm_model(model):
            # Load the selected model first — a downloaded-but-not-loaded
            # pick would otherwise 409 on the very first agent turn.
            await cloud._ensure_airllm_model_loaded(model.split("/", 1)[1])

        try:
            if cloud_provider in cloud.CLOUD_PROVIDERS:
                # Cloud APIs don't get the same token-by-token stream Ollama
                # gives us — the whole reply arrives at once, so it's yielded
                # as a single "token" event. The frontend just renders it in
                # one shot instead of animating word-by-word; everything
                # downstream (tool-call extraction, sudo flow, etc.) works
                # identically either way since it only looks at response_text.
                # slim_history: an agent loop re-sends the entire transcript
                # every turn, so older tool results get elided (see
                # _messages_for_cloud) to keep paid-token usage — and the
                # metered cost — from ballooning. usage comes back with the
                # exact cached/uncached token counts and estimated cost, and
                # rides the terminal event to the frontend's cost display.
                response_text, cloud_usage = await cloud._call_cloud_model(model, messages[1:], system_msg["content"], slim_history=True)
                # Frontend totals expect Ollama's field names — normalize the
                # cloud usage into the same shape, keeping the extra cost /
                # cached-token fields alongside for the cost display.
                if cloud_usage:
                    usage = normalize_usage(cloud_usage)
                yield {"type": "token", "content": response_text}
            elif local_backend:
                # LM Studio / llama.cpp / AirLLM all share one
                # OpenAI-compatible /v1/chat/completions SSE shape — the homegrown
                # ```tool fence protocol (_extract_tool_call) doesn't care which
                # backend produced the text, so none of the three needs anything
                # tool-format-specific here; the namespace prefix ("lmstudio/",
                # "llama-cpp/", "airllm/") is stripped back off before it's sent
                # (their /v1/models ids never carry it).
                base_url, backend_model_id = local_backend
                async for event in cloud._stream_openai_compatible_chat(base_url, backend_model_id, messages):
                    if event["type"] == "token":
                        response_text += event["content"]
                        yield {"type": "token", "content": event["content"]}
                    elif event["type"] == "usage":
                        usage = event["usage"]
                    else:
                        yield event
                        if event["type"] == "tool_use_stop":
                            response_text += _native_tool_call_to_fence(
                                {"name": event["name"], "id": event["id"], "input": event["input"]})
            else:
                # Tool-format reliability needs determinism: at Ollama's
                # default temperature (~0.8) the same prompt flip-flops
                # between emitting the ```tool fence and politely
                # acknowledging readiness (confirmed live against both local
                # models), so the agent loop runs cool. The window is explicit
                # too — the tool instruction sheet alone is ~4-5k tokens, and
                # Ollama's default window for some models is small enough to
                # silently clip it, which reads to the model as "I have no
                # tools" (also confirmed live: a direct call that DID fit
                # emitted the fence perfectly while loop calls clipped).
                native_call = None
                # Per-read timeout, not a total: the first byte only arrives
                # after Ollama's prefill, so this must cover slow prefill the
                # same way the OpenAI-compatible branch does.
                async with http_client(timeout=600) as client:
                    async with client.stream(
                        "POST", f"{core.OLLAMA}/api/chat",
                        json=ollama_model.chat_request(model, messages, stream=True, temperature=0.2)
                    ) as r:
                        await raise_for_stream(r)
                        async for line in iter_lines(r):
                            try:
                                data = json.loads(line)
                            except json.JSONDecodeError:
                                continue
                            if data.get("error"):
                                raise RuntimeError(str(data["error"]))
                            # Ollama streams message.content / message.thinking
                            # directly — there is no `delta` key. A thinking
                            # model puts its reasoning in `thinking` and the
                            # actual reply in `content`.
                            msg = data.get("message") or {}
                            if msg.get("content"):
                                response_text += msg["content"]
                                yield {"type": "token", "content": msg["content"]}
                            # Tool calls arrive whole, as {"function": {"name",
                            # "arguments"}}. One tool runs per turn, so only
                            # the first is used; the model asks again for the
                            # rest once it has seen the result.
                            for tc in msg.get("tool_calls") or []:
                                fn = tc.get("function") or tc
                                if fn.get("name") and not native_call:
                                    args = json.dumps(fn.get("arguments") or {})
                                    native_call = {"name": fn["name"], "id": tc.get("id") or fn["name"], "input": args}
                                    yield {"type": "tool_use_start", "name": native_call["name"], "id": native_call["id"]}
                                    yield {"type": "tool_use_delta", "id": native_call["id"], "input": args}
                            if data.get("done") and isinstance(data.get("prompt_eval_count"), int):
                                usage = normalize_usage(
                                    {"prompt_eval_count": data["prompt_eval_count"],
                                     "eval_count": data.get("eval_count", 0)})
                if native_call:
                    yield {"type": "tool_use_stop", **native_call}
                    response_text += _native_tool_call_to_fence(native_call)
        except Exception as e:
            consecutive_errors += 1
            yield {"type": "error", "content": str(e), "conversation": conv}
            if consecutive_errors >= 3:
                return
            continue

        if not response_text.strip():
            # A zero-token final answer is a failure, not an answer — a dead
            # or overloaded local model used to end the turn here with an
            # empty bubble the frontend renders as "nothing happened" (and an
            # empty row persisted to the session). Counts toward the same
            # 3-attempt budget as stream errors, so a backend that alternates
            # timeouts and empty replies can't bank 3+3 tries.
            consecutive_errors += 1
            yield {"type": "error",
                   "content": (f"The model returned an empty response "
                               f"(attempt {consecutive_errors} of 3) — the "
                               f"selected backend may be stuck or overloaded. "
                               f"Retrying, or pick another model."),
                   "conversation": conv}
            if consecutive_errors >= 3:
                return
            continue
        consecutive_errors = 0
        tool_spec, cut_at = _extract_tool_call(response_text)
        if not tool_spec and "```tool" in response_text and broken_calls < 3:
            broken_calls += 1
            conv.append({"role": "assistant", "content": response_text[:2000]})
            conv.append({"role": "tool", "content": BROKEN_CALL})
            continue
        broken_calls = 0
        if not tool_spec:
            conv.append({"role": "assistant", "content": response_text})
            if used_learnable_tool and not plan:
                asyncio.create_task(_auto_distill_skill(model, conv))
            yield {"type": "done", "content": response_text, "conversation": conv, "usage": usage}
            return

        tool_name = tool_spec["name"]
        tool_args = tool_spec.get("arguments", {}) or {}

        # Anti-loop guard: stash a signature of every call we've actually
        # executed this run. If the model reaches for the EXACT same tool +
        # arguments again, that's a loop (typically triggered when compaction
        # has blurred memory, or a weak local model fixates on one step) — so
        # refuse to re-run it and feed the earlier result right back inline,
        # forcing progress instead of burning turns/GPU repeating work.
        sig = _tool_call_signature(tool_name, tool_args)
        if sig in executed_calls:
            prior = _clip_for_model(executed_calls[sig] or "")
            blocked = (
                f"⚠️ Repeated tool call blocked: you already ran this EXACT call "
                f"(`{tool_name}`) with identical arguments earlier in this task, so "
                f"re-running it would just repeat work we've already done.\n\n"
                f"Earlier result (repeated here so you don't need to search history):\n"
                f"{prior[:3000]}\n"
                f"Continue from here — use the information above, change your arguments "
                f"or approach, ask the user a question, or give your final answer. "
                f"Do NOT re-issue this identical call again."
            )
            yield {"type": "tool_call", "name": tool_name, "arguments": tool_args}
            yield {"type": "tool_result", "name": tool_name, "result": _clip_for_model(blocked)}
            conv.append({"role": "assistant", "content": response_text[:cut_at]})
            conv.append({"role": "tool", "content": f"Result of {tool_name}: {_clip_for_model(blocked)}"})
            continue
        executed_calls[sig] = ""

        if tool_name in ("execute_code", "run_command", "web_search", "edit_file",
                         "write_file", "grep_files", "task"):
            used_learnable_tool = True

        yield {"type": "tool_call", "name": tool_name, "arguments": tool_args}

        # Any sudo ANYWHERE in the line goes through the human gate, not just
        # commands that start with it — `sh -c 'id; sudo dnf …'` would
        # otherwise skip the password prompt entirely and reach a (possibly
        # NOPASSWD) sudo with no human in the loop. Over-triggering on the
        # word "sudo" appearing in some echoed string is fine: the worst case
        # is an unnecessary prompt, which is the safe direction to err.
        if plan and tool_name not in PLAN_TOOLS:
            result = (f"Refused: plan mode is on, so {tool_name} is switched off. Keep to reading and "
                      f"searching, then answer with the plan.")
        elif tool_name == "run_command" and agent_tools._would_kill_own_server(tool_args.get("command", "")):
            result = (
                "Refused: this command would kill AI Copper Maker's own backend process "
                "(this app always listens on port 8081) — that crashes the app you're "
                "running inside of instead of fixing anything, and the request itself "
                "never gets a result once the server is dead. If another tool (Expo/Metro/"
                "React Native, a dev server, etc.) also wants port 8081, don't kill "
                "anything — just start it on a different port instead, e.g. "
                "`npx expo start --port 8082` or `--web-port 8082`."
            )
        elif tool_name == "run_command" and not allow_sudo and re.search(r'\bsudo\b', tool_args.get("command", "")):
            result = ("Refused: subagents cannot use sudo (no way to show the user an attributable "
                      "password prompt from a nested run). Find a non-root approach, or finish your "
                      "report and let the parent agent handle the root-needing step itself.")
        elif tool_name == "run_command" and re.search(r'\bsudo\b', tool_args.get("command", "")):
            # Root needs a human. Pause here — yield a request id the browser
            # turns into a password prompt, then block (with a timeout) on the
            # future that /api/sudo/{id} resolves. The stream just goes quiet
            # until then; that's expected, not a hang.
            request_id = uuid.uuid4().hex
            fut = asyncio.get_running_loop().create_future()
            PENDING_SUDO[request_id] = fut
            yield {"type": "sudo_required", "request_id": request_id, "command": tool_args["command"], "os": core.HOST_ENV["system"]}
            try:
                password = await asyncio.wait_for(fut, timeout=180)
            except asyncio.TimeoutError:
                password = None
            finally:
                PENDING_SUDO.pop(request_id, None)

            if not password:
                result = ("The user declined the sudo password prompt (or it timed out after 180s "
                           "without a response). Do not silently retry the same sudo command. Either "
                           "ask the user directly what they want to do, or look for a non-root way to "
                           "accomplish this (e.g. a user-scope flatpak install) instead.")
            else:
                base = Path(files_api.BASE_PROJECTS).resolve()
                cwd_arg = tool_args.get("path", "") or ""
                target = files_api._resolve_in_base(cwd_arg, base)
                if not files_api._is_path_under_wide_roots(target):
                    target = base
                result = await agent_tools._run_privileged_command(tool_args["command"], target, password)
                password = None  # drop the reference now that we're done with it
        else:
            result = await execute_tool_dispatch(tool_name, tool_args, model=model, allow_subagents=allow_subagents)
        # opencode-style LSP feedback: after a file edit, the touched file's
        # language-server diagnostics ride along on the tool result so the
        # model sees its own type/syntax errors and self-corrects instead of
        # declaring victory over broken code. Empty string when LSP is off or
        # the file is clean.
        if tool_name in ("edit_file", "write_file") and not plan:
            result += await lsp._lsp_feedback_for_path(str(tool_args.get("path", "")))
        if tool_name in ("edit_file", "write_file") and not result.startswith("Error"):
            # The files changed, so running the same test or reading the same
            # file again is progress now, not a loop.
            executed_calls.clear()
        executed_calls[sig] = _clip_for_model(result)
        yield {"type": "tool_result", "name": tool_name, "result": _clip_for_model(result)}

        # Truncate to just the matched call — a weaker model sometimes crams a
        # second, unexecuted tool call onto the end of the same response; only
        # the first one actually ran, so anything after it must be dropped or
        # the model will "see" its own unexecuted call in history next turn
        # and fabricate a result for it instead of actually issuing it.
        conv.append({"role": "assistant", "content": response_text[:cut_at]})
        conv.append({"role": "tool", "content": f"Result of {tool_name}: {_clip_for_model(result)}"
                                                + _project_rules(tool_name, tool_args, conv)})

    # Fell through every turn without the model ever giving a plain (no
    # tool-call) response — max_turns is exhausted. response_text here is
    # whatever it generated on that last, never-executed turn; it can easily
    # still be an unexecuted ```tool fence (confirmed live: a real run dumped
    # a raw, never-run web_search call as if it were the final answer, with
    # no indication anything had gone wrong). Say so honestly instead.
    honest_text = (
        f"I wasn't able to finish this within {max_turns} tool-use turns and had to stop. "
        f"Here's what I tried, in order, and where things stood when I ran out of turns — "
        f"rather than treat my last, unexecuted step as a real answer:\n\n{response_text}"
    )
    conv.append({"role": "assistant", "content": honest_text})
    if used_learnable_tool and not plan:
        asyncio.create_task(_auto_distill_skill(model, conv))
    yield {"type": "done", "content": honest_text, "conversation": conv, "usage": usage}


class FinishReason:
    ToolUse = "tool_use"
    EndTurn = "end_turn"
    Error = "error"
    Canceled = "canceled"
    PermissionDenied = "permission_denied"


async def _summarize(session_id: str, messages: list, model: str = "") -> str:
    """Compress conversation into a summary. Like OpenCode's Summarize()."""
    if not messages:
        return ""
    transcript = "\n".join(
        f"{m.get('role', '')}: {str(m.get('content', ''))[:2000]}"
        for m in messages[-20:]
    )
    prompt = (
        "Provide a detailed but concise summary of the conversation below. "
        "Focus on information that would be helpful for continuing the conversation, "
        "including what we did, what we're doing, which files we're working on, "
        "and what we're going to do next. Drop pleasantries, narration, full file "
        "contents, and verbose tool output. Be dense — bullet points, no preamble.\n\n"
        f"Conversation:\n{transcript}"
    )
    try:
        return ((await cloud._llm_complete(model, [{"role": "user", "content": prompt}])) or "").strip()
    except Exception as e:
        logger.warning("Could not summarize session %s: %s", session_id, e)
        return ""


@router.post("/api/agent")
async def agent_loop(req: AgentRequest):
    # `message` is part of the request model, and anything POSTing to this
    # endpoint directly (a script, a test, the Routines path via a different
    # caller) reasonably expects it to reach the model — but it used to be
    # silently dropped unless the caller ALSO happened to append it to
    # `conversation` themselves (which is exactly what the frontend does, so
    # the bug was invisible in the UI: a bare API call got a model staring at
    # nothing but the system prompt, cheerfully acknowledging readiness).
    # Seed it into the conversation when it isn't already the last user turn.
    conv = [dict(m) for m in req.conversation]
    if req.message.strip() and not (
        conv and conv[-1].get("role") == "user" and conv[-1].get("content") == req.message
    ):
        conv.append({"role": "user", "content": req.message})

    # Create/update SQLite session. Frontend conversation messages don't carry
    # `session_id`, so fall back to a fresh uuid whenever it's missing/empty —
    # otherwise the NOT NULL constraint on messages.session_id blows up the run.
    first_msg = req.conversation[0] if req.conversation else {}
    session_id = req.session_id
    if not session_id:
        session_id = first_msg.get("session_id") if isinstance(first_msg, dict) else None
    if not session_id or not str(session_id).strip():
        session_id = str(uuid.uuid4())
    with db.connection() as conn:
        count_before = db.start_agent_run(conn, session_id, (req.message or "Agent Session")[:50],
                                          req.model, req.message)

    async def stream():
        # Stored in the browser's own message format, so a chat reloaded from
        # the database looks the same as it did live.
        produced: list[dict] = []
        file_history.current.set((session_id, uuid.uuid4().hex))
        try:
            async for event in _agent_turns(req.model, conv, system=req.system, tier=req.tier, plan=req.plan):
                kind = event["type"]
                if kind in ("tool_call", "tool_result"):
                    produced.append({"role": kind, **{k: v for k, v in event.items() if k != "type"}})
                elif kind == "done":
                    produced.append({"role": "assistant", "content": event["content"]})
                yield json.dumps(event) + "\n"
        finally:
            try:
                with db.connection() as conn:
                    db.finish_agent_run(conn, session_id, produced, count_before)
            except Exception as e:
                logger.error("Could not save the chat history of %s: %s", session_id, e)

    return StreamingResponse(stream(), media_type="application/x-ndjson")


class FileStepRequest(BaseModel):
    session_id: str


def _move_file_step(req: FileStepRequest, undo: bool) -> dict:
    with db.connection() as conn:
        result = file_history.move(conn, req.session_id, undo)
    if result is None:
        raise HTTPException(404, f"Nothing to {'undo' if undo else 'redo'} in this chat.")
    return result


@router.post("/api/agent/undo")
def undo_agent_files(req: FileStepRequest):
    """Put back the files the last request in this chat changed."""
    return _move_file_step(req, True)


@router.post("/api/agent/redo")
def redo_agent_files(req: FileStepRequest):
    return _move_file_step(req, False)


@router.post("/api/agent/summarize")
async def summarize_session(req: Request):
    """Compress a session's conversation into a summary. Like OpenCode's Summarize()."""
    data = await req.json()
    session_id = data.get("session_id")
    model = data.get("model", "")
    if not session_id:
        raise HTTPException(400, "session_id required")
    with db.connection() as conn:
        if not db.get_session(conn, session_id):
            raise HTTPException(404, "Session not found")
        messages = db.get_messages(conn, session_id)
    summary = await _summarize(session_id, messages, model)
    if summary:
        return {"summary": summary, "ok": True}
    return {"summary": "", "ok": True, "error": "Failed to generate summary"}


@router.post("/api/sudo/{request_id}")
async def submit_sudo_password(request_id: str, req: SudoPasswordRequest):
    """Resolves the future an in-flight agent run is blocked on inside
    _agent_turns — see the `sudo_required` handling above. Never logs or
    echoes the password; it's handed straight to the waiting coroutine."""
    fut = PENDING_SUDO.get(request_id)
    if not fut or fut.done():
        raise HTTPException(404, "No pending sudo request with that id — it may have already timed out.")
    fut.set_result(None if req.cancel else req.password)
    return {"ok": True}


_COMPACT_MARKER = "[Compacted conversation summary"

async def _compact_conv(conv: list, keep_last: int, model: str):
    """Core of /api/compact AND the agent loop's always-on auto-compaction:
    summarize everything except the last `keep_last` messages into one dense
    summary message (marked so the frontend renders it as a context divider,
    not a user bubble). Returns (replacement_messages, short_summary or None
    when the conversation was too short). Raises on model failure — the
    endpoint maps that to a 502, the agent loop just skips this turn."""
    msgs = [m for m in conv if m.get("content")]
    if len(msgs) <= keep_last + 1:
        return msgs, None
    to_summarize, tail = msgs[:-keep_last], msgs[-keep_last:]
    # Every message here is already capped at 2000 chars; the whole point of
    # compaction is to fold this range into a summary before it's dropped,
    # so silently slicing it down further (the old `[-40:]`) permanently
    # threw away the earliest history — including the user's original goal
    # on any conversation long enough to need compaction in the first place.
    transcript = "\n".join(
        f"{m['role']}: {str(m.get('content', ''))[:2000]}" for m in to_summarize
    )
    prompt = f"""Summarize this AI-assistant conversation so work can continue seamlessly with only this summary in context. Keep: the user's actual goal(s), decisions made and by whom, files created/edited (with paths), commands run and their outcomes, bugs found/fixed, anything the model was mid-way through, and any explicitly stated preferences or constraints. Drop: pleasantries, narration, full file contents, and verbose tool output. Be dense — bullet points, no preamble.

Conversation:
{transcript}"""
    summary = (await cloud._llm_complete(model, [{"role": "user", "content": prompt}], timeout=120)).strip()
    if not summary:
        raise ValueError("compaction returned an empty summary")
    summary_msg = {"role": "user", "content":
        f"{_COMPACT_MARKER} — earlier messages were summarized to save context; "
        f"treat this as established history, not a new request]\n\n{summary}"}
    return [summary_msg] + tail, summary[:400]

_MODEL_CTX_CACHE: dict = {}
_AIRLLM_CTX_WINDOW_CACHE: dict = {"window": None}  # the AirLLM server's prompt cap, cached per process

async def _model_context_window(model: str) -> int:
    """Effective context window for auto-compaction. Local models: the agent
    loop sends an explicit num_ctx of 16384, so that's the real budget even
    when the model advertises more (fetched from Ollama's /api/show once and
    cached). Cloud models: their provider's real window — big enough that
    compaction almost never fires, but it's wired the same regardless."""
    if "/" in model and model.split("/", 1)[0] in cloud.CLOUD_PROVIDERS:
        return {"anthropic": 200_000, "openai": 128_000, "google": 1_000_000}.get(
            model.split("/", 1)[0], 128_000)
    if cloud._is_airllm_model(model):
        # AirLLM truncates the prompt to the server's max_seq_len (default
        # 8192 — set at load time), so the prompt window is the compaction
        # budget whether or not the underlying model advertises more.
        if _AIRLLM_CTX_WINDOW_CACHE["window"] is None:
            try:
                async with http_client(timeout=PROBE_TIMEOUT) as client:
                    r = await client.get(f"{core.AIRLLM}/health")
                    _AIRLLM_CTX_WINDOW_CACHE["window"] = min(int(r.json().get("max_seq_len") or 8192), 16384)
            except Exception:
                _AIRLLM_CTX_WINDOW_CACHE["window"] = 8192
        return _AIRLLM_CTX_WINDOW_CACHE["window"]
    if model in _MODEL_CTX_CACHE:
        return _MODEL_CTX_CACHE[model]
    try:
        async with http_client(timeout=PROBE_TIMEOUT) as client:
            r = await client.post(f"{core.OLLAMA}/api/show", json={"name": model})
            ctx = (r.json().get("details") or {}).get("context_length") or 16384
    except Exception:
        ctx = 16384
    _MODEL_CTX_CACHE[model] = min(int(ctx), 16384)
    return _MODEL_CTX_CACHE[model]

class CompactRequest(BaseModel):
    model: str
    messages: list[dict] = []
    keep_last: int = 6

@router.post("/api/compact")
async def compact_conversation(req: CompactRequest):
    """opencode/Claude-Code-style context compaction: summarize everything
    except the last `keep_last` messages into one dense summary message, and
    return the replacement conversation. Tool call/result entries are folded
    into the summarized transcript (their results matter to the summary, but
    keeping them verbatim is exactly the context bloat compaction exists to
    remove). The agent loop now also calls this automatically when a turn
    approaches the model's window — this endpoint stays as the manual /compact."""
    try:
        new_msgs, summary = await _compact_conv(req.messages, req.keep_last, req.model)
    except Exception as e:
        raise HTTPException(502, f"Model error during compaction: {e}")
    if summary is None:
        return {"messages": new_msgs, "summary": "(conversation too short to compact)"}
    return {"messages": new_msgs, "summary": summary}
