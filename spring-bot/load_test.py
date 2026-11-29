"""Small, safe load smoke test for the local Spring Bot deployment.

Uses only read APIs and temporary Bot/conversation records; it never submits a model turn.
Set LOAD_TEST_USERNAME and LOAD_TEST_PASSWORD before running it.
"""

import asyncio
import os
import re
import statistics
import time
from collections import Counter

import httpx


BASE_URL = os.environ.get("LOAD_TEST_BASE_URL", "http://127.0.0.1:8088").rstrip("/")
USERNAME = os.environ.get("LOAD_TEST_USERNAME", "")
PASSWORD = os.environ.get("LOAD_TEST_PASSWORD", "")
LEVELS = (1, 10, 25, 50)
ROUNDS = 4


def session_cookie(response: httpx.Response) -> str | None:
    for value in response.headers.get_list("set-cookie"):
        match = re.match(r"JSESSIONID=([^;]+)", value)
        if match:
            return match.group(1)
    return None


def percentile(values: list[float], fraction: float) -> float:
    ordered = sorted(values)
    return ordered[min(len(ordered) - 1, int((len(ordered) - 1) * fraction))]


async def main() -> None:
    if not USERNAME or not PASSWORD:
        raise SystemExit("Set LOAD_TEST_USERNAME and LOAD_TEST_PASSWORD first.")

    limits = httpx.Limits(max_connections=120, max_keepalive_connections=100)
    timeout = httpx.Timeout(15, connect=5)
    async with httpx.AsyncClient(base_url=BASE_URL, limits=limits, timeout=timeout,
                                 follow_redirects=False, trust_env=False) as client:
        csrf_response = await client.get("/api/csrf")
        csrf_response.raise_for_status()
        csrf = csrf_response.json()
        cookie = session_cookie(csrf_response)
        if not cookie:
            raise RuntimeError("CSRF response did not set a session cookie")

        login = await client.post("/login", data={
            "username": USERNAME,
            "password": PASSWORD,
            csrf["parameterName"]: csrf["token"],
        }, headers={"Cookie": f"JSESSIONID={cookie}"})
        cookie = session_cookie(login) or cookie
        if login.status_code not in (200, 302, 303):
            raise RuntimeError(f"Login failed: HTTP {login.status_code}")
        auth_headers = {"Cookie": f"JSESSIONID={cookie}"}
        me = await client.get("/api/me", headers=auth_headers)
        me.raise_for_status()

        csrf_response = await client.get("/api/csrf", headers=auth_headers)
        csrf_response.raise_for_status()
        csrf = csrf_response.json()
        cookie = session_cookie(csrf_response) or cookie
        auth_headers["Cookie"] = f"JSESSIONID={cookie}"
        write_headers = {
            **auth_headers,
            csrf["headerName"]: csrf["token"],
            "Content-Type": "application/json",
        }

        bot_response = await client.post("/api/bot-data/bots", headers=write_headers, json={
            "name": "temporary-load-smoke-test",
            "systemPrompt": "Load test only; do not call the model.",
            "defaultModel": "deepseek-chat",
            "modelSource": "account_pool",
            "mode": "chat",
            "tools": [],
        })
        bot_response.raise_for_status()
        bot_id = bot_response.json()["id"]
        conversation_id = None

        try:
            conversation_response = await client.post(
                f"/api/bot-data/bots/{bot_id}/conversations",
                headers=write_headers,
                json={"title": "temporary-load-smoke-test"},
            )
            conversation_response.raise_for_status()
            conversation_id = conversation_response.json()["id"]
            paths = (
                "/api/me",
                "/api/bot-data/bots",
                "/api/bot-data/model-sources",
                f"/api/bot-data/bots/{bot_id}/conversations",
                f"/api/bot-data/bots/{bot_id}/conversations/{conversation_id}/messages",
            )

            print(f"Read-only API test: {BASE_URL} (no model turns submitted)")
            for concurrency in LEVELS:
                samples: list[float] = []
                statuses: Counter[int] = Counter()
                started = time.perf_counter()

                async def hit(path: str) -> None:
                    begin = time.perf_counter()
                    try:
                        response = await client.get(path, headers=auth_headers)
                        statuses[response.status_code] += 1
                    except httpx.HTTPError:
                        statuses[0] += 1
                    samples.append((time.perf_counter() - begin) * 1000)

                for _ in range(ROUNDS):
                    requests = [hit(path) for _ in range(concurrency) for path in paths]
                    await asyncio.gather(*requests)
                elapsed = time.perf_counter() - started
                total = len(samples)
                failed = sum(count for status, count in statuses.items() if status < 200 or status >= 400)
                print(
                    f"  clients={concurrency:>2} requests={total:>4} "
                    f"RPS={total / elapsed:>6.1f} p50={statistics.median(samples):>6.1f}ms "
                    f"p95={percentile(samples, .95):>6.1f}ms max={max(samples):>6.1f}ms "
                    f"errors={failed} statuses={dict(sorted(statuses.items()))}"
                )

            print("Endpoint breakdown at 50 concurrent readers")
            for path in paths:
                samples = []
                statuses = Counter()
                started = time.perf_counter()

                async def hit_one() -> None:
                    begin = time.perf_counter()
                    try:
                        response = await client.get(path, headers=auth_headers)
                        statuses[response.status_code] += 1
                    except httpx.HTTPError:
                        statuses[0] += 1
                    samples.append((time.perf_counter() - begin) * 1000)

                for _ in range(3):
                    await asyncio.gather(*(hit_one() for _ in range(50)))
                elapsed = time.perf_counter() - started
                failed = sum(count for status, count in statuses.items() if status < 200 or status >= 400)
                short_path = path.removeprefix("/api/bot-data/")
                print(
                    f"  {short_path[:48]:<48} requests={len(samples):>3} "
                    f"RPS={len(samples) / elapsed:>6.1f} p50={statistics.median(samples):>6.1f}ms "
                    f"p95={percentile(samples, .95):>6.1f}ms max={max(samples):>6.1f}ms errors={failed}"
                )

            print("SSE admission test: opening 33 streams for one conversation (limit is 32)")
            stream_contexts = []
            stream_iterators = []
            sse_statuses: Counter[int] = Counter()

            async def open_stream() -> None:
                context = client.stream(
                    "GET",
                    f"/api/bot-data/bots/{bot_id}/conversations/{conversation_id}/events",
                    headers=auth_headers,
                    timeout=httpx.Timeout(20, connect=5),
                )
                try:
                    response = await context.__aenter__()
                    sse_statuses[response.status_code] += 1
                    if response.status_code == 200:
                        iterator = response.aiter_lines()
                        first = await asyncio.wait_for(iterator.__anext__(), timeout=5)
                        if first != "event:ready":
                            raise RuntimeError(f"Unexpected first SSE line: {first!r}")
                        await asyncio.wait_for(iterator.__anext__(), timeout=5)
                        await asyncio.wait_for(iterator.__anext__(), timeout=5)
                        stream_contexts.append(context)
                        stream_iterators.append(iterator)
                    else:
                        await context.__aexit__(None, None, None)
                except httpx.HTTPError:
                    sse_statuses[0] += 1

            await asyncio.gather(*(open_stream() for _ in range(33)))
            print(f"  statuses={dict(sorted(sse_statuses.items()))}")
            await asyncio.sleep(16)

            async def read_heartbeat(iterator) -> bool:
                try:
                    async with asyncio.timeout(3):
                        async for line in iterator:
                            if line == ":keep-alive":
                                return True
                except (TimeoutError, httpx.HTTPError):
                    return False
                return False

            heartbeats = await asyncio.gather(*(read_heartbeat(iterator) for iterator in stream_iterators))
            print(f"  ready_events={len(stream_iterators)} heartbeat_comments={sum(heartbeats)} after 16s")
            for context in stream_contexts:
                await context.__aexit__(None, None, None)

        finally:
            delete = await client.delete(f"/api/bot-data/bots/{bot_id}", headers={
                **auth_headers,
                csrf["headerName"]: csrf["token"],
            })
            if delete.status_code not in (200, 204):
                print(f"Cleanup warning: temporary Bot deletion returned HTTP {delete.status_code}")


if __name__ == "__main__":
    asyncio.run(main())
