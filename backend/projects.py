"""App analyzer, project generator and saved projects."""
import json
import re
import uuid
from datetime import datetime
from pathlib import Path

from fastapi import APIRouter, HTTPException
from fastapi.responses import StreamingResponse
from pydantic import BaseModel

import apk
import cloud
import code_runner
import core
import files_api

router = APIRouter()

class AnalyzeRequest(BaseModel):
    model: str
    app_name: str
    category: str
    description: str
    reviews: str = ""
    price_target: str = "free with premium"
    clone_mode: bool = False
    apk_context: str = ""

class GenerateRequest(BaseModel):
    model: str
    app_name: str
    platform: str = "react-native"
    features: list[str] = []
    game_rules: str = ""

class SaveProjectRequest(BaseModel):
    app_name: str
    content: str
    save_dir: str = ""


# ── App Analyzer ───────────────────────────────────────────────────────────────

@router.post("/api/analyze")
async def analyze_app(req: AnalyzeRequest):
    if req.clone_mode:
        prompt = f"""The user wants an app that replicates "{req.app_name}" as closely as possible —
full feature parity with the real thing, NOT a simplified "MVP" and NOT a
differentiated competitor. Do not propose cutting scope, do not suggest a
different pricing model, and do not shrink the feature list for a "v1" —
the goal is an identical clone.

REFERENCE APP: {req.app_name}
CATEGORY: {req.category}
ADDITIONAL DESCRIPTION FROM USER: {req.description or "Not provided — rely on your own knowledge of this real app."}
KNOWN ISSUES (context only, do not use to cut scope): {req.reviews or "Not provided"}
PLATFORM / PRICING NOTE: {req.price_target}
{f'''
REAL APK ANALYSIS (ground truth extracted from an actual installed copy of
this app — treat this as more reliable than your own memory wherever they
disagree, and make sure every screen/permission/component implied by this
shows up in your feature inventory):
{req.apk_context}
''' if req.apk_context else ""}
Provide:

## 1. Complete Feature Inventory
Exhaustively list EVERY feature/module the real "{req.app_name}" actually
has, grouped by area (core workflows, reporting, integrations, admin/settings,
platform-specific extras, etc). Use your own real knowledge of this app{" plus the real APK analysis above" if req.apk_context else ""}.
Do not omit advanced or niche features for brevity.

## 2. Data Model
The core entities/tables needed to support that full feature list.

## 3. Technical Architecture
- Platform recommendation (React Native/Flutter/PWA) and why
- Key libraries/APIs needed to cover every feature in section 1
- Backend requirements

## 4. Complete Project Scaffold
Full file structure and real, working starter code implementing as much of
the feature list in section 1 as possible — not just a couple of demo
screens. Use exactly this format per file so it can be parsed and saved
automatically:
=== FILE: path/to/filename.ext ===
[complete file content]
=== END FILE ===

## 5. Feature List
Repeat the full feature list from section 1 as a plain checklist, one
feature per line, inside a fenced code block tagged `features` (this is
machine-parsed to seed the Project Generator, so keep each line short and
plain, no numbering/bullets):
```features
feature one
feature two
```"""
    else:
        prompt = f"""Analyze this app opportunity and create a full development plan:

APP: {req.app_name}
CATEGORY: {req.category}
DESCRIPTION: {req.description}
USER COMPLAINTS/REQUESTS FROM REVIEWS:
{req.reviews or "Not provided"}
PRICING MODEL: {req.price_target}

Provide:

## 1. Market Analysis
- What users hate about existing apps
- Your competitive advantage

## 2. Core Features (MVP)
List the essential features to ship first

## 3. Monetization Strategy
How to price and upsell given the target price

## 4. Technical Architecture
- Platform recommendation (React Native/Flutter/PWA)
- Key libraries and APIs needed
- Backend requirements (if any)

## 5. Complete Project Scaffold
Provide the full file structure and starter code for the main screens.
Include real, working code — not pseudocode.

## 6. App Store Listing
- Suggested app name (unique, searchable)
- Short description (80 chars)
- Full description optimized for ASO
- 5 keyword suggestions"""

    messages = [
        {"role": "system", "content": "You are an expert mobile app developer and ASO specialist. Always provide complete, working code."},
        {"role": "user", "content": prompt}
    ]
    return StreamingResponse(cloud._stream_chat_ndjson(req.model, messages, timeout=300), media_type="application/x-ndjson")


