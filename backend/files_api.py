"""File access, for the Files tab and the agent's tools."""
import glob
import os
import shutil
from fnmatch import fnmatch
from pathlib import Path

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel

import core
from storage import read_document, write_document

router = APIRouter()

class FileReadRequest(BaseModel):
    path: str

class FileWriteRequest(BaseModel):
    path: str
    content: str

class FileEditRequest(BaseModel):
    path: str
    old_string: str
    new_string: str
    replace_all: bool = False

class FileSearchRequest(BaseModel):
    pattern: str
    path: str = ""
    content_search: bool = False

class FileDeleteRequest(BaseModel):
    path: str

class FileRenameRequest(BaseModel):
    path: str
    new_name: str

class FileMkdirRequest(BaseModel):
    path: str


# ── File Operations ────────────────────────────────────────────────────────────

# Root for the file tools (read/write/list/search/find, semantic search, and
# uploads). Widened from ~/Downloads/LLM-CODER to the full home directory at
# the user's explicit request, so the agent can search/read/write anywhere
# in their files, not just a dedicated project folder; widened again to
# _wide_scan_roots() below (home + every mounted removable/external/network
# drive) at a later explicit request ("search the whole system and network
# for what you're asking") — a project living on a USB drive or an SMB/NFS
# network share mounted under /media, /mnt, or /run/media is now actually
# reachable, not just guessable-if-it-happens-to-be-under-home. Deliberately
# still stops at "drives attached to this machine" rather than the raw "/"
# root (which would additionally expose /etc, /root, and other Linux users'
# home directories for no real benefit) — every file tool below is
# path-confined via _is_path_under_wide_roots() checks, but note this
# already gives the (already code-executing, unrestricted-system-prompt)
# agent read and write access to real personal data: SSH keys, browser
# profiles, other projects, dotfiles, everything under $HOME and every
# mounted drive.
BASE_PROJECTS = os.path.expanduser("~")

def _wide_scan_roots() -> list[Path]:
    """Home directory plus every mounted removable/external/network drive
    (anything showing up under the standard Linux mount points for those —
    /run/media, /media, /mnt, which is where an SMB/NFS network share or a
    USB drive normally lands once mounted). Used both to widen a *search*
    (find_file/search_files/grep_files scan every root, not just home) and
    to widen the file tools' access *boundary* (_resolve_in_base below) so a
    result found this way can actually be read/written too, not just listed.
    Deliberately stops at "drives actually attached to this machine" rather
    than reaching further onto the LAN — this is what a user asking to
    "search the whole system and network" for a project folder normally
    means in practice; it never widens to the raw "/" root, which would
    expose /etc, /root, and other users' home directories for zero benefit
    (nothing a user's own project would ever live in)."""
    roots = [Path.home()]
    # Inside the Docker container the repo is bind-mounted at /app (the same
    # files as ~/AI-Copper-Maker on the host). It is not literally under the
    # home directory, so without this every /app/... path a model naturally
    # probes gets "Access denied" and real "look through the project" tasks
    # can't make progress. The host runs a second instance of this app
    # directly (no /app mount) — there the append is skipped, so tool reach
    # stays identical on both.
    app_mount = Path("/app")
    if app_mount.is_dir():
        roots.append(app_mount)
    for pattern in ("/run/media/*/*", "/media/*", "/mnt/*"):
        roots.extend(Path(p) for p in glob.glob(pattern) if Path(p).is_dir())
    return roots + _windows_drives()

def _windows_drives() -> list[Path]:
    """The Windows counterpart of the mount points above: every other drive,
    but not the system one, for the same reason "/" is left out."""
    if core.HOST_ENV["system"] != "Windows":
        return []
    import ctypes
    kernel32 = ctypes.windll.kernel32
    mask = kernel32.GetLogicalDrives()
    system = os.environ.get("SystemDrive", "C:").upper()
    drives = [f"{chr(65 + i)}:" for i in range(26) if mask >> i & 1]
    removable, fixed, remote = 2, 3, 4
    return [Path(d + "\\") for d in drives
            if d != system and kernel32.GetDriveTypeW(d + "\\") in (removable, fixed, remote)
            and os.path.isdir(d + "\\")]

def _is_path_under_wide_roots(target: Path) -> bool:
    return any(target.is_relative_to(root.resolve()) for root in _wide_scan_roots())

