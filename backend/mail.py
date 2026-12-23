"""Email accounts, Google sign-in, messages, drafts and contacts."""
import asyncio
import base64
import hashlib
import html
import imaplib
import json
import os
import re
import secrets
import smtplib
import ssl
import time
import uuid
import xml.etree.ElementTree as ET
from email import message_from_bytes
from email.header import decode_header
from email.message import EmailMessage as StdEmailMessage
from email.utils import getaddresses, parseaddr
from pathlib import Path

import httpx
from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from pydantic import BaseModel

import cloud
import core
import mailspring
from http_util import http_client

router = APIRouter()

# ── Google Sign-In (OAuth) ───────────────────────────────────────────────────
# An alternative to the app-password flow above, specifically for Google:
# Gmail rejects normal passwords over IMAP outright, and Google Calendar's
# CalDAV endpoint doesn't accept app passwords at all (see the note on
# CALENDAR_PROVIDERS["google"]) — OAuth is the only way to get real read/write
# access to either. One sign-in covers both Gmail and Calendar at once, since
# they're the same Google account; the user still explicitly confirms before
# either one is actually imported (see /confirm below) rather than this
# silently wiring up access the moment they grant consent.

GOOGLE_OAUTH_FILE = Path(__file__).parent.parent / "google_oauth.json"
GOOGLE_OAUTH_SCOPES = " ".join([
    "openid", "email",
    # NOT gmail.readonly/gmail.send — those are Gmail REST API scopes, and
    # this app never calls that API; email access here is imaplib/smtplib
    # talking directly to imap.gmail.com/smtp.gmail.com via XOAUTH2, which
    # Google only honors for legacy-protocol access under the separate
    # mail.google.com scope. Requesting the REST scopes instead produces a
    # token that refreshes fine but that Gmail's IMAP server still rejects
    # with a bare "[AUTHENTICATIONFAILED] Invalid credentials" — confirmed
    # live: a real refreshed access token with gmail.readonly/gmail.send
    # scope was rejected by imap.gmail.com every time.
    "https://mail.google.com/",
    "https://www.googleapis.com/auth/calendar",
])

# In-memory only — short-lived (minutes), and losing them on a backend
# restart just means the user redoes the sign-in click, not a real problem.
_OAUTH_STATE: dict[str, dict] = {}      # state token -> {created}, CSRF guard for /login -> /callback
_OAUTH_PENDING: dict[str, dict] = {}    # pending id -> discovered account, awaiting user confirmation

def _sweep_oauth_temp(max_age: int = 900):
    """Drop states/pending sign-ins older than max_age so abandoned flows
    can't accumulate forever — nothing else ever expires them."""
    cutoff = time.time() - max_age
    for k in [k for k, v in _OAUTH_STATE.items() if v.get("created", 0) < cutoff]:
        _OAUTH_STATE.pop(k, None)
    for k in [k for k, v in _OAUTH_PENDING.items() if v.get("created", 0) < cutoff]:
        _OAUTH_PENDING.pop(k, None)

def _load_google_oauth() -> dict:
    if GOOGLE_OAUTH_FILE.exists():
        try:
            return json.loads(GOOGLE_OAUTH_FILE.read_text(encoding="utf-8"))
        except json.JSONDecodeError:
            pass
    return {"client_id": "", "client_secret": "", "accounts": []}

def _save_google_oauth(data: dict):
    GOOGLE_OAUTH_FILE.write_text(json.dumps(data, indent=2), encoding="utf-8", newline="\n")
    try:
        os.chmod(GOOGLE_OAUTH_FILE, 0o600)
    except OSError:
        pass

class GoogleOAuthConfig(BaseModel):
    client_id: str
    client_secret: str

@router.get("/api/oauth/google/config")
async def google_oauth_config():
    data = _load_google_oauth()
    return {"configured": bool(data.get("client_id") and data.get("client_secret"))}

@router.post("/api/oauth/google/config")
async def set_google_oauth_config(cfg: GoogleOAuthConfig):
    data = _load_google_oauth()
    data["client_id"] = cfg.client_id.strip()
    data["client_secret"] = cfg.client_secret.strip()
    _save_google_oauth(data)
    return {"ok": True}

def _google_redirect_uri(request: Request) -> str:
    # Built from whatever host the browser actually used to reach us (LAN IP
    # or localhost) rather than hardcoded, so it works either way — as long
    # as that exact URL is one of the ones registered in Google Cloud
    # Console (the setup step only the user can do; see the /login 400 below).
    return f"{request.url.scheme}://{request.url.netloc}/api/oauth/google/callback"

@router.get("/api/oauth/google/login")
async def google_oauth_login(request: Request):
    data = _load_google_oauth()
    if not data.get("client_id"):
        # Redirects back into the app rather than raising — a bare GET to this
        # endpoint (e.g. someone hits it directly, or a race with the frontend's
        # own pre-check) would otherwise strand the user on a raw JSON error
        # page with no way back in, unlike every other error path in this app.
        return RedirectResponse("/?google_oauth_error=not_configured")
    _sweep_oauth_temp()
    state = uuid.uuid4().hex
    _OAUTH_STATE[state] = {"created": time.time()}
    params = {
        "client_id": data["client_id"],
        "redirect_uri": _google_redirect_uri(request),
        "response_type": "code",
        "scope": GOOGLE_OAUTH_SCOPES,
        "access_type": "offline",       # needed to get a refresh_token back
        "prompt": "select_account consent",  # consent: forces a fresh refresh_token every time
        "state": state,
    }
    url = f"https://accounts.google.com/o/oauth2/v2/auth?{httpx.QueryParams(params)}"
    return RedirectResponse(url)

@router.get("/api/oauth/google/callback")
async def google_oauth_callback(request: Request, code: str = "", state: str = "", error: str = ""):
    if error:
        return RedirectResponse(f"/?google_oauth_error={error}")
    if state not in _OAUTH_STATE:
        return RedirectResponse("/?google_oauth_error=invalid_state")
    del _OAUTH_STATE[state]

    data = _load_google_oauth()
    async with http_client(timeout=15) as client:
        r = await client.post("https://oauth2.googleapis.com/token", data={
            "client_id": data["client_id"],
            "client_secret": data["client_secret"],
            "code": code,
            "grant_type": "authorization_code",
            "redirect_uri": _google_redirect_uri(request),
        })
        if r.status_code != 200:
            try:
                why = r.json().get("error_description") or r.json().get("error")
            except ValueError:
                why = f"HTTP {r.status_code}"
            return RedirectResponse(f"/?{httpx.QueryParams(google_oauth_error=f'Google said: {why}')}")
        tokens = r.json()
        access_token = tokens["access_token"]
        refresh_token = tokens.get("refresh_token", "")

        r2 = await client.get("https://www.googleapis.com/oauth2/v3/userinfo",
                               headers={"Authorization": f"Bearer {access_token}"})
        email = r2.json().get("email", "") if r2.status_code == 200 else ""

        calendars = []
        r3 = await client.get("https://www.googleapis.com/calendar/v3/users/me/calendarList",
                               headers={"Authorization": f"Bearer {access_token}"})
        if r3.status_code == 200:
            calendars = [{"id": c["id"], "summary": c.get("summary", c["id"])} for c in r3.json().get("items", [])]

    pending_id = uuid.uuid4().hex
    _OAUTH_PENDING[pending_id] = {
        "email": email, "refresh_token": refresh_token, "access_token": access_token,
        "calendars": calendars, "mail": "https://mail.google.com/" in tokens.get("scope", GOOGLE_OAUTH_SCOPES), "created": time.time(),
    }
    return RedirectResponse(f"/?google_oauth_pending={pending_id}")