# ── Project Generator ──────────────────────────────────────────────────────────

@router.post("/api/generate")
async def generate_project(req: GenerateRequest):
    features_str = "\n".join(f"- {f}" for f in req.features) if req.features else "- Core app functionality"

    # Left to its own memory the model routinely picks a long-outdated SDK
    # (confirmed live: two separate generations came back pinned to Expo SDK
    # 43 and 48, both years old) whose own dependency tree has since been
    # partly pulled from npm entirely — `npm install` then fails outright.
    # Pinning current, real, known-good versions here removes that guesswork
    # for the one thing most likely to break the whole project; anything
    # else missing/wrong still gets caught by the install-time auto-repair
    # and guaranteed-web-deps steps in /api/project/run.
    version_guidance = ""
    if req.platform == "react-native":
        version_guidance = """
IMPORTANT — package.json must pin these exact, real, currently-supported
core versions (do NOT use an older Expo SDK from memory — older SDKs'
own sub-dependencies are routinely no longer published on npm at all and
will fail to install):
"expo": "~52.0.0"
"react": "18.3.1"
"react-native": "0.76.5"
Only add further packages beyond expo/react/react-native if a required
feature actually needs one, and only packages you're confident really exist
on npm — prefer something already bundled with Expo over inventing a new
dependency you're not sure is real.
"""

    if req.platform in ("desktop", "game"):
        version_guidance = """
This is a CROSS-PLATFORM DESKTOP app for Linux, Windows and macOS, built
with Electron. Requirements:
- package.json: "main": "main.js", scripts: {"start": "electron ."},
  devDependencies: {"electron": "latest"} — use "latest" for electron so
  npm resolves a real current version at install time (an invented old
  pin can miss published builds; the auto-repair loop will catch strays).
- main.js: app/BrowserWindow (1200x800, webPreferences: contextIsolation
  true, preload: path.join(__dirname, "preload.js")), app.whenReady(),
  proper window-all-closed/activate handling for all three OSes.
- preload.js: minimal contextBridge surface the app needs (no nodeIntegration
  in the renderer).
- index.html + assets/ + renderer JS/CSS: the whole app UI as plain HTML/JS
  (no build step — everything loaded locally, no CDN dependency).
- README.md: run instructions for all three OSes (identical: npm install &&
  npx electron .), plus optional packaging notes (electron-builder →
  .AppImage/.deb on Linux, NSIS .exe on Windows, .dmg on macOS) WITHOUT
  adding electron-builder to package.json.
No server, no network requirement — everything works offline after install.
"""

    if req.platform == "game":
        version_guidance += f"""
It is an ORIGINAL GAME in the same genre as {req.app_name}, for people who enjoy that kind of game:
- Give it its own title, setting, characters, story, levels, look and music. Nothing in
  it may be named after, drawn like or laid out like {req.app_name}, or use a title, place
  or character from any game of that series. The name above only says which genre is
  meant: use your own title everywhere, also in package.json and README.md.
- Take from the genre what makes it fun: the kind of rules, controls, pace and
  difficulty curve players expect. Put speeds, timings and scores in config.js.
- Choose a scope that you can finish completely, and make that part polished.
- index.html holds no game code of its own. It loads the game with plain <script> tags, so it also runs by opening
  index.html in a browser. No modules, no build step, no game engine to download.
- Draw on a <canvas>, scaled to the window without blurring. Use a
  fixed time step, so that the speed is the same on every screen.
- The player and everything else start on free ground, never inside a wall or a building: check it against the same
  function that decides what is solid.
- Title screen, pause, game over, high score kept in localStorage, keyboard and gamepad.
- Draw all graphics in code and make all sounds and music with Web Audio.
- There are no picture or sound files, so use no Image, drawImage of a file, or Audio.
  Every car, person, building and item has a draw function made of several shapes and colours.
"""
        if req.game_rules:
            version_guidance += f"""
ABOUT THE GENRE (how {req.app_name} is played; learn from it, do not copy its content):
{req.game_rules}
"""

    includes = """- package.json, main.js, preload.js, index.html, config.js and game.js with the whole game
- README.md with the controls and how to start it""" if req.platform == "game" else """- package.json with all dependencies
- App.js / App.tsx entry point
- All screen components
- Navigation setup
- Any required API service files
- README.md with setup instructions"""

    prompt = f"""Generate a complete, ready-to-run {req.platform} project for: {f"an original game, in the genre of {req.app_name}" if req.platform == "game" else req.app_name}

Required features:
{features_str}
{version_guidance}
Output the complete project as a series of files. For each file use this format:
=== FILE: path/to/filename.ext ===
[complete file content]
=== END FILE ===

Include:
{includes}
- A small, visible "Powered by AI Copper Maker" credit with the link
  https://github.com/CopperArch/AI-Copper-Maker somewhere sensible in the app's UI
  (e.g. a Settings or About screen footer) — not intrusive, just present.

Write production-quality code, not demos."""

    messages = [
        {"role": "system", "content": core.UNCENSORED_SYSTEM},
        {"role": "user", "content": prompt}
    ]
    return StreamingResponse(cloud._stream_chat_ndjson(req.model, messages, timeout=600), media_type="application/x-ndjson")


