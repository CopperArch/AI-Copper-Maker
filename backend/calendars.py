"""Calendar accounts, events found in mail and the calendar feed."""
import asyncio
import json
import re
import uuid
from datetime import datetime, timedelta

from fastapi import APIRouter, HTTPException
from fastapi.responses import Response
from pydantic import BaseModel

import cloud
import core
import mail
from http_util import http_client

router = APIRouter()

CALENDAR_PROVIDERS = {
    "google":    {"label": "Google Calendar",           "caldav_url": "", "caldav_supported": False, "note": "Google's CalDAV endpoint requires OAuth, not an app password — direct write-back isn't supported here. Subscribe to your AI Copper Maker ICS feed URL instead (Google Calendar > Other calendars > From URL) — approved events show up there automatically."},
    "icloud":    {"label": "iCloud Calendar",            "caldav_url": "https://caldav.icloud.com",          "caldav_supported": True,  "note": "Use an app-specific password from appleid.apple.com."},
    "fastmail":  {"label": "Fastmail",                   "caldav_url": "https://caldav.fastmail.com/dav/",   "caldav_supported": True,  "note": "Use an app password from Fastmail Settings."},
    "zoho":      {"label": "Zoho Calendar",              "caldav_url": "https://calendar.zoho.com/caldav/",  "caldav_supported": True,  "note": "Use an app-specific password."},
    "nextcloud": {"label": "Nextcloud / generic CalDAV", "caldav_url": "",                                   "caldav_supported": True,  "note": "Enter your server's CalDAV base URL, e.g. https://cloud.example.com/remote.php/dav/"},
    "local":     {"label": "Local only (ICS feed)",      "caldav_url": "",                                   "caldav_supported": False, "note": "No CalDAV account — approved events publish only to your local ICS feed, which any calendar app can subscribe to."},
}

class CalendarAccount(BaseModel):
    id: str = ""
    label: str
    provider: str = "local"
    caldav_url: str = ""
    username: str = ""
    app_password: str = ""

class ScanEventsRequest(BaseModel):
    model: str
    subject: str
    sender: str
    body: str
    calendar_account_id: str = ""


# ── Calendar: accounts ────────────────────────────────────────────────────────

@router.get("/api/calendar/providers")
async def calendar_providers():
    return {"providers": CALENDAR_PROVIDERS}

@router.get("/api/calendar/accounts")
async def list_calendar_accounts():
    return {"accounts": [core._redact_account(a) for a in core._load_json_list(core.CALENDAR_ACCOUNTS_FILE)]}

def _test_caldav_login(caldav_url: str, username: str, password: str) -> None:
    """Same reasoning as _test_imap_login: connecting to principal() is what
    actually exercises auth, so failures surface here instead of silently
    saving bad credentials that only break later, on the first real sync."""
    import caldav
    client = caldav.DAVClient(url=caldav_url, username=username, password=password)
    client.principal()

@router.post("/api/calendar/accounts")
async def add_calendar_account(acc: CalendarAccount):
    data = acc.model_dump()
    # Strip every field — see the matching email-account comment: pasted app
    # passwords very easily pick up invisible leading/trailing whitespace.
    for field in ("caldav_url", "username", "app_password", "label"):
        if isinstance(data.get(field), str):
            data[field] = data[field].strip()
    # "local" (ICS-feed-only) and providers without caldav_supported (Google)
    # have no server/credentials to actually test against.
    if data.get("caldav_url"):
        try:
            await asyncio.to_thread(_test_caldav_login, data["caldav_url"], data.get("username", ""), data.get("app_password", ""))
        except Exception as e:
            raise HTTPException(400, f"Couldn't connect to {data['caldav_url']} — check your username/app password: {e}")

    accounts = core._load_json_list(core.CALENDAR_ACCOUNTS_FILE)
    data["id"] = uuid.uuid4().hex[:12]
    accounts.append(data)
    core._save_json_list(core.CALENDAR_ACCOUNTS_FILE, accounts)
    return {"ok": True, "account": core._redact_account(data)}

@router.delete("/api/calendar/accounts/{account_id}")
async def delete_calendar_account(account_id: str):
    accounts = [a for a in core._load_json_list(core.CALENDAR_ACCOUNTS_FILE) if a.get("id") != account_id]
    core._save_json_list(core.CALENDAR_ACCOUNTS_FILE, accounts)
    return {"ok": True}


