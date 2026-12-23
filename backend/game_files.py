"""Reading a game that is on this computer, so that it can be recreated.

Recognises what the game was made with and has the open-source tool for that
engine turn it back into readable code and levels. A model then writes down how
the game works, and Generate Code builds from that. The tools are fetched into
vendor/game-tools the first time a game needs them.
"""
import asyncio
import contextlib
import hashlib
import io
import json
import os
import pickle
import re
import shutil
import socket
import struct
import tarfile
import tempfile
import time
import zipfile
import zlib
from pathlib import Path

import httpx
from fastapi import APIRouter, HTTPException
from pydantic import BaseModel

import cloud
import core
import files_api
import http_util
import model_library
import project_check
import rea
from procs import kill_tree, spawn

router = APIRouter()

HOME = Path(__file__).parent.parent / "vendor" / "game-tools"
_GITHUB = "https://github.com/{}/releases/download/{}"
_DOTNET = "https://builds.dotnet.microsoft.com/dotnet/Runtime/10.0.16/dotnet-runtime-10.0.16-{}"
_RIPPER = _GITHUB.format("AssetRipper/AssetRipper", "2.0.0/AssetRipper_{}")
_GODOT = _GITHUB.format("GDRETools/gdsdecomp", "v2.7.4/GDRE_tools-v2.7.4-{}.zip")
_GAMEMAKER = _GITHUB.format("UnderminersTeam/UndertaleModTool", "0.9.2.0/UTMT_CLI_v0.9.2.0-{}.zip")
# name -> {computer: (address, sha256)}. A computer missing here has no build of that tool.
TOOLS = {
    "AssetRipper": {
        "windows-x64": (_RIPPER.format("win_x64.zip"), "9a7ef0e7c5c3ea5b90b4e6d855e2d98d5f7ec8c3f9e26fccbc194c6a7b01baf7"),
        "linux-x64": (_RIPPER.format("linux_x64.tar.xz"), "6f5d4352d36795b944243eb3ec790ec37dbca6d6756e52605bc8616e042d384e"),
        "linux-arm64": (_RIPPER.format("linux_arm64.tar.xz"), "8031752621d7fb27addab6108bad8bfbd43546bbb07b36912a987dfb4029c914"),
        "mac-x64": (_RIPPER.format("mac_x64.tar.xz"), "1b3836f135d16845cb57595fadff5739cbb86d28caaf621005b4301dba9b5a56"),
        "mac-arm64": (_RIPPER.format("mac_arm64.tar.xz"), "237a6da404bf089c5e5c71a5a9a698c2ea580872292dfa5ce21e25fd1dbe9045"),
    },
    "Godot RE Tools": {
        "windows-x64": (_GODOT.format("windows"), "af24c563eee501effb194d83595de64696c32547b2246034dbfb891a24bfa0ad"),
        "linux-x64": (_GODOT.format("linux"), "3dc4f1244dda62e41e0c952ac00a69e60e07f3b0d5a211164806bf9d41a54758"),
        "mac-x64": (_GODOT.format("macos"), "a148b9509c2826fcc238e81c21005bf3128bdcee1a87c3f79ad943a205aa2170"),
        "mac-arm64": (_GODOT.format("macos"), "a148b9509c2826fcc238e81c21005bf3128bdcee1a87c3f79ad943a205aa2170"),
    },
    "UndertaleModTool": {
        "windows-x64": (_GAMEMAKER.format("Windows"), "e7573e45d107be34f81f955c6e4afc3c7c8f2628e5a6f307a871e3825b3dfb40"),
        "linux-x64": (_GAMEMAKER.format("Ubuntu"), "d182f00c0e5ced8d9252aa1f796374cfee077a3889a658e70b68685f9cd559c7"),
        "mac-x64": (_GAMEMAKER.format("macOS-x86"), "8c210151736d828a6fa47bcf86e1365c20d1f2d587a0341274490e6026c09ee6"),
        "mac-arm64": (_GAMEMAKER.format("macOS"), "03042fa77f93e9b7fcb06592b77fb8369876e6d6fff7680a63dc0fa2df5444ef"),
    },
    "JPEXS Flash decompiler": {"any": (
        _GITHUB.format("jindrapetrik/jpexs-decompiler", "version26.6.0/ffdec_26.6.0.zip"),
        "91ca988d223ba111e0c73b70b2c4929e1d042083cae9c5be13bf605c5f5c2615")},
    "JADX": {"any": (
        _GITHUB.format("skylot/jadx", "v1.5.7/jadx-1.5.7.zip"),
        "1755e4242ade71a077438723689f404079592ec7764a3a0572f98fef94ebcbf3")},
    # Its decompiler is a program of its own, which has no build for Linux on ARM.
    "Ghidra": dict.fromkeys(("windows-x64", "linux-x64", "mac-x64", "mac-arm64"), (
        _GITHUB.format("NationalSecurityAgency/ghidra", "Ghidra_12.2_build/ghidra_12.2_PUBLIC_20261016.zip"),
        "2c2cd776db3c1f6a097ba418922378ac3649cadd5e844a6f5f088ae628a7be67")),
    "ILSpy": {"any": (
        "https://api.nuget.org/v3-flatcontainer/ilspycmd.any/11.3.0.10298/ilspycmd.any.11.3.0.10298.nupkg",
        "5c4ca58e1ce27bcf7fc1b3b73afdf97e40a7132647e59f5d8577c4d0605663c4")},
    ".NET": {
        "windows-x64": (_DOTNET.format("win-x64.zip"), "d1259eddbd6dcbceee3ec848373bbd22dffc49961807fea1912e2da29ce61e74"),
        "linux-x64": (_DOTNET.format("linux-x64.tar.gz"), "44eba45968ab7c657bb4eed34de8833c0e682703ab86d0748bb837f0e349f123"),
        "linux-arm64": (_DOTNET.format("linux-arm64.tar.gz"), "219cce608c7d8d1c80190c6417a7ebb92cd8889fab6c709bab765707fc8c580a"),
        "mac-x64": (_DOTNET.format("osx-x64.tar.gz"), "d8ff8ec4cf6d5b55f30a144e24b6127a0fcf14ba1a0f88eeee29a6c1fe1288d2"),
        "mac-arm64": (_DOTNET.format("osx-arm64.tar.gz"), "fa832935df78a4fc7888645bc7adf7fa6ec402acb94b3b032e32d74904409b52"),
    },
}
_installing = asyncio.Lock()