# ── Save Project ───────────────────────────────────────────────────────────────

def _parse_file_blocks(content: str) -> list[tuple[str, str]]:
    """Extracts (path, content) pairs from a model's freeform response, tried
    in order from strictest to loosest — used by both /api/save-project and
    the Projects tab's "Apply changes" action so multi-file rewrites only
    have to be parsed correctly in one place."""
    file_pattern = re.compile(
        r'===\s*FILE:\s*(.+?)\s*===\n(.*?)===\s*END FILE\s*===',
        re.DOTALL
    )
    # Models like to put a ``` fence around the file inside the markers too.
    # In a script it even parses, as a template string that does nothing.
    matches = [(name, re.sub(r"\A\s*(`{3,})[\w+.-]*[ \t]*\n((?:(?!^\1).)*)^\1\s*\Z", r"\2", text, flags=re.DOTALL | re.MULTILINE))
               for name, text in file_pattern.findall(content)]

    if not matches:
        # Some local models wrap the primary === FILE: === convention in
        # their own markdown heading/bold decoration instead of following it
        # literally — e.g. "#### **FILE: path/to/file.ext ===**" — confirmed
        # live (llm-coder-uncensored:14b does this routinely). Tried right
        # after the exact-format pattern above and before the two looser
        # heuristics below: those aren't anchored to an actual "FILE:"
        # marker, so against this exact shape they silently matched unrelated
        # markdown (a fence-to-fence span landing on "### **END FILE**", the
        # "# Credits" heading) and wrote garbage filenames with the wrong
        # content — confirmed live, this produced a save that looked
        # successful but silently dropped every real file.
        decorated_file_pattern = re.compile(
            r'FILE:\s*\**`?([^\n`*]+?)`?\**\s*(?:===)?\s*\**\s*\n+`{3,}[a-zA-Z0-9_+-]*\s*\n(.*?)`{3,}',
            re.DOTALL
        )
        matches = decorated_file_pattern.findall(content)

    if not matches:
        fence_pattern = re.compile(
            r'(?:#+\s*)?`{3,}(?:\w+)?\s*\n(?://|#|<!--)\s*(.+?)\s*(?:-->)?\n(.*?)`{3,}',
            re.DOTALL
        )
        matches = fence_pattern.findall(content)

    if not matches:
        # Another common model output shape: a markdown heading naming the
        # file, immediately followed by a fenced code block (filename is
        # NOT repeated as a comment inside the fence, unlike the pattern above).
        heading_pattern = re.compile(
            r'#{1,6}\s+\**`?([^\n`*]+\.\w+)`?\**\s*\n+`{3,}[a-zA-Z0-9_+-]*\s*\n(.*?)`{3,}',
            re.DOTALL
        )
        matches = heading_pattern.findall(content)

    return matches


