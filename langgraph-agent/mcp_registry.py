"""Administrator-registered MCP servers exposed to Bots as LangChain tools.

Trust model
- Only servers listed in MCP_SERVERS_FILE (written by the operator, like model-sources.json) are used.
  Users can only pick tools from that catalog for their Bot; they can never supply a command or URL.
- Each server lists the tools it may expose (`tools`); anything else the server advertises is ignored.
- Tools listed in `sensitive` have side effects and need the user's approval through the same
  LangGraph interrupt as workspace writes.
- HTTP servers must be on an internal host allow-list (MCP_ALLOWED_HOSTS, plus loopback) to avoid SSRF.
- Tool results are untrusted data like retrieved documents; they cannot authorise other tools.

File format:
{"servers": [
  {"name": "utils", "transport": "stdio", "command": "python", "args": ["mcp_tools.py"],
   "tools": ["date_difference"]},
  {"name": "tickets", "transport": "streamable_http", "url": "http://mcp-tickets:8000/mcp",
   "tools": ["search_tickets", "create_ticket"], "sensitive": ["create_ticket"], "timeoutSeconds": 20}
]}
The bundled `builtin` server (mcp_tools.py: date, time zone, encoding, diff, JSON and fetch_url) is always
available; code execution is offered by the isolated code-sandbox server (see code-sandbox/).
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urlparse

from langchain_core.tools import StructuredTool, ToolException
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client
from mcp.client.streamable_http import streamablehttp_client
from mcp.types import TextContent

logger = logging.getLogger(__name__)

NAME = re.compile(r"^[a-z][a-z0-9_-]{1,31}$")
TOOL = re.compile(r"^[A-Za-z][A-Za-z0-9_.-]{0,63}$")
TOOL_ID = re.compile(r"^mcp:([a-z][a-z0-9_-]{1,31})/([A-Za-z][A-Za-z0-9_.-]{0,63})$")
MAX_RESULT_CHARS = 12_000
CATALOG_TTL_SECONDS = 300


@dataclass(frozen=True)
class Server:
    name: str
    transport: str
    tools: tuple[str, ...]
    sensitive: frozenset[str] = frozenset()
    command: str = ""
    args: tuple[str, ...] = ()
    url: str = ""
    timeout: float = 15.0


@dataclass
class CatalogEntry:
    id: str
    server: str
    tool: str
    description: str
    input_schema: dict
    sensitive: bool


@dataclass
class _Cache:
    loaded_at: float = 0.0
    signature: tuple = ()
    entries: dict[str, CatalogEntry] = field(default_factory=dict)


_cache = _Cache()
_lock = asyncio.Lock()


# fetch_url reaches the internet, so every call is approved by the user (it could leak data in a URL).
BUILTIN_TOOLS = ("date_difference", "date_add", "convert_timezone", "encode_text", "text_diff", "json_query",
                 "fetch_url")


def builtin_server() -> Server:
    return Server(name="builtin", transport="stdio", command=sys.executable,
                  args=(str(Path(__file__).resolve().with_name("mcp_tools.py")),), tools=BUILTIN_TOOLS,
                  sensitive=frozenset({"fetch_url"}), timeout=20.0)


def _allowed_host(host: str | None) -> bool:
    allowed = {"127.0.0.1", "localhost", "::1"}
    allowed |= {h.strip() for h in os.environ.get("MCP_ALLOWED_HOSTS", "").split(",")
                if re.fullmatch(r"[a-z][a-z0-9-]{0,62}", h.strip())}
    return host in allowed


def parse_servers(raw: dict) -> list[Server]:
    servers = []
    for item in raw.get("servers", []):
        name = item.get("name", "")
        transport = item.get("transport", "")
        tools = item.get("tools", [])
        sensitive = item.get("sensitive", [])
        if (not NAME.match(name) or name == "builtin" or transport not in ("stdio", "streamable_http")
                or not isinstance(tools, list) or not 1 <= len(tools) <= 32
                or not all(isinstance(t, str) and TOOL.match(t) for t in tools)
                or not isinstance(sensitive, list) or not set(sensitive) <= set(tools)):
            raise ValueError(f"Invalid MCP server entry: {name or '?'}")
        timeout = float(item.get("timeoutSeconds", 15))
        if not 1 <= timeout <= 120:
            raise ValueError(f"Invalid MCP timeout for {name}")
        if transport == "stdio":
            command, args = item.get("command", ""), item.get("args", [])
            if not isinstance(command, str) or not command or not isinstance(args, list) \
                    or not all(isinstance(a, str) for a in args):
                raise ValueError(f"Invalid MCP stdio command for {name}")
            servers.append(Server(name, transport, tuple(tools), frozenset(sensitive),
                                  command=command, args=tuple(args), timeout=timeout))
        else:
            url = item.get("url", "")
            parsed = urlparse(url)
            if parsed.scheme not in ("http", "https") or not _allowed_host(parsed.hostname) \
                    or parsed.username or parsed.password or parsed.fragment:
                raise ValueError(f"MCP server {name} must use an allowed internal host")
            servers.append(Server(name, transport, tuple(tools), frozenset(sensitive), url=url, timeout=timeout))
    if len({s.name for s in servers}) != len(servers):
        raise ValueError("Duplicate MCP server names")
    return servers


def configured_servers() -> list[Server]:
    path = os.environ.get("MCP_SERVERS_FILE", "").strip()
    servers = [builtin_server()]
    if path:
        servers += parse_servers(json.loads(Path(path).read_text(encoding="utf-8")))
    return servers


def _signature() -> tuple:
    path = os.environ.get("MCP_SERVERS_FILE", "").strip()
    try:
        return (path, Path(path).stat().st_mtime_ns) if path else ("",)
    except OSError:
        return (path, None)


class _session:
    """Open one MCP client session for a server (stdio subprocess or streamable HTTP)."""

    def __init__(self, server: Server):
        self.server = server

    async def __aenter__(self) -> ClientSession:
        self._stack = []
        if self.server.transport == "stdio":
            # The SDK passes only a minimal default environment to the child process.
            transport = stdio_client(StdioServerParameters(command=self.server.command, args=list(self.server.args)))
        else:
            transport = streamablehttp_client(self.server.url, timeout=self.server.timeout)
        streams = await transport.__aenter__()
        self._stack.append(transport)
        session = ClientSession(streams[0], streams[1])
        await session.__aenter__()
        self._stack.append(session)
        await session.initialize()
        return session

    async def __aexit__(self, *exc):
        for item in reversed(self._stack):
            try:
                await item.__aexit__(*exc)
            except Exception:  # closing a broken transport must not mask the real error
                pass


async def _list_server(server: Server) -> list[CatalogEntry]:
    async with asyncio.timeout(server.timeout):
        async with _session(server) as session:
            listed = await session.list_tools()
    entries = []
    for tool in listed.tools:
        if tool.name not in server.tools:
            continue
        schema = tool.inputSchema if isinstance(tool.inputSchema, dict) else {"type": "object", "properties": {}}
        entries.append(CatalogEntry(id=f"mcp:{server.name}/{tool.name}", server=server.name, tool=tool.name,
                                    description=(tool.description or tool.name)[:1000],
                                    input_schema=schema, sensitive=tool.name in server.sensitive))
    return entries


async def catalog(force: bool = False) -> dict[str, CatalogEntry]:
    """tools/list for every registered server, filtered by its allow-list; cached for five minutes."""
    async with _lock:
        signature = _signature()
        if (not force and _cache.signature == signature
                and time.monotonic() - _cache.loaded_at < CATALOG_TTL_SECONDS and _cache.entries):
            return _cache.entries
        entries: dict[str, CatalogEntry] = {}
        for server in configured_servers():
            try:
                for entry in await _list_server(server):
                    entries[entry.id] = entry
            except Exception as exc:
                logger.warning("MCP server %s unavailable: %s", server.name, type(exc).__name__)
        _cache.entries, _cache.signature, _cache.loaded_at = entries, signature, time.monotonic()
        return entries


def _server(name: str) -> Server:
    for server in configured_servers():
        if server.name == name:
            return server
    raise ToolException("MCP server is no longer registered.")


async def call_tool(tool_id: str, arguments: dict) -> str:
    match = TOOL_ID.match(tool_id)
    if not match:
        raise ToolException("Invalid MCP tool.")
    server = _server(match.group(1))
    if match.group(2) not in server.tools:
        raise ToolException("MCP tool is not allowed.")
    try:
        async with asyncio.timeout(server.timeout):
            async with _session(server) as session:
                result = await session.call_tool(match.group(2), arguments)
    except TimeoutError:
        raise ToolException("MCP tool timed out.") from None
    except ToolException:
        raise
    except Exception as exc:
        logger.warning("MCP call %s failed: %s", tool_id, type(exc).__name__)
        raise ToolException("MCP tool call failed.") from None
    text = "\n".join(part.text for part in result.content if isinstance(part, TextContent))
    if result.isError:
        raise ToolException((text or "MCP tool reported an error.")[:500])
    if not text and result.structuredContent is not None:
        text = json.dumps(result.structuredContent, ensure_ascii=False)
    return text[:MAX_RESULT_CHARS] or "(empty result)"


def model_tool_name(tool_id: str) -> str:
    """OpenAI function names allow [A-Za-z0-9_-]; keep the server prefix so names cannot collide."""
    server, tool = TOOL_ID.match(tool_id).groups()
    return re.sub(r"[^A-Za-z0-9_-]", "_", f"mcp_{server}__{tool}")[:64]


def langchain_tool(entry: CatalogEntry) -> StructuredTool:
    async def run(**kwargs) -> str:
        return await call_tool(entry.id, kwargs)

    schema = dict(entry.input_schema)
    schema.setdefault("type", "object")
    schema.setdefault("properties", {})
    return StructuredTool.from_function(coroutine=run, name=model_tool_name(entry.id),
                                        description=entry.description, args_schema=schema,
                                        metadata={"mcp_id": entry.id, "sensitive": entry.sensitive})


async def tools_for(ids: list[str]) -> list[StructuredTool]:
    if not ids:
        return []
    available = await catalog()
    return [langchain_tool(available[i]) for i in ids if i in available]