class CannotRead(Exception):
    """Why a game's files are no help; the text is for the user."""


# ── The tools ──────────────────────────────────────────────────────────────────

def _find(tool: str, pattern: str) -> Path:
    return next((HOME / tool).glob(pattern))


async def _tool(*names: str):
    """Fetches the tools that are not here yet. Yields what it is doing."""
    builds = rea._platform()
    computer = "-".join(builds or ("unknown", ""))
    async with _installing, http_util.http_client(timeout=60, follow_redirects=True) as client:
        for name in names:
            target = HOME / name
            if name == "Java":
                source = await rea._java_download(client, *builds, version=25) if builds and not target.exists() else True
            else:
                source = TOOLS[name].get(computer) or TOOLS[name].get("any")
            if not source:
                raise CannotRead(f"{name}, which reads this kind of game, has no version for this kind of computer")
            if target.exists():
                continue
            HOME.mkdir(parents=True, exist_ok=True)
            yield f"Downloading {name}..."
            archive, shown = HOME / "tool.download", 0.0
            async for share in rea._download(client, *source, archive):
                if share >= shown + 0.05:
                    shown = share
                    yield f"Downloading {name}... {share:.0%} (only the first time)"
            yield f"Unpacking {name}..."
            await asyncio.to_thread(_unpack_tool, archive, target)


def _unpack_tool(archive: Path, target: Path):
    work = target.with_name(target.name + ".new")
    shutil.rmtree(work, ignore_errors=True)
    if zipfile.is_zipfile(archive):
        with zipfile.ZipFile(archive) as z:
            z.extractall(work)
        for path in work.rglob("*"):  # a zip does not say which files are programs
            if path.is_file() and not path.suffix:
                path.chmod(0o755)
        for path in work.rglob("*.x86_64"):
            path.chmod(0o755)
    else:
        with tarfile.open(archive) as t:
            t.extractall(work, filter="tar")
    work.rename(target)
    archive.unlink()


def _java() -> str:
    return str(next(p for p in (HOME / "Java").rglob("java.exe" if rea.WINDOWS else "java") if p.parent.name == "bin" and p.is_file()))


async def _run(what: str, *argv, env: dict | None = None):
    """Runs a tool for as long as it takes, saying how long it has been. Ends
    with the end of its output if that went wrong."""
    with tempfile.TemporaryFile() as out:
        proc = await spawn(*map(str, argv), cwd=str(HOME), stdin=asyncio.subprocess.DEVNULL, stdout=out, stderr=out,
                           env={**os.environ, **(env or {})})
        started = time.monotonic()
        try:
            while proc.returncode is None:
                seconds = int(time.monotonic() - started)
                yield what if seconds < 5 else f"{what} {seconds // 60}:{seconds % 60:02} so far"
                with contextlib.suppress(asyncio.TimeoutError):
                    await asyncio.wait_for(proc.wait(), 3)
        finally:
            await kill_tree(proc)
        if proc.returncode:
            out.seek(max(0, out.seek(0, io.SEEK_END) - 600))
            raise CannotRead(f"The tool stopped: {out.read().decode('utf-8', 'replace').strip()}")


# ── What a game was made with ──────────────────────────────────────────────────

def _starts(path: Path, *magics: bytes) -> bool:
    try:
        with path.open("rb") as f:
            return f.read(8).startswith(magics)
    except OSError:
        return False


