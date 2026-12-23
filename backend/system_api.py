"""Health, hardware, version and updates of the app itself."""
import asyncio
import os
import platform
import re
import subprocess

from fastapi import APIRouter

import core
from http_util import http_client, PROBE_TIMEOUT

router = APIRouter()

# ── Health ─────────────────────────────────────────────────────────────────────

@router.get("/api/system/ram")
async def system_ram():
    # This ships as a Windows app too — a bare open("/proc/meminfo") would
    # 500 this endpoint (and the RAM badge in the frontend) there.
    if platform.system() == "Windows":
        import ctypes

        class _MemStatus(ctypes.Structure):
            _fields_ = [("dwLength", ctypes.c_ulong),
                        ("dwMemoryLoad", ctypes.c_ulong),
                        ("ullTotalPhys", ctypes.c_ulonglong),
                        ("ullAvailPhys", ctypes.c_ulonglong),
                        ("ullTotalPageFile", ctypes.c_ulonglong),
                        ("ullAvailPageFile", ctypes.c_ulonglong),
                        ("ullTotalVirtual", ctypes.c_ulonglong),
                        ("ullAvailVirtual", ctypes.c_ulonglong),
                        ("ullAvailExtendedVirtual", ctypes.c_ulonglong)]

        stat = _MemStatus()
        stat.dwLength = ctypes.sizeof(_MemStatus)
        if not ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(stat)):
            return {"available_gb": None, "total_gb": None, "error": "memory status unavailable"}
        return {
            "available_gb": round(stat.ullAvailPhys / 1e9, 1),
            "total_gb": round(stat.ullTotalPhys / 1e9, 1),
        }
    if platform.system() == "Darwin":
        try:
            total = int(subprocess.run(["sysctl", "-n", "hw.memsize"], capture_output=True, text=True, timeout=5, check=True).stdout)
            pages = subprocess.run(["vm_stat"], capture_output=True, text=True, timeout=5, check=True).stdout
            size = int(re.search(r"page size of (\d+)", pages)[1])
            free = sum(int(n) for n in re.findall(r"^Pages (?:free|inactive|speculative|purgeable):\s+(\d+)", pages, re.M)) * size
            return {"available_gb": round(free / 1e9, 1), "total_gb": round(total / 1e9, 1)}
        except (OSError, subprocess.SubprocessError, ValueError, TypeError):
            return {"available_gb": None, "total_gb": None, "error": "memory info unavailable"}
    info = {}
    try:
        with open("/proc/meminfo", encoding="utf-8") as f:
            for line in f:
                parts = line.split(":")
                if len(parts) == 2:
                    info[parts[0].strip()] = int(parts[1].strip().split()[0])
    except OSError:
        return {"available_gb": None, "total_gb": None, "error": "memory info unavailable on this platform"}
    return {
        "available_gb": round(info.get("MemAvailable", 0) / 1024 / 1024, 1),
        "total_gb": round(info.get("MemTotal", 0) / 1024 / 1024, 1),
    }

@router.get("/api/system/vram")
async def system_vram():
    return core._detect_vram()

def _get_lan_ip() -> str:
    """The machine's LAN-facing address, for building URLs another device on
    the same network can actually reach — 'localhost' in a URL only ever
    means the fetching device itself, so it's useless once copied anywhere
    else (e.g. into a phone's calendar app, or another PC's client). Opens a
    UDP socket to a public address without sending anything, purely to see
    which local interface/IP the OS would route through."""
    import socket
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.connect(("8.8.8.8", 80))
            return s.getsockname()[0]
    except Exception:
        return "127.0.0.1"

@router.get("/api/system/lan-ip")
async def system_lan_ip():
    return {"ip": _get_lan_ip()}

@router.get("/api/health")
async def health():
    async def up(client, url: str) -> bool:
        try:
            return (await client.get(url)).status_code == 200
        except Exception:
            return False

    async with http_client(timeout=PROBE_TIMEOUT) as client:
        ollama, lmstudio, llama_cpp, airllm = await asyncio.gather(
            up(client, f"{core.OLLAMA}/api/tags"), up(client, f"{core.LMSTUDIO}/v1/models"),
            up(client, f"{core.LLAMA_CPP}/v1/models"), up(client, f"{core.AIRLLM}/health"))
    return {"status": "ok", "ollama": ollama, "lmstudio": lmstudio, "llama_cpp": llama_cpp, "airllm": airllm}

