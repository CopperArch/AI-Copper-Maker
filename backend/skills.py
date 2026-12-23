"""Skills, lessons and the system prompt built from them."""
import json
import re
import uuid
from datetime import datetime
from pathlib import Path

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel

import cloud
import core

router = APIRouter()

def _load_skill_content(skill_name: str) -> str:
    """Load a skill's full instructions from skills.json by name. Returns
    the instructions text or empty string if not found."""
    for s in core._load_json_list(core.SKILLS_FILE):
        if s.get("name", "").strip().lower() == skill_name.strip().lower():
            return s.get("instructions", "")
    return ""

# ── humanizer_academic (vendored skill, MIT, github.com/matsuikentaro1/
# humanizer_academic) ──────────────────────────────────────────────────────────
# The full SKILL.md ships in skills/humanizer_academic/SKILL.md and is
# registered into the user's skill library at startup by
# _register_builtin_skills() (which picks up every skills/<name>/SKILL.md) —
# that's what get_skill serves for on-demand "humanize this text" requests.
# The automatic pre-save pass (write_file/edit_file on prose) uses
# _HUMANIZER_CORE instead: the full skill is ~13k tokens and would crowd out
# the text being edited on local models, so the distilled core carries the
# operational rules.

PROSE_EXTS = {".md", ".txt", ".rst", ".tex"}

_HUMANIZER_CORE = """You are a prose editor that removes signs of AI-generated writing so the text reads as naturally and professionally human-written. Apply these rules, in order:

1. SENTENCE RHYTHM FIRST (highest impact): mix short (<15 words) and long (>30 words) sentences. Vary how sentences open — prepositional phrases, subordinate clauses, connectives — instead of starting every sentence with the subject.
2. ZERO em dashes: replace with commas, parentheses, or split sentences. No exceptions. No curly quotes, no Title Case headings.
3. Remove AI-tell vocabulary: pivotal, crucial, landscape, evolving landscape, groundbreaking, showcases, profound, comprehensive, holistic, multifaceted, underscore(s), delve, foster, navigate (metaphorical), leverage (as a verb), realm, tapestry, testament to, "It is important to note", "In conclusion". "Additionally" at most once per paragraph.
4. Copula avoidance becomes "is": "serves as / standing as / representing" -> "is".
5. No "not only X but also Y" (write "X and Y") and no decorative rule-of-three lists.
6. Term consistency: the same construct keeps the same term throughout.
7. Filler becomes plain: "in order to"->"to", "due to the fact that"->"because", "despite the fact that"->"although".
8. Hedge sensibly: keep one or two real hedges, remove stacked ones ("may suggest ... have the potential to").
9. Vague attributions ("studies have shown", "experts argue") without a citation become specific or are cut. Cut significance inflation ("a pivotal challenge in the evolving landscape") and content-free verdicts ("this is a noteworthy finding").
10. Ornamental intensifiers out (markedly, critically, remarkably, strikingly); functional ones stay (slightly, consistently, approximately). Remove intensifiers only as part of rhythm restructuring, never alone.
11. State each claim once: cut "in other words / that is / essentially" restatements.
12. PRESERVE real writing: However, Although, Whereas, Thus, Notably, Furthermore, "Based on these results"; citations; legitimate hedging; correct terminology. This is editing, not flattening — do not over-trim.
13. Keep facts, numbers, citations, and the author's meaning EXACTLY. Rewrite style, never content.

Return ONLY the fully rewritten text — no commentary, no before/after, no markdown fences."""

def _humanize_enabled() -> bool:
    """config.json "humanize_on_save": false turns the automatic pre-save
    pass off. Default on — the skill runs on every prose save."""
    return core.load_config().get("humanize_on_save", True) is not False