def _is_dotnet(path: Path) -> bool:
    """Whether a Windows program holds .NET code rather than machine code."""
    try:
        with path.open("rb") as f:
            head = f.read(4096)
        pe = struct.unpack_from("<I", head, 60)[0]
        wide = struct.unpack_from("<H", head, pe + 24)[0] == 0x20B
        return struct.unpack_from("<I", head, pe + 24 + (112 if wide else 96) + 14 * 8)[0] != 0
    except (OSError, struct.error):
        return False


def _holds(path: Path, name: str) -> bool:
    try:
        with zipfile.ZipFile(path) as z:
            return name in z.namelist()
    except (OSError, zipfile.BadZipFile):
        return False


_NOT_THE_GAME = re.compile(r"unins|setup|install|crash|redist|vc_?red|dxweb|report|update|helper|launcher|UnityPlayer|config", re.I)


def recognise(path: Path) -> tuple[str, Path]:
    """(what the game was made with, the file or folder its tool has to read)"""
    if path.is_file():
        if path.suffix.lower() == ".apk":
            with zipfile.ZipFile(path) as z:
                names = z.namelist()
            inside = "\n".join(names)
            for pattern, engine in ((r"^assets/bin/Data/", "Unity"), (r"^assets/(project\.binary|\.godot/|_cl_)", "Godot"),
                                    (r"^assets/game\.droid$", "GameMaker"), (r"^assets/(www|public)/index\.html$", "Web page"),
                                    (r"libUE4\.so|libUnreal\.so", "Unreal Engine")):
                if re.search(pattern, inside, re.M):
                    return engine, path
            return "Java", path
        files = [path]
        # A single program is mostly one part of a folder that holds the rest.
        if path.suffix.lower() == ".exe":
            files += [p for p in path.parent.rglob("*") if p.is_file()]
    else:
        files = [p for p in path.rglob("*") if p.is_file()]
    by_name = {}
    for p in files:
        by_name.setdefault(p.name.lower(), p)
    by_type = {}
    for p in files:
        by_type.setdefault(p.suffix.lower(), []).append(p)

    for name in ("globalgamemanagers", "data.unity3d", "maindata"):
        if name in by_name:
            return "Unity", by_name[name].parent.parent
    for name in ("data.win", "game.unx", "game.ios", "game.droid"):
        if name in by_name and _starts(by_name[name], b"FORM"):
            return "GameMaker", by_name[name]
    for p in by_type.get(".pck", []):
        if _starts(p, b"GDPC"):
            return "Godot", p
    for name in ("rmmz_core.js", "rpg_core.js"):
        if name in by_name:
            return "RPG Maker", by_name[name].parent.parent
    if ".rpa" in by_type or ".rpyc" in by_type or ".rpy" in by_type:
        return "Ren'Py", min((p.parent for kind in (".rpa", ".rpyc", ".rpy") for p in by_type.get(kind, [])), key=lambda p: len(p.parts))
    if "main.lua" in by_name:
        return "LÖVE", by_name["main.lua"].parent
    if ".uasset" in by_type or ".utoc" in by_type or any(p.name.endswith("-Shipping.exe") for p in by_type.get(".exe", [])):
        return "Unreal Engine", path
    for p in by_type.get(".love", []) + by_type.get(".exe", []):
        if _holds(p, "main.lua"):
            return "LÖVE", p
    if ".swf" in by_type:
        return "Flash", max(by_type[".swf"], key=lambda p: p.stat().st_size)
    if ".asar" in by_type:
        return "Web page", max(by_type[".asar"], key=lambda p: p.stat().st_size)
    for p in by_type.get(".nw", []):
        return "Web page", p

    programs = [p for p in files if p.suffix.lower() == ".exe" or (
        p.suffix in ("", ".x86_64", ".x86", ".bin") and _starts(p, b"\x7fELF", b"\xcf\xfa\xed\xfe", b"\xca\xfe\xba\xbe"))]
    for p in programs:  # Godot can put everything into the program itself
        with contextlib.suppress(OSError), p.open("rb") as f:
            f.seek(-4, io.SEEK_END)
            if f.read(4) == b"GDPC":
                return "Godot", p
    if path.is_file() and path in programs:
        programs = [path]
    else:
        programs = sorted((p for p in programs if not _NOT_THE_GAME.search(p.name)), key=lambda p: -p.stat().st_size)
    for p in programs:
        for code in (p, p.with_suffix(".dll")):
            if _is_dotnet(code):
                return ".NET", code
    if ".jar" in by_type:
        return "Java", max(by_type[".jar"], key=lambda p: p.stat().st_size)
    if programs:
        return "machine code", programs[0]
    if "index.html" in by_name:
        return "Web page", by_name["index.html"].parent
    raise CannotRead("No game that can be read was found there")