def _resolve_in_base(raw_path: str, base: Path) -> Path:
    """Every file tool joins a model-supplied path onto `base` (BASE_PROJECTS,
    i.e. the home directory) — but pathlib's `/` operator never expands a
    leading "~", so `base / "~/Downloads"` joins it LITERALLY into
    "<base>/~/Downloads", which obviously doesn't exist. Models very
    naturally write shell-style paths with "~" in tool calls (confirmed
    live: a real task stalled on exactly this — list_files("~/Downloads")
    came back "Directory not found" because of this literal join). Since
    `base` already IS the home directory, "~/X" and bare "~" both just mean
    "X relative to base" here."""
    if raw_path in ("~", "~/", "~\\", ""):
        return base
    if raw_path.startswith(("~/", "~\\")):
        raw_path = raw_path[2:]
    return (base / raw_path).resolve()

def _search_roots(explicit_path: str, base: Path) -> list[Path]:
    """Roots to walk for a search/find tool call. An explicit path narrows
    to just that one location (as before); leaving it blank now searches
    every wide root (home + mounted drives) instead of only home — this is
    what makes "find my project" actually find something living on an
    external or network-mounted drive instead of only ever looking in the
    home directory."""
    if explicit_path:
        return [_resolve_in_base(explicit_path, base)]
    return _wide_scan_roots()

def _rel_display(entry: Path, base: Path) -> str:
    """Path string for a search result — relative to `base` (home) when the
    entry is actually under it, since that's the shorter and more familiar
    form; the full absolute path otherwise (an entry from a different wide
    root, e.g. a mounted drive, has no meaningful path relative to home)."""
    try:
        return entry.relative_to(base).as_posix()
    except ValueError:
        return str(entry)

TEXT_FILE_EXTS = {".txt", ".md", ".py", ".js", ".ts", ".jsx", ".tsx", ".json", ".yml", ".yaml",
                   ".html", ".css", ".scss", ".sql", ".sh", ".env", ".cfg", ".ini", ".toml",
                   ".xml", ".svg", ".csv", ".conf", ".gradle", ".kt", ".swift", ".rb", ".php",
                   ".go", ".rs", ".java", ".c", ".cpp", ".h", ".hpp", ".vue", ".svelte"}

def _safe_stat(entry: Path):
    """entry.stat() but tolerant of broken symlinks, permission-denied
    entries, sockets, etc. Now that the file tools walk the whole home
    directory instead of one dedicated project folder, listings routinely
    hit things like dangling symlinks (e.g. Steam/Bazzite leaves some) —
    one bad entry shouldn't 500 the entire directory listing."""
    try:
        return entry.stat()
    except OSError:
        return None

def _safe_iterdir(path: Path):
    try:
        return sorted(path.iterdir())
    except OSError:
        return []

NOISE_DIRS = {".git", "node_modules", "venv", ".venv", "__pycache__", "site-packages",
              ".cache", ".npm", ".mypy_cache", ".pytest_cache", ".tox", "dist", "build",
              ".idea", ".vscode-server", ".conda", ".rustup", ".cargo", ".gradle",
              "flatpak", ".flatpak-builder", "libvirt"}

def _safe_rglob(path: Path):
    """Recursively yields files under `path`, pruning common vendored/noise
    directories (venv, node_modules, .git, __pycache__, etc.) so search and
    semantic indexing aren't drowned in dependency-tree noise now that the
    file tools reach the whole home directory. Uses os.walk (not
    Path.rglob) so pruned directories are never even descended into — much
    faster than filtering results after the fact for a huge tree like a
    venv. Tolerant of permission errors on individual subdirectories."""
    for dirpath, dirnames, filenames in os.walk(path, onerror=lambda e: None):
        dirnames[:] = [d for d in dirnames if d not in NOISE_DIRS]
        for fname in filenames:
            yield Path(dirpath) / fname

def _resolve_files_tab_path(raw_path: str) -> Path:
    """Files-tab paths are absolute now (so a mounted drive can be reached,
    not just locations under home) — but still tolerant of the old
    home-relative form (empty, or a bare non-absolute string) so any
    cached/in-flight frontend state from before this change keeps working."""
    if not raw_path:
        return Path.home().resolve()
    p = Path(raw_path)
    if not p.is_absolute():
        p = Path.home() / raw_path
    return p.resolve()

# fstype prefixes that mean "this mount is a network share" for the Files
# tab sidebar's Devices/Network split. Informational only — grouping doesn't
# affect the actual access boundary, which stays _is_path_under_wide_roots()
# for every endpoint below, same as the agent's own file tools.
_NETWORK_FS_TYPES = ("nfs", "cifs", "smb", "smbfs", "9p", "fuse.sshfs", "fuse.rclone")

