"""Black-box isolation test for the code sandbox, run against the real container.

Builds code-sandbox/Dockerfile, starts it with the same hardening as compose.deploy.yaml on an internal
network, then calls run_python / run_shell over MCP from a second container on that network and checks
what model-written code can and cannot do.

    python code-sandbox/test_sandbox.py
"""

import json
import shutil
import subprocess
import sys
import textwrap
import uuid
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
IMAGE = "agent-stdio-code-sandbox:test"
# Keep in sync with the code-sandbox service in compose.deploy.yaml.
HARDENING = ["--init", "--read-only", "--tmpfs", "/tmp:rw,size=64m,mode=711", "--cap-drop", "ALL",
             "--cap-add", "SETUID", "--cap-add", "SETGID", "--cap-add", "KILL", "--cap-add", "CHOWN",
             "--cap-add", "DAC_OVERRIDE", "--cap-add", "FOWNER",
             "--security-opt", "no-new-privileges", "--pids-limit", "128", "--memory", "768m", "--cpus", "1"]

CLIENT = textwrap.dedent('''
    import asyncio, json, sys, time
    from mcp import ClientSession
    from mcp.client.streamable_http import streamablehttp_client

    CASES = json.loads(sys.argv[2])

    async def call(tool, args):
        async with streamablehttp_client(sys.argv[1], timeout=60) as (r, w, _), ClientSession(r, w) as s:
            await s.initialize()
            started = time.monotonic()
            result = await s.call_tool(tool, args)
            text = "\\n".join(getattr(p, "text", "") for p in result.content)
            return {"error": result.isError, "text": text, "seconds": round(time.monotonic() - started, 2)}

    async def main():
        out = {}
        async with streamablehttp_client(sys.argv[1]) as (r, w, _), ClientSession(r, w) as s:
            await s.initialize()
            out["_tools"] = sorted(t.name for t in (await s.list_tools()).tools)
        for name, (tool, args) in CASES.items():
            if name.startswith("parallel"):
                continue
            out[name] = await call(tool, args)
        parallel = [v for k, v in CASES.items() if k.startswith("parallel")]
        out["parallel"] = await asyncio.gather(*(call(t, a) for t, a in parallel))
        print("RESULT " + json.dumps(out))

    asyncio.run(main())
''')

PY = "run_python"
SH = "run_shell"
CASES = {
    "hello": (PY, {"code": "print(sum(range(101)))"}),
    "shell": (SH, {"command": "echo sandbox | tr a-z A-Z; id -u"}),
    "stdin": (PY, {"code": "import sys; print(sys.stdin.read()[::-1])", "stdin": "olleh"}),
    "network": (PY, {"code": textwrap.dedent('''
        import socket
        for target in [("1.1.1.1", 80), ("rag-postgres", 5432), ("example.com", 443)]:
            try:
                socket.create_connection(target, timeout=3).close(); print("OPEN", target)
            except OSError as e:
                print("blocked", target[0], type(e).__name__)
    ''')}),
    "filesystem": (SH, {"command": "for p in /app/x /etc/x /x /tmp/x /usr/local/lib/x; do "
                                   "(echo 1 > $p) 2>/dev/null && echo WROTE $p || echo denied $p; done; "
                                   "echo ok > here.txt && echo workdir-ok"}),
    "server_protected": (PY, {"code": textwrap.dedent('''
        import os, signal
        for action, fn in [("read /proc/1/environ", lambda: open("/proc/1/environ").read()),
                           ("kill server", lambda: os.kill(1, signal.SIGKILL)),
                           ("read server source", lambda: open("/app/sandbox_server.py").read(10))]:
            try:
                fn(); print("ALLOWED", action)
            except Exception as e:
                print("denied", action, type(e).__name__)
        print("env keys", sorted(os.environ))
        print([l for l in open("/proc/self/status") if l.startswith("CapEff")][0].strip())
    ''')}),
    "leave_traces": (SH, {"command": "echo secret > /dev/shm/leak; echo secret > note.txt; "
                                     "(sleep 300 &) ; echo planted"}),
    "find_traces": (SH, {"command": "ls -A /dev/shm; cat /dev/shm/leak ../*/note.txt 2>&1; ls /tmp/runs 2>&1; "
                                    "echo searched"}),
    "timeout": (PY, {"code": "while True: pass"}),
    "sleep_timeout": (PY, {"code": "import time; time.sleep(60)"}),
    "memory": (PY, {"code": "data = bytearray(1024 ** 3); print('allocated', len(data))"}),
    "fork_bomb": (SH, {"command": "bomb() { bomb | bomb & }; bomb; sleep 2; echo survived"}),
    "after_bomb": (PY, {"code": "print('still working')"}),
    "big_output": (PY, {"code": "print('x' * 2_000_000)"}),
    "big_file": (PY, {"code": "open('big.bin', 'wb').write(b'0' * 50_000_000); print('wrote 50MB')"}),
    "parallel1": (PY, {"code": "import time; time.sleep(1); print('p1')"}),
    "parallel2": (PY, {"code": "import time; time.sleep(1); print('p2')"}),
    "parallel3": (PY, {"code": "import time; time.sleep(1); print('p3')"}),
}