@router.get("/api/oauth/google/pending/{pending_id}")
async def google_oauth_pending(pending_id: str):
    _sweep_oauth_temp()
    p = _OAUTH_PENDING.get(pending_id)
    if not p:
        raise HTTPException(404, "That sign-in has expired — try again.")
    return {"email": p["email"], "calendars": p["calendars"], "mail": p["mail"]}

class GoogleOAuthConfirm(BaseModel):
    pending_id: str
    import_email: bool = False
    import_calendar: bool = False
    calendar_id: str = "primary"

@router.post("/api/oauth/google/confirm")
async def google_oauth_confirm(req: GoogleOAuthConfirm):
    p = _OAUTH_PENDING.pop(req.pending_id, None)
    if not p:
        raise HTTPException(404, "That sign-in has expired — try again.")
    if req.import_email and not p["mail"]:
        raise HTTPException(400, "Google was not allowed to share your mail. Sign in again and tick the box for Gmail.")

    data = _load_google_oauth()
    known = next((a for a in data.setdefault("accounts", []) if a["email"] == p["email"]), None)
    if known:  # signed in again: what uses the account goes on with the new token
        known["refresh_token"] = p["refresh_token"] or known["refresh_token"]
    else:
        known = {"id": uuid.uuid4().hex[:12], "email": p["email"], "refresh_token": p["refresh_token"]}
        data["accounts"].append(known)
    account_id = known["id"]
    _save_google_oauth(data)

    def has(file: Path, **more) -> bool:
        wanted = {"google_account_id": account_id, **more}
        return any(all(a.get(k) == v for k, v in wanted.items()) for a in core._load_json_list(file))

    if req.import_email and not has(core.EMAIL_ACCOUNTS_FILE):
        accounts = core._load_json_list(core.EMAIL_ACCOUNTS_FILE)
        accounts.append({
            "id": uuid.uuid4().hex[:12], "label": f"{p['email']} (Google Sign-In)", "provider": "gmail",
            "email": p["email"], "username": p["email"],
            "imap_host": "imap.gmail.com", "imap_port": 993,
            "smtp_host": "smtp.gmail.com", "smtp_port": 587, "smtp_ssl": False,
            "auth": "oauth", "google_account_id": account_id, "app_password": "",
        })
        core._save_json_list(core.EMAIL_ACCOUNTS_FILE, accounts)

    if req.import_calendar and not has(core.CALENDAR_ACCOUNTS_FILE, calendar_id=req.calendar_id):
        accounts = core._load_json_list(core.CALENDAR_ACCOUNTS_FILE)
        accounts.append({
            "id": uuid.uuid4().hex[:12], "label": f"{p['email']} (Google Sign-In)", "provider": "google",
            "caldav_url": "", "username": p["email"], "app_password": "",
            "auth": "oauth", "google_account_id": account_id, "calendar_id": req.calendar_id,
        })
        core._save_json_list(core.CALENDAR_ACCOUNTS_FILE, accounts)

    return {"ok": True, "email": p["email"]}

@router.post("/api/oauth/google/cancel/{pending_id}")
async def google_oauth_cancel(pending_id: str):
    _OAUTH_PENDING.pop(pending_id, None)
    return {"ok": True}

async def _google_access_token(google_account_id: str) -> str:
    """Refresh tokens don't expire on their own (they're only invalidated by
    the user revoking access), but access tokens are short-lived — always
    exchange for a fresh one rather than caching, simplest thing that works
    correctly for a personal app making occasional, not high-frequency, calls."""
    data = _load_google_oauth()
    acc = next((a for a in data.get("accounts", []) if a["id"] == google_account_id), None)
    if not acc:
        raise RuntimeError("Google account not found — it may have been disconnected.")
    async with http_client(timeout=15) as client:
        r = await client.post("https://oauth2.googleapis.com/token", data={
            "client_id": data["client_id"], "client_secret": data["client_secret"],
            "refresh_token": acc["refresh_token"], "grant_type": "refresh_token",
        })
        if r.status_code != 200:
            if "invalid_grant" in r.text:
                raise RuntimeError(f"Google has ended the sign-in of {acc['email']}. Press \"Sign in with Google\" again. If this happens "
                                   "every week, press \"Publish app\" in Google's console (step 3 of the Google setup).")
            raise RuntimeError(f"Google token refresh failed: {r.text[:300]}")
        return r.json()["access_token"]


# ── Microsoft Sign-In (Outlook, Hotmail, Live, Microsoft 365) ─────────────────
# Microsoft takes no passwords from mail programs. An app on somebody's own
# computer cannot keep a secret, so it only has a client ID and proves with
# PKCE that the answer is for itself.

MICROSOFT_OAUTH_FILE = core.REPO_DIR / "microsoft_oauth.json"
# The ID of this app at Microsoft. Not a secret: whoever publishes the app can
# put theirs here, and nobody else has to register anything.
MICROSOFT_CLIENT_ID = ""
MICROSOFT_URL = "https://login.microsoftonline.com/common/oauth2/v2.0"
MICROSOFT_SCOPES = ("openid email profile offline_access "
                    "https://outlook.office.com/IMAP.AccessAsUser.All https://outlook.office.com/SMTP.Send")


def _load_microsoft() -> dict:
    try:
        return json.loads(MICROSOFT_OAUTH_FILE.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}


def _save_microsoft(data: dict):
    MICROSOFT_OAUTH_FILE.write_text(json.dumps(data, indent=2), encoding="utf-8", newline="\n")
    try:
        os.chmod(MICROSOFT_OAUTH_FILE, 0o600)
    except OSError:
        pass


def _microsoft_client_id() -> str:
    return _load_microsoft().get("client_id") or MICROSOFT_CLIENT_ID


def _microsoft_redirect(request: Request) -> str:
    # Microsoft allows plain http for the name localhost only.
    return f"http://localhost:{request.url.port or 80}/api/oauth/microsoft/callback"


def _sign_in_page(message: str, done: bool = False) -> HTMLResponse:
    return HTMLResponse(f"<!DOCTYPE html><title>Microsoft sign-in</title><body style='font:16px sans-serif;padding:2em'>"
                        f"<p>{html.escape(message)}</p><p>You can close this window.</p>"
                        + ("<script>window.close()</script>" if done else ""))


class MicrosoftConfig(BaseModel):
    client_id: str


