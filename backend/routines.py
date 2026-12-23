"""Scheduled AI tasks."""
import json
import re
import uuid
from datetime import datetime
from pathlib import Path

from apscheduler.schedulers.asyncio import AsyncIOScheduler
from apscheduler.triggers.cron import CronTrigger
from apscheduler.triggers.interval import IntervalTrigger
from fastapi import APIRouter, HTTPException
from pydantic import BaseModel

import agent
import cloud
import core

router = APIRouter()

# Routines (this module) need a scheduler running
# for the lifetime of the app. `_load_and_schedule_routines` is defined later
# in this module — Python resolves it at call time, well after the whole
# module has finished loading, so the forward reference here is safe.
scheduler: AsyncIOScheduler | None = None


# ── Routines: scheduled AI tasks ────────────────────────────────────────────────
# A routine runs the same tool-using agent loop as Agent mode, on a schedule,
# for as long as this backend process is running — there's no persistent
# service layer here, so a routine due while the app is closed simply won't
# fire (run launch.sh via a systemd user service for reliable scheduling).
#
# Creating one is a 3-step conversational flow, driven from the frontend:
#   1. interpret  — LLM reflects back what it understood + proposes a schedule
#   2. the user reviews: Agree / Change (re-interpret) / Cancel, then adjusts
#      the proposed time if needed
#   3. create — actually persists the routine and registers it with the
#      scheduler


ROUTINES_FILE = Path(__file__).parent.parent / "routines.json"

class RoutineInterpretRequest(BaseModel):
    model: str
    request: str

class RoutineCreateRequest(BaseModel):
    name: str
    task: str
    model: str
    schedule_type: str          # "daily" | "weekly" | "interval"
    time: str = "09:00"         # "HH:MM", for daily/weekly
    weekday: str = "mon"        # for weekly
    interval_minutes: int = 60  # for interval


async def run_routine_task(model: str, task: str) -> dict:
    conv = [{"role": "user", "content": task}]
    final_text = ""
    error = "The task ended without an answer."
    finished = False
    tool_log = []
    async for event in agent._agent_turns(model, conv):
        if event["type"] == "token":
            final_text += event["content"]
        elif event["type"] == "done":
            final_text = event["content"] or final_text
            finished = True
        elif event["type"] == "tool_call":
            tool_log.append({"tool": event["name"], "arguments": event.get("arguments")})
        elif event["type"] == "error":
            error = event["content"]  # the agent retries by itself; only the outcome counts
    return {"success": finished, "result": final_text if finished else error, "tool_calls": tool_log}


def _routine_job_id(routine_id: str) -> str:
    return f"routine-{routine_id}"


async def _execute_routine(routine_id: str):
    routines = core._load_json_list(ROUTINES_FILE)
    routine = next((r for r in routines if r.get("id") == routine_id), None)
    if not routine:
        return
    outcome = await run_routine_task(routine["model"], routine["task"])
    # A run can take many minutes. Read again, so that routines edited or
    # deleted meanwhile are not put back as they were.
    routines = core._load_json_list(ROUTINES_FILE)
    routine = next((r for r in routines if r.get("id") == routine_id), None)
    if not routine:
        return
    history = routine.setdefault("run_history", [])
    history.insert(0, {
        "time": datetime.now().isoformat(),
        "success": outcome["success"],
        "result": outcome["result"][:4000],
        "tool_calls": outcome["tool_calls"],
    })
    routine["run_history"] = history[:20]
    routine["last_run"] = datetime.now().isoformat()
    core._save_json_list(ROUTINES_FILE, routines)

    if outcome["success"]:
        core._notify(f"Routine: {routine['name']}", outcome["result"][:200] or "Finished with no output.")
    else:
        core._notify(f"Routine failed: {routine['name']}", outcome["result"][:200])


def _build_trigger(routine: dict):
    schedule_type = routine.get("schedule_type")
    if schedule_type == "interval":
        return IntervalTrigger(minutes=max(1, int(routine.get("interval_minutes") or 60)))
    hh, _, mm = (routine.get("time") or "09:00").partition(":")
    hour, minute = int(hh or 9), int(mm or 0)
    if schedule_type == "weekly":
        return CronTrigger(day_of_week=routine.get("weekday") or "mon", hour=hour, minute=minute)
    return CronTrigger(hour=hour, minute=minute)  # daily


def _schedule_routine(routine: dict):
    if scheduler is None:
        return
    job_id = _routine_job_id(routine["id"])
    try:
        scheduler.remove_job(job_id)
    except Exception:
        pass
    if routine.get("status") == "active":
        scheduler.add_job(_execute_routine, _build_trigger(routine), args=[routine["id"]], id=job_id, replace_existing=True)