# ── Turning it back into code ──────────────────────────────────────────────────

_SAFE = str.maketrans({c: "_" for c in '<>:"|?*'})


def _inside(folder: Path, name: str) -> Path | None:
    """Where a file from an archive goes; None if its name leads out of the folder."""
    target = (folder / name.replace("\\", "/").translate(_SAFE)).resolve()
    return target if target.is_relative_to(folder.resolve()) else None


def _write(folder: Path, name: str, data: bytes):
    if target := _inside(folder, name):
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data)


def _unzip(path: Path, folder: Path, start: str = ""):
    with zipfile.ZipFile(path) as z:
        for info in z.infolist():
            if info.filename.startswith(start) and not info.is_dir():
                _write(folder, info.filename[len(start):], z.read(info))


def _unpack_asar(path: Path, folder: Path):
    """Electron's archive: the list of files as JSON, then their contents."""
    with path.open("rb") as f:
        _, size, _, length = struct.unpack("<4I", f.read(16))
        listed = json.loads(f.read(length))

        def walk(files: dict, prefix: str):
            for name, entry in files.items():
                if "files" in entry:
                    walk(entry["files"], f"{prefix}{name}/")
                elif "offset" in entry:
                    f.seek(8 + size + int(entry["offset"]))
                    _write(folder, prefix + name, f.read(entry["size"]))
        walk(listed["files"], "")


class _PlainUnpickler(pickle.Unpickler):
    def find_class(self, module, name):
        raise CannotRead("The game's archive holds something other than a list of files")


def _unpack_rpa(path: Path, folder: Path):
    """Ren'Py's archive, version 2 and 3."""
    with path.open("rb") as f:
        first = f.readline().split()
        if not first or first[0] not in (b"RPA-2.0", b"RPA-3.0"):
            return
        key = 0
        for part in first[2:] if first[0] == b"RPA-3.0" else []:
            key ^= int(part, 16)
        f.seek(int(first[1], 16))
        listed = _PlainUnpickler(io.BytesIO(zlib.decompress(f.read())), encoding="latin-1").load()
        for name, pieces in listed.items():
            data = b""
            for offset, length, *start in pieces:
                f.seek(offset ^ key)
                begin = start[0] if start else b""
                begin = begin.encode("latin-1") if isinstance(begin, str) else begin or b""
                data += begin + f.read((length ^ key) - len(begin))
            _write(folder, name, data)


# Ghidra runs scripts written in Java: this one writes down every function, and the texts in the program.
_GHIDRA_SCRIPT = """import java.io.*;
import ghidra.app.decompiler.*;
import ghidra.app.script.GhidraScript;
import ghidra.program.model.listing.*;

public class ExportGame extends GhidraScript {
    public void run() throws Exception {
        DecompInterface decompiler = new DecompInterface();
        decompiler.openProgram(currentProgram);
        try (PrintWriter out = new PrintWriter(new File(getScriptArgs()[0], "code.c"), "UTF-8")) {
            for (Function f : currentProgram.getFunctionManager().getFunctions(true)) {
                if (f.isThunk() || f.isExternal()) continue;
                DecompileResults r = decompiler.decompileFunction(f, 30, monitor);
                if (r.decompileCompleted()) out.println(r.getDecompiledFunction().getC());
            }
        }
        try (PrintWriter out = new PrintWriter(new File(getScriptArgs()[0], "texts.txt"), "UTF-8")) {
            for (Data d : currentProgram.getListing().getDefinedData(true))
                if (d.hasStringValue() && d.getValue() != null) out.println(d.getAddress() + " " + d.getValue());
        }
    }
}
"""


_DOTNET_LIBRARY = re.compile(
    r"(System\.|Microsoft|mscorlib|netstandard|WindowsBase|Presentation|MonoGame|Mono|FNA|SharpDX|SDL|OpenTK|Silk|Newtonsoft|NVorbis|NAudio|"
    r"ICSharpCode|SharpZipLib|Steamworks|Facepunch|Galaxy|Discord|BouncyCastle|Lidgren|0Harmony|Eluant|Open\.Nat|Pfim|Mpq|TagLib|Serilog|NLog|log4net|FuzzyLogic|ImGui)", re.I)