@router.get("/api/oauth/microsoft/config")
async def microsoft_config(request: Request):
    return {"configured": bool(_microsoft_client_id()), "redirect_uri": _microsoft_redirect(request)}


@router.post("/api/oauth/microsoft/config")
async def set_microsoft_config(cfg: MicrosoftConfig):
    client_id = cfg.client_id.strip()
    if not re.fullmatch(r"[0-9a-fA-F]{8}(-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}", client_id):
        raise HTTPException(400, "That is not an Application (client) ID. It looks like 1a2b3c4d-1234-1234-1234-1a2b3c4d5e6f.")
    _save_microsoft({**_load_microsoft(), "client_id": client_id})
    return {"ok": True}


@router.get("/api/oauth/microsoft/login")
async def microsoft_login(request: Request):
    client_id = _microsoft_client_id()
    if not client_id:
        return _sign_in_page("Microsoft sign-in is not set up yet. Press \"Microsoft setup\" in the app first.")
    _sweep_oauth_temp()
    state, verifier = uuid.uuid4().hex, secrets.token_urlsafe(48)
    _OAUTH_STATE[state] = {"created": time.time(), "verifier": verifier}
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).decode().rstrip("=")
    return RedirectResponse(f"{MICROSOFT_URL}/authorize?" + str(httpx.QueryParams({
        "client_id": client_id, "response_type": "code", "redirect_uri": _microsoft_redirect(request),
        "scope": MICROSOFT_SCOPES, "state": state, "prompt": "select_account",
        "code_challenge": challenge, "code_challenge_method": "S256"})))


@router.get("/api/oauth/microsoft/callback")
async def microsoft_callback(request: Request, code: str = "", state: str = "", error: str = "", error_description: str = ""):
    started = _OAUTH_STATE.pop(state, None)
    if not started or "verifier" not in started:
        return _sign_in_page("That sign-in has expired. Please try again.")
    if error or not code:
        return _sign_in_page(f"Microsoft did not sign you in: {error_description or error or 'no reason given'}")
    async with http_client(timeout=15) as client:
        r = await client.post(f"{MICROSOFT_URL}/token", data={
            "client_id": _microsoft_client_id(), "grant_type": "authorization_code", "code": code,
            "redirect_uri": _microsoft_redirect(request), "code_verifier": started["verifier"], "scope": MICROSOFT_SCOPES})
    tokens = {}
    try:
        tokens = r.json()
        refresh_token = tokens["refresh_token"]
        # Straight from Microsoft over TLS, so its signature need not be checked.
        payload = tokens["id_token"].split(".")[1]
        who = json.loads(base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4)))
        address = who.get("email") or who["preferred_username"]
    except (ValueError, KeyError, IndexError):
        reason = tokens.get("error_description", "") if r.status_code != 200 else ""
        return _sign_in_page(f"Microsoft did not sign you in. {reason[:300]}")

    data = _load_microsoft()
    data.setdefault("tokens", {})[address] = refresh_token
    _save_microsoft(data)
    accounts = [a for a in core._load_json_list(core.EMAIL_ACCOUNTS_FILE)
                if not (a.get("email") == address and a.get("provider") == "outlook")]
    account = {
        "id": uuid.uuid4().hex[:12], "label": f"{address} (Microsoft Sign-In)", "email": address, "username": address,
        **{k: v for k, v in EMAIL_PROVIDERS["outlook"].items() if k.startswith(("imap", "smtp"))},
        "provider": "outlook", "auth": "oauth", "app_password": ""}
    if _known_provider(address.rsplit("@", 1)[-1].lower()) == "outlook":  # a personal mailbox, not one of a company
        account["smtp_host"] = "smtp-mail.outlook.com"
    core._save_json_list(core.EMAIL_ACCOUNTS_FILE, accounts + [account])

    def try_mailbox():
        with _open_imap(account["imap_host"], account["imap_port"]) as imap:
            _imap_login(imap, account, tokens["access_token"])
    try:
        await asyncio.to_thread(try_mailbox)
    except Exception as e:
        return _sign_in_page(f"You are signed in as {address}, but the mailbox does not open yet ({e}). In Outlook on the web, open Settings, Mail, "
                             "Forwarding and IMAP, switch on \"Let devices and apps use IMAP\" and press Save. Then press Refresh in the app.")
    return _sign_in_page(f"Signed in as {address}.", done=True)


async def _microsoft_access_token(address: str) -> str:
    data = _load_microsoft()
    refresh_token = data.get("tokens", {}).get(address)
    if not refresh_token:
        raise RuntimeError("Please sign in with Microsoft again.")
    async with http_client(timeout=15) as client:
        r = await client.post(f"{MICROSOFT_URL}/token", data={
            "client_id": _microsoft_client_id(), "grant_type": "refresh_token",
            "refresh_token": refresh_token, "scope": MICROSOFT_SCOPES})
    if r.status_code != 200:
        raise RuntimeError("Microsoft has ended this sign-in. Please sign in with Microsoft again.")
    tokens = r.json()
    if tokens.get("refresh_token"):  # each use gives a new one, and the old one runs out
        data = _load_microsoft()
        data.setdefault("tokens", {})[address] = tokens["refresh_token"]
        _save_microsoft(data)
    return tokens["access_token"]


async def _access_token(account: dict) -> str:
    """What a signed-in account logs in with; empty for one with a password."""
    if account.get("auth") != "oauth":
        return ""
    if account.get("provider") == "outlook":
        return await _microsoft_access_token(account["email"])
    return await _google_access_token(account["google_account_id"])


# Provider presets covering the most common mail/calendar suppliers via the
# standard IMAP/SMTP/CalDAV protocols (app-password auth — no OAuth app
# registration required). "custom" covers any other standards-compliant
# server. Google Calendar's CalDAV endpoint requires OAuth and rejects app
# passwords, so it's marked unsupported for direct write — the universal ICS
# feed below is the way to get events into Google Calendar (or any other
# calendar app) without needing per-provider write access.