@router.post("/api/save-project")
async def save_project(req: SaveProjectRequest):
    cfg = core.load_config()
    configured = Path(cfg.get("save_dir", core.DEFAULT_SAVE_DIR)).expanduser().resolve()
    base = Path(req.save_dir or str(configured)).expanduser().resolve()
    # The request's save_dir must be at (or inside) the configured workspace.
    # An unvalidated client-chosen root would let any local process — or any
    # webpage, since this API serves the browser — write arbitrary files
    # anywhere the user can write (~/.bashrc, systemd user units, etc.).
    if not base.is_relative_to(configured):
        raise HTTPException(403, "Save directory must be the configured workspace (or inside it)")

    folder_name = re.sub(r'[^\w\s-]', '', req.app_name).strip().replace(' ', '-')
    if not folder_name:
        # An empty app name sanitizes to "" and project_dir collapses to the
        # workspace root itself — every "project file" would then be written
        # straight into the save dir's top level.
        raise HTTPException(422, "App name is empty — refusing to write into the workspace root")
    project_dir = (base / folder_name).resolve()

    matches = _parse_file_blocks(req.content)
    if not matches:
        raise HTTPException(status_code=422, detail="No parseable file blocks found in output")

    saved = []
    refused = []
    for rel_path, content in matches:
        target = (project_dir / rel_path.strip()).resolve()
        if not target.is_relative_to(project_dir):
            # say so rather than dropping it silently — a "successful" save
            # that quietly skipped files is worse than an honest refusal.
            refused.append(rel_path.strip())
            continue
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content.strip() + "\n", encoding="utf-8", newline="\n")
        saved.append(str(target.relative_to(project_dir)))

    # The prompt asks the model to credit AI Copper Maker somewhere in the app's own
    # UI, but that's only ever best-effort (freeform generated code, no
    # guarantee it complied) — so always guarantee it in the README too,
    # regardless of what the model actually produced.
    ATTRIBUTION = (
        "\n\n---\n\nBuilt with [AI Copper Maker](https://github.com/CopperArch/AI-Copper-Maker) "
        "— a local, self-hosted AI coding studio.\n"
    )
    readme_rel = next((p for p in saved if Path(p).name.lower() == "readme.md"), None)
    if readme_rel:
        readme_path = project_dir / readme_rel
        readme_path.write_text(readme_path.read_text(encoding="utf-8") + ATTRIBUTION, encoding="utf-8", newline="\n")
    else:
        readme_path = project_dir / "README.md"
        readme_path.write_text(f"# {req.app_name}\n{ATTRIBUTION}", encoding="utf-8", newline="\n")
        saved.append("README.md")

    return {"saved": saved, "project_dir": str(project_dir), "file_count": len(saved),
            "refused": refused}


# ── Code Projects (Chat's "Projects" tab) ───────────────────────────────────────
# Distinct from Generate Project's on-disk "Load Saved Project" above (which
# lists real folders under the configured save_dir) — these are code
# snippets/scaffolds that came out of a Chat conversation, tracked in their
# own JSON file exactly like skills.json/lessons.json, and kept until the
# user deletes them (not tied to any workspace folder). One project per
# source conversation: each new assistant code block in that chat updates
# the same project rather than creating a new one.

CODE_PROJECTS_FILE = Path(__file__).parent.parent / "code_projects.json"

class CodeProjectFile(BaseModel):
    path: str
    content: str

class CodeProject(BaseModel):
    id: str = ""
    name: str
    language: str = ""
    files: list[CodeProjectFile] = []
    source_conversation_id: str = ""