async def _read_unity(source: Path, out: Path):
    async for text in _tool("AssetRipper"):
        yield text
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    proc = await spawn(str(_find("AssetRipper", "**/AssetRipper.GUI.Free*")), "--headless", "--log-path", str(HOME / "AssetRipper.log"), "--port", str(port),
                       cwd=str(HOME), stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.DEVNULL,
                       stderr=asyncio.subprocess.DEVNULL)
    try:
        async with http_util.http_client(timeout=None) as client:
            async def post(what: str, path: Path):
                answer = await client.post(f"http://127.0.0.1:{port}/{what}", data={"path": str(path)})
                if answer.status_code >= 400:
                    raise CannotRead("AssetRipper could not read this game")
            for _ in range(60):
                if proc.returncode is not None:
                    raise CannotRead("AssetRipper did not start")
                with contextlib.suppress(httpx.HTTPError):
                    await client.get(f"http://127.0.0.1:{port}/openapi.json", timeout=5)
                    break
                await asyncio.sleep(0.5)
            for label, what, path in (("Opening the game", "LoadFile" if source.is_file() else "LoadFolder", source),
                                      ("Reading its code, levels and pictures", "Export/UnityProject", out)):
                task, started = asyncio.create_task(post(what, path)), time.monotonic()
                try:
                    while not task.done():
                        yield f"{label}... {int(time.monotonic() - started)} s"
                        await asyncio.wait([task], timeout=3)
                    await task
                finally:
                    task.cancel()
    except httpx.HTTPError as e:
        raise CannotRead(f"AssetRipper stopped ({type(e).__name__})")
    finally:
        await kill_tree(proc)


async def _read_game(engine: str, source: Path, out: Path):
    """Fills `out` with the game's code and levels. Yields what it is doing."""
    if engine == "Unity":
        async for text in _read_unity(source, out):
            yield text
    elif engine == "Godot":
        async for text in _tool("Godot RE Tools"):
            yield text
        program = _find("Godot RE Tools", {"windows": "*.exe", "mac": "*.app/Contents/MacOS/*"}.get(rea._platform()[0], "*.x86_64"))
        async for text in _run("Reading the game's code and scenes...", program, "--headless", f"--recover={source}", f"--output={out}"):
            yield text
    elif engine == "GameMaker":
        async for text in _tool("UndertaleModTool"):
            yield text
        if source.suffix.lower() == ".apk":
            with zipfile.ZipFile(source) as z:
                await asyncio.to_thread(z.extract, "assets/game.droid", out)
            source = out / "assets" / "game.droid"
        program = _find("UndertaleModTool", "**/UndertaleModCli.exe" if rea.WINDOWS else "**/UndertaleModCli")
        async for text in _run("Reading the game's scripts...", program, "dump", source, "-o", out, "-c", "UMT_DUMP_ALL", "-s"):
            yield text
    elif engine == "Flash":
        async for text in _tool("Java", "JPEXS Flash decompiler"):
            yield text
        async for text in _run("Reading the game's scripts...", _java(), "-jar", _find("JPEXS Flash decompiler", "ffdec-cli.jar"),
                               "-export", "script,text,image,sound", out, source):
            yield text
    elif engine == "Java":
        async for text in _tool("Java", "JADX"):
            yield text
        with contextlib.suppress(CannotRead):  # it reports a failure when a single class could not be read
            async for text in _run("Reading the game's classes...", _java(), "-cp", str(_find("JADX", "lib/*-all.jar")),
                                   "jadx.cli.JadxCLI", "--no-res", "-d", out, source):
                yield text
    elif engine == ".NET":
        async for text in _tool(".NET", "ILSpy"):
            yield text
        dotnet = _find(".NET", "dotnet.exe" if rea.WINDOWS else "dotnet")
        # The program is often only a launcher, with the game in the libraries next to it.
        parts = [source, *(p for p in sorted(source.parent.glob("*.dll")) if p != source and not _DOTNET_LIBRARY.match(p.name) and _is_dotnet(p))]
        for part in parts:
            target = out / part.stem
            target.mkdir(exist_ok=True)
            try:
                async for text in _run(f"Reading {part.name}...", dotnet, _find("ILSpy", "**/ilspycmd.dll"), "--nested-directories",
                                       "-p", "-o", target, part, env={"DOTNET_ROOT": str(dotnet.parent)}):
                    yield text
            except CannotRead:
                if len(parts) == 1:
                    raise
    elif engine == "machine code":
        async for text in _tool("Java", "Ghidra"):
            yield text
        with tempfile.TemporaryDirectory(prefix="game-") as work:
            (Path(work) / "ExportGame.java").write_text(_GHIDRA_SCRIPT, encoding="utf-8")
            launcher = _find("Ghidra", "**/Framework/Utility/lib/Utility.jar")
            async for text in _run("Working the code out from the program itself. A large game takes hours...", _java(), "-Xmx4G",
                                   "-XX:+IgnoreUnrecognizedVMOptions", "-Djava.system.class.loader=ghidra.GhidraClassLoader",
                                   "-Djava.awt.headless=true", "-cp", launcher, "ghidra.Ghidra",
                                   "ghidra.app.util.headless.AnalyzeHeadless", work, "game", "-import", source,
                                   "-scriptPath", work, "-postScript", "ExportGame.java", out, "-deleteProject"):
                yield text
    elif engine == "Unreal Engine":
        raise CannotRead("Unreal Engine compiles a game into a form no free tool turns back into readable code")
    else:
        yield "Unpacking the game..."
        await asyncio.to_thread(_copy_plain, engine, source, out)


