"""Finding model files on disk and analysing Android apps."""
import asyncio
import os
import re
import time
from pathlib import Path

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel

import core
import files_api
import model_library

router = APIRouter()

# ── APK Analysis (for the App Analyzer's "clone an existing app" flow) ────────
# Finds and decompiles a real APK so Clone Mode can ground its feature
# inventory in actual manifest/bytecode facts instead of the model's memory
# alone. Uses the shared _wide_scan_roots()/_is_path_under_wide_roots() (see
# their definition near BASE_PROJECTS) — the same reach the core file tools
# now use, since APKs pulled off a phone often live on an external drive.

APK_UPLOAD_DIR_NAME = "apk-uploads"

@router.get("/api/apk/scan")
async def scan_for_apks():
    def _scan():
        found = []
        visited = 0
        # A pure visited-count cap assumes roughly constant walk speed, which
        # doesn't hold once a home directory has a large model-weights
        # directory or similar in it — confirmed live: this hung past 60s on
        # a real desktop with the visited-count cap alone. Same fix already
        # proven on scan_disk_for_models below; a wall-clock deadline is the
        # only bound that's actually reliable.
        deadline = time.monotonic() + 20
        for root in files_api._wide_scan_roots():
            for f in files_api._safe_rglob(root):
                visited += 1
                if visited > 200_000 or len(found) >= 200 or time.monotonic() > deadline:
                    return found
                if f.suffix.lower() == ".apk":
                    st = files_api._safe_stat(f)
                    found.append({
                        "path": str(f),
                        "name": f.name,
                        "size": st.st_size if st else 0,
                        "modified": st.st_mtime if st else 0,
                    })
        return found
    results = await asyncio.to_thread(_scan)
    return {"results": results}

@router.get("/api/models/scan-disk")
async def scan_disk_for_models():
    """Finds GGUF weight files anywhere under the home directory or a
    mounted drive — reuses the same wide root list and noise-pruned walk
    (_wide_scan_roots/_safe_rglob) the APK scanner uses, just for a different
    extension — so a model downloaded by hand outside Ollama's store or LM
    Studio's models folder (e.g. `hf download ... --local-dir ./somewhere`)
    still shows up instead of silently existing on disk but nowhere in the
    app. Anything already inside LM Studio's own models folder is excluded —
    that's already visible through the normal installed-models list."""
    lmstudio_root = (Path.home() / ".lmstudio" / "models").resolve()
    def _scan():
        found = []
        visited = 0
        # A pure visited-count cap assumes a roughly constant walk speed,
        # which doesn't hold once a home directory has a Steam library,
        # browser profile, or VM image directory in it (confirmed live: the
        # 200k-file cap alone still ran past a minute on a real desktop) —
        # a wall-clock deadline is the only bound that's actually reliable
        # regardless of what's really out there.
        deadline = time.monotonic() + 20
        for root in files_api._wide_scan_roots():
            for f in files_api._safe_rglob(root):
                visited += 1
                if visited > 200_000 or len(found) >= 200 or time.monotonic() > deadline:
                    return found
                if f.suffix.lower() != ".gguf":
                    continue
                try:
                    resolved = f.resolve()
                except OSError:
                    continue
                if resolved.is_relative_to(lmstudio_root):
                    continue
                st = files_api._safe_stat(f)
                found.append({
                    "path": str(f),
                    "name": f.stem,
                    "size_gb": round((st.st_size if st else 0) / (1024 ** 3), 2),
                })
        return found
    results = await asyncio.to_thread(_scan)
    return {"results": results}

class LinkLocalModelRequest(BaseModel):
    path: str

@router.post("/api/models/link-local")
async def link_local_model(req: LinkLocalModelRequest):
    """A GGUF file found by /api/models/scan-disk isn't actually usable yet —
    LM Studio's server only loads from its own models folder, it doesn't
    know an arbitrary path on disk exists. This symlinks the file in rather
    than copying it (a found weight file is routinely tens of GB; copying it
    would double the disk cost for zero benefit), after which it shows up
    through the normal LM Studio list and works through the same chat path
    as any other LM Studio install."""
    src = Path(req.path).expanduser().resolve()
    if not files_api._is_path_under_wide_roots(src) or not src.exists() or src.suffix.lower() != ".gguf":
        raise HTTPException(400, "Invalid or inaccessible model path")
    dest_dir = Path.home() / ".lmstudio" / "models" / "local-disk" / src.parent.name
    dest_dir.mkdir(parents=True, exist_ok=True)
    dest = dest_dir / src.name
    if not dest.exists():
        try:
            dest.symlink_to(src)
        except OSError:
            # Windows only lets administrators and developers make symlinks.
            # A hard link does the same job when both are on one drive.
            try:
                os.link(src, dest)
            except OSError as e:
                raise HTTPException(500, f"Could not link: {e}. Move the file to the same drive as LM Studio's models folder and try again.")
    model_library._invalidate_rankings_cache()
    return {"success": True, "linked_as": f"local-disk/{src.parent.name}/{src.name}"}

