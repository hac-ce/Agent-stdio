"""Tools served by the bundled `builtin` MCP subprocess.

All tools are stateless. `fetch_url` is the only one that leaves the process: it is marked sensitive
in mcp_registry (the user approves every call), only reaches public addresses (checked before the
request, on every redirect, and against the address actually connected to), and returns text only.
Code execution lives in a separate, isolated container (code-sandbox/), never in this process.
"""

import asyncio
import base64
import difflib
import hashlib
import ipaddress
import json
import re
import socket
import sys
from datetime import date, datetime, timedelta
from html.parser import HTMLParser
from pathlib import Path
from typing import Literal
from urllib.parse import quote, unquote, urljoin, urlparse
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import httpx
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client
from mcp.server.fastmcp import FastMCP
from mcp.types import TextContent


server = FastMCP("agent-stdio utilities")

MAX_INPUT_CHARS = 100_000
MAX_OUTPUT_CHARS = 12_000
FETCH_MAX_BYTES = 2_000_000
FETCH_MAX_REDIRECTS = 5
FETCH_TIMEOUT = 10.0
WEEKDAYS = ["Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday"]


def _limit(text: str, name: str = "input") -> str:
    if len(text) > MAX_INPUT_CHARS:
        raise ValueError(f"The {name} is longer than {MAX_INPUT_CHARS} characters.")
    return text


def _cap(text: str) -> str:
    return text if len(text) <= MAX_OUTPUT_CHARS else text[:MAX_OUTPUT_CHARS] + "\n...[truncated]"


# --- dates and time -------------------------------------------------------------------------------

@server.tool()
def date_difference(start_date: str, end_date: str) -> str:
    """Find the number of calendar days between two ISO dates (YYYY-MM-DD)."""
    try:
        days = (date.fromisoformat(end_date) - date.fromisoformat(start_date)).days
    except ValueError:
        raise ValueError("Dates must use the ISO format YYYY-MM-DD.") from None
    order = "after" if days > 0 else "before" if days < 0 else "the same day as"
    return f"{abs(days)} calendar days; {end_date} is {order} {start_date}."


@server.tool()
def date_add(start_date: str, days: int) -> str:
    """Add (or with a negative number, subtract) calendar days to an ISO date (YYYY-MM-DD) and give the weekday."""
    if abs(days) > 1_000_000:
        raise ValueError("days must be between -1000000 and 1000000.")
    try:
        result = date.fromisoformat(start_date) + timedelta(days=days)
    except (ValueError, OverflowError):
        raise ValueError("start_date must be YYYY-MM-DD and the result must stay within years 1-9999.") from None
    return f"{result.isoformat()} ({WEEKDAYS[result.weekday()]})"


def _zone(name: str) -> ZoneInfo:
    try:
        return ZoneInfo(name)
    except (ZoneInfoNotFoundError, ValueError):
        raise ValueError(f"Unknown IANA time zone: {name!r} (examples: Asia/Shanghai, America/New_York, UTC).") from None


@server.tool()
def convert_timezone(time: str, from_timezone: str, to_timezone: str) -> str:
    """Convert a local date-time (ISO, e.g. 2026-12-14 09:30) from one IANA time zone to another."""
    source, target = _zone(from_timezone), _zone(to_timezone)
    try:
        moment = datetime.fromisoformat(time.strip())
    except ValueError:
        raise ValueError("time must be ISO format, for example 2026-12-14 09:30.") from None
    moment = moment.replace(tzinfo=source) if moment.tzinfo is None else moment
    converted = moment.astimezone(target)
    return (f"{converted.strftime('%Y-%m-%d %H:%M:%S')} {to_timezone} (UTC{converted.strftime('%z')}, "
            f"{WEEKDAYS[converted.weekday()]}); source {moment.strftime('%Y-%m-%d %H:%M:%S')} {from_timezone}")


# --- text utilities -------------------------------------------------------------------------------

