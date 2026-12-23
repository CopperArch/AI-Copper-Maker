"""Reading and writing files without losing data.

App state (settings, keys, lists) is replaced atomically, so a crash or a full
disk leaves the previous version intact. Users' own files are written in place
to keep their permissions and links, and always as UTF-8."""
import json
import logging
import os
import shutil
import time
import uuid
from pathlib import Path

logger = logging.getLogger(__name__)


def atomic_write(path: Path, text: str, private: bool = False):
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f"{path.name}.{uuid.uuid4().hex[:8]}.tmp")
    try:
        with open(os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600 if private else 0o644),
                  "w", encoding="utf-8", newline="\n") as f:
            f.write(text)
        for attempt in range(6):
            try:
                os.replace(tmp, path)
                return
            except PermissionError:
                # Windows refuses while a virus scanner or another reader has
                # the old file open; that lasts milliseconds.
                if attempt == 5:
                    raise
                time.sleep(0.05 * (attempt + 1))
    finally:
        tmp.unlink(missing_ok=True)


def read_json(path: Path, default):
    """Parsed JSON, or `default` when the file is missing or unreadable. A
    damaged file is kept beside the original, because the next save would
    otherwise overwrite whatever could still be recovered from it."""
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return default
    except OSError as e:
        logger.warning("Could not read %s: %s", path.name, e)
        return default
    except ValueError as e:
        kept = path.with_name(path.name + ".damaged")
        logger.error("%s is damaged (%s); a copy is kept as %s", path.name, e, kept.name)
        try:
            shutil.copy2(path, kept)
        except OSError:
            pass
        return default


def read_document(path: Path) -> tuple[str, str]:
    """A user's text file as (text with \\n line endings, its own line
    ending). Raises ValueError if it cannot be written back unchanged."""
    try:
        text = path.read_bytes().decode("utf-8")
    except UnicodeDecodeError:
        raise ValueError(f"{path.name} is not a UTF-8 text file, so editing it here would damage it")
    crlf = text.count("\r\n")
    if crlf and crlf == text.count("\n"):
        return text.replace("\r\n", "\n"), "\r\n"
    return text, "\n"


def write_document(path: Path, text: str, newline: str = "\n"):
    if newline == "\r\n":
        text = text.replace("\r\n", "\n").replace("\n", "\r\n")
    data = text.encode("utf-8")  # before opening: a failure must not empty the file
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
