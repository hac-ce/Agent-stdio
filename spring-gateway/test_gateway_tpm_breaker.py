"""Token-per-minute limiting, usage accounting and provider circuit breakers. No paid model calls.

Starts the packaged gateway jar against local fake OpenAI-compatible providers that report fixed `usage`.
Local mode (SQLite token window) always runs. The Redis-mode section runs when a Redis is reachable:
--redis-port / GATEWAY_TEST_REDIS_PORT, or Docker (starts redis:8.2.3-alpine); otherwise it is skipped.
"""
import argparse
import contextlib
import hashlib
import json
import os
from pathlib import Path
import shutil
import socket
import sqlite3
import subprocess
import tempfile
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import httpx

ROOT = Path(__file__).resolve().parents[1]
JAR = ROOT / "spring-gateway/target/spring-gateway-0.1.0-SNAPSHOT.jar"
# Upstream model -> usage reported by the fake provider (None = no usage field at all).
USAGE = {"usage-300": (200, 100), "usage-50": (40, 10), "usage-900": (800, 100), "nousage": None}
FAILURE_THRESHOLD = 3
OPEN_SECONDS = 2


def free_port():
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


class Provider(BaseHTTPRequestHandler):
    def do_POST(self):
        request = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        server = self.server
        with server.lock:
            server.calls.append(request)
        if not server.healthy:
            self.send_response(503)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(b'{"error":"overloaded"}')
            return
        usage = USAGE.get(request["model"], (1, 1))
        usage_obj = None if usage is None else {"prompt_tokens": usage[0], "completion_tokens": usage[1],
                                                "total_tokens": usage[0] + usage[1]}
        if request.get("stream"):
            events = [{"id": "c1", "choices": [{"index": 0, "delta": {"role": "assistant", "content": "hi"}}]},
                      {"id": "c1", "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}]}]
            if usage_obj and (request.get("stream_options") or {}).get("include_usage"):
                events.append({"id": "c1", "choices": [], "usage": usage_obj})
            body = b"".join(b"data: " + json.dumps(e).encode() + b"\n\n" for e in events) + b"data: [DONE]\n\n"
            server.last_stream_body = body
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.end_headers()
            # Split mid-event so the gateway must handle SSE lines spanning network chunks.
            for i in range(0, len(body), 37):
                self.wfile.write(body[i:i + 37])
                self.wfile.flush()
            return
        reply = {"id": "c1", "object": "chat.completion", "model": request["model"],
                 "choices": [{"index": 0, "message": {"role": "assistant", "content": "hi"}, "finish_reason": "stop"}]}
        if usage_obj:
            reply["usage"] = usage_obj
        payload = json.dumps(reply).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def log_message(self, *_args):
        pass


def provider_server():
    server = ThreadingHTTPServer(("127.0.0.1", 0), Provider)
    server.calls, server.lock, server.healthy, server.last_stream_body = [], threading.Lock(), True, b""
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server


class Resp:
    """Minimal RESP2 client for inspecting Redis without extra Python packages."""

    def __init__(self, port):
        self.sock = socket.create_connection(("127.0.0.1", port), timeout=5)
        self.file = self.sock.makefile("rb")

    def __call__(self, *args):
        out = b"*%d\r\n" % len(args) + b"".join(b"$%d\r\n%s\r\n" % (len(a), a) for a in (str(x).encode() for x in args))
        self.sock.sendall(out)
        return self._read()

    def _read(self):
        line = self.file.readline().rstrip(b"\r\n")
        kind, rest = line[:1], line[1:]
        if kind in (b"+", b"-"):
            if kind == b"-":
                raise RuntimeError(rest.decode())
            return rest.decode()
        if kind == b":":
            return int(rest)
        if kind == b"$":
            n = int(rest)
            if n < 0:
                return None
            data = self.file.read(n + 2)[:-2]
            return data.decode()
        if kind == b"*":
            n = int(rest)
            return None if n < 0 else [self._read() for _ in range(n)]
        raise RuntimeError(f"Unexpected RESP reply {line!r}")

    def close(self):
        self.sock.close()


def gateway_config(providers):
    tpm, a, b, c = providers
    url = lambda server: f"http://127.0.0.1:{server.server_port}/v1"  # noqa: E731
    keys = [("tpm", 1000, ["m-usage"], False), ("adjust", 1000, ["m-small", "m-nousage"], False),
            ("over", 1000, ["m-over"], False), ("breaker", 0, ["m-flaky", "m-solo"], False),
            ("admin", 0, ["m-small"], True)]
    route = {"m-usage": [("tpm", "usage-300")], "m-small": [("tpm", "usage-50")],
             "m-nousage": [("tpm", "nousage")], "m-over": [("tpm", "usage-900")],
             "m-flaky": [("flaky", "a-native"), ("backup", "b-native")], "m-solo": [("solo", "c-native")]}
    return {
        "keys": [{"id": name, "ownerUserId": name, "secretEnv": f"T_{name.upper()}_KEY", "enabled": True,
                  "models": models, "requestsPerMinute": 0, "maxRequestsTotal": 0, "tokensPerMinute": limit,
                  "admin": admin} for name, limit, models, admin in keys],
        "providers": [{"id": pid, "baseUrl": url(server), "apiKeyEnv": "T_PROVIDER_KEY", "enabled": True}
                      for pid, server in (("tpm", tpm), ("flaky", a), ("backup", b), ("solo", c))],
        "routes": [{"keyId": name, "model": model, "candidates": [
            {"provider": p, "upstreamModel": m} for p, m in route[model]]}
            for name, _, models, _ in keys for model in models],
        "prices": {"m-small": {"promptPer1M": 2.0, "completionPer1M": 8.0, "currency": "CNY"}},
    }


@contextlib.contextmanager
def gateway(temp, config, name, extra_env):
    path = temp / f"{name}.json"
    path.write_text(json.dumps(config), encoding="utf-8")
    port = free_port()
    env = os.environ.copy()
    env.update({f"T_{k['id'].upper()}_KEY": f"{k['id']}-secret" for k in config["keys"]})
    env.update(SPRING_GATEWAY_PORT=str(port), SERVER_ADDRESS="127.0.0.1", SPRING_GATEWAY_CONFIG_FILE=str(path),
               SPRING_GATEWAY_USAGE_DB=str(temp / f"{name}.db"), T_PROVIDER_KEY="provider-secret",
               GATEWAY_BREAKER_FAILURE_THRESHOLD=str(FAILURE_THRESHOLD),
               GATEWAY_BREAKER_OPEN_SECONDS=str(OPEN_SECONDS), **extra_env)
    log_path = temp / f"{name}.log"
    with open(log_path, "wb") as log:
        process = subprocess.Popen(["java", "-Xmx256m", "-jar", str(JAR)], env=env, stdout=log, stderr=log)
        try:
            for _ in range(200):
                if process.poll() is not None:
                    raise AssertionError(log_path.read_text(encoding="utf-8", errors="replace"))
                try:
                    with socket.create_connection(("127.0.0.1", port), timeout=.2):
                        break
                except OSError:
                    time.sleep(.1)
            else:
                raise AssertionError("Gateway startup timed out")
            yield f"http://127.0.0.1:{port}", temp / f"{name}.db"
        finally:
            process.terminate()
            try:
                process.wait(timeout=10)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait()


def chat(client, base, key, model, stream=False, max_tokens=None, content="hello"):
    body = {"model": model, "messages": [{"role": "user", "content": content}], "stream": stream}
    if max_tokens is not None:
        body["max_tokens"] = max_tokens
    return client.post(f"{base}/v1/chat/completions", json=body, headers={"Authorization": f"Bearer {key}-secret"})


def rows(db, key):
    with sqlite3.connect(db) as conn:
        return conn.execute("SELECT status, estimated_tokens, reserved_tokens, prompt_tokens, completion_tokens, "
                            "total_tokens, provider_id FROM gateway_requests WHERE key_id=? ORDER BY created_at",
                            (key,)).fetchall()


def settled(db, key, count):
    """Accounting is finished asynchronously after the response completes; wait for it."""
    for _ in range(100):
        current = rows(db, key)
        if len(current) == count and all(row[0] != "started" for row in current):
            return current
        time.sleep(.05)
    raise AssertionError(rows(db, key))


def check_tpm(client, base, db, providers, results, redis=None, redis_check=None):
    tpm_server = providers[0]
    # (a) budget 1000/min; each call is estimated at ~body/3+100 and actually costs 300 tokens.
    before = len(tpm_server.calls)
    statuses = []
    for i in range(4):
        reply = chat(client, base, "tpm", "m-usage", max_tokens=100)
        statuses.append(reply.status_code)
        if reply.status_code == 200:
            settled(db, "tpm", i + 1)
            if redis_check:
                redis_check("tpm", i + 1)
    assert statuses == [200, 200, 200, 429], statuses
    retry_after = int(reply.headers.get("retry-after", "0"))
    assert 1 <= retry_after <= 60, reply.headers
    assert len(tpm_server.calls) - before == 3
    data = rows(db, "tpm")
    assert [r[2] for r in data] == [300, 300, 300] and all(r[1] < 300 for r in data), data
    too_large = chat(client, base, "tpm", "m-usage", max_tokens=5000)
    assert too_large.status_code == 429 and len(tpm_server.calls) - before == 3, too_large.text
    results["a_tpm_rejection"] = {"tokensPerMinute": 1000, "estimate_per_request": data[0][1],
                                  "actual_per_request": 300, "statuses": statuses,
                                  "retry_after_s": retry_after, "upstream_calls": 3,
                                  "oversized_request_status": too_large.status_code}

    # (b) estimate ~ body/3+600 but actual usage 50: without the refund the 2nd request would exceed 1000.
    stream_statuses = []
    for i in range(3):
        reply = chat(client, base, "adjust", "m-small", stream=True, max_tokens=600)
        stream_statuses.append(reply.status_code)
        assert reply.status_code == 200, reply.text
        # Bytes reach the client unchanged, including the usage chunk the gateway asked for.
        assert reply.content == tpm_server.last_stream_body, (reply.content, tpm_server.last_stream_body)
        settled(db, "adjust", i + 1)
        if redis_check:
            redis_check("adjust", i + 1)
    sent = tpm_server.calls[-1]
    assert sent["stream_options"] == {"include_usage": True}, sent
    reply = chat(client, base, "adjust", "m-small", max_tokens=600)  # non-stream: usage read from the JSON
    assert reply.status_code == 200 and "stream_options" not in tpm_server.calls[-1]
    settled(db, "adjust", 4)
    reply = chat(client, base, "adjust", "m-nousage", max_tokens=100)  # no usage -> estimate kept
    assert reply.status_code == 200
    data = settled(db, "adjust", 5)
    assert [r[2:6] for r in data[:4]] == [(50, 40, 10, 50)] * 4, data
    assert data[0][1] > 600, data
    assert data[4][2] == data[4][1] and data[4][5] is None, data
    # Extra charge: estimate ~50, provider reports 900 -> the next 150-token estimate no longer fits.
    first = chat(client, base, "over", "m-over", max_tokens=10)
    over_rows = settled(db, "over", 1)
    if redis_check:
        redis_check("over", 1)
    second = chat(client, base, "over", "m-over", max_tokens=100)
    assert first.status_code == 200 and second.status_code == 429, (first.status_code, second.status_code)
    assert over_rows[0][1] < 100 and over_rows[0][2] == 900, over_rows
    results["b_adjustment"] = {"estimate_stream_request": data[0][1], "actual": 50,
                               "stream_statuses": stream_statuses, "nousage_estimate_kept": data[4][2],
                               "undercharged_estimate": over_rows[0][1], "charged_after_usage": over_rows[0][2],
                               "next_request_status": second.status_code}


def check_usage_endpoint(client, base, results):
    own = client.get(f"{base}/v1/usage", params={"days": 1}, headers={"Authorization": "Bearer adjust-secret"})
    assert own.status_code == 200, own.text
    small = next(item for item in own.json()["usage"] if item["model"] == "m-small")
    assert (small["requests"], small["requestsWithUsage"], small["promptTokens"], small["completionTokens"],
            small["totalTokens"]) == (4, 4, 160, 40, 200), small
    assert abs(float(small["cost"]) - 0.00064) < 1e-9 and small["currency"] == "CNY", small
    nousage = next(item for item in own.json()["usage"] if item["model"] == "m-nousage")
    assert nousage["requestsWithUsage"] == 0 and nousage["cost"] is None, nousage
    forbidden = client.get(f"{base}/v1/usage", params={"keyId": "tpm"}, headers={"Authorization": "Bearer adjust-secret"})
    assert forbidden.status_code == 403
    assert client.get(f"{base}/v1/usage").status_code == 401
    everyone = client.get(f"{base}/v1/usage", headers={"Authorization": "Bearer admin-secret"})
    assert {item["keyId"] for item in everyone.json()["usage"]} >= {"tpm", "adjust", "over"}, everyone.text
    assert client.get(f"{base}/v1/admin/breakers", headers={"Authorization": "Bearer adjust-secret"}).status_code == 403
    results["usage_endpoint"] = {"m-small": small, "non_admin_other_key": forbidden.status_code}


def breaker_state(client, base, provider):
    report = client.get(f"{base}/v1/admin/breakers", headers={"Authorization": "Bearer admin-secret"})
    assert report.status_code == 200, report.text
    return next((item for item in report.json()["providers"] if item["provider"] == provider), None)


def check_breaker(client, base, providers, results):
    _, a, b, c = providers
    a.healthy, c.healthy = False, False
    a_before, b_before = len(a.calls), len(b.calls)
    trace = []
    for _ in range(10):
        started = time.perf_counter()
        reply = chat(client, base, "breaker", "m-flaky")
        trace.append({"status": reply.status_code, "provider": reply.headers.get("x-gateway-provider"),
                      "a_calls": len(a.calls) - a_before, "ms": round((time.perf_counter() - started) * 1000, 1)})
    assert all(t["status"] == 200 and t["provider"] == "backup" for t in trace), trace
    assert [t["a_calls"] for t in trace] == [1, 2, 3] + [3] * 7, trace
    assert len(b.calls) - b_before == 10
    opened = breaker_state(client, base, "flaky")
    assert opened["state"] == "OPEN" and opened["timesOpened"] == 1 and opened["shortCircuited"] == 7, opened
    # Cooldown -> half-open trial goes to A again; success closes the breaker.
    a.healthy = True
    time.sleep(OPEN_SECONDS + .3)
    recovered = chat(client, base, "breaker", "m-flaky")
    assert recovered.status_code == 200 and recovered.headers["x-gateway-provider"] == "flaky"
    assert len(a.calls) - a_before == 4
    closed = breaker_state(client, base, "flaky")
    assert closed["state"] == "CLOSED", closed
    # Single-provider route: after the threshold every candidate is open -> 503 without an upstream call.
    c_before = len(c.calls)
    solo = [chat(client, base, "breaker", "m-solo").status_code for _ in range(FAILURE_THRESHOLD)]
    started = time.perf_counter()
    fast = chat(client, base, "breaker", "m-solo")
    fast_ms = round((time.perf_counter() - started) * 1000, 1)
    assert solo == [502] * FAILURE_THRESHOLD and fast.status_code == 503, (solo, fast.status_code)
    assert 1 <= int(fast.headers["retry-after"]) <= OPEN_SECONDS and len(c.calls) - c_before == FAILURE_THRESHOLD
    # Half-open trial fails -> open again, still no extra calls while open.
    time.sleep(OPEN_SECONDS + .3)
    assert chat(client, base, "breaker", "m-solo").status_code == 502
    assert chat(client, base, "breaker", "m-solo").status_code == 503
    assert len(c.calls) - c_before == FAILURE_THRESHOLD + 1
    reopened = breaker_state(client, base, "solo")
    assert reopened["state"] == "OPEN" and reopened["timesOpened"] == 2, reopened
    results["c_breaker"] = {"failure_threshold": FAILURE_THRESHOLD, "open_seconds": OPEN_SECONDS,
                            "requests": len(trace), "provider_a_calls": trace[-1]["a_calls"],
                            "provider_b_calls": len(b.calls) - b_before,
                            "ms_while_closed": [t["ms"] for t in trace[:3]],
                            "ms_while_open": [t["ms"] for t in trace[3:]],
                            "a_state_after": opened, "a_calls_after_cooldown": len(a.calls) - a_before,
                            "a_state_after_trial": closed["state"],
                            "all_open_status": fast.status_code, "all_open_ms": fast_ms,
                            "solo_calls": len(c.calls) - c_before, "solo_times_opened": reopened["timesOpened"]}


@contextlib.contextmanager
def redis_server(port_arg):
    if port_arg:
        yield int(port_arg)
        return
    if not shutil.which("docker") or subprocess.run(["docker", "info"], stdout=subprocess.DEVNULL,
                                                    stderr=subprocess.DEVNULL).returncode != 0:
        yield None
        return
    container = subprocess.check_output(["docker", "run", "--rm", "-d", "-p", "127.0.0.1::6379",
                                         "redis:8.2.3-alpine"], text=True).strip()
    try:
        port = int(subprocess.check_output(["docker", "port", container, "6379/tcp"], text=True)
                   .strip().splitlines()[0].rsplit(":", 1)[1])
        for _ in range(50):
            try:
                if Resp(port)("PING") == "PONG":
                    break
            except OSError:
                time.sleep(.1)
        yield port
    finally:
        subprocess.run(["docker", "rm", "-f", container], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--redis-port", default=os.environ.get("GATEWAY_TEST_REDIS_PORT"))
    parser.add_argument("--output", default=None, help="optional JSON file for the measured results")
    args = parser.parse_args()
    assert JAR.is_file(), "Build the gateway jar first"
    providers = [provider_server() for _ in range(4)]
    results = {}
    try:
        with tempfile.TemporaryDirectory(prefix="gateway-tpm-breaker-", ignore_cleanup_errors=True) as directory:
            temp = Path(directory)
            config = gateway_config(providers)
            with httpx.Client(timeout=15, trust_env=False) as client:
                with gateway(temp, config, "local", {"GATEWAY_RATE_LIMIT_MODE": "local"}) as (base, db):
                    check_tpm(client, base, db, providers, results)
                    print("PASS local: TPM 429 + Retry-After, refund/extra charge to actual usage, stream usage tap")
                    check_usage_endpoint(client, base, results)
                    print("PASS: /v1/usage per key/model/day with tokens and cost; admin scoping")
                    check_breaker(client, base, providers, results)
                    print("PASS: provider breaker opens, skips A, half-open trial, all-open 503")
                with redis_server(args.redis_port) as redis_port:
                    if redis_port is None:
                        print("SKIP redis: no --redis-port/GATEWAY_TEST_REDIS_PORT and Docker unavailable")
                        results["redis"] = "skipped"
                    else:
                        namespace = f"tpmtest:{time.time_ns()}:"
                        resp = Resp(redis_port)

                        def redis_check(key, count):
                            base_key = namespace + "tpm:{" + hashlib.sha256(key.encode()).hexdigest() + "}"
                            expected = [r[2] for r in rows(db, key)][:count]
                            for _ in range(100):
                                amounts = resp("HVALS", base_key + ":amounts") or []
                                if sorted(map(int, amounts)) == sorted(expected):
                                    assert resp("ZCARD", base_key) == count
                                    assert 0 < resp("PTTL", base_key) <= 60000
                                    return
                                time.sleep(.05)
                            raise AssertionError((key, amounts, expected))

                        for p in providers:
                            p.healthy = True
                        with gateway(temp, config, "redis", {"GATEWAY_RATE_LIMIT_MODE": "redis",
                                                             "GATEWAY_REDIS_HOST": "127.0.0.1",
                                                             "GATEWAY_REDIS_PORT": str(redis_port),
                                                             "GATEWAY_RATE_LIMIT_NAMESPACE": namespace}) as (base, db):
                            local_results = dict(results)
                            check_tpm(client, base, db, providers, results, redis_check=redis_check)
                            results["redis"] = {"a": results["a_tpm_rejection"], "b": results["b_adjustment"]}
                            results["a_tpm_rejection"] = local_results["a_tpm_rejection"]
                            results["b_adjustment"] = local_results["b_adjustment"]
                        resp.close()
                        print("PASS redis: Lua token window reserve/adjust, ZSET+HASH amounts and TTL")
        print(json.dumps(results, ensure_ascii=False, indent=1))
        if args.output:
            Path(args.output).parent.mkdir(parents=True, exist_ok=True)
            Path(args.output).write_text(json.dumps(results, ensure_ascii=False, indent=2), encoding="utf-8")
    finally:
        for server in providers:
            server.shutdown()
            server.server_close()


if __name__ == "__main__":
    main()
