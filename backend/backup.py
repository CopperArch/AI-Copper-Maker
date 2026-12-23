"""Backup and restore."""
import json
from datetime import datetime
from pathlib import Path

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import Response

import core
import db
import routines
from storage import atomic_write

router = APIRouter()

# ── Backup / Restore ─────────────────────────────────────────────────────────────
# Cheap insurance for everything that now lives in local JSON files. Account
# credential files are exported with passwords stripped (same _redact_account
# used elsewhere) — a backup zip is the kind of thing that ends up on a USB
# stick or cloud drive, so it shouldn't carry app passwords in the clear.

BACKUP_FILES = ["conversations.json", "skills.json", "code_projects.json", "routines.json", "calendar_events.json", "contacts.json", "config.json"]
BACKUP_ACCOUNT_FILES = ["email_accounts.json", "calendar_accounts.json"]

@router.get("/api/backup/export")
def export_backup():
    import io
    import zipfile

    base = Path(__file__).parent.parent
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        with db.connection() as conn:
            zf.writestr("conversations.json", json.dumps(db.sessions_list(conn), indent=2, ensure_ascii=False))
        for name in BACKUP_FILES:
            p = base / name
            if name != "conversations.json" and p.exists():
                zf.writestr(name, p.read_bytes())
        for name in BACKUP_ACCOUNT_FILES:
            accounts = core._load_json_list(core._ACCOUNT_FILES[name])
            redacted = [core._redact_account(a) for a in accounts]
            zf.writestr(name, json.dumps(redacted, indent=2))
        zf.writestr("_backup_meta.json", json.dumps({
            "exported_at": datetime.now().isoformat(),
            "note": "email_accounts.json and calendar_accounts.json have app passwords stripped — re-enter them after restoring.",
        }, indent=2))

    filename = f"llm-coder-backup-{datetime.now().strftime('%Y%m%d-%H%M%S')}.zip"
    return Response(
        content=buf.getvalue(),
        media_type="application/zip",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )

@router.post("/api/backup/import")
async def import_backup(request: Request):
    import io
    import zipfile

    form = await request.form()
    file_field = None
    for key in form:
        field = form[key]
        if hasattr(field, "filename") and field.filename:
            file_field = field
            break
    if not file_field:
        raise HTTPException(422, "No file uploaded")

    content = await file_field.read()
    try:
        zf = zipfile.ZipFile(io.BytesIO(content))
    except zipfile.BadZipFile:
        raise HTTPException(422, "Not a valid zip file")

    base = Path(__file__).parent.parent
    allowed = set(BACKUP_FILES) | set(BACKUP_ACCOUNT_FILES)
    restored = []
    for name in zf.namelist():
        if name not in allowed:
            continue  # whitelist only — ignores unknown entries and blocks zip-slip path traversal
        try:
            data = zf.read(name).decode("utf-8")
            content = json.loads(data)  # validate before writing anything to disk
        except (UnicodeDecodeError, json.JSONDecodeError):
            continue
        if not isinstance(content, dict if name == "config.json" else list):
            continue
        if name == "conversations.json":
            with db.connection() as conn:
                db.save_conversations(conn, content)
        elif name == "config.json":
            core.write_config({**core.load_config(), **content})
        elif name in core._ACCOUNT_FILES:
            # Backups carry no passwords; keep the ones this machine has.
            current = {a.get("id"): a for a in core._load_json_list(core._ACCOUNT_FILES[name])}
            core._save_json_list(core._ACCOUNT_FILES[name], [
                {**current.get(a.get("id"), {}), **{k: v for k, v in a.items() if k != "has_password"}}
                for a in content if isinstance(a, dict)])
        else:
            atomic_write(base / name, data, private=True)
        restored.append(name)

    if routines.ROUTINES_FILE.name in restored:
        # Restoring just overwrites routines.json on disk — without this, a
        # restored routine shows as "active" in the UI but has no actual
        # APScheduler job behind it until the next full backend restart.
        routines._load_and_schedule_routines()

    return {"ok": True, "restored": restored}