def _mount_fstype_map() -> dict[str, str]:
    fstypes: dict[str, str] = {}
    try:
        with open("/proc/mounts", encoding="utf-8", errors="replace") as f:
            for line in f:
                parts = line.split()
                if len(parts) >= 3:
                    fstypes[parts[1]] = parts[2]
    except OSError:
        pass
    return fstypes

@router.get("/api/files/roots")
async def files_roots():
    """Sidebar entries for the Files tab (Places / Devices / Network),
    built from the same _wide_scan_roots() the agent's own file tools use —
    reusing that boundary keeps the Files tab UI's reach and the agent's
    reach consistent instead of maintaining a second mount-detection path."""
    home = Path.home().resolve()
    places = [{"label": "Home", "path": str(home)}]
    for name in ("Desktop", "Documents", "Downloads", "Pictures", "Videos", "Music"):
        sub = home / name
        if sub.is_dir():
            places.append({"label": name, "path": str(sub)})

    fstypes = _mount_fstype_map()
    devices, network = [], []
    for root in _wide_scan_roots():
        resolved = root.resolve()
        if resolved == home:
            continue
        fstype = fstypes.get(str(resolved), "")
        entry = {"label": resolved.name, "path": str(resolved)}
        if fstype.startswith(_NETWORK_FS_TYPES):
            network.append(entry)
        else:
            devices.append(entry)

    return {"places": places, "devices": devices, "network": network}

@router.get("/api/files/list")
def list_files(path: str = ""):
    target = _resolve_files_tab_path(path)
    if not _is_path_under_wide_roots(target):
        raise HTTPException(403, "Path outside allowed directory")
    if not target.exists():
        return {"files": [], "dirs": [], "current_path": str(target)}
    files, dirs = [], []
    for entry in _safe_iterdir(target):
        item = {"name": entry.name, "path": str(entry)}
        st = _safe_stat(entry)
        item["modified"] = st.st_mtime if st else 0
        if entry.is_dir():
            dirs.append(item)
        else:
            item["size"] = st.st_size if st else 0
            files.append(item)
    return {"files": files, "dirs": dirs, "current_path": str(target)}

@router.post("/api/files/read")
def read_file(req: FileReadRequest):
    target = _resolve_files_tab_path(req.path)
    if not _is_path_under_wide_roots(target):
        raise HTTPException(403, "Path outside allowed directory")
    if not target.is_file():
        raise HTTPException(404, "File not found")
    try:
        content = target.read_text(encoding="utf-8", errors="replace")
        return {"content": content, "path": str(target)}
    except Exception as e:
        raise HTTPException(500, f"Cannot read file: {e}")

@router.post("/api/files/write")
def write_file(req: FileWriteRequest):
    target = _resolve_files_tab_path(req.path)
    if not _is_path_under_wide_roots(target):
        raise HTTPException(403, "Path outside allowed directory")
    target.parent.mkdir(parents=True, exist_ok=True)
    try:
        # The browser's text box turns every line ending into \n.
        newline = "\n"
        if target.is_file():
            try:
                newline = read_document(target)[1]
            except ValueError as e:
                raise HTTPException(415, str(e))
        write_document(target, req.content, newline)
        return {"saved": True, "path": str(target)}
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(500, f"Cannot write file: {e}")

@router.post("/api/files/mkdir")
def mkdir_file(req: FileMkdirRequest):
    target = _resolve_files_tab_path(req.path)
    if not _is_path_under_wide_roots(target) or target in {r.resolve() for r in _wide_scan_roots()}:
        raise HTTPException(403, "Path outside allowed directory")
    if target.exists():
        raise HTTPException(409, "An item with that name already exists")
    try:
        target.mkdir(parents=True)
        return {"created": True, "path": str(target)}
    except Exception as e:
        raise HTTPException(500, f"Cannot create folder: {e}")

@router.post("/api/files/delete")
def delete_file(req: FileDeleteRequest):
    target = _resolve_files_tab_path(req.path)
    if not _is_path_under_wide_roots(target) or target in {r.resolve() for r in _wide_scan_roots()}:
        raise HTTPException(403, "Path outside allowed directory")
    if not target.exists():
        raise HTTPException(404, "Not found")
    try:
        if target.is_dir():
            shutil.rmtree(target)
        else:
            target.unlink()
        return {"deleted": True, "path": str(target)}
    except Exception as e:
        raise HTTPException(500, f"Cannot delete: {e}")