class CaptureCodeProjectRequest(BaseModel):
    conversation_id: str = ""
    name: str
    language: str = ""
    files: list[CodeProjectFile]

class ProjectAnalyzeRequest(BaseModel):
    model: str
    action: str  # "bugs" | "improve" | "features" | "suggest"
    instruction: str = ""

class ApplyProjectFilesRequest(BaseModel):
    content: str

@router.get("/api/code-projects")
async def list_code_projects():
    return {"projects": core._load_json_list(CODE_PROJECTS_FILE)}

@router.post("/api/code-projects/capture")
async def capture_code_project(req: CaptureCodeProjectRequest):
    """Called by the Chat tab right after each assistant turn that contains
    code — upserts by source_conversation_id so an evolving back-and-forth
    in one chat keeps updating a single project instead of spawning a new
    one per message."""
    projects = core._load_json_list(CODE_PROJECTS_FILE)
    now = datetime.now().isoformat()
    files = [f.model_dump() for f in req.files]
    existing = next(
        (p for p in projects if req.conversation_id and p.get("source_conversation_id") == req.conversation_id),
        None,
    )
    if existing:
        existing["files"] = files
        existing["language"] = req.language or existing.get("language", "")
        existing["name"] = req.name or existing.get("name", "")
        existing["updated_at"] = now
        core._save_json_list(CODE_PROJECTS_FILE, projects)
        return {"ok": True, "project": existing}

    data = {
        "id": uuid.uuid4().hex[:12],
        "name": req.name,
        "language": req.language,
        "files": files,
        "source_conversation_id": req.conversation_id,
        "created_at": now,
        "updated_at": now,
    }
    projects.append(data)
    core._save_json_list(CODE_PROJECTS_FILE, projects)
    return {"ok": True, "project": data}

@router.put("/api/code-projects/{project_id}")
async def update_code_project(project_id: str, req: CodeProject):
    projects = core._load_json_list(CODE_PROJECTS_FILE)
    for i, p in enumerate(projects):
        if p.get("id") == project_id:
            data = req.model_dump()
            data["id"] = project_id
            data["created_at"] = p.get("created_at", datetime.now().isoformat())
            data["updated_at"] = datetime.now().isoformat()
            data["source_conversation_id"] = p.get("source_conversation_id", "")
            projects[i] = data
            core._save_json_list(CODE_PROJECTS_FILE, projects)
            return {"ok": True, "project": data}
    raise HTTPException(404, "Project not found")

@router.delete("/api/code-projects/{project_id}")
async def delete_code_project(project_id: str):
    projects = [p for p in core._load_json_list(CODE_PROJECTS_FILE) if p.get("id") != project_id]
    core._save_json_list(CODE_PROJECTS_FILE, projects)
    return {"ok": True}

def _get_code_project_or_404(project_id: str) -> dict:
    proj = next((p for p in core._load_json_list(CODE_PROJECTS_FILE) if p.get("id") == project_id), None)
    if not proj:
        raise HTTPException(404, "Project not found")
    return proj

@router.post("/api/code-projects/{project_id}/execute")
async def execute_code_project(project_id: str):
    """Runs the project's primary file the same way the Code Runner tab
    does — reuses _execute_code_stream so C/C++/Rust/Go/C#/SQL all work here
    too, with no separate execution path to keep in sync."""
    proj = _get_code_project_or_404(project_id)
    files = proj.get("files") or []
    if not files:
        raise HTTPException(422, "Project has no files")
    code = files[0]["content"]
    language = proj.get("language") or "python"

    async def stream():
        async for kind, text in code_runner._execute_code_stream(language, code, timeout=30):
            if kind == "exit":
                yield json.dumps({"type": "exit", "code": text}) + "\n"
            else:
                yield json.dumps({"type": kind, "text": text}) + "\n"

    return StreamingResponse(stream(), media_type="application/x-ndjson")