async def _humanize_text(model: str, text: str) -> str:
    """One LLM pass applying the humanizer_academic skill's core rules.
    Returns the ORIGINAL text on any failure or implausible output — the
    humanizer is best-effort and must never block or corrupt a save."""
    if not text.strip() or len(text) > 60_000 or not model:
        return text
    try:
        out = (await cloud._llm_complete(model, [
            {"role": "system", "content": _HUMANIZER_CORE},
            {"role": "user", "content":
                "Rewrite this text to remove AI-writing patterns. "
                "Return ONLY the rewritten text, nothing else:\n\n" + text},
        ], timeout=180)).strip()
        if out and len(out) > len(text) * 0.5:
            return out
        return text
    except Exception:
        return text

async def _register_builtin_skills():
    """Registers every in-tree skill (skills/<name>/SKILL.md) as a builtin,
    then bulk-imports every Claude-format SKILL.md found under skills/vendor/
    (cloned third-party collections; the dir is gitignored). Idempotent by
    name — drop a new skill dir in skills/ (or a new vendor repo in) and
    restart, and it appears. Called from the lifespan (this app's
    @app.on_event handlers never fire)."""
    try:
        skills_root = Path(__file__).parent.parent / "skills"
        skills = core._load_json_list(core.SKILLS_FILE)
        for d in sorted(skills_root.iterdir()):
            skill_file = d / "SKILL.md"
            if not d.is_dir() or d.name == "vendor" or not skill_file.is_file():
                continue
            name, desc, body = _parse_skill_md(skill_file)
            if not name or any(s.get("name") == name for s in skills):
                continue
            skills.append({
                "id": uuid.uuid4().hex[:12],
                "name": name,
                "description": desc or f"Builtin skill ({name})",
                "instructions": body,
                "source": "builtin",
            })
        if len(skills) > len(core._load_json_list(core.SKILLS_FILE)):
            core._save_json_list(core.SKILLS_FILE, skills)
    except Exception:
        pass
    _import_vendor_skills()

# Import preference order — first repo to define a skill name wins, so the
# focused collections take precedence over the big aggregates.
_VENDOR_ORDER = ["agent-skills", "superpowers", "marketingskills", "nvidia-skills",
                 "scientific-agent-skills", "awesome-llm-apps", "awesome-claude-skills",
                 "wondelai-skills", "browser-act-skills", "gsap-skills", "expo-skills",
                 "finance-skills", "openskills", "ai-marketing-skills",
                 "supabase-agent-skills", "binance-skills-hub", "agentHack-skills",
                 "heckit"]

def _parse_skill_md(path: Path):
    """Tolerant Claude-skills frontmatter parser: name/description when the
    YAML cooperates, sensible fallbacks (parent dir name, first body line)
    when it doesn't. Returns (name, description, full_text)."""
    text = path.read_text(encoding="utf-8", errors="replace")
    name, desc = "", ""
    m = re.match(r"^---\s*\n(.*?)\n---\s*\n?(.*)$", text, re.DOTALL)
    if m:
        fm, _ = m.group(1), m.group(2)
        nm = re.search(r"^name:\s*(.+)$", fm, re.MULTILINE)
        if nm:
            name = nm.group(1).strip().strip("\"'")
        dm = re.search(r"^description:\s*(.+?)(?=^\s*\w[\w-]*:|\Z)", fm, re.MULTILINE | re.DOTALL)
        if dm:
            raw = dm.group(1).strip()
            if raw in ("|", ">", "|-", ">-", "|+", ">+"):
                block = []
                for ln in fm[dm.end():].splitlines():
                    if ln.strip() and not ln.startswith((" ", "\t")):
                        break
                    block.append(ln.strip())
                desc = " ".join(x for x in block if x)
            else:
                desc = " ".join(x.strip() for x in raw.splitlines() if x.strip())
    if not name:
        name = (path.stem if path.parent.name == "agents" or path.name.endswith(".agent.md")
                else path.parent.name)
    if not desc:
        for ln in text.splitlines():
            s = ln.strip().lstrip("#").strip()
            if s and not s.startswith("---"):
                desc = s
                break
    return name.strip()[:120], desc.strip()[:500], text

