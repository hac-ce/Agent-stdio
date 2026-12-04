"""End-to-end smoke: real Spring gateway process + LangGraph + two local mock providers."""

import json
import os
import socket
import subprocess
import sys
import tempfile
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from fastapi.testclient import TestClient

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "langgraph-agent"))
from app import app  # noqa: E402


class Upstream(BaseHTTPRequestHandler):
    calls = []

    def do_POST(self):
        request = json.loads(self.rfile.read(int(self.headers["content-length"])))
        self.calls.append((self.server.server_address[1], request))
        if self.path.endswith("/embeddings"):
            values = request["input"]
            vectors = [[1.0, 0.0] if "cobalt fox" in value.lower() or "mascot" in value.lower()
                       else [0.0, 1.0] for value in values]
            payload = json.dumps({"data": [{"index": index, "embedding": vector}
                                            for index, vector in enumerate(vectors)]}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)
            return
        if request["model"] == "review-native":
            evidence = json.loads(request["messages"][-1]["content"])
            if "review-failure" in evidence["question"]:
                self.send_response(503)
                self.end_headers()
                return
            payload = json.dumps({"id": "review", "object": "chat.completion", "model": "review-native",
                                  "choices": [{"index": 0, "message": {"role": "assistant",
                                               "content": "Reviewed: the mascot is the cobalt fox [来源1]."},
                                               "finish_reason": "stop"}]}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)
            return
        if request["model"] == "fail-native":
            payload = b'{"error":"temporary"}'
            self.send_response(503)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(payload)
            return
        has_tool_result = any(message.get("role") == "tool" for message in request["messages"])
        latest_user = next((message for message in reversed(request["messages"])
                            if message.get("role") == "user"), {})
        wants_memory = str(latest_user.get("content", "")).startswith("记住：")
        has_rag = any("cobalt fox" in str(message.get("content", "")).lower() for message in request["messages"])
        invalid_citation = any("invalid citation test" in str(message.get("content", "")).lower()
                               for message in request["messages"] if message.get("role") == "user")
        if invalid_citation:
            chunks = [{"choices": [{"index": 0, "delta": {"role": "assistant", "content": "Unsupported [来源9]."}, "finish_reason": "stop"}]}]
        elif has_rag and not wants_memory:
            chunks = [{"choices": [{"index": 0, "delta": {"role": "assistant", "content": "The mascot is cobalt fox [来源1]."}, "finish_reason": "stop"}]}]
        elif request.get("tools") and not has_tool_result:
            offered = {item["function"]["name"] for item in request["tools"]}
            wants_conversion = "18" in str(request["messages"][-1].get("content", "")) and "convert_units" in offered
            name = "remember" if wants_memory and "remember" in offered else "convert_units" if wants_conversion else "calculate"
            arguments = ('{}' if name == "remember" else '{"value":"18","from_unit":"C","to_unit":"F"}' if wants_conversion
                         else '{"left":"2","operator":"*","right":"3"}')
            chunks = [
                {"choices": [{"index": 0, "delta": {"role": "assistant", "tool_calls": [
                    {"index": 0, "id": "call_1", "type": "function", "function": {
                        "name": name, "arguments": arguments}}
                ]}}]},
                {"choices": [{"index": 0, "delta": {}, "finish_reason": "tool_calls"}]},
            ]
        else:
            tool_result = next((message.get("content", "") for message in reversed(request["messages"])
                                if message.get("role") == "tool"), "6")
            final_text = f"Converted {tool_result}" if "convert_units" in str(request["messages"]) else f"Result {tool_result}"
            chunks = [
                {"choices": [{"index": 0, "delta": {"role": "assistant", "content": final_text}, "finish_reason": "stop"}]},
            ]
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.end_headers()
        for chunk in chunks:
            chunk.update(id="chatcmpl-integration", object="chat.completion.chunk", model=request["model"])
            self.wfile.write(f"data: {json.dumps(chunk)}\n\n".encode())
        self.wfile.write(b"data: [DONE]\n\n")

    def log_message(self, *_args):
        pass


def free_port():
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def wait_port(port, process):
    for _ in range(100):
        if process.poll() is not None:
            raise AssertionError("Spring gateway exited before accepting requests")
        try:
            with socket.create_connection(("127.0.0.1", port), timeout=0.2):
                return
        except OSError:
            time.sleep(0.1)
    raise AssertionError("Spring gateway did not start")