EMAIL_PROVIDERS = {
    "gmail":    {"label": "Gmail",                      "imap_host": "imap.gmail.com",        "imap_port": 993, "smtp_host": "smtp.gmail.com",      "smtp_port": 587, "smtp_ssl": False, "key_url": "https://myaccount.google.com/apppasswords", "note": "Press \"Sign in with Google\" above. Or use an app password, which works at once but needs 2-Step Verification to be on."},
    "outlook":  {"label": "Outlook / Hotmail / Microsoft 365", "imap_host": "outlook.office365.com", "imap_port": 993, "smtp_host": "smtp.office365.com",  "smtp_port": 587, "smtp_ssl": False, "note": "Press \"Sign in with Microsoft\" above. Microsoft does not accept passwords from mail programs."},
    "yahoo":    {"label": "Yahoo Mail",                 "imap_host": "imap.mail.yahoo.com",   "imap_port": 993, "smtp_host": "smtp.mail.yahoo.com", "smtp_port": 587, "smtp_ssl": False, "key_url": "https://login.yahoo.com/account/security/app-passwords", "note": "Yahoo wants an app password instead of your normal one."},
    "icloud":   {"label": "iCloud Mail",                "imap_host": "imap.mail.me.com",      "imap_port": 993, "smtp_host": "smtp.mail.me.com",    "smtp_port": 587, "smtp_ssl": False, "note": "Generate an app-specific password at appleid.apple.com."},
    "fastmail": {"label": "Fastmail",                   "imap_host": "imap.fastmail.com",     "imap_port": 993, "smtp_host": "smtp.fastmail.com",   "smtp_port": 587, "smtp_ssl": False, "note": "Generate an app password in Fastmail Settings > Password & Security."},
    "zoho":     {"label": "Zoho Mail",                  "imap_host": "imap.zoho.com",         "imap_port": 993, "smtp_host": "smtp.zoho.com",       "smtp_port": 587, "smtp_ssl": False, "note": "Generate an app-specific password in Zoho Account Security."},
    "aol":      {"label": "AOL Mail",                   "imap_host": "imap.aol.com",          "imap_port": 993, "smtp_host": "smtp.aol.com",        "smtp_port": 587, "smtp_ssl": False, "note": "Generate an app password in AOL Account Security."},
    "gmx":      {"label": "GMX Mail",                   "imap_host": "imap.gmx.com",          "imap_port": 993, "smtp_host": "smtp.gmx.com",        "smtp_port": 587, "smtp_ssl": False, "note": ""},
    "custom":   {"label": "Custom / Other (IMAP+SMTP)", "imap_host": "",                      "imap_port": 993, "smtp_host": "",                    "smtp_port": 587, "smtp_ssl": False, "note": "Works with any standards-compliant IMAP/SMTP server — enter your provider's host/port."},
}

# Domain → EMAIL_PROVIDERS key, so typing any address at these domains
# resolves instantly without a network round-trip.
_EMAIL_DOMAIN_MAP = {
    "gmail.com": "gmail", "googlemail.com": "gmail",
    "outlook.com": "outlook", "hotmail.com": "outlook", "live.com": "outlook", "msn.com": "outlook",
    "yahoo.com": "yahoo", "ymail.com": "yahoo", "rocketmail.com": "yahoo",
    "icloud.com": "icloud", "me.com": "icloud", "mac.com": "icloud",
    "fastmail.com": "fastmail", "fastmail.fm": "fastmail",
    "zoho.com": "zoho",
    "aol.com": "aol",
    "gmx.com": "gmx", "gmx.net": "gmx",
}

def _known_provider(domain: str) -> str | None:
    """Also the many country versions, such as hotmail.co.uk and yahoo.fr."""
    family = {"hotmail": "outlook", "outlook": "outlook", "live": "outlook", "yahoo": "yahoo"}
    name, _, ending = domain.partition(".")
    return _EMAIL_DOMAIN_MAP.get(domain) or (family.get(name) if re.fullmatch(r"(com?\.)?[a-z]{2}|com", ending) else None)


def _parse_autoconfig_xml(xml_text: str) -> dict | None:
    """Parses a Mozilla autoconfig (config-v1.1.xml) document — the same
    format Thunderbird queries to auto-detect IMAP/SMTP settings from just an
    email address, instead of asking the user to hunt down their provider's
    host/port themselves."""
    try:
        root = ET.fromstring(xml_text)
        incoming = root.find(".//incomingServer[@type='imap']")
        outgoing = root.find(".//outgoingServer[@type='smtp']")
        if incoming is None or outgoing is None:
            return None
        return {
            "imap_host": incoming.findtext("hostname", ""),
            "imap_port": int(incoming.findtext("port", "993")),
            "smtp_host": outgoing.findtext("hostname", ""),
            "smtp_port": int(outgoing.findtext("port", "587")),
            "smtp_ssl": outgoing.findtext("socketType", "") == "SSL",
        }
    except (ET.ParseError, ValueError):
        return None

async def _autoconfig_lookup(domain: str) -> dict | None:
    """Tries the same three sources Thunderbird does, in the same priority
    order: the domain's own hosted autoconfig, its well-known path, then
    Mozilla's central ISPDB (which covers thousands of providers that don't
    self-host autoconfig at all)."""
    urls = [
        f"https://autoconfig.{domain}/mail/config-v1.1.xml",
        f"https://{domain}/.well-known/autoconfig/mail/config-v1.1.xml",
        f"https://autoconfig.thunderbird.net/v1.1/{domain}",
    ]
    async with http_client(timeout=5, follow_redirects=True) as client:
        for url in urls:
            try:
                r = await client.get(url, params={"emailaddress": f"user@{domain}"})
                if r.status_code == 200:
                    parsed = _parse_autoconfig_xml(r.text)
                    if parsed:
                        return parsed
            except Exception:
                continue
    return None

@router.get("/api/email/autoconfig")
async def email_autoconfig(email: str):
    domain = email.rsplit("@", 1)[-1].lower().strip()
    if not domain:
        raise HTTPException(400, "Not a valid email address")
    key = _known_provider(domain)
    if key:
        return {"provider": key, **{k: v for k, v in EMAIL_PROVIDERS[key].items() if k != "label"}}
    found = await _autoconfig_lookup(domain)
    if found:
        return {"provider": "custom", **found}
    raise HTTPException(404, f"Couldn't auto-detect mail settings for {domain} — enter them manually.")


class EmailAccount(BaseModel):
    id: str = ""
    label: str
    provider: str = "custom"
    email: str
    imap_host: str
    imap_port: int = 993
    smtp_host: str
    smtp_port: int = 587
    smtp_ssl: bool = False
    username: str = ""
    app_password: str

class DraftRepliesRequest(BaseModel):
    model: str
    subject: str
    sender: str
    body: str
    instructions: str = ""

class ComposeEmailRequest(BaseModel):
    model: str
    to: str = ""
    instructions: str

class SendEmailRequest(BaseModel):
    account_id: str
    to: str
    subject: str
    body: str
    in_reply_to: str = ""


# ── Email: accounts ──────────────────────────────────────────────────────────

@router.get("/api/email/providers")
async def email_providers():
    return {"providers": EMAIL_PROVIDERS}

@router.get("/api/email/accounts")
async def list_email_accounts():
    own = [core._redact_account(a) for a in core._load_json_list(core.EMAIL_ACCOUNTS_FILE)]
    return {"accounts": await mailspring.accounts() + own}


async def _with_mailspring(work):
    try:
        return await work
    except Exception as e:
        raise HTTPException(502, str(e) or type(e).__name__)


def _tls(host: str) -> ssl.SSLContext:
    """imaplib and smtplib accept any certificate unless they are given a context,
    which would hand the password to whoever answers in the server's place."""
    context = ssl.create_default_context()
    if host.lower() in ("localhost", "127.0.0.1", "::1"):  # e.g. Proton Bridge, which signs its own
        context.check_hostname = False
        context.verify_mode = ssl.CERT_NONE
    return context

def _open_imap(host: str, port: int) -> imaplib.IMAP4_SSL:
    return imaplib.IMAP4_SSL(host, port, ssl_context=_tls(host), timeout=30)