def _import_vendor_skills() -> int:
    """Scans skills/vendor/ for Claude-format SKILL.md files (kind=skill)
    and agent definition .md files (kind=agent: */agents/*.md, *.agent.md)
    and registers any name not already in the library. Returns the number
    added (0 on a repeat boot)."""
    vendor = Path(__file__).parent.parent / "skills" / "vendor"
    if not vendor.is_dir():
        return 0

    def _repo_md(repo: Path):
        if not repo.is_dir():
            return []
        return [p for p in repo.rglob("*.md") if ".git" not in p.parts]

    def _is_agent_md(p: Path) -> bool:
        return (p.name.endswith(".agent.md") or p.parent.name == "agents") \
            and p.name != "SKILL.md" and not p.name.lower().startswith("readme")

    skill_paths, agent_paths = [], []
    repos = [vendor / r for r in _VENDOR_ORDER]
    repos += [d for d in sorted(vendor.iterdir())
              if d.is_dir() and d.name not in _VENDOR_ORDER and d.name != ".git"]
    for repo in repos:
        skill_paths += [p for p in _repo_md(repo) if p.name == "SKILL.md"]
    for repo in repos:
        agent_paths += [p for p in _repo_md(repo) if _is_agent_md(p)]
    if not skill_paths and not agent_paths:
        return 0

    skills = core._load_json_list(core.SKILLS_FILE)
    existing = {str(s.get("name", "")).lower() for s in skills}
    added = 0

    def _register(path: Path, kind: str):
        nonlocal added
        if added >= 3000:
            return
        try:
            name, desc, text = _parse_skill_md(path)
        except Exception:
            return
        if kind == "agent" and not re.search(r"^name:", text[:600], re.MULTILINE):
            name = path.name[:-len(".agent.md")] if path.name.endswith(".agent.md") else path.stem
        if not name or name.lower() in existing or len(text) < 80:
            return
        skills.append({
            "id": uuid.uuid4().hex[:12],
            "name": name,
            "description": desc or "(imported skill — fetch instructions for details)",
            "instructions": text,
            "kind": kind,
            "source": f"agent:{path.relative_to(vendor).parts[0]}" if kind == "agent"
                      else f"imported:{path.relative_to(vendor).parts[0]}",
            "created_at": datetime.now().isoformat(),
        })
        existing.add(name.lower())
        added += 1

    for path in skill_paths:
        _register(path, "skill")
    for path in agent_paths:
        _register(path, "agent")
    if added:
        core._save_json_list(core.SKILLS_FILE, skills)
    return added

class Lesson(BaseModel):
    id: str = ""
    title: str
    lesson: str
    why: str = ""

@router.get("/api/lessons")
async def list_lessons():
    return {"lessons": core._load_json_list(core.LESSONS_FILE)}

@router.post("/api/lessons")
async def add_lesson(lesson: Lesson):
    lessons = core._load_json_list(core.LESSONS_FILE)
    data = lesson.model_dump()
    data["id"] = data["id"] or uuid.uuid4().hex[:12]
    data["added"] = datetime.now().date().isoformat()
    lessons.append(data)
    core._save_json_list(core.LESSONS_FILE, lessons)
    return {"ok": True, "lesson": data}

@router.put("/api/lessons/{lesson_id}")
async def update_lesson(lesson_id: str, lesson: Lesson):
    lessons = core._load_json_list(core.LESSONS_FILE)
    for i, l in enumerate(lessons):
        if l.get("id") == lesson_id:
            data = lesson.model_dump()
            data["id"] = lesson_id
            data["added"] = l.get("added", datetime.now().date().isoformat())
            lessons[i] = data
            core._save_json_list(core.LESSONS_FILE, lessons)
            return {"ok": True, "lesson": data}
    raise HTTPException(404, "Lesson not found")

