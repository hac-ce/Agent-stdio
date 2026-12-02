"""Two real gateway JVMs, isolated Redis, mock streaming provider. No paid model calls.

Run after building the gateway jar. Writes a reproducible JSON report under tmp/.
"""
import argparse
import asyncio
import collections
import contextlib
import hashlib
import json
import math
import os
from pathlib import Path
import platform
import socket
import subprocess
import tempfile
import threading
import time
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import httpx

ROOT = Path(__file__).resolve().parents[1]


def free_port():
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


class Provider(BaseHTTPRequestHandler):
    count = 0
    lock = threading.Lock()

    def do_POST(self):
        self.rfile.read(int(self.headers["Content-Length"]))
        with self.lock:
            type(self).count += 1
        # Deterministic 20ms provider wait; consume the complete SSE body in the client.
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.end_headers()
        self.wfile.write(b'data: {"choices":[{"delta":{"content":"ok"}}]}\n\n')
        self.wfile.flush()
        time.sleep(.02)
        self.wfile.write(b'data: [DONE]\n\n')

    def log_message(self, *_args):
        pass


class ProviderServer(ThreadingHTTPServer):
    request_queue_size = 256


def redis_cli(container, *args):
    return subprocess.check_output(["docker", "exec", container, "redis-cli", "--raw", *args], text=True).strip()