@router.post("/api/files/rename")
def rename_file(req: FileRenameRequest):
    target = _resolve_files_tab_path(req.path)
    if not _is_path_under_wide_roots(target) or target in {r.resolve() for r in _wide_scan_roots()}:
        raise HTTPException(403, "Path outside allowed directory")
    if not target.exists():
        raise HTTPException(404, "Not found")
    new_name = Path(req.new_name).name  # strip any path components
    if not new_name or new_name in (".", ".."):
        raise HTTPException(400, "Invalid name")
    dest = target.parent / new_name
    if dest.exists() and dest != target:
        raise HTTPException(409, "An item with that name already exists")
    try:
        target.rename(dest)
        return {"renamed": True, "old_path": str(target), "new_path": str(dest)}
    except Exception as e:
        raise HTTPException(500, f"Cannot rename: {e}")


# ── File Upload ────────────────────────────────────────────────────────────────

@router.post("/api/upload")
async def upload_file(request: Request):
    import aiofiles
    form = await request.form()
    uploaded = []
    for key in form:
        field = form[key]
        if hasattr(field, "filename") and field.filename:
            filename = field.filename
            content_bytes = await field.read()
            ext = Path(filename).suffix.lower()
            if ext in TEXT_FILE_EXTS or ext == "":
                try:
                    content = content_bytes.decode("utf-8")
                    uploaded.append({"filename": filename, "type": "text", "content": content, "size": len(content)})
                except UnicodeDecodeError:
                    uploaded.append({"filename": filename, "type": "binary", "content": f"[Binary file: {filename}, {len(content_bytes)} bytes]", "size": len(content_bytes)})
            else:
                uploaded.append({"filename": filename, "type": "binary", "content": f"[Binary file: {filename}, {len(content_bytes)} bytes]", "size": len(content_bytes)})

            # Save into the configured workspace, not a bare ~/uploads — BASE_PROJECTS
            # is the whole home directory now (for the file tools' read/search/write
            # reach), but drag-dropped chat attachments should still land somewhere
            # predictable rather than cluttering the top of the user's home dir.
            uploads_base = (Path(core.load_config().get("save_dir", core.DEFAULT_SAVE_DIR)).expanduser() / "uploads").resolve()
            save_path = (uploads_base / filename).resolve()
            if not save_path.is_relative_to(uploads_base):
                continue  # reject path-traversal attempts (e.g. "../../etc/passwd") silently
            save_path.parent.mkdir(parents=True, exist_ok=True)
            async with aiofiles.open(str(save_path), "wb") as f:
                await f.write(content_bytes)

    return {"uploaded": uploaded}

@router.post("/api/files/search")
def search_files(req: FileSearchRequest):
    # Mirrors the agent-tool "search_files" dispatch branch: an explicit
    # absolute path (e.g. a mounted drive under /run/media, /media, /mnt)
    # must resolve there, not get silently forced under `base` — pathlib's
    # `/` operator already returns the absolute path as-is when joined, but
    # the old `is_relative_to(base)` check then rejected that same path
    # with a 403 since it wasn't under home. Use the shared wide-roots
    # helpers so this endpoint has the same reach as the tool version.
    base = Path(BASE_PROJECTS).resolve()
    search_roots = _search_roots(req.path, base)
    for root in search_roots:
        if not _is_path_under_wide_roots(root):
            raise HTTPException(403, "Path outside allowed directory")
    if req.path and not search_roots[0].exists():
        return {"results": []}

    results = []
    for search_path in search_roots:
        if len(results) >= 500:
            break
        for entry in _safe_rglob(search_path):
            if len(results) >= 500:
                break  # searching the whole home directory can otherwise return an enormous list
            if entry.is_file():
                rel = _rel_display(entry, base)
                if fnmatch(entry.name, req.pattern) or fnmatch(rel, req.pattern):
                    st = _safe_stat(entry)
                    size = st.st_size if st else 0
                    if req.content_search:
                        try:
                            content = entry.read_text(encoding="utf-8", errors="replace")[:2000]
                            results.append({"path": rel, "size": size, "preview": content[:200]})
                        except Exception:
                            results.append({"path": rel, "size": size, "preview": "[binary]"})
                    else:
                        results.append({"path": rel, "size": size})
    return {"results": results}