def _load_and_schedule_routines():
    for r in core._load_json_list(ROUTINES_FILE):
        _schedule_routine(r)


@router.post("/api/routines/interpret")
async def interpret_routine(req: RoutineInterpretRequest):
    now = datetime.now().strftime("%A %Y-%m-%d %H:%M")
    prompt = f"""The user wants to set up a recurring automated task for an AI agent that has tools (code execution, web search, file read/write, email, calendar). Interpret their request and propose a schedule. Current time: {now}. Respond with ONLY a JSON object (no other text, no markdown fences): {{"task": string (clear, complete, self-contained instructions for what the agent should do each time this runs), "schedule_type": "daily" | "weekly" | "interval", "time": "HH:MM" (24h, for daily/weekly), "weekday": "mon"|"tue"|"wed"|"thu"|"fri"|"sat"|"sun" (for weekly only), "interval_minutes": integer (for interval only), "explanation": string (one plain-English sentence describing the schedule)}}.

User's request: {req.request}"""
    try:
        content = await cloud._llm_complete(req.model, [{"role": "user", "content": prompt}])
    except Exception as e:
        raise HTTPException(502, f"Model error: {e}")

    match = re.search(r'\{.*\}', content, re.DOTALL)
    if match:
        try:
            draft = json.loads(match.group(0))
            return {
                "task": str(draft.get("task", req.request))[:2000],
                "schedule_type": draft.get("schedule_type") if draft.get("schedule_type") in ("daily", "weekly", "interval") else "daily",
                "time": str(draft.get("time") or "09:00"),
                "weekday": str(draft.get("weekday") or "mon"),
                "interval_minutes": int(draft.get("interval_minutes") or 60),
                "explanation": str(draft.get("explanation", "")),
            }
        except (json.JSONDecodeError, ValueError, TypeError):
            pass
    raise HTTPException(502, "Could not interpret that request — try rephrasing.")


@router.get("/api/routines")
async def list_routines():
    return {"routines": core._load_json_list(ROUTINES_FILE)}


@router.post("/api/routines")
async def create_routine(req: RoutineCreateRequest):
    routines = core._load_json_list(ROUTINES_FILE)
    routine = {
        "id": uuid.uuid4().hex[:12],
        "name": req.name,
        "task": req.task,
        "model": req.model,
        "schedule_type": req.schedule_type,
        "time": req.time,
        "weekday": req.weekday,
        "interval_minutes": req.interval_minutes,
        "status": "active",
        "created_at": datetime.now().isoformat(),
        "last_run": None,
        "run_history": [],
    }
    routines.append(routine)
    core._save_json_list(ROUTINES_FILE, routines)
    _schedule_routine(routine)
    return {"ok": True, "routine": routine}


@router.post("/api/routines/{routine_id}/pause")
async def pause_routine(routine_id: str):
    routines = core._load_json_list(ROUTINES_FILE)
    routine = next((r for r in routines if r.get("id") == routine_id), None)
    if not routine:
        raise HTTPException(404, "Routine not found")
    routine["status"] = "paused"
    core._save_json_list(ROUTINES_FILE, routines)
    _schedule_routine(routine)
    return {"ok": True, "routine": routine}


@router.post("/api/routines/{routine_id}/resume")
async def resume_routine(routine_id: str):
    routines = core._load_json_list(ROUTINES_FILE)
    routine = next((r for r in routines if r.get("id") == routine_id), None)
    if not routine:
        raise HTTPException(404, "Routine not found")
    routine["status"] = "active"
    core._save_json_list(ROUTINES_FILE, routines)
    _schedule_routine(routine)
    return {"ok": True, "routine": routine}


@router.delete("/api/routines/{routine_id}")
async def delete_routine(routine_id: str):
    routines = [r for r in core._load_json_list(ROUTINES_FILE) if r.get("id") != routine_id]
    core._save_json_list(ROUTINES_FILE, routines)
    if scheduler is not None:
        try:
            scheduler.remove_job(_routine_job_id(routine_id))
        except Exception:
            pass
    return {"ok": True}


@router.post("/api/routines/{routine_id}/run-now")
async def run_routine_now(routine_id: str):
    routines = core._load_json_list(ROUTINES_FILE)
    if not any(r.get("id") == routine_id for r in routines):
        raise HTTPException(404, "Routine not found")
    await _execute_routine(routine_id)
    routines = core._load_json_list(ROUTINES_FILE)
    routine = next((r for r in routines if r.get("id") == routine_id), None)
    return {"ok": True, "routine": routine}