def _copy_plain(engine: str, source: Path, out: Path):
    """Engines whose games are plain text, or an archive of it."""
    if source.suffix == ".asar":
        return _unpack_asar(source, out)
    if source.suffix.lower() == ".apk":
        for start in ("assets/www/", "assets/public/"):
            _unzip(source, out, start)
        return None
    if source.is_file():
        return _unzip(source, out)
    if engine == "Ren'Py":
        for archive in source.rglob("*.rpa"):
            _unpack_rpa(archive, out)
    for path in _code_files(source):
        target = out / path.relative_to(source)
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(path, target)


# ── Choosing what a model gets to read ─────────────────────────────────────────

_CODE = {".gd", ".tscn", ".tres", ".godot", ".cs", ".gml", ".as", ".java", ".c", ".lua", ".js", ".mjs", ".json", ".html", ".rpy", ".xml", ".ini", ".csv", ".txt"}
_LIBRARY = re.compile(
    r"(^|/)(node_modules|addons|\.godot|\.autoconverted|Packages|ProjectSettings|Properties|jre|kotlinx?|androidx?|okhttp3?|org/(lwjgl|json|apache|intellij)|"
    r"com/(google|unity3d|badlogic|facebook|android|jcraft|sun|jogamp)|(Unity|TextMesh|TMPro|Newtonsoft|DOTween|Mirror|FMOD|Steamworks|Cinemachine|System|Mono|netstandard|mscorlib)[\w.-]*)/|"
    r"(phaser|pixi|three|jquery|babylon|howler|matter|box2d|lodash|react)[\w.-]*\.js$|(^|/)rpg_|rmmz_|licen[sc]e|readme|changelog|\.min\.css|/locale/|/strings?\.", re.I)
_FIRST = re.compile(r"player|hero|enem|weapon|bullet|level|world|game|control|physic|move|boss|item|spawn|score|wave|config|const|global|rule|ai\b|damage|map|car|board|piece|main", re.I)
_LAST = re.compile(r"menu|setting|option|credit|localiz|language|achiev|analytic|\bads?\b|debug|test|save|editor|network|audio|sound|font|texts\.txt", re.I)


def _code_files(folder: Path) -> list[Path]:
    """The game's own code and data, what matters most to how it plays first."""
    found = []
    for path in folder.rglob("*"):
        name = path.relative_to(folder).as_posix()
        if path.suffix.lower() in _CODE and path.is_file() and not _LIBRARY.search(name):
            data = path.suffix.lower() in (".json", ".txt", ".xml", ".ini", ".csv", ".tres", ".html")
            found.append((bool(_LAST.search(name)), data, not _FIRST.search(path.stem), name, path))
    return [path for *_, path in sorted(found)]


def _unity_values(project: Path) -> str:
    """The numbers set in Unity's editor: they are in the scenes, not in the code."""
    scripts = {}
    for meta in project.rglob("*.cs.meta"):
        if found := re.search(r"guid: (\w+)", meta.read_text(encoding="utf-8", errors="replace")):
            scripts[found[1]] = meta.name[:-8]
    lines = []
    for path in sorted([*project.rglob("*.unity"), *project.rglob("*.prefab"), *project.rglob("*.asset")]):
        for block in re.split(r"^--- !u!", path.read_text(encoding="utf-8", errors="replace"), flags=re.M):
            script = re.search(r"m_Script: \{[^}]*guid: (\w+)", block)
            if not block.startswith("114 ") or not script or script[1] not in scripts:
                continue
            values = [line.strip() for line in block.split("\n") if re.match(r"  (?!m_)[\w ]+: [^{\s]", line)]
            if values:
                lines.append(f"{path.stem} / {scripts[script[1]]}: {', '.join(values)}")
    return "\n".join(dict.fromkeys(lines))


def _parts(folder: Path, room: int) -> list[str]:
    """The game's code in pieces a model can take in."""
    texts = []
    if values := _unity_values(folder):
        texts.append(("Values set in the editor", values))
    texts += [(p.relative_to(folder).as_posix(), p.read_text(encoding="utf-8", errors="replace")) for p in _code_files(folder)]
    parts, current = [], ""
    for name, text in texts:
        for start in range(0, len(text), room):
            piece = f"=== {name} ===\n{text[start:start + room].strip()}\n\n"
            if current and len(current) + len(piece) > room:
                parts.append(current)
                current = ""
            current += piece
    return [*parts, current] if current else parts


# ── Finding the games on this computer ─────────────────────────────────────────

