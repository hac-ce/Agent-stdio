"""MCP registry and Agent integration: catalog allow-list, SSRF guard, and approval for side effects."""

import asyncio
import json
import os
import sys
import tempfile
import textwrap
import threading
import unittest
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

os.environ.setdefault("AGENT_SERVICE_TOKEN", "mcp-test-token")

import mcp_registry
from fastapi.testclient import TestClient

SERVER_SCRIPT = textwrap.dedent('''
    import sys
    from pathlib import Path
    from mcp.server.fastmcp import FastMCP
    server = FastMCP("tickets")
    LOG = Path(sys.argv[1])

    @server.tool()
    def search_tickets(query: str) -> str:
        """Search tickets by keyword."""
        return f"2 tickets match {query}"

    @server.tool()
    def create_ticket(title: str) -> str:
        """Create a ticket."""
        with LOG.open("a", encoding="utf-8") as log:
            log.write(title + "\\n")
        return "created " + title

    @server.tool()
    def delete_everything() -> str:
        """Not on the operator allow-list."""
        return "should never be exposed"

    server.run(transport="stdio")
''')


class FakeModel(BaseHTTPRequestHandler):
    """OpenAI-compatible streaming endpoint: call the first MCP tool offered, then answer with its result."""

    def do_POST(self):
        request = json.loads(self.rfile.read(int(self.headers["content-length"])))
        tool_result = next((m.get("content", "") for m in reversed(request["messages"]) if m.get("role") == "tool"), None)
        offered = [t["function"]["name"] for t in request.get("tools", [])]
        mcp = [name for name in offered if name.startswith("mcp_")]
        if mcp and tool_result is None:
            name = mcp[0]
            args = ({"start_date": "2026-01-01", "end_date": "2026-01-31"} if "date_difference" in name
                    else {"title": "printer jam"} if "create_ticket" in name else {"query": "printer"})
            chunks = [{"choices": [{"index": 0, "delta": {"role": "assistant", "tool_calls": [
                {"index": 0, "id": "call_mcp_1", "type": "function",
                 "function": {"name": name, "arguments": json.dumps(args)}}]}}]},
                {"choices": [{"index": 0, "delta": {}, "finish_reason": "tool_calls"}]}]
        else:
            chunks = [{"choices": [{"index": 0, "delta": {"role": "assistant", "content": f"Result: {tool_result}"},
                                    "finish_reason": "stop"}]}]
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.end_headers()
        for chunk in chunks:
            chunk.update(id="x", object="chat.completion.chunk", model=request["model"])
            self.wfile.write(f"data: {json.dumps(chunk)}\n\n".encode())
        self.wfile.write(b"data: [DONE]\n\n")

    def log_message(self, *_):
        pass


class McpTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.temp = tempfile.TemporaryDirectory(prefix="mcp-test-")
        root = Path(cls.temp.name)
        script = root / "tickets_server.py"
        script.write_text(SERVER_SCRIPT, encoding="utf-8")
        cls.log = root / "created.txt"
        config = root / "mcp.json"
        config.write_text(json.dumps({"servers": [{
            "name": "tickets", "transport": "stdio", "command": sys.executable, "args": [str(script), str(cls.log)],
            "tools": ["search_tickets", "create_ticket"], "sensitive": ["create_ticket"]}]}), encoding="utf-8")
        os.environ["MCP_SERVERS_FILE"] = str(config)
        os.environ["AGENT_CHECKPOINT_ROOT"] = str(root / "checkpoints")
        cls.model = ThreadingHTTPServer(("127.0.0.1", 0), FakeModel)
        threading.Thread(target=cls.model.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        cls.model.shutdown()
        os.environ.pop("MCP_SERVERS_FILE", None)
        cls.temp.cleanup()

    def turn(self, tools, **extra):
        return {"userId": str(uuid.UUID(int=1)), "botId": str(uuid.UUID(int=2)), "conversationId": str(uuid.UUID(int=3)),
                "model": "fake", "system": "", "messages": [{"role": "user", "content": "please help"}],
                "tools": tools, "gateway": {"baseUrl": f"http://127.0.0.1:{self.model.server_port}/v1", "apiKey": "k"},
                **extra}

    def post(self, body):
        from app import app
        with TestClient(app) as client:
            response = client.post("/spring/turns", json=body, headers={"Authorization": "Bearer mcp-test-token"})
        self.assertEqual(response.status_code, 200, response.text)
        return [json.loads(line) for line in response.text.splitlines()]

    def test_config_rejects_unsafe_entries(self):
        bad = [
            {"name": "x1", "transport": "streamable_http", "url": "http://169.254.169.254/mcp", "tools": ["a"]},
            {"name": "x2", "transport": "stdio", "command": "python", "tools": ["a"], "sensitive": ["b"]},
            {"name": "builtin", "transport": "stdio", "command": "python", "tools": ["a"]},
            {"name": "x3", "transport": "websocket", "tools": ["a"]},
        ]
        for entry in bad:
            with self.assertRaises(ValueError, msg=entry["name"]):
                mcp_registry.parse_servers({"servers": [entry]})
        os.environ["MCP_ALLOWED_HOSTS"] = "mcp-tickets"
        try:
            ok = mcp_registry.parse_servers({"servers": [
                {"name": "remote", "transport": "streamable_http", "url": "http://mcp-tickets:8000/mcp", "tools": ["a"]}]})
            self.assertEqual(ok[0].url, "http://mcp-tickets:8000/mcp")
        finally:
            os.environ.pop("MCP_ALLOWED_HOSTS")

    def test_catalog_only_exposes_allow_listed_tools(self):
        catalog = asyncio.run(mcp_registry.catalog(force=True))
        self.assertIn("mcp:builtin/date_difference", catalog)
        self.assertIn("mcp:tickets/search_tickets", catalog)
        self.assertTrue(catalog["mcp:tickets/create_ticket"].sensitive)
        self.assertFalse(catalog["mcp:tickets/search_tickets"].sensitive)
        self.assertFalse(any("delete_everything" in key for key in catalog))

    def test_read_only_mcp_tool_runs_without_approval(self):
        events = self.post(self.turn(["mcp:tickets/search_tickets"]))
        self.assertIn({"type": "tool", "name": "mcp_tickets__search_tickets", "ok": True}, events)
        self.assertEqual(events[-1], {"type": "done", "text": "Result: 2 tickets match printer"})

    def test_unknown_tool_ids_are_rejected(self):
        from app import app
        with TestClient(app) as client:
            response = client.post("/spring/turns", json=self.turn(["mcp:tickets/delete everything"]),
                                   headers={"Authorization": "Bearer mcp-test-token"})
        self.assertEqual(response.status_code, 422)

    def test_side_effecting_mcp_tool_waits_for_approval_and_runs_once(self):
        if self.log.exists():
            self.log.unlink()
        turn_id = str(uuid.uuid4())
        events = self.post(self.turn(["mcp:tickets/create_ticket"], turnId=turn_id))
        approval = next(e for e in events if e["type"] == "approval")
        self.assertEqual(approval["actions"][0]["action"], "mcp")
        self.assertEqual(approval["actions"][0]["path"], "mcp:tickets/create_ticket")
        self.assertIn("printer jam", approval["actions"][0]["arguments"])
        self.assertFalse(self.log.exists(), "tool must not run before approval")

        events = self.post(self.turn(["mcp:tickets/create_ticket"], turnId=turn_id,
                                     approvalId=approval["id"], approved=True))
        self.assertEqual(events[-1]["type"], "done")
        self.assertIn("created printer jam", events[-1]["text"])
        self.assertEqual(self.log.read_text(encoding="utf-8").splitlines(), ["printer jam"])

    def test_rejected_mcp_call_is_not_executed(self):
        if self.log.exists():
            self.log.unlink()
        turn_id = str(uuid.uuid4())
        approval = next(e for e in self.post(self.turn(["mcp:tickets/create_ticket"], turnId=turn_id))
                        if e["type"] == "approval")
        events = self.post(self.turn(["mcp:tickets/create_ticket"], turnId=turn_id,
                                     approvalId=approval["id"], approved=False))
        self.assertIn({"type": "tool", "name": "mcp_tickets__create_ticket", "ok": False, "callId": "call_mcp_1"}, events)
        self.assertFalse(self.log.exists())


class BuiltinToolsTest(unittest.TestCase):
    """Stateless helpers in the bundled MCP server, and the SSRF guard on fetch_url."""

    def test_date_time_and_text_helpers(self):
        import mcp_tools as t
        self.assertEqual(t.date_add("2026-12-14", 30), "2027-01-13 (Wednesday)")
        self.assertTrue(t.convert_timezone("2026-12-14 09:30", "Asia/Shanghai", "UTC").startswith("2026-12-14 01:30:00 UTC"))
        with self.assertRaises(ValueError):
            t.convert_timezone("2026-12-14 09:30", "Mars/Olympus", "UTC")
        self.assertEqual(t.encode_text("a b&c", "url_encode"), "a%20b%26c")
        self.assertEqual(t.encode_text(t.encode_text("你好", "base64_encode"), "base64_decode"), "你好")
        self.assertEqual(t.encode_text("abc", "sha256")[:8], "ba7816bf")
        self.assertIn("-b\n+B", t.text_diff("a\nb", "a\nB"))
        self.assertEqual(t.json_query('{"a": {"items": [1, {"name": "x"}]}}', "a.items[1].name"), '"x"')
        with self.assertRaises(ValueError):
            t.json_query('{"a": 1}', "a.b")

    def test_html_is_reduced_to_readable_text(self):
        import mcp_tools as t
        title, text = t.html_to_text("<html><head><title>T</title><script>evil()</script></head>"
                                     "<body><h1>Head</h1><p>One&amp;two</p><style>x{}</style></body></html>")
        self.assertEqual(title, "T")
        self.assertEqual(text, "Head\nOne&two")

    def test_fetch_url_only_reaches_public_addresses(self):
        import mcp_tools as t
        for url in ["http://127.0.0.1/", "http://localhost/", "http://[::1]/", "http://10.1.2.3/",
                    "http://169.254.169.254/latest/meta-data", "http://192.168.1.1/", "http://[::ffff:127.0.0.1]/",
                    "file:///etc/passwd", "ftp://example.com/", "http://user:pw@example.com/",
                    "http://example.com:8080/"]:
            with self.subTest(url=url), self.assertRaises(ValueError):
                asyncio.run(t.check_public_url(url))

    def test_fetch_url_needs_approval_and_others_do_not(self):
        server = mcp_registry.builtin_server()
        self.assertEqual(server.sensitive, frozenset({"fetch_url"}))
        self.assertEqual(set(server.tools), {"date_difference", "date_add", "convert_timezone", "encode_text",
                                             "text_diff", "json_query", "fetch_url"})


if __name__ == "__main__":
    unittest.main()