# ── Calendar: LLM event extraction → pending approval queue ──────────────────
# Nothing here writes to a real calendar without a human approving it first
# (see /api/calendar/events/{id}/approve below).

@router.post("/api/calendar/scan-events")
async def scan_events(req: ScanEventsRequest):
    today = datetime.now().strftime("%Y-%m-%d")
    prompt = f"""Extract any calendar-worthy events (meetings, flights, hotel bookings, appointments, deadlines) from this email. Respond with ONLY a JSON array (no other text, no markdown fences). Each item: {{"title": string, "start": "YYYY-MM-DDTHH:MM", "end": "YYYY-MM-DDTHH:MM or empty string", "all_day": boolean, "location": string, "notes": string}}. Use today's date ({today}) to resolve relative dates like "next Tuesday". If there are no events, respond with [].

Email
From: {req.sender}
Subject: {req.subject}
Body:
{req.body[:4000]}"""

    try:
        content = await cloud._llm_complete(req.model, [{"role": "user", "content": prompt}])
    except Exception as e:
        raise HTTPException(502, f"Model error: {e}")

    match = re.search(r'\[.*\]', content, re.DOTALL)
    extracted = []
    if match:
        try:
            extracted = json.loads(match.group(0))
        except json.JSONDecodeError:
            extracted = []

    events = core._load_json_list(core.CALENDAR_EVENTS_FILE)
    added = []
    for item in extracted if isinstance(extracted, list) else []:
        if not isinstance(item, dict) or not item.get("title") or not item.get("start"):
            continue
        ev = {
            "id": uuid.uuid4().hex[:12],
            "title": str(item.get("title", ""))[:200],
            "start": str(item.get("start", "")),
            "end": str(item.get("end") or ""),
            "all_day": bool(item.get("all_day", False)),
            "location": str(item.get("location", ""))[:200],
            "notes": str(item.get("notes", ""))[:1000],
            "source_subject": req.subject[:200],
            "calendar_account_id": req.calendar_account_id,
            "status": "pending",
            "created_at": datetime.now().isoformat(),
        }
        events.append(ev)
        added.append(ev)
    core._save_json_list(core.CALENDAR_EVENTS_FILE, events)
    if added:
        core._notify("Calendar", f"{len(added)} new event(s) pending approval")
    return {"added": added}


@router.get("/api/calendar/events")
async def list_calendar_events(status: str = ""):
    events = core._load_json_list(core.CALENDAR_EVENTS_FILE)
    if status:
        events = [e for e in events if e.get("status") == status]
    return {"events": events}


def _event_times(event: dict) -> tuple:
    """(start, end) for a calendar. All-day events use dates, and their end
    is the day after the last one, which is how every calendar counts."""
    start = datetime.fromisoformat(event["start"])
    end = datetime.fromisoformat(event["end"]) if event.get("end") else start
    if event.get("all_day"):
        return start.date(), max(start.date(), end.date()) + timedelta(days=1)
    if bool(start.tzinfo) != bool(end.tzinfo):
        start, end = start.astimezone(), end.astimezone()
    return start, max(start, end)

def _push_to_caldav(account: dict, event: dict):
    import caldav
    from icalendar import Calendar as ICal, Event as ICalEvent

    client = caldav.DAVClient(url=account["caldav_url"], username=account.get("username") or "", password=account.get("app_password") or "")
    principal = client.principal()
    calendars = principal.calendars()
    if not calendars:
        raise RuntimeError("No calendars found on this CalDAV account")
    cal = calendars[0]

    ical = ICal()
    ical.add("prodid", "-//AI Copper Maker//EN")
    ical.add("version", "2.0")
    vevent = ICalEvent()
    vevent.add("summary", event["title"])
    start, end = _event_times(event)
    vevent.add("dtstart", start)
    vevent.add("dtend", end)
    if event.get("location"):
        vevent.add("location", event["location"])
    if event.get("notes"):
        vevent.add("description", event["notes"])
    vevent.add("uid", f"{event['id']}@llm-coder.local")
    ical.add_component(vevent)

    cal.save_event(ical.to_ical().decode())