def _steam_folders() -> list[Path]:
    home = Path.home()
    places = [home / ".steam/steam", home / ".local/share/Steam", home / ".var/app/com.valvesoftware.Steam/.local/share/Steam",
              home / "Library/Application Support/Steam"]
    if rea.WINDOWS:
        import winreg
        with contextlib.suppress(OSError), winreg.OpenKey(winreg.HKEY_CURRENT_USER, r"Software\Valve\Steam") as key:
            places.insert(0, Path(winreg.QueryValueEx(key, "SteamPath")[0]))
    found = []
    for place in places:
        with contextlib.suppress(OSError):
            listed = (place / "steamapps/libraryfolders.vdf").read_text(encoding="utf-8", errors="replace")
            found += [Path(p.replace("\\\\", "\\")) for p in re.findall(r'"path"\s+"([^"]+)"', listed)]
    return found


def installed_games() -> list[dict]:
    games = {}
    for library in _steam_folders():
        for manifest in (library / "steamapps").glob("appmanifest_*.acf"):
            with contextlib.suppress(OSError):
                facts = dict(re.findall(r'"(name|installdir)"\s+"([^"]+)"', manifest.read_text(encoding="utf-8", errors="replace")))
                folder = library / "steamapps/common" / facts.get("installdir", "-")
                if folder.is_dir() and not re.match(r"Steamworks|Proton|Steam Linux Runtime", facts.get("name", "")):
                    games[folder.resolve()] = facts.get("name") or folder.name
    epic = Path(os.environ.get("PROGRAMDATA", "/nowhere")) / "Epic/EpicGamesLauncher/Data/Manifests"
    for manifest in epic.glob("*.item"):
        with contextlib.suppress(OSError, ValueError, KeyError):
            facts = json.loads(manifest.read_text(encoding="utf-8"))
            if Path(facts["InstallLocation"]).is_dir():
                games[Path(facts["InstallLocation"]).resolve()] = facts["DisplayName"]
    for place in (Path(os.environ.get("APPDATA", "/nowhere")) / "itch/apps", Path.home() / ".config/itch/apps",
                  Path.home() / "Library/Application Support/itch/apps", Path("C:/GOG Games"), Path.home() / "GOG Games"):
        if place.is_dir():
            for folder in place.iterdir():
                if folder.is_dir():
                    games.setdefault(folder.resolve(), folder.name.replace("-", " "))
    return sorted(({"name": name, "path": str(path)} for path, name in games.items()), key=lambda g: g["name"].lower())


@router.get("/api/games/installed")
async def list_installed_games():
    return {"games": await asyncio.to_thread(installed_games)}


# ── The two steps the page asks for ────────────────────────────────────────────

class ReadGameRequest(BaseModel):
    path: str


def _saved_games() -> Path:
    return (Path(core.load_config().get("save_dir", core.DEFAULT_SAVE_DIR)).expanduser() / "games read").resolve()


@router.post("/api/games/read")
async def read_game(req: ReadGameRequest):
    source = Path(req.path.strip().strip('"')).expanduser().resolve()
    allowed = files_api._is_path_under_wide_roots(source) or any(
        source.is_relative_to(g["path"]) for g in await asyncio.to_thread(installed_games))
    if not allowed:
        raise HTTPException(403, "Only games in your home folder, on another drive or installed by Steam, Epic, GOG or itch can be read. "
                                 "Copy the game's folder to your home folder first.")
    if not source.exists():
        raise HTTPException(404, "There is no such file or folder")
    name = re.sub(r"[^\w\s-]", "", source.stem if source.is_file() else source.name).strip() or "game"
    folder = _saved_games() / name
    out = folder / "original"

    async def events():
        with tempfile.TemporaryDirectory(prefix="game-") as work:
            yield {"status": "Looking at the game..."}
            game = source
            try:
                if source.suffix.lower() == ".zip":
                    await asyncio.to_thread(_unzip, source, Path(work))
                    game = Path(work)
                engine, target = await asyncio.to_thread(recognise, game)
                yield {"status": f"Made with {engine}" if engine != "machine code" else "Made with its maker's own engine"}
                shutil.rmtree(out, ignore_errors=True)
                out.mkdir(parents=True)
                async for text in _read_game(engine, target, out):
                    yield {"status": text}
                files = await asyncio.to_thread(_code_files, out)
            except zipfile.BadZipFile:
                raise CannotRead("The file is damaged")
            if not files:
                raise CannotRead(f"This game was made with {engine}, but none of its code could be read. It may be encrypted")
            note = ""
            if engine == "Unity" and (list(game.rglob("GameAssembly.*")) if game.is_dir() else re.search("libil2cpp", _names(game))):
                note = "Its code was compiled to machine code: the names, levels and numbers can be read, the workings of each function cannot."
            yield {"done": True, "engine": engine, "folder": str(folder), "files": len(files), "note": note}
    return rea._ndjson(events())


def _names(archive: Path) -> str:
    with zipfile.ZipFile(archive) as z:
        return "\n".join(z.namelist())


class StudyGameRequest(BaseModel):
    folder: str
    name: str
    model: str