# No formal release process (no GitHub Releases/tags exist for this repo —
# see the note on /api/update/check below) — bump this by hand alongside the
# README's own "v0.2" heading whenever a notable batch of changes lands.
def _app_version() -> str:
    try:
        r = subprocess.run(["git", "describe", "--tags", "--always", "--dirty"],
                           capture_output=True, text=True, cwd=core.REPO_DIR, timeout=10)
        return r.stdout.strip() or "dev"
    except (OSError, subprocess.TimeoutExpired):
        return "dev"  # git is optional: only the version label and updates need it


APP_VERSION = _app_version()


async def _run_git(*args: str) -> tuple[int, str]:
    try:
        proc = await asyncio.create_subprocess_exec(
            "git", *args, cwd=str(core.REPO_DIR), env={**os.environ, "GIT_TERMINAL_PROMPT": "0"},
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT,
        )
    except FileNotFoundError:
        return 127, "git is not installed"
    out, _ = await proc.communicate()
    return proc.returncode, out.decode(errors="replace").strip()

@router.get("/api/version")
async def get_version():
    return {"version": APP_VERSION}

def _no_git_repo_message() -> str:
    return (
        "This install has no .git directory (e.g. a Docker build or a "
        "downloaded ZIP), so it can't check GitHub for updates this way — "
        "pull the latest source on the host and rebuild/reinstall instead."
    )

@router.get("/api/update/check")
async def check_for_update():
    """No GitHub Releases exist for this repo yet (checked: no tags at all),
    so this compares against the remote branch's actual latest commit rather
    than a formal release — functionally the same "is there something newer"
    notification without requiring a release process to be set up first."""
    if not (core.REPO_DIR / ".git").exists():
        return {"update_available": False, "error": _no_git_repo_message()}
    try:
        code, _ = await _run_git("fetch", "origin", "master")
        if code != 0:
            return {"update_available": False, "error": "Could not reach GitHub to check for updates."}
        _, local_sha = await _run_git("rev-parse", "HEAD")
        _, remote_sha = await _run_git("rev-parse", "origin/master")
        _, count_str = await _run_git("rev-list", "--count", f"{local_sha}..{remote_sha}")
        commits_behind = int(count_str or 0)
        _, latest_msg = await _run_git("log", "-1", "--pretty=%s", remote_sha)
        return {
            "update_available": commits_behind > 0,
            "commits_behind": commits_behind,
            "local_sha": local_sha[:8],
            "remote_sha": remote_sha[:8],
            "latest_commit_message": latest_msg,
        }
    except Exception as e:
        return {"update_available": False, "error": str(e)}

@router.post("/api/update/apply")
async def apply_update():
    if not (core.REPO_DIR / ".git").exists():
        return {"ok": False, "error": _no_git_repo_message()}
    _, status_out = await _run_git("status", "--porcelain")
    if status_out.strip():
        return {"ok": False, "error": "You have uncommitted local changes in this repo — commit or stash them first, then try updating again. Pulling over dirty local changes risks losing or conflicting with them."}
    code, output = await _run_git("fetch", "origin", "master")
    if code != 0:
        return {"ok": False, "error": output}
    code, _ = await _run_git("merge-base", "--is-ancestor", "origin/master", "HEAD")
    if code == 0:
        return {"ok": True, "output": "Already up to date.", "restart_required": False}
    # A plain `pull --ff-only` fails whenever HEAD is a feature branch or a
    # local master whose work was squash-merged on GitHub — the content is
    # already in origin/master but the commit hashes differ. Moving to
    # origin/master is safe exactly when nothing local would be lost.
    _, branch = await _run_git("rev-parse", "--abbrev-ref", "HEAD")
    refs = ["HEAD"] if branch == "master" else ["HEAD", "master"]
    for ref in refs:
        if not await _is_published(ref):
            name = branch if ref == "HEAD" else ref
            return {"ok": False, "error": f"'{name}' has commits that aren't on GitHub's master yet — publish or merge them first, then try updating again. Updating now would discard them."}
    code, output = await _run_git("checkout", "-B", "master", "origin/master")
    if code != 0:
        return {"ok": False, "error": output}
    return {"ok": True, "output": output, "restart_required": True}

async def _is_published(ref: str) -> bool:
    """True if `ref` is missing, behind origin/master, or its content is
    already identical to origin/master (the squash-merge case)."""
    code, _ = await _run_git("rev-parse", "--verify", "--quiet", ref)
    if code != 0:
        return True
    code, _ = await _run_git("merge-base", "--is-ancestor", ref, "origin/master")
    if code == 0:
        return True
    code, _ = await _run_git("diff", "--quiet", ref, "origin/master")
    return code == 0