def _test_imap_login(host: str, port: int, username: str, password: str) -> None:
    """Raises with the real IMAP error on failure. Runs in a worker thread —
    imaplib is blocking — so the add-account request doesn't stall the event
    loop while it connects."""
    with _open_imap(host, port) as imap:
        if "LOGINDISABLED" in imap.capabilities:
            raise RuntimeError("this mail service no longer accepts passwords or app passwords from other apps")
        imap.login(username, password)

@router.post("/api/email/accounts")
async def add_email_account(acc: EmailAccount):
    data = acc.model_dump()
    # Strip every field — a stray leading/trailing space or newline picked up
    # from copy-pasting an app password is invisible in the UI but makes IMAP
    # reject otherwise-correct credentials with the same generic auth error.
    for field in ("email", "username", "app_password", "imap_host", "smtp_host", "label"):
        if isinstance(data.get(field), str):
            data[field] = data[field].strip()
    if not data.get("username"):
        data["username"] = data["email"]
    if data["provider"] == "gmail":
        # Google shows an app password in four groups, with spaces in between
        data["app_password"] = "".join(data["app_password"].split())
        if not re.fullmatch(r"[a-zA-Z]{16}", data["app_password"]):
            raise HTTPException(400, "That is not a Google app password: those have 16 letters. Your normal Google password does not work here.")
    # Verify the credentials actually work before saving — otherwise a typo'd
    # or non-app-specific password (Gmail/Outlook/etc. reject your normal
    # account password over IMAP) silently "succeeds" here and only surfaces
    # as a confusing empty inbox later, with no indication what went wrong.
    try:
        await asyncio.to_thread(_test_imap_login, data["imap_host"], data["imap_port"], data["username"], data["app_password"])
    except imaplib.IMAP4.error as e:
        if data["provider"] == "gmail" and "AUTHENTICATIONFAILED" in str(e):
            raise HTTPException(400, "Google did not accept this address and app password. Check the address, and make the app password while signed in to that same account.")
        raise HTTPException(400, f"Login failed — check your email/app password: {e}")
    except Exception as e:
        raise HTTPException(400, f"Couldn't connect to {data['imap_host']}:{data['imap_port']} — {e}")

    accounts = core._load_json_list(core.EMAIL_ACCOUNTS_FILE)
    data["id"] = uuid.uuid4().hex[:12]
    accounts.append(data)
    core._save_json_list(core.EMAIL_ACCOUNTS_FILE, accounts)
    return {"ok": True, "account": core._redact_account(data)}

@router.delete("/api/email/accounts/{account_id}")
async def delete_email_account(account_id: str):
    accounts = [a for a in core._load_json_list(core.EMAIL_ACCOUNTS_FILE) if a.get("id") != account_id]
    core._save_json_list(core.EMAIL_ACCOUNTS_FILE, accounts)
    return {"ok": True}

class ReorderAccounts(BaseModel):
    order: list[str]  # account ids in the desired display order

@router.put("/api/email/accounts/reorder")
async def reorder_email_accounts(body: ReorderAccounts):
    """Persist a new account order — list position controls both the
    accounts-list display order and which account the dropdown/inbox
    defaults to on load (the select's first <option> is whichever
    account is first in this list)."""
    accounts = core._load_json_list(core.EMAIL_ACCOUNTS_FILE)
    by_id = {a.get("id"): a for a in accounts}
    reordered = [by_id[i] for i in body.order if i in by_id]
    reordered += [a for a in accounts if a.get("id") not in body.order]  # anything unlisted keeps its place at the end
    core._save_json_list(core.EMAIL_ACCOUNTS_FILE, reordered)
    return {"ok": True, "accounts": [core._redact_account(a) for a in reordered]}

def _get_email_account(account_id: str) -> dict:
    for a in core._load_json_list(core.EMAIL_ACCOUNTS_FILE):
        if a.get("id") == account_id:
            return a
    raise HTTPException(404, "Email account not found")


# ── Email: IMAP fetch ────────────────────────────────────────────────────────

def _decode_mime(value: str) -> str:
    if not value:
        return ""
    out = ""
    for text, enc in decode_header(value):
        if isinstance(text, bytes):
            try:
                text = text.decode(enc or "utf-8", errors="replace")
            except LookupError:  # a charset Python has never heard of
                text = text.decode("utf-8", errors="replace")
        out += text
    return out

def _html_to_text(markup: str) -> str:
    markup = re.sub(r"(?is)<(script|style|head)\b.*?</\1\s*>", " ", markup)
    markup = re.sub(r"(?i)<br\s*/?>|</(p|div|tr|li|h[1-6])>", "\n", markup)
    text = html.unescape(re.sub(r"<[^>]+>", " ", markup))
    return re.sub(r"\n\s*\n+", "\n\n", re.sub(r"[ \t\xa0]+", " ", text))

def _extract_body(msg) -> str:
    if msg.is_multipart():
        for part in msg.walk():
            if part.get_content_type() == "text/plain" and "attachment" not in str(part.get("Content-Disposition", "")):
                try:
                    return part.get_payload(decode=True).decode(part.get_content_charset() or "utf-8", errors="replace")
                except Exception:
                    continue
        for part in msg.walk():
            if part.get_content_type() == "text/html" and "attachment" not in str(part.get("Content-Disposition", "")):
                try:
                    markup = part.get_payload(decode=True).decode(part.get_content_charset() or "utf-8", errors="replace")
                    return _html_to_text(markup)
                except Exception:
                    continue
        return ""
    try:
        text = msg.get_payload(decode=True).decode(msg.get_content_charset() or "utf-8", errors="replace")
        return _html_to_text(text) if msg.get_content_type() == "text/html" else text
    except Exception:
        return str(msg.get_payload())

# Messages are always addressed by UID. The plain sequence numbers IMAP also
# offers shift whenever anything is deleted, on any device, so an action sent
# a moment later would hit a different message.

def _imap_mailbox(name: str) -> str:
    """A folder name as an IMAP argument: modified UTF-7 (see
    _decode_imap_utf7), then quoted, since real names contain spaces."""
    out, pending = "", ""

    def flush() -> str:
        encoded = base64.b64encode(pending.encode("utf-16-be")).decode().rstrip("=")
        return f"&{encoded.replace('/', ',')}-" if pending else ""

    for ch in name:
        if " " <= ch <= "~":
            out, pending = out + flush() + ("&-" if ch == "&" else ch), ""
        else:
            pending += ch
    out += flush()
    return '"' + out.replace("\\", "\\\\").replace('"', '\\"') + '"'

def _imap_select(imap, folder: str, readonly: bool = False):
    status, data = imap.select(_imap_mailbox(folder or "INBOX"), readonly=readonly)
    if status != "OK":
        raise RuntimeError(f"Could not open the folder {folder}: {data[0]!r}")

def _imap_uids(imap) -> list[bytes]:
    status, data = imap.uid("SEARCH", None, "ALL")
    return data[0].split() if status == "OK" and data and data[0] else []