def main():
    servers = [ThreadingHTTPServer(("127.0.0.1", 0), Upstream) for _ in range(2)]
    for server in servers:
        threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        with tempfile.TemporaryDirectory(prefix="spring-gateway-smoke-") as temp:
            config = Path(temp) / "gateway.json"
            usage = Path(temp) / "usage.db"
            port = free_port()
            config.write_text(json.dumps({
                "keys": [{"id": "alice", "ownerUserId": "usr-existing", "secretEnv": "SMOKE_GATEWAY_KEY",
                          "enabled": True, "models": ["smoke-model"], "requestsPerMinute": 10,
                          "maxRequestsTotal": 10}],
                "providers": [
                    {"id": "first", "baseUrl": f"http://127.0.0.1:{servers[0].server_port}/v1",
                     "apiKeyEnv": "SMOKE_PROVIDER_1_KEY", "enabled": True},
                    {"id": "second", "baseUrl": f"http://127.0.0.1:{servers[1].server_port}/v1",
                     "apiKeyEnv": "SMOKE_PROVIDER_2_KEY", "enabled": True}],
                "routes": [{"keyId": "alice", "model": "smoke-model", "candidates": [
                    {"provider": "first", "upstreamModel": "fail-native"},
                    {"provider": "second", "upstreamModel": "success-native"}]}]
            }), encoding="utf-8")
            env = os.environ.copy()
            env.update(SPRING_GATEWAY_CONFIG_FILE=str(config), SPRING_GATEWAY_USAGE_DB=str(usage),
                       SPRING_GATEWAY_PORT=str(port), SMOKE_GATEWAY_KEY="smoke-gateway-key",
                       SMOKE_PROVIDER_1_KEY="first-key", SMOKE_PROVIDER_2_KEY="second-key")
            jar = ROOT / "spring-gateway" / "target" / "spring-gateway-0.1.0-SNAPSHOT.jar"
            if not jar.is_file():
                raise AssertionError("Build the Spring gateway jar before this smoke test")
            with open(Path(temp) / "gateway.log", "wb") as log:
                process = subprocess.Popen(["java", "-jar", str(jar)], env=env, stdout=log, stderr=log)
                try:
                    wait_port(port, process)
                    os.environ["AGENT_SERVICE_TOKEN"] = "smoke-agent-token"
                    turn = {"userId": "11111111-1111-4111-8111-111111111111",
                            "botId": "bot-1", "conversationId": "conversation-1", "model": "smoke-model",
                            "system": "Answer clearly", "messages": [{"role": "user", "content": "What is 2 * 3?"}],
                            "tools": ["calculate"], "gateway": {
                                "baseUrl": f"http://127.0.0.1:{port}/v1", "apiKey": "smoke-gateway-key"}}
                    with TestClient(app) as client:
                        reply = client.post("/spring/turns", json=turn,
                                            headers={"Authorization": "Bearer smoke-agent-token"})
                    assert reply.status_code == 200, reply.text
                    events = [json.loads(line) for line in reply.text.splitlines()]
                    assert {"type": "tool", "name": "calculate", "ok": True} in events, events
                    assert events[-1] == {"type": "done", "text": "Result 6"}, events
                    first_calls = [request for host, request in Upstream.calls if host == servers[0].server_port]
                    second_calls = [request for host, request in Upstream.calls if host == servers[1].server_port]
                    assert len(first_calls) == 2 and len(second_calls) == 2, Upstream.calls
                    assert second_calls[-1]["messages"][-1]["content"] == "6", second_calls[-1]
                    turn["tools"] = []
                    with TestClient(app) as client:
                        plain = client.post("/spring/turns", json=turn,
                                            headers={"Authorization": "Bearer smoke-agent-token"})
                    assert plain.status_code == 200, plain.text
                    plain_events = [json.loads(line) for line in plain.text.splitlines()]
                    assert plain_events[-1] == {"type": "done", "text": "Result 6"}, plain_events
                    assert len(Upstream.calls) == 6, Upstream.calls
                    turn["tools"] = ["convert_units"]
                    turn["messages"] = [{"role": "user", "content": "Convert 18 Celsius to Fahrenheit."}]
                    with TestClient(app) as client:
                        conversion = client.post("/spring/turns", json=turn,
                                                 headers={"Authorization": "Bearer smoke-agent-token"})
                    assert conversion.status_code == 200, conversion.text
                    conversion_events = [json.loads(line) for line in conversion.text.splitlines()]
                    assert {"type": "tool", "name": "convert_units", "ok": True} in conversion_events, conversion_events
                    assert conversion_events[-1] == {"type": "done", "text": "Converted 18 C = 64.4 F"}, conversion_events
                    assert len(Upstream.calls) == 10, Upstream.calls
                    print("PASS: LangGraph chat, calculate and unit conversion -> gateway -> provider failover")
                finally:
                    process.terminate()
                    try:
                        process.wait(timeout=10)
                    except subprocess.TimeoutExpired:
                        process.kill()
                        process.wait(timeout=5)
    finally:
        for server in servers:
            server.shutdown()
            server.server_close()


if __name__ == "__main__":
    main()