@server.tool()
def encode_text(text: str, operation: Literal["base64_encode", "base64_decode", "url_encode", "url_decode",
                                              "sha256", "md5", "hex_encode", "hex_decode"]) -> str:
    """Encode, decode or hash UTF-8 text (Base64, URL percent-encoding, hex, SHA-256, MD5)."""
    data = _limit(text)
    try:
        if operation == "base64_encode":
            return base64.b64encode(data.encode()).decode()
        if operation == "base64_decode":
            return base64.b64decode(data.strip(), validate=True).decode("utf-8")
        if operation == "url_encode":
            return quote(data, safe="")
        if operation == "url_decode":
            return unquote(data)
        if operation == "sha256":
            return hashlib.sha256(data.encode()).hexdigest()
        if operation == "md5":
            return hashlib.md5(data.encode()).hexdigest()
        if operation == "hex_encode":
            return data.encode().hex()
        return bytes.fromhex(data.strip()).decode("utf-8")
    except (ValueError, UnicodeDecodeError):
        raise ValueError(f"The text is not valid input for {operation}.") from None


@server.tool()
def text_diff(old_text: str, new_text: str, context_lines: int = 3) -> str:
    """Compare two texts line by line and return a unified diff plus a similarity ratio."""
    old, new = _limit(old_text, "old_text"), _limit(new_text, "new_text")
    diff = "\n".join(difflib.unified_diff(old.splitlines(), new.splitlines(), "old", "new",
                                          n=max(0, min(context_lines, 10)), lineterm=""))
    ratio = difflib.SequenceMatcher(None, old, new, autojunk=False).quick_ratio() if old or new else 1.0
    return _cap(f"similarity {ratio:.2f}\n" + (diff or "(no differences)"))


_PATH_PART = re.compile(r"([^.\[\]]+)|\[(-?\d+)\]")


@server.tool()
def json_query(json_text: str, path: str = "") -> str:
    """Validate and pretty-print JSON, optionally extracting a value by path such as data.items[0].name."""
    try:
        value = json.loads(_limit(json_text, "json_text"))
    except json.JSONDecodeError as exc:
        raise ValueError(f"Invalid JSON at line {exc.lineno}, column {exc.colno}: {exc.msg}.") from None
    for match in _PATH_PART.finditer(path.strip()):
        key, index = match.groups()
        try:
            value = value[int(index)] if index is not None else value[key]
        except (KeyError, IndexError, TypeError):
            raise ValueError(f"Path {path!r} does not exist in the JSON (failed at {match.group(0)!r}).") from None
    return _cap(json.dumps(value, ensure_ascii=False, indent=2))


# --- fetch_url ------------------------------------------------------------------------------------

class _TextExtractor(HTMLParser):
    SKIP = {"script", "style", "noscript", "svg", "template", "head"}
    BLOCK = {"p", "div", "br", "li", "tr", "h1", "h2", "h3", "h4", "h5", "h6", "section", "article", "pre", "table"}

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.parts: list[str] = []
        self.title = ""
        self._skip = 0
        self._in_title = False

    def handle_starttag(self, tag, attrs):
        if tag == "title":
            self._in_title = True
        elif tag in self.SKIP:
            self._skip += 1
        elif tag in self.BLOCK:
            self.parts.append("\n")

    def handle_endtag(self, tag):
        if tag == "title":
            self._in_title = False
        elif tag in self.SKIP and self._skip:
            self._skip -= 1
        elif tag in self.BLOCK:
            self.parts.append("\n")

    def handle_data(self, data):
        if self._in_title:
            self.title += data
        elif not self._skip:
            self.parts.append(data)


def html_to_text(html: str) -> tuple[str, str]:
    parser = _TextExtractor()
    parser.feed(html)
    text = re.sub(r"[ \t\r\f\v]+", " ", "".join(parser.parts))
    text = re.sub(r"\s*\n\s*", "\n", text)
    return parser.title.strip(), re.sub(r"\n{3,}", "\n\n", text).strip()


def _public(address: str) -> bool:
    ip = ipaddress.ip_address(address.split("%", 1)[0])
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped:
        ip = ip.ipv4_mapped
    return ip.is_global and not ip.is_multicast