def _imap_supports(imap, capability: str) -> bool:
    """Asked after signing in: servers often announce more by then."""
    try:
        status, data = imap.capability()
        return status == "OK" and capability in b" ".join(data).decode("ascii", "replace").upper().split()
    except (imaplib.IMAP4.error, AttributeError):
        return capability in imap.capabilities

def _imap_remove(imap, uids: str):
    """Delete messages for good. Plain EXPUNGE would also remove messages
    another mail program had marked, so it is only the fallback."""
    imap.uid("STORE", uids, "+FLAGS", "(\\Deleted)")
    if _imap_supports(imap, "UIDPLUS"):
        imap.uid("EXPUNGE", uids)
    else:
        imap.expunge()

def _imap_login(imap: imaplib.IMAP4_SSL, account: dict, access_token: str = ""):
    """Branches on how this account authenticates — Google Sign-In accounts
    carry a short-lived access token (fetched fresh by the caller, since
    refreshing one requires an async HTTP call this sync function can't make
    itself) instead of a stored app password."""
    user = account.get("username") or account["email"]
    if account.get("auth") == "oauth":
        auth_string = f"user={user}\x01auth=Bearer {access_token}\x01\x01"
        imap.authenticate("XOAUTH2", lambda _: auth_string.encode())
    else:
        imap.login(user, account["app_password"])

def _imap_fetch(account: dict, folder: str, limit: int, access_token: str = "") -> list:
    messages = []
    with _open_imap(account["imap_host"], account.get("imap_port", 993)) as imap:
        _imap_login(imap, account, access_token)
        _imap_select(imap, folder, readonly=True)
        uids = _imap_uids(imap)[-limit:] if limit > 0 else []
        if not uids:
            return []
        # PEEK, because looking at the list must not mark mail as read.
        status, data = imap.uid("FETCH", b",".join(uids).decode(), "(UID FLAGS BODY.PEEK[])")
        if status != "OK":
            raise RuntimeError("The mail server did not return the messages")
        for i, item in enumerate(data):
            if not isinstance(item, tuple):
                continue
            meta, raw = item
            # Servers may send the flags after the message as well as before.
            if i + 1 < len(data) and isinstance(data[i + 1], bytes):
                meta += data[i + 1]
            uid_match = re.search(rb"UID (\d+)", meta)
            if not uid_match:
                continue
            msg = message_from_bytes(raw)
            body = _extract_body(msg)
            messages.append({
                "uid": uid_match.group(1).decode(),
                "subject": _decode_mime(msg.get("Subject", "")),
                "from": _decode_mime(msg.get("From", "")),
                "date": msg.get("Date", ""),
                "preview": body.strip()[:200],
                "body": body.strip()[:20000],
                "unread": b"\\Seen" not in meta,
            })
    messages.sort(key=lambda m: int(m["uid"]), reverse=True)
    return messages

@router.get("/api/email/{account_id}/messages")
async def get_email_messages(account_id: str, folder: str = "INBOX", limit: int = 25):
    if mailspring.is_ours(account_id):
        messages = await _with_mailspring(mailspring.messages(account_id, folder, limit))
        for m in messages:
            body = m.pop("html")
            m["body"] = (_html_to_text(body) if re.search(r"<\w+[^>]*>", body) else html.unescape(body)).strip()[:20000]
        _harvest_contacts(messages)
        return {"messages": messages}
    account = _get_email_account(account_id)
    try:
        access_token = await _access_token(account)
        messages = await asyncio.to_thread(_imap_fetch, account, folder, limit, access_token)
        _harvest_contacts(messages)
        return {"messages": messages}
    except Exception as e:
        raise HTTPException(502, f"IMAP error: {e}")


def _decode_imap_utf7(name: str) -> str:
    """IMAP folder names are encoded in RFC 3501's modified UTF-7 ('&' where
    standard UTF-7 uses '+', ',' where it uses '/', no padding, '&-' as a
    literal ampersand). Real folder names (INBOX, Sent, Drafts...) are plain
    ASCII and never hit this path — falls back to the raw name on anything
    unexpected rather than failing the whole folder list over one oddly
    named folder."""
    if "&" not in name:
        return name
    try:
        result, i = [], 0
        while i < len(name):
            if name[i] == "&":
                j = name.index("-", i)
                chunk = name[i + 1:j]
                if not chunk:
                    result.append("&")
                else:
                    b64 = (chunk.replace(",", "/") + "=" * (-len(chunk) % 4)).encode("ascii")
                    result.append(base64.b64decode(b64).decode("utf-16-be"))
                i = j + 1
            else:
                result.append(name[i])
                i += 1
        return "".join(result)
    except Exception:
        return name

def _imap_list_folders(account: dict, access_token: str = "") -> list:
    with _open_imap(account["imap_host"], account.get("imap_port", 993)) as imap:
        _imap_login(imap, account, access_token)
        status, data = imap.list()
        if status != "OK" or not data:
            return [{"name": "INBOX", "unread": 0}]
        raw_names = []
        for entry in data:
            if not entry:
                continue
            # A LIST response line looks like: (\HasNoChildren) "/" "INBOX"
            # — the folder name is always the last quoted (or bare) token.
            decoded = (b" ".join(entry) if isinstance(entry, tuple) else entry).decode(errors="replace")
            match = re.search(r'"([^"]*)"\s*$', decoded)
            raw_names.append(match.group(1) if match else decoded.rsplit(" ", 1)[-1])

        folders = []
        for raw_name in raw_names:
            # One STATUS round trip per folder for its unread count (Outlook's
            # "Inbox 11" badges) — quoted since names with spaces ("Sent
            # Mail") are otherwise invalid IMAP syntax. Wrapped per-folder so
            # one folder a server won't report STATUS for (seen on some
            # [Gmail]/... container folders) doesn't blank out every count.
            unread = 0
            try:
                st, st_data = imap.status(f'"{raw_name}"', "(UNSEEN)")
                if st == "OK" and st_data and st_data[0]:
                    m = re.search(rb"UNSEEN\s+(\d+)", st_data[0])
                    if m:
                        unread = int(m.group(1))
            except Exception:
                pass
            folders.append({"name": _decode_imap_utf7(raw_name), "unread": unread})

        # INBOX first, then alphabetical — the order every real mail client uses.
        folders.sort(key=lambda f: (f["name"].upper() != "INBOX", f["name"].lower()))
        return folders or [{"name": "INBOX", "unread": 0}]

@router.get("/api/email/{account_id}/folders")
async def get_email_folders(account_id: str):
    if mailspring.is_ours(account_id):
        return {"folders": await _with_mailspring(mailspring.folders(account_id))}
    account = _get_email_account(account_id)
    try:
        access_token = await _access_token(account)
        folders = await asyncio.to_thread(_imap_list_folders, account, access_token)
        return {"folders": folders}
    except Exception as e:
        raise HTTPException(502, f"IMAP error: {e}")


def _imap_delete(account: dict, folder: str, uid: str, access_token: str = ""):
    with _open_imap(account["imap_host"], account.get("imap_port", 993)) as imap:
        _imap_login(imap, account, access_token)
        _imap_select(imap, folder)
        _imap_remove(imap, uid)