@router.post("/api/apk/upload")
async def upload_apk(request: Request):
    import aiofiles
    form = await request.form()
    field = next((form[k] for k in form if hasattr(form[k], "filename") and form[k].filename), None)
    if not field:
        raise HTTPException(422, "No file uploaded")
    if not field.filename.lower().endswith(".apk"):
        raise HTTPException(422, "Not an .apk file")

    cfg = core.load_config()
    dest_dir = (Path(cfg.get("save_dir", core.DEFAULT_SAVE_DIR)).expanduser() / APK_UPLOAD_DIR_NAME).resolve()
    dest_dir.mkdir(parents=True, exist_ok=True)
    dest = (dest_dir / Path(field.filename).name).resolve()
    if not dest.is_relative_to(dest_dir):
        raise HTTPException(400, "Invalid filename")

    content = await field.read()
    async with aiofiles.open(dest, "wb") as out:
        await out.write(content)
    return {"path": str(dest), "name": dest.name, "size": len(content)}

# Strings pulled straight out of a DEX's constant pool are mostly internal
# noise (type descriptors, obfuscated/minified identifiers, single tokens) —
# this keeps only the ones that read like real UI copy, since that's the
# actual feature signal we want (e.g. "Create Invoice", "Pay with Bank
# Transfer"), and caps the result since a real app can have tens of thousands
# of DEX strings.
_SMALI_TYPE_RE = re.compile(r'^[\[]*L[a-zA-Z0-9_$/]+;$')

def _filter_apk_strings(raw_strings: list[str], cap: int = 300) -> list[str]:
    seen = set()
    kept = []
    for s in raw_strings:
        s = s.strip()
        if not (4 <= len(s) <= 80):
            continue
        if not s.isprintable():
            continue
        if _SMALI_TYPE_RE.match(s) or s.startswith("Landroid") or s.startswith("Lkotlin") or s.startswith("Landroidx"):
            continue
        if "/" in s and ";" in s:  # another common smali-descriptor shape
            continue
        if not re.search(r'[a-zA-Z]{3}', s):  # needs at least one real word-ish run
            continue
        if s in seen:
            continue
        seen.add(s)
        kept.append(s)
    kept.sort(key=len, reverse=True)
    return kept[:cap]

class ApkAnalyzeRequest(BaseModel):
    path: str

@router.post("/api/apk/analyze")
async def analyze_apk(req: ApkAnalyzeRequest):
    target = Path(req.path).expanduser().resolve()
    if not files_api._is_path_under_wide_roots(target):
        raise HTTPException(403, "Path outside allowed directories")
    if not target.exists() or target.suffix.lower() != ".apk":
        raise HTTPException(404, "Not an existing .apk file")

    def _analyze():
        # Imported here because it adds a second to every start otherwise.
        from androguard.core.apk import APK as AndroguardAPK
        from androguard.misc import AnalyzeAPK
        # androguard logs every parsed manifest tag at DEBUG via loguru (not
        # stdlib logging), which would flood the console.
        from loguru import logger as apk_logger
        apk_logger.remove()

        a = AndroguardAPK(str(target))
        info = {
            "package": a.get_package(),
            "app_name": a.get_app_name() or a.get_package(),
            "version_name": a.get_androidversion_name(),
            "version_code": a.get_androidversion_code(),
            "min_sdk": a.get_min_sdk_version(),
            "target_sdk": a.get_target_sdk_version(),
            "permissions": sorted(a.get_permissions()),
            "activities": sorted(a.get_activities()),
            "services": sorted(a.get_services()),
            "receivers": sorted(a.get_receivers()),
            "providers": sorted(a.get_providers()),
            "strings_sample": [],
            "strings_total": 0,
            "decompiled": False,
        }
        try:
            _, _, dx = AnalyzeAPK(str(target))
            raw_strings = [s.get_value() for s in dx.get_strings()]
            info["strings_total"] = len(raw_strings)
            info["strings_sample"] = _filter_apk_strings(raw_strings)
            info["decompiled"] = True
        except Exception:
            # DEX bytecode analysis is much heavier and more failure-prone
            # than the manifest read above (odd multidex layouts, obfuscation,
            # corrupt files) — the manifest facts alone are still useful, so
            # don't fail the whole request over the decompile step.
            pass
        return info

    try:
        info = await asyncio.to_thread(_analyze)
    except Exception as e:
        raise HTTPException(422, f"Could not parse this APK: {e}")

    def _short(names: list[str]) -> list[str]:
        pkg_prefix = (info["package"] or "") + "."
        return [n[len(pkg_prefix):] if n.startswith(pkg_prefix) else n for n in names]

    context_lines = [
        f"App name: {info['app_name']}",
        f"Package: {info['package']}",
        f"Version: {info['version_name']} (code {info['version_code']})",
        f"SDK range: min {info['min_sdk']} / target {info['target_sdk']}",
        f"Permissions ({len(info['permissions'])}): {', '.join(info['permissions']) or 'none declared'}",
        f"Activities/screens ({len(info['activities'])}): {', '.join(_short(info['activities']))}",
        f"Services ({len(info['services'])}): {', '.join(_short(info['services'])) or 'none'}",
        f"Receivers ({len(info['receivers'])}): {', '.join(_short(info['receivers'])) or 'none'}",
    ]
    if info["strings_sample"]:
        context_lines.append(
            f"Sample of real in-app text found in the compiled code "
            f"({len(info['strings_sample'])} of {info['strings_total']} total strings, "
            f"longest/most descriptive first): {' | '.join(info['strings_sample'][:150])}"
        )
    info["apk_context"] = "\n".join(context_lines)
    return info
