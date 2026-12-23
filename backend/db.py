"""SQLite storage for conversations, agent sessions and permissions."""
import json
import sqlite3
import uuid
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path

DB_PATH = Path(__file__).parent / "trainer.db"

_schema = """
CREATE TABLE IF NOT EXISTS sessions (
    id TEXT PRIMARY KEY,
    title TEXT NOT NULL DEFAULT '',
    model TEXT NOT NULL DEFAULT '',
    created_at INTEGER NOT NULL,
    updated_at INTEGER NOT NULL,
    summary_message_id TEXT DEFAULT '',
    cost REAL NOT NULL DEFAULT 0.0,
    prompt_tokens INTEGER NOT NULL DEFAULT 0,
    completion_tokens INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS messages (
    id TEXT PRIMARY KEY,
    session_id TEXT NOT NULL,
    role TEXT NOT NULL,
    content TEXT NOT NULL DEFAULT '',
    tool_calls TEXT DEFAULT '[]',
    finish_reason TEXT DEFAULT '',
    created_at INTEGER NOT NULL,
    FOREIGN KEY (session_id) REFERENCES sessions(id) ON DELETE CASCADE
);

CREATE INDEX IF NOT EXISTS idx_messages_session ON messages(session_id, created_at);
CREATE INDEX IF NOT EXISTS idx_messages_role ON messages(role);

CREATE TABLE IF NOT EXISTS usage (
    id TEXT PRIMARY KEY,
    session_id TEXT NOT NULL,
    input_tokens INTEGER NOT NULL DEFAULT 0,
    output_tokens INTEGER NOT NULL DEFAULT 0,
    cost REAL NOT NULL DEFAULT 0.0,
    created_at INTEGER NOT NULL,
    FOREIGN KEY (session_id) REFERENCES sessions(id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS permissions (
    id TEXT PRIMARY KEY,
    session_id TEXT NOT NULL,
    tool_name TEXT NOT NULL,
    tool_args TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'pending',
    created_at INTEGER NOT NULL,
    responded_at INTEGER,
    FOREIGN KEY (session_id) REFERENCES sessions(id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS file_changes (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    session_id TEXT NOT NULL,
    step_id TEXT NOT NULL,
    path TEXT NOT NULL,
    kept INTEGER NOT NULL,
    before BLOB,
    after BLOB,
    undone INTEGER NOT NULL DEFAULT 0,
    created_at INTEGER NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_file_changes_session ON file_changes(session_id, undone, id);
CREATE INDEX IF NOT EXISTS idx_file_changes_step ON file_changes(step_id);
"""

# Added after the first release, so existing databases need ALTER TABLE.
# `data` is the browser's own message object (attachments, display text, tool
# arguments); `extra` is every session field that has no column of its own.
_added_columns = (("sessions", "extra", "TEXT NOT NULL DEFAULT '{}'"),
                  ("messages", "data", "TEXT NOT NULL DEFAULT ''"))

_SESSION_COLUMNS = {"id", "title", "model", "created_at", "updated_at", "summary_message_id",
                    "cost", "prompt_tokens", "completion_tokens", "extra", "messages"}

_ready: set[str] = set()


def _now() -> int:
    return int(datetime.now().timestamp())


def get_conn() -> sqlite3.Connection:
    """Open the database, creating or upgrading it the first time."""
    path = str(DB_PATH)
    first = path not in _ready or not DB_PATH.exists()
    if first:
        DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path, check_same_thread=False, timeout=5)
    conn.row_factory = sqlite3.Row
    if first:
        conn.execute("PRAGMA journal_mode=WAL")
        conn.executescript(_schema)
        for table, column, definition in _added_columns:
            if column not in {row["name"] for row in conn.execute(f"PRAGMA table_info({table})")}:
                conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {definition}")
        conn.commit()
        _ready.add(path)
    return conn


init_db = get_conn


@contextmanager
def connection():
    conn = get_conn()
    try:
        yield conn
    finally:
        conn.close()


def _migrate_from_json(conn: sqlite3.Connection) -> int:
    """Import the pre-SQLite conversations.json, once. Running it again on a
    later start would bring back chats deleted since."""
    if conn.execute("PRAGMA user_version").fetchone()[0] >= 1:
        return 0
    count = 0
    json_path = Path(__file__).parent.parent / "conversations.json"
    if json_path.exists() and not conn.execute("SELECT 1 FROM sessions LIMIT 1").fetchone():
        try:
            data = json.loads(json_path.read_text(encoding="utf-8"))
        except (ValueError, OSError):
            return 0
        count = save_conversations(conn, data) if isinstance(data, list) else 0
    conn.execute("PRAGMA user_version = 1")
    conn.commit()
    return count