async def check_public_url(url: str) -> None:
    """Reject anything except http(s) on default ports whose host resolves only to public addresses."""
    parsed = urlparse(url)
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        raise ValueError("Only http and https URLs can be fetched.")
    if parsed.username or parsed.password:
        raise ValueError("URLs with credentials are not allowed.")
    if parsed.port not in (None, 80, 443):
        raise ValueError("Only the default ports 80 and 443 are allowed.")
    try:
        infos = await asyncio.get_running_loop().getaddrinfo(parsed.hostname, parsed.port or 443,
                                                             type=socket.SOCK_STREAM)
    except socket.gaierror:
        raise ValueError(f"Cannot resolve host {parsed.hostname}.") from None
    if not infos or not all(_public(info[4][0]) for info in infos):
        raise ValueError("The URL points to a private, loopback or reserved address and was blocked.")


@server.tool()
async def fetch_url(url: str, start_index: int = 0, max_chars: int = 6000) -> str:
    """Download a public web page or text/JSON document and return its readable text.
    Long pages are paginated: call again with start_index to continue."""
    start_index, max_chars = max(0, start_index), max(500, min(max_chars, 10_000))
    current = url.strip()
    async with httpx.AsyncClient(follow_redirects=False, timeout=FETCH_TIMEOUT, trust_env=False,
                                 headers={"User-Agent": "agent-stdio-fetch/1.0"}) as client:
        for _ in range(FETCH_MAX_REDIRECTS + 1):
            await check_public_url(current)
            async with client.stream("GET", current) as response:
                stream = response.extensions.get("network_stream")
                peer = stream.get_extra_info("server_addr") if stream is not None else None
                if peer and not _public(peer[0]):  # DNS changed between the check and the connection
                    raise ValueError("The URL points to a private, loopback or reserved address and was blocked.")
                if response.is_redirect and "location" in response.headers:
                    current = urljoin(current, response.headers["location"])
                    continue
                if response.status_code >= 400:
                    raise ValueError(f"HTTP {response.status_code} from {current}.")
                kind = response.headers.get("content-type", "").split(";")[0].strip().lower()
                if not (kind.startswith("text/") or kind in ("application/json", "application/xml",
                                                              "application/xhtml+xml", "")):
                    raise ValueError(f"Unsupported content type {kind}; only text, HTML and JSON are returned.")
                body = bytearray()
                async for chunk in response.aiter_bytes():
                    body += chunk
                    if len(body) > FETCH_MAX_BYTES:
                        break
                text = bytes(body[:FETCH_MAX_BYTES]).decode(response.encoding or "utf-8", errors="replace")
                break
        else:
            raise ValueError("Too many redirects.")
    title = ""
    if "html" in kind or text.lstrip()[:15].lower().startswith(("<!doctype html", "<html")):
        title, text = html_to_text(text)
    page = text[start_index:start_index + max_chars]
    end = start_index + len(page)
    more = f"; call again with start_index={end} for more" if end < len(text) else ""
    header = f"URL: {current}\n" + (f"Title: {title}\n" if title else "")
    return f"{header}[characters {start_index}-{end} of {len(text)}{more}]\n\n{page}"


async def call_date_difference(start_date: str, end_date: str) -> str:
    # Pass only the SDK's default environment to the fixed, bundled tool process.
    parameters = StdioServerParameters(command=sys.executable, args=[str(Path(__file__).resolve())])
    async with asyncio.timeout(10), stdio_client(parameters) as (read, write), ClientSession(read, write) as session:
        await session.initialize()
        catalog = await session.list_tools()
        if not any(tool.name == "date_difference" for tool in catalog.tools):
            raise ValueError("The MCP server did not advertise the date tool.")
        result = await session.call_tool("date_difference", {"start_date": start_date, "end_date": end_date})
        if result.isError or len(result.content) != 1 or not isinstance(result.content[0], TextContent):
            raise ValueError("Invalid dates or MCP tool response.")
        return result.content[0].text


if __name__ == "__main__":
    server.run(transport="stdio")