@router.delete("/api/email/{account_id}/messages/{uid}")
async def delete_email_message(account_id: str, uid: str, folder: str = "INBOX"):
    if mailspring.is_ours(account_id):
        await _with_mailspring(mailspring.change("trash_threads", uid))
        return {"ok": True}
    account = _get_email_account(account_id)
    try:
        access_token = await _access_token(account)
        await asyncio.to_thread(_imap_delete, account, folder, uid, access_token)
        return {"ok": True}
    except Exception as e:
        raise HTTPException(502, f"IMAP error: {e}")


def _imap_mark_read(account: dict, folder: str, uid: str, access_token: str = ""):
    with _open_imap(account["imap_host"], account.get("imap_port", 993)) as imap:
        _imap_login(imap, account, access_token)
        _imap_select(imap, folder)
        imap.uid("STORE", uid, "+FLAGS", "(\\Seen)")

@router.post("/api/email/{account_id}/messages/{uid}/read")
async def mark_email_read(account_id: str, uid: str, folder: str = "INBOX"):
    if mailspring.is_ours(account_id):
        await _with_mailspring(mailspring.change("set_unread", uid, unread=False))
        return {"ok": True}
    account = _get_email_account(account_id)
    try:
        access_token = await _access_token(account)
        await asyncio.to_thread(_imap_mark_read, account, folder, uid, access_token)
        return {"ok": True}
    except Exception as e:
        raise HTTPException(502, f"IMAP error: {e}")


def _imap_archive(account: dict, folder: str, uid: str, access_token: str = "") -> str:
    """Moves a message to this account's archive-equivalent folder — swipe-
    to-archive in the frontend. Returns the folder it moved to. Gmail has no
    real "Archive" folder (archiving there just means removing it from
    INBOX; the message stays visible under [Gmail]/All Mail, which is what
    that IMAP folder actually is), so Gmail accounts target that folder
    specifically; everything else looks for a folder literally named
    "Archive". Raises ValueError (→ 400, a real "can't do this" answer) when
    neither exists, rather than silently picking an unrelated folder."""
    existing = _imap_list_folders(account, access_token)
    target = None
    if account.get("provider") == "gmail":
        target = next((f["name"] for f in existing if f["name"] == "[Gmail]/All Mail"), None)
    if not target:
        target = next((f["name"] for f in existing if f["name"].lower() == "archive"), None)
    if not target:
        raise ValueError("No Archive folder found on this account — create one (Gmail accounts use [Gmail]/All Mail automatically and don't need one).")

    with _open_imap(account["imap_host"], account.get("imap_port", 993)) as imap:
        _imap_login(imap, account, access_token)
        _imap_select(imap, folder)
        # IMAP MOVE (RFC 6851) is one round trip and supported by every
        # mainstream provider; copy-then-delete is for servers without it.
        mailbox = _imap_mailbox(target)
        can_move = _imap_supports(imap, "MOVE")
        typ, _ = imap.uid("MOVE" if can_move else "COPY", uid, mailbox)
        if typ != "OK":
            raise ValueError(f"Could not move this message to {target}")
        if not can_move:
            _imap_remove(imap, uid)
    return target

@router.post("/api/email/{account_id}/messages/{uid}/archive")
async def archive_email_message(account_id: str, uid: str, folder: str = "INBOX"):
    if mailspring.is_ours(account_id):
        await _with_mailspring(mailspring.change("archive_threads", uid))
        return {"ok": True, "archived_to": "Archive"}
    account = _get_email_account(account_id)
    try:
        access_token = await _access_token(account)
        target = await asyncio.to_thread(_imap_archive, account, folder, uid, access_token)
        return {"ok": True, "archived_to": target}
    except ValueError as e:
        raise HTTPException(400, str(e))
    except Exception as e:
        raise HTTPException(502, f"IMAP error: {e}")


def _imap_empty_folder(account: dict, folder: str, access_token: str = "") -> int:
    """Permanently deletes every message in `folder` — the "Empty Trash/
    Spam/Junk" action real mail clients offer for exactly those folders.
    Returns how many were removed. `folder` takes a query param, not a path
    segment, since real folder names contain "/" (e.g. "[Gmail]/Bin")."""
    with _open_imap(account["imap_host"], account.get("imap_port", 993)) as imap:
        _imap_login(imap, account, access_token)
        _imap_select(imap, folder)
        uids = [uid.decode() for uid in _imap_uids(imap)]
        for start in range(0, len(uids), 500):  # servers limit the command length
            _imap_remove(imap, ",".join(uids[start:start + 500]))
        return len(uids)

@router.post("/api/email/{account_id}/folders/empty")
async def empty_email_folder(account_id: str, folder: str):
    if mailspring.is_ours(account_id):
        raise HTTPException(400, "Please empty this folder in Mailspring itself.")
    account = _get_email_account(account_id)
    try:
        access_token = await _access_token(account)
        count = await asyncio.to_thread(_imap_empty_folder, account, folder, access_token)
        return {"ok": True, "deleted": count}
    except Exception as e:
        raise HTTPException(502, f"IMAP error: {e}")


def _imap_count_new(account: dict, seen: str | None, access_token: str = "") -> tuple[int, str | None]:
    """How many messages arrived since `seen`, and the new marker to pass
    next time. The marker is "<uidvalidity>:<highest uid>"; when the server
    renumbers a mailbox the first part changes and counting starts afresh."""
    with _open_imap(account["imap_host"], account.get("imap_port", 993)) as imap:
        _imap_login(imap, account, access_token)
        _imap_select(imap, "INBOX", readonly=True)
        validity = (imap.response("UIDVALIDITY")[1] or [b"0"])[0] or b"0"
        uids = [int(uid) for uid in _imap_uids(imap)]
        old_validity, _, last = (seen or "").partition(":")
        same_mailbox = old_validity == validity.decode() and last.isdigit()
        highest = max(uids, default=0)
        if same_mailbox:
            highest = max(highest, int(last))
        new_count = sum(1 for uid in uids if uid > int(last)) if same_mailbox else 0
        return new_count, f"{validity.decode()}:{highest}"


async def _check_new_mail():
    async def check(account: dict):
        try:
            access_token = await _access_token(account)
            return await asyncio.to_thread(_imap_count_new, account, account.get("mail_seen"), access_token)
        except Exception:
            return 0, None  # one broken account shouldn't stop the others

    accounts = core._load_json_list(core.EMAIL_ACCOUNTS_FILE)
    results = await asyncio.gather(*(check(a) for a in accounts))
    markers = {}
    for account, (new_count, seen) in zip(accounts, results):
        if new_count:
            core._notify(f"New email — {account.get('label', account.get('email', ''))}", f"{new_count} new message(s)")
        if seen and seen != account.get("mail_seen"):
            markers[account.get("id")] = seen
    if markers:
        # Read again: accounts may have been added, changed or removed while
        # the servers were being asked.
        accounts = core._load_json_list(core.EMAIL_ACCOUNTS_FILE)
        core._save_json_list(core.EMAIL_ACCOUNTS_FILE, [
            {**a, "mail_seen": markers[a["id"]]} if a.get("id") in markers else a for a in accounts])