def _project_code_blob(proj: dict) -> str:
    return "\n\n".join(
        f"=== FILE: {f['path']} ===\n{f['content']}\n=== END FILE ==="
        for f in proj.get("files", [])
    )

@router.post("/api/code-projects/{project_id}/analyze")
async def analyze_code_project(project_id: str, req: ProjectAnalyzeRequest):
    proj = _get_code_project_or_404(project_id)
    blob = _project_code_blob(proj)
    lang = proj.get("language") or "the project's language"
    rewrite_format = (
        "Respond with the complete rewritten file(s) (including any unchanged "
        "files) using exactly this format so it can be parsed and applied "
        "automatically:\n=== FILE: path/to/filename.ext ===\n[complete file "
        "content]\n=== END FILE ==="
    )

    if req.action == "bugs":
        prompt = (f"Review the following {lang} project for bugs, correctness issues, "
                   f"and edge cases it doesn't handle. List each issue you find with a "
                   f"short explanation and, where useful, the fix. Be specific and "
                   f"reference the actual code — don't give generic advice.\n\n{blob}")
    elif req.action == "suggest":
        prompt = (f"Suggest additional features or improvements that would make this "
                   f"{lang} project more complete, useful, or polished. List them as a "
                   f"short bullet list, each with a one-line rationale — don't write "
                   f"code, just ideas.\n\n{blob}")
    elif req.action == "improve":
        prompt = (f"Improve the following {lang} project — fix bugs, improve "
                   f"readability/performance/correctness — without changing its "
                   f"overall purpose. {rewrite_format}\n\n{blob}")
    elif req.action == "features":
        if not req.instruction.strip():
            raise HTTPException(422, "Describe the feature(s) to add")
        prompt = (f"Add the following feature(s) to this {lang} project: "
                   f"{req.instruction}\n\n{rewrite_format}\n\n{blob}")
    else:
        raise HTTPException(422, f"Unknown action: {req.action}")

    messages = [
        {"role": "system", "content": "You are an expert software engineer reviewing and improving real code."},
        {"role": "user", "content": prompt},
    ]
    return StreamingResponse(cloud._stream_chat_ndjson(req.model, messages, timeout=300), media_type="application/x-ndjson")


class AgentSuggestionsRequest(BaseModel):
    model: str

@router.post("/api/code-projects/{project_id}/agent-suggestions")
async def code_project_agent_suggestions(project_id: str, req: AgentSuggestionsRequest):
    """Proposes 3-5 concrete, ready-to-run agent tasks for this specific
    project — the "what would a senior dev do next with this codebase" list
    (bugs to fix, missing error handling, untested paths, obvious polish).
    Each suggestion's `task` field is written to be handed STRAIGHT to the
    autonomous agent as-is: self-contained, naming real files/lines from the
    blob, no 'maybe consider' hedging — the frontend renders them as
    one-click 'Run in Agent' cards."""
    proj = _get_code_project_or_404(project_id)
    blob = _project_code_blob(proj)
    lang = proj.get("language") or "the project's language"
    prompt = f"""Analyze this {lang} project and propose the 4 highest-value next tasks for an autonomous AI coding agent to do on it. Prioritize by real impact: actual bugs and unhandled errors first, then missing input/edge-case handling, then meaningful improvements or obvious missing features. Never propose busywork (comment additions, formatting, renaming for taste).

For each task, write `title` (3-6 words) and `task` — a fully self-contained instruction the agent can execute with zero extra context: name the exact file(s) and function(s) involved, what's wrong or missing, and what "done" looks like. Reference real identifiers from the code below, not generic placeholders.

Respond with ONLY a JSON array (no markdown fences, no other text), exactly this shape:
[{{"title": "...", "task": "..."}}, ...]

Project:
{blob[:60000]}"""
    try:
        content = (await cloud._llm_complete(req.model, [
            {"role": "system", "content": "You are an expert software engineer planning autonomous agent work."},
            {"role": "user", "content": prompt},
        ], timeout=120)).strip()
    except Exception as e:
        raise HTTPException(502, f"Model error: {e}")

    suggestions = []
    match = re.search(r'\[.*\]', content, re.DOTALL)
    if match:
        try:
            parsed = json.loads(match.group(0))
            if isinstance(parsed, list):
                for item in parsed:
                    if isinstance(item, dict) and item.get("title") and item.get("task"):
                        suggestions.append({
                            "title": str(item["title"])[:80],
                            "task": str(item["task"])[:600],
                        })
        except json.JSONDecodeError:
            pass
    if not suggestions:
        raise HTTPException(502, "Could not parse suggestions from the model's response — try again.")
    return {"suggestions": suggestions[:5]}