async def exercise(ports, seconds):
    base = [f"http://127.0.0.1:{port}/v1/chat/completions" for port in ports]
    body = {"model": "mock", "messages": [{"role": "user", "content": "hello"}], "stream": True}
    async with httpx.AsyncClient(timeout=15, trust_env=False,
                                 limits=httpx.Limits(max_connections=110, max_keepalive_connections=100)) as client:
        async def hit(index, key):
            started = time.perf_counter()
            try:
                response = await client.post(base[index % 2], json=body,
                                             headers={"Authorization": f"Bearer {key}"})
                if response.status_code == 200:
                    assert "[DONE]" in response.text, "Incomplete stream"
                return response.status_code, (time.perf_counter()-started)*1000, response.headers.get("retry-after")
            except httpx.HTTPError:
                return 0, (time.perf_counter()-started)*1000, None

        before = Provider.count
        burst = await asyncio.gather(*(hit(i, "limited-secret") for i in range(100)))
        statuses = dict(collections.Counter(row[0] for row in burst))
        assert statuses == {200: 12, 429: 88}, statuses
        assert Provider.count - before == 12, (Provider.count, before)
        assert all(row[2] and 1 <= int(row[2]) <= 60 for row in burst if row[0] == 429)
        # Another key has its own independent rolling window.
        assert (await hit(0, "other-secret"))[0] == 200
        checks = {"shared_limit_100_requests": statuses, "upstream_calls_for_limited_key": 12,
                  "retry_after_valid": True, "different_key_independent": True}
        quota = await asyncio.gather(*(hit(i, "quota-secret") for i in range(20)))
        quota_status = dict(collections.Counter(row[0] for row in quota))
        assert quota_status == {200: 5, 429: 15}, quota_status
        checks["shared_sqlite_quota_20_requests"] = quota_status
        results = []
        # Warm both gateway instances before reporting elapsed request latencies.
        await asyncio.gather(*(hit(i, "load-secret") for i in range(10)))
        for concurrency in (1, 10, 30, 50):
            rows = []
            started = time.perf_counter()
            deadline = started + seconds

            async def worker(index):
                while time.perf_counter() < deadline:
                    rows.append(await hit(index, "load-secret"))

            await asyncio.gather(*(worker(i) for i in range(concurrency)))
            elapsed = time.perf_counter()-started
            times = sorted(row[1] for row in rows)
            counts = dict(collections.Counter(row[0] for row in rows))
            result = {"concurrency": concurrency, "requests": len(rows), "elapsed_s": round(elapsed, 3),
                      "rps": round(len(rows)/elapsed, 2), "statuses": counts,
                      "mean_ms": round(sum(times)/len(times), 2),
                      "p50_ms": round(times[math.ceil(len(times)*.5)-1], 2),
                      "p95_ms": round(times[math.ceil(len(times)*.95)-1], 2),
                      "p99_ms": round(times[math.ceil(len(times)*.99)-1], 2)}
            results.append(result)
            print(json.dumps(result), flush=True)
            assert counts == {200: len(rows)}, result
        return checks, results


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--seconds", type=float, default=3)
    parser.add_argument("--output", default=str(ROOT / "tmp/gateway-redis-load.json"))
    args = parser.parse_args()
    assert 1 <= args.seconds <= 60
    jar = ROOT / "spring-gateway/target/spring-gateway-0.1.0-SNAPSHOT.jar"
    assert jar.is_file(), "Build gateway jar first"
    subprocess.run(["docker", "info"], check=True, stdout=subprocess.DEVNULL)
    container = subprocess.check_output(["docker", "run", "--rm", "-d", "-p", "127.0.0.1::6379",
                                          "redis:8.2.3-alpine"], text=True).strip()
    processes = []
    provider = ProviderServer(("127.0.0.1", 0), Provider)
    threading.Thread(target=provider.serve_forever, daemon=True).start()
    try:
        for _ in range(50):
            try:
                if redis_cli(container, "PING") == "PONG":
                    break
            except subprocess.CalledProcessError:
                time.sleep(.1)
        redis_port = int(subprocess.check_output(["docker", "port", container, "6379/tcp"], text=True).strip().rsplit(":", 1)[1])
        script = (ROOT / "spring-gateway/src/main/resources/redis/sliding-window.lua").read_text()
        # Test expiry with the same script and a small test window, no one-minute sleep.
        assert redis_cli(container, "EVAL", script, "1", "expiry-probe", "1", "1500", "first") == "0"
        assert int(redis_cli(container, "EVAL", script, "1", "expiry-probe", "1", "1500", "second")) > 0
        time.sleep(1.6)
        assert redis_cli(container, "EVAL", script, "1", "expiry-probe", "1", "1500", "third") == "0"
        with tempfile.TemporaryDirectory(prefix="gateway-redis-load-", ignore_cleanup_errors=True) as directory, contextlib.ExitStack() as stack:
            temp = Path(directory)
            keys = [("limited", 12, 0), ("other", 12, 0), ("load", 100000, 0), ("quota", 0, 5)]
            config = {"keys": [{"id": name, "ownerUserId": name, "secretEnv": name.upper()+"_SECRET",
                               "enabled": True, "models": ["mock"], "requestsPerMinute": limit,
                               "maxRequestsTotal": quota} for name, limit, quota in keys],
                      "providers": [{"id": "mock", "baseUrl": f"http://127.0.0.1:{provider.server_port}/v1",
                                     "apiKeyEnv": "MOCK_SECRET", "enabled": True}],
                      "routes": [{"keyId": name, "model": "mock", "candidates": [
                          {"provider": "mock", "upstreamModel": "mock-native"}]} for name, _, _ in keys]}
            path = temp / "gateway.json"
            path.write_text(json.dumps(config), encoding="utf-8")
            ports = [free_port(), free_port()]
            namespace = "loadtest:gateway:"
            for i, port in enumerate(ports):
                env = os.environ.copy()
                env.update({name.upper()+"_SECRET": name+"-secret" for name, _, _ in keys})
                env.update(SPRING_GATEWAY_PORT=str(port), SERVER_ADDRESS="127.0.0.1",
                           SPRING_GATEWAY_CONFIG_FILE=str(path), SPRING_GATEWAY_USAGE_DB=str(temp / "usage.db"),
                           GATEWAY_RATE_LIMIT_MODE="redis", GATEWAY_REDIS_HOST="127.0.0.1",
                           GATEWAY_REDIS_PORT=str(redis_port), GATEWAY_REDIS_PASSWORD="",
                           GATEWAY_RATE_LIMIT_NAMESPACE=namespace, MOCK_SECRET="mock-provider-secret")
                log = stack.enter_context(open(temp / f"gateway-{i}.log", "w", encoding="utf-8"))
                process = subprocess.Popen(["java", "-Xmx256m", "-jar", str(jar)], env=env, stdout=log, stderr=log)
                processes.append(process)
                for _ in range(150):
                    if process.poll() is not None:
                        raise AssertionError((temp / f"gateway-{i}.log").read_text(encoding="utf-8"))
                    try:
                        with socket.create_connection(("127.0.0.1", port), timeout=.2):
                            break
                    except OSError:
                        time.sleep(.1)
                else:
                    raise AssertionError("Gateway startup timed out")
            checks, results = asyncio.run(exercise(ports, args.seconds))
            redis_key = namespace + hashlib.sha256(b"limited").hexdigest()
            assert redis_cli(container, "ZCARD", redis_key) == "12"
            assert 0 < int(redis_cli(container, "PTTL", redis_key)) <= 60000
            checks["sliding_window_expiry"] = True
            checks["redis_ttl_present"] = True
            subprocess.run(["docker", "stop", container], check=True, stdout=subprocess.DEVNULL)
            before = Provider.count
            reply = httpx.post(f"http://127.0.0.1:{ports[0]}/v1/chat/completions", trust_env=False, timeout=10,
                               headers={"Authorization": "Bearer load-secret"},
                               json={"model": "mock", "messages": [{"role": "user", "content": "hello"}]})
            assert reply.status_code == 503 and Provider.count == before, reply.status_code
            checks["redis_outage_status"] = reply.status_code
            report = {"utc": datetime.now(timezone.utc).isoformat(), "platform": platform.platform(),
                      "cpu_count": os.cpu_count(), "java": subprocess.check_output(["java", "-version"], stderr=subprocess.STDOUT, text=True).splitlines()[0],
                      "gateway_instances": 2, "provider_wait_ms": 20, "window_seconds": 60,
                      "seconds_per_level": args.seconds, "checks": checks, "load": results,
                      "scope": "Host JVMs + isolated Redis + mock SSE provider; excludes browser, Spring Bot, Python Agent, RAG and real LLM latency."}
            output = Path(args.output)
            output.parent.mkdir(parents=True, exist_ok=True)
            output.write_text(json.dumps(report, indent=2, ensure_ascii=False), encoding="utf-8")
            print("PASS: shared Redis admission, independent keys, expiry, quota and outage; report:", output)
    finally:
        for process in processes:
            process.terminate()
        for process in processes:
            try:
                process.wait(timeout=10)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait()
        provider.shutdown()
        provider.server_close()
        subprocess.run(["docker", "rm", "-f", container], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


if __name__ == "__main__":
    main()