# ── Email: LLM-drafted replies (draft-only — never sent automatically) ───────

@router.post("/api/email/draft-replies")
async def draft_replies(req: DraftRepliesRequest):
    prompt = f"""You are drafting an email reply. Write exactly 3 distinct reply options as a JSON array of strings (no other text, no markdown fences).

Original email
From: {req.sender}
Subject: {req.subject}
Body:
{req.body[:4000]}

{"Extra instructions: " + req.instructions if req.instructions else ""}

Each reply should be a complete, ready-to-send email body (no subject line). Vary the 3 options — e.g. one brief, one detailed, one alternative angle. Respond with ONLY a JSON array of exactly 3 strings."""

    try:
        content = await cloud._llm_complete(req.model, [{"role": "user", "content": prompt}])
    except Exception as e:
        raise HTTPException(502, f"Model error: {e}")

    match = re.search(r'\[.*\]', content, re.DOTALL)
    if match:
        try:
            replies = json.loads(match.group(0))
            if isinstance(replies, list) and replies:
                return {"replies": [str(r) for r in replies[:3]]}
        except json.JSONDecodeError:
            pass
    return {"replies": [content.strip()] if content.strip() else ["(No draft generated — try again.)"]}


@router.post("/api/email/compose")
async def compose_email(req: ComposeEmailRequest):
    """Drafts a brand-new email (subject + body) from a short instruction —
    the "Copper AI" compose path, distinct from draft_replies above which
    always answers an existing message. Same JSON-extraction-with-fallback
    shape as draft_replies for consistency."""
    prompt = f"""Draft a new email from scratch based on the instructions below. Respond with ONLY a JSON object (no other text, no markdown fences): {{"subject": string, "body": string}}.

{"Recipient: " + req.to if req.to else ""}
Instructions: {req.instructions}

The body should be a complete, ready-to-send email — no placeholder brackets like [Your Name] unless the instructions specifically ask for a signature placeholder."""
    try:
        content = await cloud._llm_complete(req.model, [{"role": "user", "content": prompt}])
    except Exception as e:
        raise HTTPException(502, f"Model error: {e}")

    match = re.search(r'\{.*\}', content, re.DOTALL)
    if match:
        try:
            draft = json.loads(match.group(0))
            if isinstance(draft, dict) and draft.get("body"):
                return {"subject": str(draft.get("subject", "")), "body": str(draft.get("body", ""))}
        except json.JSONDecodeError:
            pass
    return {"subject": "", "body": content.strip()}


@router.post("/api/email/send")
async def send_email(req: SendEmailRequest):
    # Explicit user-triggered send only — nothing in this app calls this
    # endpoint automatically. Reply drafting (above) never reaches this path
    # on its own; the frontend requires the user to pick a draft and click Send.
    if mailspring.is_ours(req.account_id):
        body = "<br>".join(html.escape(req.body).splitlines())
        await _with_mailspring(mailspring.send(req.account_id, [a for a in getaddresses([req.to]) if a[1]], req.subject, body))
        return {"ok": True}
    account = _get_email_account(req.account_id)
    access_token = await _access_token(account)

    def _send():
        msg = StdEmailMessage()
        msg["From"] = account["email"]
        msg["To"] = req.to
        msg["Subject"] = req.subject
        if req.in_reply_to:
            msg["In-Reply-To"] = req.in_reply_to
            msg["References"] = req.in_reply_to
        msg.set_content(req.body)

        if account.get("smtp_ssl"):
            server = smtplib.SMTP_SSL(account["smtp_host"], account.get("smtp_port", 465), timeout=30, context=_tls(account["smtp_host"]))
        else:
            server = smtplib.SMTP(account["smtp_host"], account.get("smtp_port", 587), timeout=30)
            server.starttls(context=_tls(account["smtp_host"]))
        try:
            user = account.get("username") or account["email"]
            if account.get("auth") == "oauth":
                auth_string = f"user={user}\x01auth=Bearer {access_token}\x01\x01"
                code, resp = server.docmd("AUTH", "XOAUTH2 " + base64.b64encode(auth_string.encode()).decode())
                if code == 334:  # refused; an empty answer makes the server say why
                    code, resp = server.docmd("")
                if code != 235:
                    raise smtplib.SMTPAuthenticationError(code, resp)
            else:
                server.login(user, account["app_password"])
            server.send_message(msg)
        finally:
            try:
                server.quit()
            except smtplib.SMTPServerDisconnected:
                pass  # already gone; the real error, if any, is on its way

    try:
        await asyncio.to_thread(_send)
        return {"ok": True}
    except Exception as e:
        if "SmtpClientAuthentication is disabled" in str(e):
            raise HTTPException(502, "Microsoft has switched off sending from other mail programs for this mailbox. Reading works. "
                                     "To send, switch on SMTP AUTH in its Outlook settings, or ask Microsoft or your administrator.")
        raise HTTPException(502, f"SMTP error: {e}")


# ── Contacts ─────────────────────────────────────────────────────────────────────
# Auto-harvested from inbox fetches (see _harvest_contacts, called from
# get_email_messages above) plus manual entries.

CONTACTS_FILE = Path(__file__).parent.parent / "contacts.json"

class Contact(BaseModel):
    id: str = ""
    name: str
    email: str
    notes: str = ""

def _harvest_contacts(messages: list):
    contacts = core._load_json_list(CONTACTS_FILE)
    by_email = {c["email"].lower(): c for c in contacts if c.get("email")}
    changed = False
    for m in messages:
        name, addr = parseaddr(m.get("from", ""))
        if not addr:
            continue
        key = addr.lower()
        if key in by_email:
            if name and not by_email[key].get("name"):
                by_email[key]["name"] = name
                changed = True
        else:
            new_contact = {"id": uuid.uuid4().hex[:12], "name": name or addr, "email": addr, "notes": "", "source": "harvested"}
            contacts.append(new_contact)
            by_email[key] = new_contact
            changed = True
    if changed:
        core._save_json_list(CONTACTS_FILE, contacts)

@router.get("/api/contacts")
async def list_contacts():
    contacts = core._load_json_list(CONTACTS_FILE)
    contacts.sort(key=lambda c: (c.get("name") or c.get("email") or "").lower())
    return {"contacts": contacts}

@router.post("/api/contacts")
async def add_contact(c: Contact):
    contacts = core._load_json_list(CONTACTS_FILE)
    data = c.model_dump()
    data["id"] = uuid.uuid4().hex[:12]
    data["source"] = "manual"
    contacts.append(data)
    core._save_json_list(CONTACTS_FILE, contacts)
    return {"ok": True, "contact": data}

@router.delete("/api/contacts/{contact_id}")
async def delete_contact(contact_id: str):
    contacts = [c for c in core._load_json_list(CONTACTS_FILE) if c.get("id") != contact_id]
    core._save_json_list(CONTACTS_FILE, contacts)
    return {"ok": True}
