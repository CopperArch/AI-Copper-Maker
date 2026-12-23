"""Mail through Mailspring, a free mail program (GPL-3.0) that people sign in to
the usual way with Google, Outlook, Yahoo and others. It keeps the sign-ins; this
app reads and sends through the local interface it has for assistants (MCP)."""
import asyncio
import io
import json
import os
import platform
import shutil
import subprocess
import uuid
import zipfile
from pathlib import Path

import httpx
from fastapi import APIRouter, HTTPException

import rea
from http_util import http_client

router = APIRouter()

PREFIX = "ms-"  # what the ids of its accounts start with here
FLATPAK = "com.getmailspring.Mailspring"
# github.com/CopperArch/addon-springmail, GPL-3.0
ADDONS_COMMIT = "f942a01a1a3397fdac3d3e36b72094035a88957a"
ADDONS_URL = f"https://github.com/CopperArch/addon-springmail/archive/{ADDONS_COMMIT}.zip"
_session: dict = {}


class NotReady(RuntimeError):
    pass


def _has_flatpak() -> bool:
    return bool(shutil.which("flatpak")) and subprocess.run(["flatpak", "info", FLATPAK], capture_output=True).returncode == 0


def _program() -> list[str] | None:
    """The command that starts it, if it is installed."""
    system = platform.system()
    if system == "Windows":
        exe = Path(os.environ.get("LOCALAPPDATA", "")) / "Mailspring" / "mailspring.exe"
        return [str(exe)] if exe.is_file() else None
    if system == "Darwin":
        return ["open", "-a", "Mailspring"] if Path("/Applications/Mailspring.app").exists() else None
    if own := shutil.which("mailspring"):
        return [own]
    return ["flatpak", "run", FLATPAK] if _has_flatpak() else None


def _config_file() -> Path:
    system = platform.system()
    if system == "Windows":
        folder = Path(os.environ.get("APPDATA", ""))
    elif system == "Darwin":
        folder = Path.home() / "Library" / "Application Support"
    else:
        folder = Path.home() / ".config" if shutil.which("mailspring") else Path.home() / ".var" / "app" / FLATPAK / "config"
    return folder / "Mailspring" / "config.json"


def _settings() -> dict:
    try:
        return json.loads(_config_file().read_text(encoding="utf-8")).get("*") or {}
    except (OSError, ValueError, AttributeError):
        return {}


def _access() -> dict:
    return (_settings().get("core") or {}).get("mcp") or {}


# ── Its local interface ───────────────────────────────────────────────────────

async def _post(client, url: str, headers: dict, body: dict) -> httpx.Response:
    return await client.post(url, headers={**headers, "Accept": "application/json, text/event-stream"}, json={"jsonrpc": "2.0", **body})


def _result(answer: httpx.Response) -> dict:
    text = answer.text
    if "text/event-stream" in answer.headers.get("content-type", ""):
        text = next((line[5:] for line in text.splitlines() if line.startswith("data:") and '"id"' in line), "{}")
    data = json.loads(text)
    if "error" in data:
        raise RuntimeError(data["error"].get("message", "Mailspring gave an error"))
    return data.get("result") or {}