def save_conversations(conn: sqlite3.Connection, conversations: list) -> int:
    """Store conversations exactly as the browser sent them. Ones that have
    not changed are left alone, including their dates. A conversation sent
    without `messages` only has its details updated."""
    saved = 0
    now = _now()
    # The browser lists newest first; inserting in reverse keeps that order
    # for conversations that share a timestamp.
    for conv in reversed(conversations):
        sid = str(conv.get("id") or "") if isinstance(conv, dict) else ""
        if not sid:
            continue
        row = conn.execute("SELECT * FROM sessions WHERE id = ?", (sid,)).fetchone()
        old_extra = json.loads(row["extra"] or "{}") if row else {}
        extra = {**old_extra, **{k: v for k, v in conv.items() if k not in _SESSION_COLUMNS}}
        title = str(conv.get("title", row["title"] if row else "") or "")
        model = str(conv.get("model", row["model"] if row else "") or "")
        changed = row is None or (title, model, extra) != (row["title"], row["model"], old_extra)
        if row is None:
            created = conv.get("created_at") or (conv.get("created") or 0) // 1000 or now
            conn.execute(
                "INSERT INTO sessions (id, title, model, created_at, updated_at, summary_message_id, cost,"
                " prompt_tokens, completion_tokens, extra) VALUES (?,?,?,?,?,?,?,?,?,?)",
                (sid, title, model, created, conv.get("updated_at") or now, conv.get("summary_message_id") or "",
                 conv.get("cost") or 0.0, conv.get("prompt_tokens") or 0, conv.get("completion_tokens") or 0,
                 json.dumps(extra, ensure_ascii=False)))
        if isinstance(conv.get("messages"), list):
            changed = _replace_messages(conn, sid, conv["messages"], now) or changed
        if changed and row is not None:
            conn.execute("UPDATE sessions SET title = ?, model = ?, extra = ?, updated_at = ? WHERE id = ?",
                         (title, model, json.dumps(extra, ensure_ascii=False), now, sid))
        saved += 1
    conn.commit()
    return saved


def _replace_messages(conn: sqlite3.Connection, sid: str, messages: list, now: int) -> bool:
    """Make the stored messages match, rewriting only from the first
    difference onwards. Returns whether anything changed."""
    wanted = [m for m in messages if isinstance(m, dict)]
    rows = conn.execute("SELECT * FROM messages WHERE session_id = ? ORDER BY created_at, rowid", (sid,)).fetchall()
    same = 0
    while same < min(len(rows), len(wanted)) and _msg_to_frontend(dict(rows[same])) == wanted[same]:
        same += 1
    if same == len(rows) == len(wanted):
        return False
    conn.executemany("DELETE FROM messages WHERE id = ?", [(r["id"],) for r in rows[same:]])
    earliest = rows[same - 1]["created_at"] if same else 0
    for message in wanted[same:]:
        earliest = max(earliest, message.get("created_at") or now)
        _insert_message(conn, sid, message, earliest)
    return True


def _insert_message(conn: sqlite3.Connection, sid: str, message: dict, created_at: int):
    content = message.get("content", "")
    if message.get("role") in ("tool_call", "tool_result"):
        content = json.dumps({k: message.get(k) for k in ("name", "arguments", "result") if k in message})
    elif not isinstance(content, str):
        content = json.dumps(content)
    conn.execute(
        "INSERT INTO messages (id, session_id, role, content, tool_calls, finish_reason, created_at, data)"
        " VALUES (?,?,?,?,?,?,?,?)",
        (uuid.uuid4().hex, sid, message.get("role", "user"), content, json.dumps(message.get("tool_calls") or []),
         message.get("finish_reason") or "", created_at, json.dumps(message, ensure_ascii=False)))


def start_agent_run(conn: sqlite3.Connection, sid: str, title: str, model: str, user_message: str) -> int:
    """Make sure the session exists and ends with the user's message. Returns
    the number of stored messages, for finish_agent_run()."""
    now = _now()
    conn.execute("INSERT OR IGNORE INTO sessions (id, title, model, created_at, updated_at) VALUES (?,?,?,?,?)",
                 (sid, title, model, now, now))
    last = conn.execute("SELECT role, content FROM messages WHERE session_id = ?"
                        " ORDER BY created_at DESC, rowid DESC LIMIT 1", (sid,)).fetchone()
    if user_message.strip() and (last is None or tuple(last) != ("user", user_message)):
        _insert_message(conn, sid, {"role": "user", "content": user_message}, now)
    conn.commit()
    return count_messages(conn, sid)


