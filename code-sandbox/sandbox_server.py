"""Isolated code execution exposed as an MCP server (streamable HTTP).

Isolation is layered so that no single mistake gives model-written code access to anything else:

Container (compose.deploy.yaml / test_sandbox.py)
- Only on an `internal` Docker network shared with langgraph-agent: no internet, no database, no Spring.
- Read-only root filesystem; the only writable place is a size-limited tmpfs at /tmp.
- All Linux capabilities dropped except SETUID/SETGID/KILL/CHOWN/DAC_OVERRIDE/FOWNER, which the server needs
  to prepare, run, stop and delete each run as another user; runs lose every capability when they switch uid,
  no-new-privileges, pids/memory/CPU limits, and an init process that reaps orphaned runs.

Each run (this file)
- Runs as its own unprivileged uid (one per concurrency slot), never as the server's user, so code cannot
  signal the server or read another run's files.
- Fresh private working directory under /tmp, deleted afterwards; empty environment except PATH/HOME/LANG.
- rlimits: CPU seconds, address space, file size, open files, process count.
- Wall-clock timeout kills the whole process group; output is written to size-capped files and truncated.
"""

import asyncio
import os
import shutil
import signal
import sys
import tempfile
import time
from pathlib import Path

from mcp.server.fastmcp import FastMCP

TIMEOUT_SECONDS = float(os.environ.get("SANDBOX_TIMEOUT_SECONDS", "10"))
CPU_SECONDS = int(os.environ.get("SANDBOX_CPU_SECONDS", "8"))
MEMORY_BYTES = int(os.environ.get("SANDBOX_MEMORY_MB", "256")) * 1024 * 1024
FILE_BYTES = int(os.environ.get("SANDBOX_FILE_MB", "8")) * 1024 * 1024
MAX_PROCESSES = int(os.environ.get("SANDBOX_MAX_PROCESSES", "16"))
OUTPUT_CHARS = int(os.environ.get("SANDBOX_OUTPUT_CHARS", "8000"))
MAX_CODE_CHARS = 50_000
RUN_UIDS = [20001, 20002]  # one uid per concurrent slot
RUN_ROOT = Path(os.environ.get("SANDBOX_RUN_ROOT", "/tmp/runs"))

server = FastMCP("code sandbox", host="0.0.0.0", port=int(os.environ.get("SANDBOX_PORT", "8000")),
                 stateless_http=True, json_response=True)
_free_uids: asyncio.Queue[int] | None = None


def isolation_available() -> bool:
    return sys.platform == "linux" and os.geteuid() == 0


def _limits(uid: int):
    import resource

    def apply() -> None:
        os.setsid()
        resource.setrlimit(resource.RLIMIT_CPU, (CPU_SECONDS, CPU_SECONDS))
        resource.setrlimit(resource.RLIMIT_AS, (MEMORY_BYTES, MEMORY_BYTES))
        resource.setrlimit(resource.RLIMIT_FSIZE, (FILE_BYTES, FILE_BYTES))
        resource.setrlimit(resource.RLIMIT_NOFILE, (64, 64))
        resource.setrlimit(resource.RLIMIT_NPROC, (MAX_PROCESSES, MAX_PROCESSES))
        resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
        os.setgroups([])
        os.setgid(uid)
        os.setuid(uid)  # after this the child holds no capabilities and cannot regain root

    return apply


def _read(path: Path) -> str:
    with path.open("rb") as handle:
        data = handle.read(OUTPUT_CHARS * 4 + 1)
    text = data.decode("utf-8", errors="replace")
    total = path.stat().st_size
    if len(text) > OUTPUT_CHARS or total > len(data):
        return text[:OUTPUT_CHARS] + f"\n...[output truncated, {total} bytes total]"
    return text


def _live_pids(uid: int) -> list[int]:
    pids = []
    for entry in Path("/proc").iterdir():
        if entry.name.isdigit():
            try:
                if entry.stat().st_uid == uid and (entry / "stat").read_text().split(") ", 1)[1][0] != "Z":
                    pids.append(int(entry.name))
            except (OSError, IndexError):
                pass
    return pids