async def call(tool: str, **args):
    access = _access()
    if not (access.get("enabled") and access.get("token")):
        raise NotReady("Mailspring is not connected yet. Press \"Set up mail\".")
    url, token = f"http://127.0.0.1:{access.get('port') or 2587}/mcp", access["token"]
    headers = {"Authorization": f"Bearer {token}"}
    try:
        async with http_client(timeout=100, trust_env=False) as client:
            for fresh in (False, True):
                if fresh or _session.get("for") != (url, token):
                    hello = await _post(client, url, headers, {"id": 0, "method": "initialize", "params": {
                        "protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "ai-copper-maker", "version": "1"}}})
                    hello.raise_for_status()
                    _session.update({"for": (url, token), "id": hello.headers["mcp-session-id"]})
                    await _post(client, url, {**headers, "mcp-session-id": _session["id"]}, {"method": "notifications/initialized"})
                answer = await _post(client, url, {**headers, "mcp-session-id": _session["id"]},
                                     {"id": 1, "method": "tools/call", "params": {"name": tool, "arguments": args}})
                if answer.status_code not in (400, 404):  # it was restarted and has forgotten the session
                    break
            answer.raise_for_status()
    except httpx.ConnectError:
        raise NotReady("Mailspring is not running. Press \"Open Mailspring\".")
    except httpx.HTTPStatusError as e:
        raise RuntimeError(f"Mailspring refused the request (HTTP {e.response.status_code}).")
    result = _result(answer)
    text = "".join(part.get("text", "") for part in result.get("content", []))
    try:
        data = json.loads(text)
    except ValueError:
        data = {"error": text} if result.get("isError") else text
    if result.get("isError"):
        raise RuntimeError(data.get("error") or text)
    return data


# ── Mail ──────────────────────────────────────────────────────────────────────

def is_ours(account_id: str) -> bool:
    return account_id.startswith(PREFIX)


async def accounts() -> list[dict]:
    try:
        found = await asyncio.wait_for(call("list_accounts"), 10)
    except (RuntimeError, TimeoutError, httpx.HTTPError, ValueError, KeyError):
        return []
    return [{"id": PREFIX + a["id"], "label": a["email"], "email": a["email"], "provider": "mailspring"} for a in found]


async def _folders(account: str) -> list[dict]:
    found = await call("list_folders", accountId=account)
    folders = [{"id": f["id"], "role": f["role"], "name": "INBOX" if f["role"] == "inbox" else f["name"]} for f in found]
    return sorted(folders, key=lambda f: (f["name"] != "INBOX", f["role"] is None, f["name"].lower()))


async def _folder_id(account: str, name: str) -> str:
    for folder in await _folders(account):
        if folder["name"] == name:
            return folder["id"]
    raise RuntimeError(f"There is no folder {name}. Mailspring may still be fetching your mail.")


async def folders(account_id: str) -> list[dict]:
    account = account_id.removeprefix(PREFIX)
    found = await _folders(account)
    inbox = next((f["id"] for f in found if f["name"] == "INBOX"), None)
    unread = len(await call("list_threads", accountId=account, folderId=inbox, unread=True, limit=100)) if inbox else 0
    return [{"name": f["name"], "unread": unread if f["id"] == inbox else 0} for f in found]


async def messages(account_id: str, folder: str, limit: int) -> list[dict]:
    """The newest message of each conversation, its body still in HTML."""
    account = account_id.removeprefix(PREFIX)
    threads = await call("list_threads", accountId=account, folderId=await _folder_id(account, folder), limit=limit)
    few = asyncio.Semaphore(5)

    async def newest(thread: dict) -> dict:
        async with few:
            mails = [m for m in (await call("get_thread", threadId=thread["id"]))["messages"] if not m.get("draft")] or [{}]
        mail = mails[-1]
        sender = (mail.get("from") or [{}])[0]
        name, address = sender.get("name") or "", sender.get("email") or ""
        return {"uid": thread["id"], "subject": thread.get("subject") or "", "from": f"{name} <{address}>" if name and name != address else address,
                "date": mail.get("date") or "", "preview": thread.get("snippet") or "", "html": mail.get("body") or "", "unread": bool(thread.get("unread"))}
    return list(await asyncio.gather(*(newest(t) for t in threads)))


async def change(tool: str, uid: str, **more):
    await call(tool, threadIds=[uid], **more)


async def send(account_id: str, to: list[tuple[str, str]], subject: str, body_html: str, attachments: list[str] = ()):
    more = {"attachments": [str(a) for a in attachments]} if attachments else {}
    draft = await call("create_draft", accountId=account_id.removeprefix(PREFIX), subject=subject, body=body_html,
                       to=[{"name": name, "email": address} for name, address in to], **more)
    await call("send_draft", headerMessageId=draft["headerMessageId"])


# ── Setting it up ─────────────────────────────────────────────────────────────

def _merge(into: dict, new: dict):
    for key, value in new.items():
        if isinstance(value, dict):
            _merge(into.setdefault(key, {}), value)
        elif isinstance(value, list):
            into[key] = into.get(key, []) + [v for v in value if v not in into.get(key, [])]
        elif value is not None:
            into[key] = value


def _save_settings(changes: dict):
    """Adds to its settings and keeps the rest, the sign-ins above all."""
    file = _config_file()
    if file.exists():
        whole = json.loads(file.read_text(encoding="utf-8"))  # unreadable: stop, and leave it alone
        shutil.copy2(file, file.with_name("config.json.before-copper-maker"))
    else:
        file.parent.mkdir(parents=True, exist_ok=True)
        whole = {"*": {"env": "production", "core": {"themes": ["ui-light"], "disabledPackages": [
            "message-view-on-github", "personal-level-indicators", "phishing-detection", "nylas-private-salesforce", "github-contact-card",
            "keybase", "composer-markdown", "composer-scheduler", "composer-mail-merge"]}}}
    _merge(whole.setdefault("*", {}), changes)
    new = file.with_name("config.json.new")
    new.write_text(json.dumps(whole, indent=2), encoding="utf-8")
    if os.name != "nt":
        new.chmod(0o600)
    os.replace(new, file)


def _is_running() -> bool:
    if platform.system() == "Windows":
        listed = subprocess.run(["tasklist", "/FI", "IMAGENAME eq mailspring.exe", "/NH"], capture_output=True, text=True).stdout
        return "mailspring.exe" in listed.lower()
    return subprocess.run(["pgrep", "-if", "mailspring( |$)|/mailspring.app/"], capture_output=True).returncode == 0


def _unpack_addons(data: bytes, packages: Path) -> dict:
    """Puts the add-ons in place. Returns the settings that go with them."""
    settings = {}
    with zipfile.ZipFile(io.BytesIO(data)) as archive:
        names = [n for n in archive.namelist() if not n.endswith("/")]
        for name in names:
            inside = name.split("/", 1)[1]
            if inside == "settings.json":
                settings = json.loads(archive.read(name))
            elif inside.startswith("packages/"):
                target = (packages / inside.removeprefix("packages/")).resolve()
                if target.is_relative_to(packages.resolve()):
                    target.parent.mkdir(parents=True, exist_ok=True)
                    target.write_bytes(archive.read(name))
    return settings


def _installer() -> list[list[str]] | None:
    if platform.system() == "Windows" and shutil.which("winget"):
        return [["winget", "install", "--id", "Foundry376.Mailspring", "--exact", "--silent", "--accept-package-agreements",
                 "--accept-source-agreements", "--disable-interactivity"]]
    if platform.system() == "Darwin" and shutil.which("brew"):
        return [["brew", "install", "--cask", "mailspring"]]
    if platform.system() == "Linux" and shutil.which("flatpak"):
        return [["flatpak", "remote-add", "--user", "--if-not-exists", "flathub", "https://dl.flathub.org/repo/flathub.flatpakrepo"],
                ["flatpak", "install", "--user", "-y", "flathub", FLATPAK]]
    return None


def start():
    program = _program()
    if not program:
        raise HTTPException(404, "Mailspring is not installed.")
    # Without this app's own Python settings, and not ending together with it
    apart = {"creationflags": subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP} if os.name == "nt" else {"start_new_session": True}
    subprocess.Popen(program, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, cwd=Path.home(), **apart)


@router.get("/api/mailspring")
async def status():
    installed = bool(await asyncio.to_thread(_program))
    return {"installed": installed, "connected": bool(_access().get("enabled")), "accounts": await accounts() if installed else []}


@router.post("/api/mailspring/open")
async def open_mailspring():
    await asyncio.to_thread(start)
    return {"ok": True}


@router.post("/api/mailspring/setup")
async def set_up():
    async def events():
        if not await asyncio.to_thread(_program):
            steps = _installer()
            if not steps:
                yield {"error": "Install Mailspring from https://www.getmailspring.com/download first, then press this button again."}
                return
            yield {"status": "Downloading and installing Mailspring (about 300 MB)..."}
            for step in steps:
                done = await asyncio.to_thread(subprocess.run, step, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=1800)
            # The installer starts it straight away, before anything is set up
            if not await asyncio.to_thread(_program):
                yield {"error": f"Mailspring could not be installed: {(done.stdout + done.stderr).strip()[-300:]}"}
                return
        if not _access().get("enabled"):
            if await asyncio.to_thread(_is_running):
                yield {"error": "Mailspring is open. Close it (right-click its icon next to the clock and choose Quit), then press this button again."}
                return
            yield {"status": "Adding your Springmail add-ons..."}
            async with http_client(timeout=60, follow_redirects=True) as client:
                answer = await client.get(ADDONS_URL)
                answer.raise_for_status()
            settings = await asyncio.to_thread(_unpack_addons, answer.content, _config_file().parent / "packages")
            settings.setdefault("core", {})["mcp"] = {"enabled": True, "accessLevel": "read-write-send", "port": 2587,
                                                      "token": _access().get("token") or str(uuid.uuid4())}
            await asyncio.to_thread(_save_settings, settings)
        await asyncio.to_thread(start)
        yield {"status": "Mailspring is opening. Choose your mail provider there and sign in. Your mail then shows up here.", "done": True}
    return rea._ndjson(events())