def finish_agent_run(conn: sqlite3.Connection, sid: str, messages: list[dict], count_before: int):
    """Store what a run produced, unless the browser already saved its own
    copy (it does so by itself when the user presses Stop) or the chat was
    deleted meanwhile."""
    if count_messages(conn, sid) != count_before or not get_session(conn, sid):
        return
    now = _now()
    for message in messages:
        _insert_message(conn, sid, message, now)
    conn.execute("UPDATE sessions SET updated_at = ? WHERE id = ?", (now, sid))
    conn.commit()


def count_messages(conn: sqlite3.Connection, sid: str) -> int:
    return conn.execute("SELECT COUNT(*) FROM messages WHERE session_id = ?", (sid,)).fetchone()[0]


def get_session(conn: sqlite3.Connection, sid: str) -> dict | None:
    row = conn.execute("SELECT * FROM sessions WHERE id = ?", (sid,)).fetchone()
    return dict(row) if row else None


def get_messages(conn: sqlite3.Connection, sid: str) -> list[dict]:
    rows = conn.execute("SELECT * FROM messages WHERE session_id = ? ORDER BY created_at, rowid", (sid,))
    return [{k: r[k] for k in r.keys() if k != "data"} for r in rows]


def append_messages(conn: sqlite3.Connection, sid: str, messages: list[dict]):
    now = _now()
    for message in messages:
        _insert_message(conn, sid, message, message.get("created_at") or now)
    conn.commit()


def update_session_summary(conn: sqlite3.Connection, sid: str, summary_message_id: str):
    conn.execute("UPDATE sessions SET summary_message_id = ?, updated_at = ? WHERE id = ?",
                 (summary_message_id, _now(), sid))
    conn.commit()


def delete_session(conn: sqlite3.Connection, sid: str):
    for table in ("messages", "usage", "permissions", "file_changes"):
        conn.execute(f"DELETE FROM {table} WHERE session_id = ?", (sid,))
    conn.execute("DELETE FROM sessions WHERE id = ?", (sid,))
    conn.commit()


def create_permission(conn: sqlite3.Connection, pid: str, sid: str, tool_name: str, tool_args: dict) -> str:
    conn.execute("INSERT INTO permissions (id, session_id, tool_name, tool_args, status, created_at)"
                 " VALUES (?,?,?,?,?,?)", (pid, sid, tool_name, json.dumps(tool_args), "pending", _now()))
    conn.commit()
    return pid


def get_permission(conn: sqlite3.Connection, pid: str) -> dict | None:
    row = conn.execute("SELECT * FROM permissions WHERE id = ?", (pid,)).fetchone()
    return dict(row) if row else None


def respond_permission(conn: sqlite3.Connection, pid: str, approved: bool):
    conn.execute("UPDATE permissions SET status = ?, responded_at = ? WHERE id = ?",
                 ("approved" if approved else "denied", _now(), pid))
    conn.commit()


def get_pending_permissions(conn: sqlite3.Connection, sid: str) -> list[dict]:
    rows = conn.execute("SELECT * FROM permissions WHERE session_id = ? AND status = 'pending'", (sid,))
    return [dict(r) for r in rows]


def _msg_to_frontend(m: dict) -> dict:
    if m.get("data"):
        return json.loads(m["data"])
    # Rows written before the `data` column existed.
    role = m.get("role", "user")
    content = m.get("content", "")
    if role == "tool":
        head, _, result = content.partition(": ")
        return {"role": "tool_result", "name": head.removeprefix("Result of "), "result": result}
    if role in ("tool_call", "tool_result"):
        try:
            payload = json.loads(content)
        except (ValueError, TypeError):
            payload = {}
        if role == "tool_call":
            return {"role": role, "name": payload.get("name", ""), "arguments": payload.get("arguments", {})}
        return {"role": role, "name": payload.get("name", ""), "result": payload.get("result", "")}
    return {"role": role, "content": content}


def sessions_list(conn: sqlite3.Connection) -> list[dict]:
    """Every conversation with its messages, most recent first."""
    messages: dict[str, list] = {}
    for row in conn.execute("SELECT * FROM messages ORDER BY created_at, rowid"):
        messages.setdefault(row["session_id"], []).append(_msg_to_frontend(dict(row)))
    sessions = []
    # TEXT PRIMARY KEY allows NULL, and old versions wrote such rows; they
    # could never be deleted through the API, so they are not listed.
    for row in conn.execute("SELECT * FROM sessions WHERE id IS NOT NULL AND id != ''"
                            " ORDER BY updated_at DESC, rowid DESC"):
        session = dict(row)
        extra = json.loads(session.pop("extra") or "{}")
        sessions.append({**extra, **session, "messages": messages.get(session["id"], [])})
    return sessions
