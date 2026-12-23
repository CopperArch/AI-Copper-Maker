"""Installs, starts and builds generated projects."""
import asyncio
import json
import os
import re
import shutil
import socket
import subprocess
import time
import uuid
from pathlib import Path

from fastapi import APIRouter, HTTPException
from fastapi.responses import StreamingResponse
from pydantic import BaseModel

import code_runner
import core
from http_util import http_client
from procs import kill_tree, spawn, stream_output

router = APIRouter()

# "Run Code" project runs (npx expo start / flutter run web-server) live here,
# keyed by run_id — see the "Project Run" section. Declared this
# early because the lifespan shutdown handler needs to clean these up.
RUNNING_PROJECT_RUNS: dict[str, dict] = {}


# ── Project Run (installs + starts a saved generated project for a live
#    browser preview, driven from Generate Project's "Run Code" button) ───────
# Unlike /api/execute above, this isn't a one-shot script — it npm-installs a
# real multi-file project, then starts a dev server that's meant to keep
# running indefinitely, so it's tracked in RUNNING_PROJECT_RUNS rather than
# awaited to completion.

class ProjectRunRequest(BaseModel):
    project_dir: str
    platform: str = "react-native"

async def _iter_lines(stream):
    while True:
        line = await stream.readline()
        if not line:
            break
        yield line.decode(errors="replace")

def _find_free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]

_NPM_BAD_VERSION_RE = re.compile(r"No matching version found for (@?[\w./-]+)@(\S+?)\.")
_NPM_NOT_FOUND_RE = re.compile(r"'([^']+?)@[^']+' could not be found")
_NPM_NO_VERSIONS_RE = re.compile(r"No versions available for (\S+)")

def _find_bad_npm_package(log_text: str):
    """Local models routinely hallucinate a dependency version, or even a
    whole package that was never published — confirmed live: one generated
    project's package.json referenced 5 different nonexistent expo-*/
    stripe-react-native entries in a row, each with npm's own distinct error
    shape. Returns (package, action) where action is "relax" (the package is
    real but that exact pinned version isn't — try "latest" instead) or
    "remove" (the package itself doesn't exist at all), or None if this
    doesn't look like that kind of failure."""
    m = _NPM_BAD_VERSION_RE.search(log_text)
    if m:
        return m.group(1), "relax"
    m = _NPM_NOT_FOUND_RE.search(log_text)
    if m:
        return m.group(1), "remove"
    m = _NPM_NO_VERSIONS_RE.search(log_text)
    if m:
        return m.group(1), "remove"
    return None