@router.delete("/api/lessons/{lesson_id}")
async def delete_lesson(lesson_id: str):
    lessons = [l for l in core._load_json_list(core.LESSONS_FILE) if l.get("id") != lesson_id]
    core._save_json_list(core.LESSONS_FILE, lessons)
    return {"ok": True}


class Skill(BaseModel):
    id: str = ""
    name: str
    description: str
    instructions: str
    source: str = "manual"

class LearnSkillRequest(BaseModel):
    model: str
    context: str

@router.get("/api/skills")
async def list_skills():
    return {"skills": core._load_json_list(core.SKILLS_FILE)}

@router.post("/api/skills")
async def add_skill(skill: Skill):
    skills = core._load_json_list(core.SKILLS_FILE)
    data = skill.model_dump()
    data["id"] = uuid.uuid4().hex[:12]
    data["created_at"] = datetime.now().isoformat()
    skills.append(data)
    core._save_json_list(core.SKILLS_FILE, skills)
    return {"ok": True, "skill": data}

@router.put("/api/skills/{skill_id}")
async def update_skill(skill_id: str, skill: Skill):
    skills = core._load_json_list(core.SKILLS_FILE)
    for i, s in enumerate(skills):
        if s.get("id") == skill_id:
            data = skill.model_dump()
            data["id"] = skill_id
            data["created_at"] = s.get("created_at", datetime.now().isoformat())
            skills[i] = data
            core._save_json_list(core.SKILLS_FILE, skills)
            return {"ok": True, "skill": data}
    raise HTTPException(404, "Skill not found")

@router.delete("/api/skills/{skill_id}")
async def delete_skill(skill_id: str):
    skills = [s for s in core._load_json_list(core.SKILLS_FILE) if s.get("id") != skill_id]
    core._save_json_list(core.SKILLS_FILE, skills)
    return {"ok": True}

@router.post("/api/skills/learn")
async def learn_skill(req: LearnSkillRequest):
    prompt = f"""Summarize the following into a reusable "skill" — a named playbook the AI can follow again for similar future requests. Respond with ONLY a JSON object (no other text, no markdown fences): {{"name": string (short, 2-5 words), "description": string (one sentence — used to decide when this skill applies), "instructions": string (step-by-step instructions the AI should follow when this skill is invoked)}}.

Content to learn from:
{req.context[:6000]}"""
    try:
        content = await cloud._llm_complete(req.model, [{"role": "user", "content": prompt}])
    except Exception as e:
        raise HTTPException(502, f"Model error: {e}")

    match = re.search(r'\{.*\}', content, re.DOTALL)
    if match:
        try:
            draft = json.loads(match.group(0))
            return {
                "name": str(draft.get("name", ""))[:100],
                "description": str(draft.get("description", ""))[:300],
                "instructions": str(draft.get("instructions", "")),
            }
        except json.JSONDecodeError:
            pass
    raise HTTPException(502, "Could not parse a skill from the model's response — try again or edit manually.")


class TitleRequest(BaseModel):
    model: str
    text: str

@router.post("/api/title")
async def generate_title(req: TitleRequest):
    """3-6 word conversation title (opencode/ChatGPT-style auto session names).
    Deliberately tiny prompt, tiny max answer, and a hard strip of quotes/
    markup so a chatty local model can't turn it into a paragraph."""
    prompt = ("Write a 3-6 word title (no quotes, no punctuation at the ends, Title Case) "
              "summarizing what this conversation is about. Respond with ONLY the title.\n\n"
              + req.text[:3000])
    try:
        title = (await cloud._llm_complete(req.model, [{"role": "user", "content": prompt}], timeout=60)).strip()
    except Exception as e:
        raise HTTPException(502, f"Model error: {e}")
    title = title.strip('"\'` \n\r\t').split("\n")[0][:60]
    if not title:
        raise HTTPException(502, "Empty title")
    return {"title": title}