@router.post("/api/code-projects/{project_id}/apply")
async def apply_code_project_files(project_id: str, req: ApplyProjectFilesRequest):
    """Parses an Improve/Add Feature result's === FILE: === blocks (same
    parser /api/save-project uses) and overwrites the project's files with
    them — the explicit action a user takes after reviewing the diff-free
    rewrite, never automatic."""
    projects = core._load_json_list(CODE_PROJECTS_FILE)
    proj = next((p for p in projects if p.get("id") == project_id), None)
    if not proj:
        raise HTTPException(404, "Project not found")
    matches = _parse_file_blocks(req.content)
    if not matches:
        raise HTTPException(422, "No parseable file blocks found in output")
    proj["files"] = [{"path": path.strip(), "content": content.strip() + "\n"} for path, content in matches]
    proj["updated_at"] = datetime.now().isoformat()
    core._save_json_list(CODE_PROJECTS_FILE, projects)
    return {"ok": True, "project": proj}


# ── Load Saved Project (Generate Project's "Load" button) ──────────────────────
# Reconstructs a previously saved project back into the same === FILE: === /
# === END FILE === text the Generate tab already works with, so Save/Copy/Run
# Code all keep working unchanged on a reloaded project.

MAX_LOAD_FILE_BYTES = 512 * 1024  # matches the semantic-index file-size cap elsewhere

@router.get("/api/projects/list")
async def list_saved_projects():
    cfg = core.load_config()
    base = Path(cfg.get("save_dir", core.DEFAULT_SAVE_DIR)).expanduser().resolve()
    if not base.exists():
        return {"projects": []}
    projects = []
    for entry in files_api._safe_iterdir(base):
        if entry.is_dir() and entry.name not in files_api.NOISE_DIRS and entry.name not in ("uploads", "decompiled", apk.APK_UPLOAD_DIR_NAME):
            st = files_api._safe_stat(entry)
            projects.append({"name": entry.name, "modified": st.st_mtime if st else 0})
    projects.sort(key=lambda p: p["modified"], reverse=True)
    return {"projects": projects}

class LoadProjectRequest(BaseModel):
    name: str

@router.post("/api/projects/load")
async def load_project(req: LoadProjectRequest):
    cfg = core.load_config()
    base = Path(cfg.get("save_dir", core.DEFAULT_SAVE_DIR)).expanduser().resolve()
    project_dir = (base / req.name).resolve()
    if not project_dir.is_relative_to(base):
        raise HTTPException(403, "Path outside allowed directory")
    if not project_dir.is_dir():
        raise HTTPException(404, "Project not found")

    parts = []
    file_count = 0
    for f in sorted(files_api._safe_rglob(project_dir)):
        if f.is_symlink():
            continue
        st = files_api._safe_stat(f)
        if not st or st.st_size > MAX_LOAD_FILE_BYTES:
            continue
        try:
            content = f.read_text(encoding="utf-8")
        except (UnicodeDecodeError, OSError):
            continue  # skip binary/unreadable files (images, lockfiles, etc.)
        rel = f.relative_to(project_dir)
        parts.append(f"=== FILE: {rel} ===\n{content}\n=== END FILE ===")
        file_count += 1

    if not parts:
        raise HTTPException(422, "No readable text files found in this project")

    return {"content": "\n\n".join(parts), "project_dir": str(project_dir), "file_count": file_count}