def _kill_user(uid: int) -> None:
    """Kill every process of this run's uid (even ones that escaped the process group) and clear its shm files.
    Repeats until nothing is left, because a fork bomb keeps spawning while it is being killed. Zombies are
    reaped by the container's init process (compose `init: true`)."""
    for _ in range(50):
        pids = _live_pids(uid)
        if not pids:
            break
        for pid in pids:
            try:
                os.kill(pid, signal.SIGKILL)
            except (OSError, ProcessLookupError):
                pass
        time.sleep(0.02)
    # /dev/shm is the only other place a run can write; clear what this uid left there.
    shm = Path("/dev/shm")
    for entry in shm.iterdir() if shm.is_dir() else []:
        try:
            if entry.lstat().st_uid == uid:
                shutil.rmtree(entry) if entry.is_dir() and not entry.is_symlink() else entry.unlink()
        except OSError:
            pass


async def execute(argv: list[str], files: dict[str, str], stdin: str) -> str:
    global _free_uids
    if not isolation_available():
        raise RuntimeError("Code execution is disabled: the sandbox must run as root inside its Linux container.")
    if _free_uids is None:
        _free_uids = asyncio.Queue()
        for uid in RUN_UIDS:
            _free_uids.put_nowait(uid)
    try:
        uid = await asyncio.wait_for(_free_uids.get(), timeout=5)
    except TimeoutError:
        raise RuntimeError("The sandbox is busy; try again in a few seconds.") from None
    RUN_ROOT.mkdir(mode=0o711, parents=True, exist_ok=True)
    workdir = Path(tempfile.mkdtemp(prefix="run-", dir=RUN_ROOT))
    started = time.monotonic()
    try:
        for name, content in files.items():
            (workdir / name).write_text(content, encoding="utf-8")
        stdout, stderr = workdir / ".stdout", workdir / ".stderr"
        stdout.touch(), stderr.touch()
        for path in [workdir, *workdir.iterdir()]:
            os.chown(path, uid, uid)
        workdir.chmod(0o700)
        env = {"PATH": "/usr/local/bin:/usr/bin:/bin", "HOME": str(workdir), "LANG": "C.UTF-8",
               "PYTHONIOENCODING": "utf-8", "PYTHONDONTWRITEBYTECODE": "1", "TMPDIR": str(workdir)}
        with stdout.open("wb") as out, stderr.open("wb") as err:
            process = await asyncio.create_subprocess_exec(
                *argv, cwd=workdir, env=env, stdin=asyncio.subprocess.PIPE, stdout=out, stderr=err,
                preexec_fn=_limits(uid), close_fds=True)
            timed_out = False
            try:
                await asyncio.wait_for(process.communicate(stdin.encode()), timeout=TIMEOUT_SECONDS)
            except TimeoutError:
                timed_out = True
            finally:
                await asyncio.to_thread(_kill_user, uid)
                await process.wait()
        elapsed = time.monotonic() - started
        code = process.returncode
        status = (f"timed out after {TIMEOUT_SECONDS:g}s" if timed_out
                  else f"killed by signal {signal.Signals(-code).name}" if code < 0 else f"exit code {code}")
        parts = [f"[{status}, {elapsed:.2f}s]"]
        if (text := _read(stdout)).strip():
            parts.append("stdout:\n" + text)
        if (text := _read(stderr)).strip():
            parts.append("stderr:\n" + text)
        return "\n".join(parts)
    finally:
        await asyncio.to_thread(_kill_user, uid)
        shutil.rmtree(workdir, ignore_errors=True)
        _free_uids.put_nowait(uid)


def _check(code: str, stdin: str) -> None:
    if len(code) > MAX_CODE_CHARS or len(stdin) > MAX_CODE_CHARS:
        raise ValueError(f"code and stdin are limited to {MAX_CODE_CHARS} characters each.")


@server.tool()
async def run_python(code: str, stdin: str = "") -> str:
    """Run a Python 3.11 script in an isolated sandbox (no network, no access to user files, standard
    library only, about 10 s and 256 MB). Print results to stdout. Files written to the current
    directory are discarded after the run."""
    _check(code, stdin)
    return await execute([sys.executable, "-I", "main.py"], {"main.py": code}, stdin)


@server.tool()
async def run_shell(command: str, stdin: str = "") -> str:
    """Run a POSIX shell command (/bin/sh with coreutils, grep, sed, awk, python3) in the same isolated
    sandbox as run_python: no network, no user files, short time and memory limits."""
    _check(command, stdin)
    return await execute(["/bin/sh", "-c", command], {}, stdin)


if __name__ == "__main__":
    server.run(transport="streamable-http")