def build_system_prompt(base: str) -> str:
    # Local models otherwise have no way to know "today" and fall back to a
    # guess from their training data (confirmed live: asked for today's date
    # with nothing injected, the model guessed a date from 2023) — so always
    # tell it the real current date/time regardless of which skills exist.
    # Hour precision, deliberately: a minute-precision timestamp here changes
    # the system prompt every minute, which kills the llama.cpp KV prefix
    # cache reuse for the ~8.5k tokens that follow it (every agent turn then
    # pays the full prefill again). Direct "what time is it" queries never
    # reach the model — _deterministic_date_answer answers them from the clock.
    now = datetime.now().strftime("%A, %Y-%m-%d %H:00")
    base = f"{base}\n\nThe current date and time is approximately {now} (hour precision). Use this as ground truth for any question about today's date, time, or relative dates — do not guess from your training data."

    skills = core._load_json_list(core.SKILLS_FILE)
    if not skills:
        return base
    # The library can hold 1000+ skills (imported collections live in
    # skills/vendor/) — listing every one in the prompt would eat the local
    # models' 16k window. Show a bounded, prioritized slice (manual > builtin
    # > imported > auto, newest first) and hint the rest exist by name: the
    # full library is always reachable through get_skill.
    _prio = {"manual": 3, "builtin": 2, "": 2, "imported": 1}
    ranked = sorted(
        skills,
        key=lambda s: (_prio.get(str(s.get("source", "")).split(":")[0], 1),
                       str(s.get("created_at", "")), s.get("name", "")),
        reverse=True)
    agents = [s for s in ranked if s.get("kind") == "agent"][:40]
    shown = [s for s in ranked if s.get("kind") != "agent"][:80]
    directory = "\n".join(
        f"- {s['name']}: {str(s.get('description', ''))[:160]}"
        for s in shown if s.get("name"))
    agent_dir = "\n".join(
        f"- {s['name']}: {str(s.get('description', ''))[:160]}"
        for s in agents if s.get("name"))
    more = len(skills) - len(shown) - len(agents)
    more_note = f"\n(and {more} more — call get_skill with an exact name if you know one)" if more > 0 else ""
    agents_section = ""
    if agent_dir:
        agents_section = f"""

Specialist subagents: call the task tool with {{"description": "...", "agent": "<exact name>"}} and that specialist's persona will drive a fresh subagent with the same tools (no sudo). Delegate to one whenever the request matches its specialty instead of doing it yourself.
Available agents:
{agent_dir}"""
    return f"""{base}

You have access to a library of saved skills (reusable playbooks). If the user's request matches one, call the get_skill tool with its exact name to fetch full instructions before proceeding.

Available skills:
{directory}{more_note}{agents_section}"""


def _relevant_skills_hint(text: str) -> str:
    """Cheap keyword-overlap match between the user's request and the skill/
    agent directory — surfaces the most relevant entries by name so the
    model fetches (get_skill) or delegates (task agent=) without being told
    to. No LLM call, just substring matching over names+descriptions."""
    if not text:
        return ""
    skills = core._load_json_list(core.SKILLS_FILE)
    if len(skills) > 3000:
        skills = skills[-3000:]
    words = set(re.findall(r"[a-z][a-z0-9-]{2,}", text.lower()))
    if not words:
        return ""
    scored = []
    for s in skills:
        hay = f"{s.get('name', '')} {s.get('description', '')}".lower()
        if len(hay) < 5:
            continue
        score = sum(1 for w in words if w in hay)
        if score >= 3:
            scored.append((score, s.get("kind", "skill"), s.get("name", "")))
    if not scored:
        return ""
    scored.sort(key=lambda x: -x[0])
    lines = ["The request seems related to these library entries — fetch them (get_skill) before starting, or delegate to the agent ones (task with agent=):"]
    lines += [f"- {name} ({kind})" for _, kind, name in scored[:3]]
    return "\n".join(lines)