def _patch_package_json(project_dir: Path, package: str, action: str) -> bool:
    pkg_file = project_dir / "package.json"
    try:
        data = json.loads(pkg_file.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return False
    changed = False
    for section in ("dependencies", "devDependencies"):
        deps = data.get(section)
        if isinstance(deps, dict) and package in deps:
            if action == "remove":
                del deps[package]
            else:
                deps[package] = "latest"
            changed = True
    if changed:
        pkg_file.write_text(json.dumps(data, indent=2), encoding="utf-8", newline="\n")
    return changed

MAX_INSTALL_REPAIR_ATTEMPTS = 8

async def _install_packages(project_dir: Path, install_cmd: list[str]):
    """Runs the install and yields its log as events, repairing package.json
    when it names packages that do not exist. An "error" event comes last."""
    for _ in range(MAX_INSTALL_REPAIR_ATTEMPTS):
        log_so_far = ""
        try:
            proc = await spawn(
                *code_runner._win_exec_args(install_cmd), cwd=str(project_dir),
                stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT,
            )
            async for _label, line in stream_output(proc, 600):
                log_so_far += line
                yield {"type": "log", "text": line}
        except asyncio.TimeoutError:
            yield {"type": "error", "text": "Install timed out after 10 minutes.\n"}
            return
        if proc.returncode == 0:
            return
        bad = _find_bad_npm_package(log_so_far) if install_cmd[0] == "npm" else None
        if not (bad and _patch_package_json(project_dir, *bad)):
            yield {"type": "error", "text": f"Install failed (exit code {proc.returncode}).\n"}
            return
        pkg, action = bad
        fix = "removing it" if action == "remove" else "relaxing its pinned version to latest"
        yield {"type": "log", "text": f"'{pkg}' doesn't exist on npm — {fix} and retrying install...\n"}
    yield {"type": "error", "text": f"Install still failing after {MAX_INSTALL_REPAIR_ATTEMPTS} automatic dependency repairs — giving up.\n"}

async def _drain_running_process(run_id: str):
    """Keeps reading a dev server's stdout after we've already told the
    frontend it's ready — otherwise a full stdout pipe buffer would eventually
    block (and hang) the still-running child process."""
    state = RUNNING_PROJECT_RUNS.get(run_id)
    proc = state.get("process") if state else None
    if not proc:
        return
    async for _ in _iter_lines(proc.stdout):
        pass

@router.post("/api/project/run")
async def run_project(req: ProjectRunRequest):
    cfg = core.load_config()
    base = Path(cfg.get("save_dir", core.DEFAULT_SAVE_DIR)).expanduser().resolve()
    project_dir = Path(req.project_dir).expanduser().resolve()
    if not project_dir.is_relative_to(base):
        raise HTTPException(403, "Path outside allowed directory")
    if not project_dir.exists():
        raise HTTPException(404, "Project directory not found — save the project to disk first")

    # Sweep runs that ended (errored, or process died) over an hour ago —
    # errored runs without an explicit Stop were never removed, so this dict
    # grew without bound across a long session.
    now = time.time()
    for stale in [k for k, v in RUNNING_PROJECT_RUNS.items()
                  if v.get("started_at", 0) and now - v["started_at"] > 3600
                  and (v.get("status") == "error" or not v.get("process")
                       or v["process"].returncode is not None)]:
        RUNNING_PROJECT_RUNS.pop(stale, None)

    run_id = uuid.uuid4().hex
    RUNNING_PROJECT_RUNS[run_id] = {"status": "installing", "process": None, "url": None,
                                    "started_at": time.time()}
    state = RUNNING_PROJECT_RUNS[run_id]

    async def stream():
        yield json.dumps({"type": "run_id", "run_id": run_id}) + "\n"

        if req.platform == "react-native-cli":
            # Bare RN CLI has no web target without a from-scratch webpack
            # setup the generator doesn't produce — an emulator/device is the
            # only real way to run this one, so say so rather than pretend.
            yield json.dumps({"type": "error", "text": "Bare React Native CLI projects need a connected Android/iOS device or emulator — there's no browser preview available for this platform. Regenerate with React Native (Expo) if you want a live preview here.\n"}) + "\n"
            state["status"] = "error"
            return

        is_flutter = req.platform == "flutter"
        is_desktop = req.platform in ("desktop", "game")
        install_cmd = ["flutter", "pub", "get"] if is_flutter else ["npm", "install"]
        runtime_needed = "flutter" if is_flutter else "npm"
        if shutil.which(runtime_needed) is None:
            yield json.dumps({"type": "error", "text": f"'{runtime_needed}' not found on this system — install {'the Flutter SDK' if is_flutter else 'Node.js'} first.\n"}) + "\n"
            state["status"] = "error"
            return

        yield json.dumps({"type": "status", "status": "installing"}) + "\n"
        async for event in _install_packages(project_dir, install_cmd):
            yield json.dumps(event) + "\n"
            if event["type"] == "error":
                state["status"] = "error"
                return

        if not is_flutter and not is_desktop:
            # Guaranteed regardless of what the model's package.json declared
            # — confirmed live, one at a time: `expo start --web` refuses to
            # start at all without each of these, and generated projects
            # routinely omit some or all of them since the model has no way
            # to know this ahead of time. Best-effort: a failure here isn't
            # fatal, the start command below will surface a clearer error if
            # some other package turns out to still be missing.
            #
            # @expo/webpack-config (only needed pre-SDK49) is installed in a
            # SEPARATE call from the rest — confirmed live: on a modern SDK
            # its peer-dependency requirement conflicts with the installed
            # expo version, and npm aborts the ENTIRE install command on a
            # peer conflict, not just the one bad package — bundled together,
            # a single incompatible entry silently took the other, otherwise
            # perfectly installable packages down with it.
            yield json.dumps({"type": "status", "status": "installing_web_deps"}) + "\n"
            for web_deps_cmd in (
                ["npx", "--yes", "expo", "install", "react-dom", "react-native-web",
                 "@expo/metro-runtime", "expo-asset", "expo-status-bar"],
                ["npx", "--yes", "expo", "install", "@expo/webpack-config"],
            ):
                try:
                    web_deps_proc = await spawn(
                        *code_runner._win_exec_args(web_deps_cmd), cwd=str(project_dir),
                        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT,
                    )
                    async for _, line in stream_output(web_deps_proc, 120):
                        yield json.dumps({"type": "log", "text": line}) + "\n"
                except asyncio.TimeoutError:
                    yield json.dumps({"type": "log", "text": "Installing web packages took too long, carrying on without them.\n"}) + "\n"

        if is_desktop:
            # Electron apps run as a real desktop window, not a browser URL.
            # CI=1 keeps npm tooling non-interactive; ELECTRON_OZONE_PLATFORM_HINT
            # lets Electron pick Wayland or X11 correctly on Wayland sessions.
            yield json.dumps({"type": "status", "status": "starting"}) + "\n"
            server_proc = await spawn(
                *code_runner._win_exec_args(["npx", "--yes", "electron", "."]),
                cwd=str(project_dir),
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT,
                env={**os.environ, "CI": "1", "ELECTRON_OZONE_PLATFORM_HINT": "auto"},
            )
            state["process"] = server_proc
            try:
                server_proc.stdin.close()
            except (BrokenPipeError, ConnectionResetError):
                pass
            # No URL line to look for — "ready" = still alive after a short
            # grace period (electron exits immediately on a startup error,
            # so survival is the signal).
            await asyncio.sleep(8)
            if server_proc.returncode is None:
                state["status"] = "ready"
                state["url"] = None
                yield json.dumps({"type": "ready", "url": None, "desktop": True,
                                  "run_id": run_id,
                                  "text": "Desktop window launched on your screen.\n"}) + "\n"
                asyncio.create_task(_drain_running_process(run_id))
            else:
                out, _ = await server_proc.communicate()
                state["status"] = "error"
                yield json.dumps({"type": "error", "text": "Desktop app exited during startup:\n" + out.decode(errors="replace")[:4000]}) + "\n"
            return

        port = _find_free_port()
        # Ports picked explicitly rather than relying on each tool's own
        # default — Expo's own default (8081) collides with this app's own
        # backend port, confirmed live.
        start_cmd = (["flutter", "run", "-d", "web-server", f"--web-port={port}"] if is_flutter
                     # --yes: some SDKs (older ones especially) don't bundle
                     # their own @expo/cli, so npx has to fetch it — without
                     # --yes it prompts "install it globally?" and, since
                     # there's no TTY attached here, silently answers "no"
                     # and exits clean instead of actually starting anything.
                     # Confirmed live against a real SDK 43 project.
                     else ["npx", "--yes", "expo", "start", "--web", "--port", str(port)])

        yield json.dumps({"type": "status", "status": "starting"}) + "\n"
        server_proc = await spawn(
            *code_runner._win_exec_args(start_cmd), cwd=str(project_dir),
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT,
            env={**os.environ, "CI": "1"},
        )
        state["process"] = server_proc
        # Older SDKs' "This command requires Expo CLI. Do you want to install
        # it globally [Y/n]?" prompt isn't suppressed by CI=1 or npx --yes —
        # confirmed live against a real SDK 43 project — so feed it an
        # explicit "y" in case it's waiting on stdin, then close stdin (any
        # newer SDK that never prompts just ignores this).
        try:
            server_proc.stdin.write(b"y\n")
            await server_proc.stdin.drain()
            server_proc.stdin.close()
        except (BrokenPipeError, ConnectionResetError):
            pass

        url_re = re.compile(r"https?://[\w.\-]+:\d+\S*")
        found_url = None
        deadline = time.monotonic() + 120
        while time.monotonic() < deadline:
            if server_proc.returncode is not None:
                break
            try:
                raw = await asyncio.wait_for(server_proc.stdout.readline(), timeout=5)
            except asyncio.TimeoutError:
                continue
            if not raw:
                break
            text = raw.decode(errors="replace")
            yield json.dumps({"type": "log", "text": text}) + "\n"
            m = url_re.search(text)
            if m:
                found_url = m.group(0)
                break

        if found_url:
            state["status"] = "ready"
            state["url"] = found_url
            yield json.dumps({"type": "ready", "url": found_url, "run_id": run_id}) + "\n"
            asyncio.create_task(_drain_running_process(run_id))
        else:
            state["status"] = "error"
            exit_note = "" if server_proc.returncode is None else f" (process exited with code {server_proc.returncode})"
            yield json.dumps({"type": "error", "text": f"Dev server didn't report a ready URL in time{exit_note}.\n"}) + "\n"
            await kill_tree(server_proc)

    return StreamingResponse(stream(), media_type="application/x-ndjson")

@router.post("/api/project/run/{run_id}/stop")
async def stop_project_run(run_id: str):
    state = RUNNING_PROJECT_RUNS.get(run_id)
    if not state:
        raise HTTPException(404, "No such run")
    proc = state.get("process")
    await kill_tree(proc)
    del RUNNING_PROJECT_RUNS[run_id]
    return {"ok": True}


class BuildApkRequest(BaseModel):
    project_dir: str

@router.post("/api/project/build-apk")
async def build_apk(req: BuildApkRequest):
    """Builds a real, installable .apk via EAS Build (Expo's cloud build
    service) — no local Android SDK/Java toolchain needed, but it does need
    the user's own Expo account (a free-tier EXPO_TOKEN, checked below) since
    the build actually runs on Expo's servers, not this machine. A cloud
    build commonly takes 5-20+ minutes; this streams progress the whole way
    and only returns once the .apk has been downloaded back into the project
    folder (or the build failed)."""
    cfg = core.load_config()
    base = Path(cfg.get("save_dir", core.DEFAULT_SAVE_DIR)).expanduser().resolve()
    project_dir = Path(req.project_dir).expanduser().resolve()
    if not project_dir.is_relative_to(base):
        raise HTTPException(403, "Path outside allowed directory")
    if not project_dir.exists():
        raise HTTPException(404, "Project directory not found — save the project to disk first")

    token = core._load_api_keys().get("expo_token")
    if not token:
        raise HTTPException(400, "No Expo access token configured — add one first (get one at expo.dev under Account Settings → Access Tokens).")

    async def stream():
        env = {**os.environ, "EXPO_TOKEN": token, "CI": "1"}

        if not (project_dir / "eas.json").exists():
            yield json.dumps({"type": "status", "status": "configuring"}) + "\n"
            try:
                proc = await spawn(
                    *code_runner._win_exec_args(["npx", "--yes", "eas-cli", "build:configure", "-p", "android"]),
                    cwd=str(project_dir), env=env,
                    stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT,
                )
                async for _, line in stream_output(proc, 180):
                    yield json.dumps({"type": "log", "text": line}) + "\n"
            except asyncio.TimeoutError:
                yield json.dumps({"type": "error", "text": "eas build:configure timed out.\n"}) + "\n"
                return

        yield json.dumps({"type": "status", "status": "building"}) + "\n"
        try:
            # stdout stays pure JSON in --json mode; stderr (warnings,
            # progress) is kept apart — merging the
            # two made full_output.index("[") grab the first "[" in any
            # warning line, breaking the URL parse on successful builds.
            proc = await spawn(
                *code_runner._win_exec_args(["npx", "--yes", "eas-cli", "build", "-p", "android", "-e", "preview",
                "--non-interactive", "--wait", "--json"]),
                cwd=str(project_dir), env=env,
                stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
            )
            output_lines = []
            async for label, text in stream_output(proc, 3600):
                if label == "stdout":
                    output_lines.append(text)
                yield json.dumps({"type": "log", "text": ("[stderr] " if label == "stderr" else "") + text}) + "\n"
            code = proc.returncode
        except asyncio.TimeoutError:
            yield json.dumps({"type": "error", "text": "Build timed out after 60 minutes.\n"}) + "\n"
            return

        if code != 0:
            yield json.dumps({"type": "error", "text": f"Build failed (exit code {code}).\n"}) + "\n"
            return

        # --json emits a single JSON array as the LAST thing on stdout —
        # find the last line that starts a top-level array rather than the
        # first "[" anywhere.
        try:
            arr_start = next(i for i in range(len(output_lines) - 1, -1, -1)
                             if output_lines[i].lstrip().startswith("["))
            build_info = json.loads("".join(output_lines[arr_start:]))
            entry = build_info[0] if isinstance(build_info, list) else build_info
            apk_url = entry["artifacts"]["buildUrl"]
        except (StopIteration, ValueError, KeyError, IndexError, json.JSONDecodeError, TypeError):
            yield json.dumps({"type": "error", "text": "Build finished but the download URL couldn't be found in EAS's output — check the log above, or run `npx eas-cli build:list` in the project folder to find it manually.\n"}) + "\n"
            return

        yield json.dumps({"type": "status", "status": "downloading"}) + "\n"
        dest = project_dir / f"{project_dir.name}.apk"
        try:
            async with http_client(timeout=300, follow_redirects=True) as client:
                async with client.stream("GET", apk_url) as r:
                    with open(dest, "wb") as f:
                        async for chunk in r.aiter_bytes():
                            f.write(chunk)
        except Exception as e:
            yield json.dumps({"type": "error", "text": f"Build succeeded but downloading the .apk failed: {e}\nDownload it manually from: {apk_url}\n"}) + "\n"
            return

        yield json.dumps({"type": "ready", "path": str(dest)}) + "\n"

    return StreamingResponse(stream(), media_type="application/x-ndjson")


def _find_android_sdk() -> Path | None:
    for candidate in (
        os.environ.get("ANDROID_HOME"),
        os.environ.get("ANDROID_SDK_ROOT"),
        str(Path.home() / "Android" / "Sdk"),
        str(Path.home() / "Library" / "Android" / "sdk"),
        str(Path(os.environ.get("LOCALAPPDATA") or Path.home() / "AppData" / "Local") / "Android" / "Sdk"),
    ):
        if candidate and (Path(candidate) / "platform-tools").exists():
            return Path(candidate)
    return None

def _find_java_home() -> str | None:
    """Gradle needs a real JDK, not just a JRE — Android's own build tooling
    won't run on the stripped-down JRE some systems ship by default. Checked
    in order: an explicit JAVA_HOME, java already resolvable on PATH, a
    Homebrew-installed openjdk (how this was set up on this machine, since
    Bazzite/atomic distros can't just `dnf install` a JDK), then common
    system install paths."""
    if os.environ.get("JAVA_HOME"):
        return os.environ["JAVA_HOME"]
    if shutil.which("java"):
        return None  # already resolvable with no override needed
    brew = shutil.which("brew")
    if brew:
        for formula in ("openjdk@17", "openjdk"):
            try:
                out = subprocess.run([brew, "--prefix", formula], capture_output=True, text=True, timeout=10)
                if out.returncode == 0 and out.stdout.strip() and Path(out.stdout.strip()).exists():
                    return out.stdout.strip()
            except (subprocess.SubprocessError, OSError):
                pass
    for candidate in ("/usr/lib/jvm/java-17-openjdk", "/usr/lib/jvm/default-jdk"):
        if Path(candidate).exists():
            return candidate
    return None

@router.get("/api/project/android-sdk-status")
async def android_sdk_status():
    sdk = _find_android_sdk()
    return {"available": sdk is not None, "path": str(sdk) if sdk else None}

def _fix_kotlin_classpath_version(android_dir: Path) -> bool:
    """`expo prebuild`'s generated root build.gradle declares its own
    kotlinVersion ext var (matched to the Compose compiler a given Expo SDK
    ships), but its kotlin-gradle-plugin classpath entry has no version
    pinned to it — so Gradle resolves that from React Native's own gradle
    plugin instead, which routinely lags one Kotlin patch version behind.
    The Compose compiler then refuses to build over that mismatch (confirmed
    live: SDK 52 fails exactly this way, every time, until this is patched).
    Pinning the classpath to the same ext var fixes it at the source."""
    build_gradle = android_dir / "build.gradle"
    if not build_gradle.exists():
        return False
    text = build_gradle.read_text(encoding="utf-8")
    unpinned = "classpath('org.jetbrains.kotlin:kotlin-gradle-plugin')"
    if unpinned not in text:
        return False
    build_gradle.write_text(text.replace(
        unpinned,
        'classpath("org.jetbrains.kotlin:kotlin-gradle-plugin:$kotlinVersion")',
    ), encoding="utf-8", newline="\n")
    return True

RELEASE_KEYSTORE_PATH = Path(__file__).parent.parent / "release.keystore"
RELEASE_KEYSTORE_PASSWORD = "llmcoder-local-build"
RELEASE_KEYSTORE_ALIAS = "llmcoder"

def _ensure_release_keystore(java_home: str | None) -> tuple[str, str, str, str]:
    """A single, persistent, self-signed keystore reused across every local
    release build on this machine — NOT meant for Play Store submission
    (that needs its own real signing identity you control), just so a
    "release" build variant is actually installable like debug builds
    already are out of the box."""
    if not RELEASE_KEYSTORE_PATH.exists():
        keytool = str(Path(java_home) / "bin" / "keytool") if java_home else "keytool"
        subprocess.run([
            keytool, "-genkeypair", "-v",
            "-keystore", str(RELEASE_KEYSTORE_PATH),
            "-alias", RELEASE_KEYSTORE_ALIAS, "-keyalg", "RSA", "-keysize", "2048", "-validity", "10000",
            "-storepass", RELEASE_KEYSTORE_PASSWORD, "-keypass", RELEASE_KEYSTORE_PASSWORD,
            "-dname", "CN=AI Copper Maker Local Build",
        ], check=True, capture_output=True)
    return str(RELEASE_KEYSTORE_PATH), RELEASE_KEYSTORE_PASSWORD, RELEASE_KEYSTORE_ALIAS, RELEASE_KEYSTORE_PASSWORD

class BuildApkLocalRequest(BaseModel):
    project_dir: str
    build_type: str = "debug"  # "debug" or "release" — see the gradle_task branch below

@router.post("/api/project/build-apk-local")
async def build_apk_local(req: BuildApkLocalRequest):
    """Builds a real, installable .apk entirely on this machine — no Expo
    account, no cloud service, nothing leaves this computer. Needs a local
    Android SDK (checked below) and a JDK; both are one-time setup costs but
    every build after that is fully offline."""
    cfg = core.load_config()
    base = Path(cfg.get("save_dir", core.DEFAULT_SAVE_DIR)).expanduser().resolve()
    project_dir = Path(req.project_dir).expanduser().resolve()
    if not project_dir.is_relative_to(base):
        raise HTTPException(403, "Path outside allowed directory")
    if not project_dir.exists():
        raise HTTPException(404, "Project directory not found — save the project to disk first")

    sdk = _find_android_sdk()
    if not sdk:
        raise HTTPException(400, "No local Android SDK found on this machine — use the EAS Cloud build option instead, or ask to have the local Android SDK set up.")

    build_type = req.build_type if req.build_type in ("debug", "release") else "debug"
    java_home = _find_java_home()

    async def stream():
        env = {**os.environ, "CI": "1", "ANDROID_HOME": str(sdk), "ANDROID_SDK_ROOT": str(sdk)}
        if java_home:
            env["JAVA_HOME"] = java_home
            env["PATH"] = str(Path(java_home) / "bin") + os.pathsep + env.get("PATH", "")

        # A project that was generated but never run has no packages yet, and
        # both prebuild and Gradle read them.
        if (project_dir / "package.json").exists() and not (project_dir / "node_modules").exists():
            if shutil.which("npm") is None:
                yield json.dumps({"type": "error", "text": "'npm' not found on this system — install Node.js first.\n"}) + "\n"
                return
            yield json.dumps({"type": "status", "status": "installing"}) + "\n"
            async for event in _install_packages(project_dir, ["npm", "install"]):
                yield json.dumps(event) + "\n"
                if event["type"] == "error":
                    return

        android_dir = project_dir / "android"
        if not android_dir.exists():
            # Expo-managed projects have no native android/ folder until
            # "prebuilt" — this generates it (a one-time step per project,
            # cached afterward the same way node_modules is).
            yield json.dumps({"type": "status", "status": "prebuild"}) + "\n"
            try:
                proc = await spawn(
                    *code_runner._win_exec_args(["npx", "--yes", "expo", "prebuild", "--platform", "android"]),
                    cwd=str(project_dir), env=env,
                    stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT,
                )
                async for _, line in stream_output(proc, 600):
                    yield json.dumps({"type": "log", "text": line}) + "\n"
                code = proc.returncode
            except asyncio.TimeoutError:
                yield json.dumps({"type": "error", "text": "expo prebuild timed out.\n"}) + "\n"
                return
            if code != 0 or not android_dir.exists():
                yield json.dumps({"type": "error", "text": f"expo prebuild failed (exit code {code}) — this may not be an Expo-managed project.\n"}) + "\n"
                return

        # The Gradle wrapper always ships both scripts; the Unix `gradlew`
        # has no shebang Windows' CreateProcess understands, so it must run
        # `gradlew.bat` there instead — invoking the bare `gradlew` name would
        # not fail loudly, it would just silently pick the wrong executable
        # via PATHEXT resolution or error out depending on shell context.
        gradlew = android_dir / ("gradlew.bat" if core.HOST_ENV["system"] == "Windows" else "gradlew")
        if not gradlew.exists():
            yield json.dumps({"type": "error", "text": "No gradlew found under android/ after prebuild.\n"}) + "\n"
            return
        if core.HOST_ENV["system"] != "Windows":
            os.chmod(gradlew, 0o755)

        if _fix_kotlin_classpath_version(android_dir):
            yield json.dumps({"type": "log", "text": "Pinned the Kotlin Gradle plugin version to match the Compose compiler's expectation (confirmed live: expo prebuild's generated build.gradle otherwise resolves a Kotlin version one patch behind what Compose requires, and Gradle refuses to build over that mismatch).\n"}) + "\n"

        gradle_task = "assembleRelease" if build_type == "release" else "assembleDebug"
        # Windows' CreateProcess can't launch a .bat directly without going
        # through cmd.exe (it isn't a real PE executable) — create_subprocess_exec
        # with shell=False would fail with WinError 193 otherwise.
        gradle_args = (["cmd", "/c", str(gradlew)] if core.HOST_ENV["system"] == "Windows" else [str(gradlew)])
        gradle_args += [gradle_task, "--console=plain"]
        if build_type == "release":
            try:
                keystore, ks_pass, key_alias, key_pass = await asyncio.to_thread(_ensure_release_keystore, java_home)
            except subprocess.CalledProcessError as e:
                yield json.dumps({"type": "error", "text": f"Couldn't create a signing keystore: {e}\n"}) + "\n"
                return
            gradle_args += [
                f"-Pandroid.injected.signing.store.file={keystore}",
                f"-Pandroid.injected.signing.store.password={ks_pass}",
                f"-Pandroid.injected.signing.key.alias={key_alias}",
                f"-Pandroid.injected.signing.key.password={key_pass}",
            ]

        yield json.dumps({"type": "status", "status": "building"}) + "\n"
        try:
            proc = await spawn(
                *gradle_args, cwd=str(android_dir), env=env,
                stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT,
            )
            async for _, line in stream_output(proc, 2400):
                yield json.dumps({"type": "log", "text": line}) + "\n"
            code = proc.returncode
        except asyncio.TimeoutError:
            yield json.dumps({"type": "error", "text": "Gradle build timed out after 40 minutes.\n"}) + "\n"
            return

        if code != 0:
            yield json.dumps({"type": "error", "text": f"Build failed (exit code {code}).\n"}) + "\n"
            return

        out_dir = android_dir / "app" / "build" / "outputs" / "apk" / build_type
        apk_files = sorted(out_dir.glob("*.apk")) if out_dir.exists() else []
        if not apk_files:
            yield json.dumps({"type": "error", "text": f"Build succeeded but no .apk was found under {out_dir}.\n"}) + "\n"
            return

        dest = project_dir / f"{project_dir.name}-{build_type}.apk"
        shutil.copy(apk_files[0], dest)
        yield json.dumps({"type": "ready", "path": str(dest)}) + "\n"

    return StreamingResponse(stream(), media_type="application/x-ndjson")