async def _push_to_google_calendar(account: dict, event: dict, access_token: str):
    """Google's own Calendar API — the actual read/write path for a Google
    Sign-In account, since (per the CALENDAR_PROVIDERS note) Google's CalDAV
    endpoint doesn't accept app-password auth at all."""
    start, end = _event_times(event)
    if event.get("all_day"):
        times = {"start": {"date": start.isoformat()}, "end": {"date": end.isoformat()}}
    else:
        # Google rejects a time without an offset; the user means local time.
        times = {"start": {"dateTime": start.astimezone().isoformat()}, "end": {"dateTime": end.astimezone().isoformat()}}
    body: dict = {"summary": event["title"], **times}
    if event.get("location"):
        body["location"] = event["location"]
    if event.get("notes"):
        body["description"] = event["notes"]

    async with http_client(timeout=15) as client:
        r = await client.post(
            f"https://www.googleapis.com/calendar/v3/calendars/{account.get('calendar_id', 'primary')}/events",
            headers={"Authorization": f"Bearer {access_token}"}, json=body,
        )
        if r.status_code not in (200, 201):
            raise RuntimeError(f"Google Calendar API error ({r.status_code}): {r.text[:300]}")


@router.post("/api/calendar/events/{event_id}/{action}")
async def act_on_event(event_id: str, action: str):
    if action not in ("approve", "reject"):
        raise HTTPException(422, "action must be 'approve' or 'reject'")
    events = core._load_json_list(core.CALENDAR_EVENTS_FILE)
    target = next((e for e in events if e.get("id") == event_id), None)
    if not target:
        raise HTTPException(404, "Event not found")

    if action == "reject":
        target["status"] = "rejected"
        core._save_json_list(core.CALENDAR_EVENTS_FILE, events)
        return {"ok": True, "event": target}

    target["status"] = "approved"
    account_id = target.get("calendar_account_id")
    if account_id:
        account = next((a for a in core._load_json_list(core.CALENDAR_ACCOUNTS_FILE) if a.get("id") == account_id), None)
        if account and account.get("auth") == "oauth":
            try:
                access_token = await mail._google_access_token(account["google_account_id"])
                await _push_to_google_calendar(account, target, access_token)
                target["pushed_to_caldav"] = True
            except Exception as e:
                target["caldav_error"] = str(e)
        elif account and account.get("caldav_url"):
            try:
                await asyncio.to_thread(_push_to_caldav, account, target)
                target["pushed_to_caldav"] = True
            except Exception as e:
                target["caldav_error"] = str(e)
    # Read again: a mail scan may have added events during the upload.
    core._save_json_list(core.CALENDAR_EVENTS_FILE, [target if e.get("id") == event_id else e
                                           for e in core._load_json_list(core.CALENDAR_EVENTS_FILE)])
    return {"ok": True, "event": target}


# ── Calendar: universal ICS subscribe feed ────────────────────────────────────
# Works with any calendar app (Google, Outlook, Apple, Fastmail, Thunderbird...)
# via "subscribe by URL" — no per-provider integration needed. This is the
# only path for providers like Google Calendar that don't accept CalDAV
# app-password writes. Since the whole point of this one endpoint is to be
# reachable by something other than your own browser (another device's
# calendar app, potentially over the LAN), it can't rely on "only this
# machine can reach the API" the way every other endpoint now does — so it
# carries its own per-install random token in the URL instead of being a
# bare, guessable path.

def _get_ics_feed_token() -> str:
    cfg = core.load_config()
    token = cfg.get("ics_feed_token")
    if not token:
        token = uuid.uuid4().hex
        cfg["ics_feed_token"] = token
        core.write_config(cfg)
    return token

@router.get("/api/calendar/feed-token")
async def calendar_feed_token():
    return {"token": _get_ics_feed_token()}

@router.get("/api/calendar/feed.ics")
async def calendar_feed(token: str = ""):
    if token != _get_ics_feed_token():
        raise HTTPException(403, "Missing or incorrect feed token.")
    from icalendar import Calendar as ICal, Event as ICalEvent

    ical = ICal()
    ical.add("prodid", "-//AI Copper Maker//EN")
    ical.add("version", "2.0")
    ical.add("x-wr-calname", "AI Copper Maker")

    for event in core._load_json_list(core.CALENDAR_EVENTS_FILE):
        if event.get("status") != "approved":
            continue
        try:
            start, end = _event_times(event)
        except (KeyError, ValueError):
            continue
        vevent = ICalEvent()
        vevent.add("summary", event["title"])
        vevent.add("dtstart", start)
        vevent.add("dtend", end)
        if event.get("location"):
            vevent.add("location", event["location"])
        if event.get("notes"):
            vevent.add("description", event["notes"])
        vevent.add("uid", f"{event['id']}@llm-coder.local")
        ical.add_component(vevent)

    return Response(content=ical.to_ical(), media_type="text/calendar")
