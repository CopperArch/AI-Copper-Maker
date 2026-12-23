"""Stored conversations."""
from typing import Any

from fastapi import APIRouter, Body, HTTPException

import db

router = APIRouter()

# ── Conversations (SQLite-backed) ──────────────────────────────────────

# Plain `def` handlers run in a worker thread, so a large history never
# stalls replies that are streaming at the same time.

@router.get("/api/conversations")
def get_conversations():
    with db.connection() as conn:
        return db.sessions_list(conn)

@router.post("/api/conversations")
def save_conversations(data: Any = Body(None)):
    if not isinstance(data, list):
        raise HTTPException(status_code=400, detail="Conversations payload must be a list")
    with db.connection() as conn:
        db.save_conversations(conn, data)
    return {"ok": True}

@router.post("/api/conversations/{session_id}/messages")
def save_messages(session_id: str, data: Any = Body(None)):
    messages = [m for m in (data if isinstance(data, list) else [data]) if isinstance(m, dict)]
    with db.connection() as conn:
        db.append_messages(conn, session_id, messages)
    return {"ok": True}

@router.delete("/api/conversations/{session_id}")
def delete_conversation(session_id: str):
    with db.connection() as conn:
        db.delete_session(conn, session_id)
    return {"ok": True}

@router.get("/api/conversations/{session_id}/messages")
def get_messages(session_id: str):
    with db.connection() as conn:
        return db.get_messages(conn, session_id)

@router.post("/api/conversations/{session_id}/summary")
def set_summary(session_id: str, data: dict = Body(...)):
    with db.connection() as conn:
        db.update_session_summary(conn, session_id, data.get("summary_message_id", ""))
    return {"ok": True}