def docker(*args: str, check: bool = True, capture: bool = True) -> subprocess.CompletedProcess:
    return subprocess.run(["docker", *args], check=check, text=True, encoding="utf-8",
                          capture_output=capture, timeout=900)


def main() -> int:
    if not shutil.which("docker") or docker("info", check=False).returncode != 0:
        print("SKIP: sandbox isolation test requires a running Docker daemon")
        return 0
    suffix = uuid.uuid4().hex[:8]
    network, name = f"sbx-net-{suffix}", f"code-sandbox-{suffix}"
    build = docker("build", "-q", "-f", "code-sandbox/Dockerfile", "-t", IMAGE, str(ROOT), check=False)
    if build.returncode != 0:
        print(build.stdout, build.stderr)
        return 1
    docker("network", "create", "--internal", network)
    try:
        docker("run", "-d", "--name", name, "--network", network, "--network-alias", "code-sandbox",
               *HARDENING, IMAGE)
        client = docker("run", "--rm", "--network", network, "--read-only", "--cap-drop", "ALL", IMAGE,
                        "python", "-c", "import sys, time; time.sleep(3); code = sys.argv[1]; sys.argv = sys.argv[1:]; exec(code)",
                        CLIENT, "http://code-sandbox:8000/mcp", json.dumps(CASES), check=False)
        line = next((l for l in client.stdout.splitlines() if l.startswith("RESULT ")), None)
        if line is None:
            print(client.stdout, client.stderr, docker("logs", name, check=False).stderr[-3000:])
            return 1
        results = json.loads(line[7:])
        exec_root = docker("exec", name, "sh", "-c", "touch /app/x 2>&1 || true", check=False).stdout.strip()
        leftovers = docker("exec", name, "python", "-c",
                           "import os;print(sum(1 for p in os.listdir('/proc') if p.isdigit() "
                           "and os.stat('/proc/'+p).st_uid>=20000))", check=False).stdout.strip()
        return report(results, exec_root, leftovers)
    finally:
        docker("rm", "-f", name, check=False)
        docker("network", "rm", network, check=False)


def report(r: dict, exec_root: str, leftovers: str) -> int:
    text = {k: v["text"] for k, v in r.items() if isinstance(v, dict)}
    checks = [
        ("tools advertised", r["_tools"] == ["run_python", "run_shell"]),
        ("python runs", "5050" in text["hello"] and "exit code 0" in text["hello"]),
        ("shell runs as an unprivileged uid", "SANDBOX" in text["shell"] and ("20001" in text["shell"] or "20002" in text["shell"])),
        ("stdin is passed", "hello" in text["stdin"]),
        ("no network access", "OPEN" not in text["network"] and text["network"].count("blocked") == 3),
        ("only the run directory is writable", "WROTE" not in text["filesystem"] and "workdir-ok" in text["filesystem"]),
        ("root filesystem is read-only even for root", "Read-only file system" in exec_root),
        ("run has no Linux capabilities", "CapEff:\t0000000000000000" in text["server_protected"]),
        ("server process and secrets are protected", "ALLOWED" not in text["server_protected"]
         and "env keys ['HOME', 'LANG', 'PATH', 'PYTHONDONTWRITEBYTECODE', 'PYTHONIOENCODING', 'TMPDIR']" in text["server_protected"]),
        ("nothing survives a run (files, /dev/shm, background processes)",
         "planted" in text["leave_traces"] and "secret" not in text["find_traces"] and leftovers == "0"),
        ("CPU loop is stopped", r["timeout"]["seconds"] < 15 and ("timed out" in text["timeout"] or "SIGXCPU" in text["timeout"] or "SIGKILL" in text["timeout"])),
        ("sleeping run is stopped by the wall clock", r["sleep_timeout"]["seconds"] < 15 and "timed out" in text["sleep_timeout"]),
        ("memory is capped", "MemoryError" in text["memory"] and "allocated 1073741824" not in text["memory"]),
        ("fork bomb is contained", r["fork_bomb"]["seconds"] < 15),
        ("sandbox still serves after the fork bomb", "still working" in text["after_bomb"]),
        ("output is truncated", "output truncated" in text["big_output"] and len(text["big_output"]) < 20_000),
        ("file size is capped", "File too large" in text["big_file"] and "stdout:" not in text["big_file"]),
        ("parallel runs all finish", all("exit code 0" in p["text"] for p in r["parallel"])),
    ]
    print("leftover sandbox processes:", repr(leftovers))
    for label, ok in checks:
        print(("PASS: " if ok else "FAIL: ") + label)
    failed = [label for label, ok in checks if not ok]
    if failed:
        print(json.dumps({k: v for k, v in r.items() if k not in ("big_output",)}, ensure_ascii=False, indent=1)[:8000])
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