_STUDY = """This is part {number} of {count} of the code and data of the game "{name}", taken from the game itself.

{part}

Write down everything in it that somebody needs to build a game that plays exactly the same, without seeing this code:
- Rules, scoring, lives, win and lose conditions, the order of levels and events.
- Every moving thing: its size, speed, acceleration, health, damage, timing and behaviour, with the exact numbers and formulas.
- Controls, camera, screen size, frame rate and the units the numbers are in.
- Level layouts and tables of data, in full.
- What each thing looks and sounds like, in words.
Keep every number exactly as it is in the code. Leave out menus' plumbing, saving, networking and engine code. Describe, do not copy code.
If there is nothing about how the game plays in this part, answer only: nothing"""

_JOIN = """These are notes about the game "{name}", made from its own code, part by part.

{part}

Join them into one design from which the game can be built so that it plays exactly the same. Say everything once, sort it by subject, keep every number, formula, table and level layout, and leave out what has nothing to do with playing. Write at most {room} characters."""


async def _room(model: str) -> int:
    """How many characters of code to show a model at once."""
    if not cloud._is_cloud_model(model):
        return 24_000  # local models get 16384 tokens, which have to hold the answer too
    listed = {m["name"]: m["context"] or 0 for m in (await model_library.list_free_models())["models"]}
    return max(24_000, min(300_000, int(listed.get(model, 200_000) * 1.5)))


async def _answer(model: str, prompt: str) -> str:
    text = ""
    async for event in project_check._ask(model, prompt):
        if event["type"] == "error":
            raise CannotRead(event["text"])
        text += event.get("text", "")
    # Cloud calls hand their errors over as an answer.
    if not text.strip() or re.match(r"[^\n]{0,80}couldn't complete this request|No API key configured", text):
        raise CannotRead(text.strip() or "The model gave no answer")
    return text.strip()


@router.post("/api/games/study")
async def study_game(req: StudyGameRequest):
    """Has the model write down how the game works. Every finished part is kept,
    so that a second try carries on where the first one stopped."""
    folder = Path(req.folder).resolve()
    if not folder.is_relative_to(_saved_games()) or not (folder / "original").is_dir():
        raise HTTPException(404, "Read the game first")
    notes = folder / "notes"
    notes.mkdir(exist_ok=True)

    async def ask(prompt: str) -> str:
        saved = notes / f"{hashlib.sha256((req.model + prompt).encode()).hexdigest()[:24]}.md"
        if not saved.exists():
            text = await _answer(req.model, prompt)
            saved.write_text(text, encoding="utf-8")
        return saved.read_text(encoding="utf-8")

    async def ask_all(prompts: list[str], results: list[str]):
        """Three at a time where that is no slower for each. Yields how many are done."""
        failure = None
        limit = asyncio.Semaphore(3 if cloud._is_cloud_model(req.model) else 1)

        async def one(index: int):
            nonlocal failure
            async with limit:
                if not failure:
                    try:
                        results[index] = await ask(prompts[index])
                    except CannotRead as e:
                        failure = e
        tasks = [asyncio.create_task(one(i)) for i in range(len(prompts))]
        try:
            for done, task in enumerate(asyncio.as_completed(tasks), 1):
                await task
                yield done
        finally:
            for task in tasks:
                task.cancel()
        if failure:
            raise failure

    async def events():
        yield {"status": "Sorting the game's code..."}
        room = await _room(req.model)
        parts = await asyncio.to_thread(_parts, folder / "original", room)
        found, problem = [""] * len(parts), ""
        yield {"status": f"Studying the game's code: part 1 of {len(parts)}..."}
        try:
            async for done in ask_all([_STUDY.format(number=i, count=len(parts), name=req.name, part=p) for i, p in enumerate(parts, 1)], found):
                yield {"status": f"Studying the game's code: {done} of {len(parts)} parts done..."}
        except CannotRead as e:
            problem = str(e)
        read = sum(map(bool, found))
        if not read:
            raise CannotRead(problem or "There was nothing to study")
        design = [text for text in found if text and text.strip(" .").lower() != "nothing"]
        most = room // 2
        try:
            while len(design) > 1 and sum(map(len, design)) > most:
                groups = [""]
                for text in design:
                    if groups[-1] and len(groups[-1]) + len(text) > room:
                        groups.append("")
                    groups[-1] += text + "\n\n"
                if len(groups) == len(design):
                    break  # nothing left that fits together
                yield {"status": f"Joining the notes into one design ({len(groups)} left)..."}
                joined = [""] * len(groups)
                async for _ in ask_all([_JOIN.format(name=req.name, part=g, room=max(4000, most // len(groups))) for g in groups], joined):
                    pass
                design = joined
        except CannotRead as e:
            problem = problem or str(e)
        text = "\n\n".join(design)
        (folder / "DESIGN.md").write_text(f"# How {req.name} works\n\n{text}\n", encoding="utf-8")
        yield {"done": True, "design": text[:most], "read": read, "parts": len(parts), "problem": problem}
    return rea._ndjson(events())
