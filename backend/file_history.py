"""Undo and redo for the files an agent changes.

Each request to the agent is one step. Only write_file and edit_file are
covered: what a shell command does to the disk cannot be known."""
import sqlite3
import time
from contextvars import ContextVar
from pathlib import Path

import db

MAX_BYTES = 5_000_000  # larger files are noted but not kept
KEEP_STEPS = 100

# (session id, step id) of the request being answered; tools and subagents
# running inside it inherit the value.
current: ContextVar[tuple[str, str] | None] = ContextVar("agent_step", default=None)


def _read(path: Path) -> bytes | None:
    try:
        return path.read_bytes()
    except FileNotFoundError:
        return None


def record(path: Path, before: bytes | None):
    """Note that a tool has just changed `path`, which used to hold `before`
    (None if it did not exist)."""
    step = current.get()
    after = _read(path)
    if step is None or before == after:
        return
    kept = max(len(before or b""), len(after or b"")) <= MAX_BYTES
    with db.connection() as conn:
        # As in any editor, a new change ends the possibility to redo.
        conn.execute("DELETE FROM file_changes WHERE session_id = ? AND undone = 1", step[:1])
        conn.execute("INSERT INTO file_changes (session_id, step_id, path, kept, before, after, created_at)"
                     " VALUES (?,?,?,?,?,?,?)",
                     (*step, str(path), kept, before if kept else None, after if kept else None, int(time.time())))
        conn.execute("DELETE FROM file_changes WHERE step_id NOT IN"
                     " (SELECT step_id FROM file_changes GROUP BY step_id ORDER BY MAX(id) DESC LIMIT ?)", (KEEP_STEPS,))
        conn.commit()


def move(conn: sqlite3.Connection, session_id: str, undo: bool) -> dict | None:
    """Undo the newest step, or redo the oldest undone one. Files changed by
    anyone else since then are left alone. None if there is nothing to do."""
    row = conn.execute(f"SELECT step_id FROM file_changes WHERE session_id = ? AND undone = ?"
                       f" ORDER BY id {'DESC' if undo else 'ASC'} LIMIT 1", (session_id, 0 if undo else 1)).fetchone()
    if row is None:
        return None
    step_id = row["step_id"]
    ends: dict[str, list] = {}
    for r in conn.execute("SELECT * FROM file_changes WHERE step_id = ? ORDER BY id", (step_id,)):
        # [content before the step, content after it, whether both are known]
        end = ends.setdefault(r["path"], [r["before"], None, True])
        end[1], end[2] = r["after"], end[2] and bool(r["kept"])
    changed, skipped = [], []
    for name, (before, after, kept) in ends.items():
        have, want = (after, before) if undo else (before, after)
        path = Path(name)
        try:
            if not kept:
                skipped.append({"path": name, "reason": "too large to keep a copy of"})
            elif _read(path) != have:
                skipped.append({"path": name, "reason": "changed since then"})
            else:
                if want is None:
                    path.unlink(missing_ok=True)
                else:
                    path.parent.mkdir(parents=True, exist_ok=True)
                    path.write_bytes(want)
                changed.append(name)
        except OSError as e:
            skipped.append({"path": name, "reason": str(e)})
    # A step nothing could be done for would otherwise block the ones before
    # it for ever, so it counts as done too.
    conn.execute("UPDATE file_changes SET undone = ? WHERE step_id = ?", (int(undo), step_id))
    conn.commit()
    return {"changed": changed, "skipped": skipped}
