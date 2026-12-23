"""Child process helpers that behave the same on Linux and Windows."""
import asyncio
import codecs
import os
import signal
import subprocess
import sys
import tempfile
import time

WINDOWS = sys.platform == "win32"


async def spawn(*argv, **kwargs) -> asyncio.subprocess.Process:
    """create_subprocess_exec, in its own process group so kill_tree() can
    reach the programs it starts, not just the shell or npm wrapper."""
    if not WINDOWS:
        kwargs.setdefault("start_new_session", True)
    return await asyncio.create_subprocess_exec(*argv, **kwargs)


async def kill_tree(proc: asyncio.subprocess.Process | None):
    """Stop a process and everything it started, then reap it."""
    if proc is None or proc.returncode is not None:
        return
    if WINDOWS:
        try:
            killer = await asyncio.create_subprocess_exec(
                "taskkill", "/T", "/F", "/PID", str(proc.pid),
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            await asyncio.wait_for(killer.wait(), timeout=10)
        except (OSError, asyncio.TimeoutError):
            pass
    else:
        try:
            # Only a process started by spawn() leads its own group; never
            # signal the group this app itself belongs to.
            if os.getpgid(proc.pid) == proc.pid:
                os.killpg(proc.pid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError):
            pass
    if proc.returncode is None:
        try:
            proc.kill()
        except (ProcessLookupError, PermissionError):
            pass
    try:
        await asyncio.wait_for(proc.wait(), timeout=5)
    except asyncio.TimeoutError:
        pass


async def _read_text(stream):
    """Decoded text as it arrives, in whole lines where possible. Unlike
    readline() this has no 64 KB line limit."""
    decoder = codecs.getincrementaldecoder("utf-8")("replace")
    pending = ""
    while True:
        data = await stream.read(65536)
        pending += decoder.decode(data, final=not data)
        if not data:
            break
        cut = pending.rfind("\n") + 1
        if not cut and len(pending) > 65536:
            cut = len(pending)
        if cut:
            yield pending[:cut]
            pending = pending[cut:]
    if pending:
        yield pending


async def stream_output(proc: asyncio.subprocess.Process, timeout: float):
    """Yield (label, text) from stdout and stderr together, then return once
    the process has exited. The time limit covers the whole run; when it
    passes (or the consumer goes away) the process tree is killed."""
    queue: asyncio.Queue = asyncio.Queue(maxsize=64)

    async def pump(stream, label):
        async for text in _read_text(stream):
            await queue.put((label, text))

    async def pump_all():
        try:
            await asyncio.gather(*(pump(s, label) for s, label in
                                   ((proc.stdout, "stdout"), (proc.stderr, "stderr")) if s))
        finally:
            await queue.put(None)

    deadline = time.monotonic() + timeout
    task = asyncio.create_task(pump_all())
    try:
        while True:
            item = await asyncio.wait_for(queue.get(), max(0, deadline - time.monotonic()))
            if item is None:
                break
            yield item
        await asyncio.wait_for(proc.wait(), max(0.1, deadline - time.monotonic()))
    finally:
        task.cancel()
        await kill_tree(proc)


def _decode(data: bytes) -> str:
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError:
        # Windows' own tools answer in the console's code page.
        return data.decode("oem" if WINDOWS else "utf-8", errors="replace")


async def run_shell(command: str, cwd: str, timeout: float, keep: int = 64_000) -> tuple[int | None, str]:
    """Run a shell command and return (exit code, end of its output). The
    code is None if it was stopped for taking too long.

    Output goes to a file, not a pipe: a pipe only closes when every process
    holding it has ended, so `server &` would never return."""
    with tempfile.TemporaryFile() as out:
        kwargs = {} if WINDOWS else {"start_new_session": True}
        proc = await asyncio.create_subprocess_shell(
            command, stdin=asyncio.subprocess.DEVNULL, stdout=out, stderr=asyncio.subprocess.STDOUT,
            cwd=cwd, **kwargs)
        code = None
        try:
            code = await asyncio.wait_for(proc.wait(), timeout)
        except asyncio.TimeoutError:
            pass
        finally:
            await kill_tree(proc)
        size = out.seek(0, os.SEEK_END)
        out.seek(max(0, size - keep))
        return code, _decode(out.read()).replace("\r\n", "\n")
