"""Loopback-only LangGraph turn executor for the standalone Spring Bot."""

import hmac
import base64
import binascii
import io
import json
import os
import re
import zipfile
import asyncio
from functools import lru_cache
from datetime import datetime
from decimal import Decimal
from typing import Literal
from urllib.parse import urlparse
import logging
import math
import httpx
from pypdf import PdfReader
from docx import Document

from fastapi import FastAPI, Header, HTTPException
from fastapi.responses import StreamingResponse
from langchain_core.messages import AIMessage, HumanMessage, SystemMessage
from langchain_core.tools import tool
from langchain_openai import ChatOpenAI
from langgraph.graph import END, START, MessagesState, StateGraph
from langgraph.prebuilt import ToolNode, tools_condition
from pydantic import BaseModel, Field
from rag_pipeline import chunk_document

app = FastAPI()


class Gateway(BaseModel):
    baseUrl: str
    apiKey: str


class HistoryMessage(BaseModel):
    role: Literal["user", "assistant"]
    content: str = Field(min_length=1, max_length=100000)


class SpringTurn(BaseModel):
    botId: str = Field(min_length=1, max_length=128)
    conversationId: str = Field(min_length=1, max_length=256)
    model: str = Field(min_length=1, max_length=256)
    system: str = Field(max_length=40000)
    messages: list[HistoryMessage] = Field(min_length=1, max_length=20)
    tools: list[Literal["current_time", "calculate"]] = Field(default_factory=list, max_length=2)
    gateway: Gateway


class DocumentInput(BaseModel):
    name: str = Field(min_length=1, max_length=180)
    contentBase64: str = Field(min_length=1, max_length=17_000_000)


class EmbedInput(BaseModel):
    text: str = Field(min_length=1, max_length=2000)


def extract_document(name: str, data: bytes) -> str:
    suffix = name.rsplit(".", 1)[-1].lower()
    if suffix in {"txt", "md", "csv", "json"}:
        try:
            text = data.decode("utf-8-sig")
        except UnicodeDecodeError:
            raise HTTPException(400, "Text document must be UTF-8") from None
    elif suffix == "pdf":
        reader = PdfReader(io.BytesIO(data), strict=True)
        if len(reader.pages) > 200:
            raise HTTPException(413, "PDF has too many pages")
        text = "\n\n".join(page.extract_text() or "" for page in reader.pages)
    elif suffix == "docx":
        with zipfile.ZipFile(io.BytesIO(data)) as archive:
            if sum(item.file_size for item in archive.infolist()) > 20 * 1024 * 1024:
                raise HTTPException(413, "DOCX expanded content is too large")
        doc = Document(io.BytesIO(data))
        text = "\n".join(item.text for item in doc.paragraphs)
    else:
        raise HTTPException(400, "Supported formats: txt, md, csv, json, pdf, docx")
    if not text.strip() or len(text) > 80_000:
        raise HTTPException(400, "Document is empty or exceeds 80,000 characters")
    return text


LOCAL_EMBEDDING_MODEL = "sentence-transformers/paraphrase-multilingual-MiniLM-L12-v2"


@lru_cache(maxsize=1)
def local_embedder():
    from fastembed import TextEmbedding
    return TextEmbedding(model_name=LOCAL_EMBEDDING_MODEL)


def embed_local(texts: list[str]) -> list[list[float]]:
    normalized = []
    for vector in local_embedder().embed(texts, batch_size=16):
        values = vector.astype(float).tolist()
        norm = math.sqrt(sum(value * value for value in values))
        if not norm or not math.isfinite(norm):
            raise ValueError("Invalid local embedding vector")
        normalized.append([value / norm for value in values])
    return normalized


async def embed_texts(texts: list[str]) -> tuple[str, list[list[float]]]:
    base = os.environ.get("RAG_EMBEDDING_BASE_URL", "").rstrip("/")
    if not base:
        try:
            vectors = await asyncio.to_thread(embed_local, texts)
        except Exception as exc:
            logger.warning("Local embedding failed: %s", type(exc).__name__)
            raise HTTPException(503, "Local embedding model unavailable") from None
        if len(vectors) != len(texts) or any(len(vector) != 384 for vector in vectors):
            raise HTTPException(503, "Local embedding dimensions mismatch")
        return LOCAL_EMBEDDING_MODEL, vectors
    model = os.environ.get("RAG_EMBEDDING_MODEL", "")
    url = urlparse(base)
    if (not model or url.scheme not in {"https", "http"} or not url.hostname
            or url.username or url.password or url.query or url.fragment
            or (url.scheme == "http" and url.hostname not in {"127.0.0.1", "localhost", "::1"})
            or url.path != "/v1"):
        raise HTTPException(503, "Embedding service is not configured")
    headers = {}
    if os.environ.get("RAG_EMBEDDING_API_KEY"):
        headers["Authorization"] = "Bearer " + os.environ["RAG_EMBEDDING_API_KEY"]
    vectors = []
    async with httpx.AsyncClient(timeout=60, follow_redirects=False) as client:
        for offset in range(0, len(texts), 16):
            response = await client.post(base + "/embeddings", json={"model": model, "input": texts[offset:offset + 16]}, headers=headers)
            if response.status_code != 200:
                raise HTTPException(502, "Embedding service failed")
            rows = response.json().get("data", [])
            if len(rows) != len(texts[offset:offset + 16]):
                raise HTTPException(502, "Embedding count mismatch")
            rows = sorted(rows, key=lambda row: row["index"])
            for index, row in enumerate(rows):
                values = row.get("embedding")
                if (row.get("index") != index or not isinstance(values, list)
                        or not 1 <= len(values) <= 4096
                        or any(not isinstance(x, (int, float)) or not (-1e20 < x < 1e20) for x in values)):
                    raise HTTPException(502, "Invalid embedding vector")
                norm = sum(float(x) ** 2 for x in values) ** .5
                if norm == 0:
                    raise HTTPException(502, "Zero embedding vector")
                vectors.append([float(x) / norm for x in values])
    if len({len(vector) for vector in vectors}) != 1:
        raise HTTPException(502, "Embedding dimensions mismatch")
    return model, vectors


@app.post("/internal/rag/prepare")
async def prepare_document(input: DocumentInput, authorization: str | None = Header(default=None)):
    authorize(authorization)
    if not re.fullmatch(r"[^/\\\x00-\x1f\x7f]{1,180}\.(txt|md|csv|json|pdf|docx)", input.name, re.I):
        raise HTTPException(400, "Invalid document name")
    try:
        data = base64.b64decode(input.contentBase64, validate=True)
    except (ValueError, binascii.Error):
        raise HTTPException(400, "Invalid document bytes") from None
    if not 0 < len(data) <= 12 * 1024 * 1024:
        raise HTTPException(413, "Document must be 1 byte to 12 MB")
    try:
        content = extract_document(input.name, data)
    except HTTPException:
        raise
    except Exception:
        raise HTTPException(400, "Document could not be parsed") from None
    try:
        if os.environ.get("RAG_EMBEDDING_BASE_URL"):
            chunks = await asyncio.to_thread(chunk_document, input.name, content)
        else:
            def local_chunks():
                tokenizer = local_embedder().model.tokenizer.__class__.from_str(
                    local_embedder().model.tokenizer.to_str())
                tokenizer.no_truncation()
                return chunk_document(input.name, content, tokenizer)
            chunks = await asyncio.to_thread(local_chunks)
    except Exception as exc:
        logger.warning("Document chunking failed: %s", type(exc).__name__)
        raise HTTPException(503, "Document chunking unavailable") from None
    if not chunks:
        raise HTTPException(400, "Document has no searchable text")
    if len(chunks) > 120:
        raise HTTPException(413, "Document contains too many chunks")
    model, vectors = await embed_texts(chunks)
    return {"model": model, "chunks": [{"text": text, "embedding": vector} for text, vector in zip(chunks, vectors)]}


@app.post("/internal/rag/embed")
async def embed_query(input: EmbedInput, authorization: str | None = Header(default=None)):
    authorize(authorization)
    model, vectors = await embed_texts([input.text])
    return {"model": model, "embedding": vectors[0]}


@tool
def current_time() -> str:
    """Return the current local date, time, and UTC offset when the user asks for it."""
    return datetime.now().astimezone().isoformat(timespec="seconds")


@tool
def calculate(left: str, operator: Literal["+", "-", "*", "/"], right: str) -> str:
    """Calculate arithmetic exactly with decimal numbers."""
    a, b = Decimal(left), Decimal(right)
    if operator == "+":
        return str(a + b)
    if operator == "-":
        return str(a - b)
    if operator == "*":
        return str(a * b)
    return str(a / b)


TOOLS = [current_time, calculate]
TOOL_BY_NAME = {item.name: item for item in TOOLS}
logger = logging.getLogger(__name__)


def validate_gateway(gateway: Gateway) -> None:
    url = urlparse(gateway.baseUrl)
    internal_host = os.environ.get("AGENT_GATEWAY_HOST", "")
    allowed_hosts = {"127.0.0.1", "localhost", "::1"}
    if re.fullmatch(r"[a-z][a-z0-9-]{1,62}", internal_host):
        allowed_hosts.add(internal_host)
    try:
        port = url.port
    except ValueError:
        port = None
    if (url.scheme != "http" or url.hostname not in allowed_hosts
            or not port or url.path != "/v1" or url.query or url.fragment
            or url.username or not gateway.apiKey):
        raise HTTPException(400, "Gateway must be an allowed internal /v1 endpoint")


def graph_for(turn: SpringTurn):
    model = ChatOpenAI(model=turn.model, base_url=turn.gateway.baseUrl,
                       api_key=turn.gateway.apiKey, streaming=True, timeout=120)
    tools = [TOOL_BY_NAME[name] for name in turn.tools]
    executor = model.bind_tools(tools) if tools else model

    async def agent(state: MessagesState):
        return {"messages": [await executor.ainvoke(state["messages"])]}

    builder = StateGraph(MessagesState)
    builder.add_node("agent", agent)
    builder.add_edge(START, "agent")
    if tools:
        builder.add_node("tools", ToolNode(tools, handle_tool_errors=True))
        builder.add_conditional_edges("agent", tools_condition, {"tools": "tools", END: END})
        builder.add_edge("tools", "agent")
    else:
        builder.add_edge("agent", END)
    return builder.compile()


def event(kind: str, **fields: object) -> str:
    return json.dumps({"type": kind, **fields}, ensure_ascii=False) + "\n"


@app.get("/healthz")
def healthz():
    return {"ok": True}


def authorize(authorization: str | None) -> None:
    secret = os.environ.get("AGENT_SERVICE_TOKEN", "")
    if not secret or not hmac.compare_digest(authorization or "", f"Bearer {secret}"):
        raise HTTPException(401, "Unauthorized")


def stream_graph(turn: SpringTurn, messages: list[SystemMessage | HumanMessage | AIMessage]):
    validate_gateway(turn.gateway)
    graph = graph_for(turn)

    async def run():
        final = ""
        try:
            async for mode, payload in graph.astream({"messages": messages},
                                                     stream_mode=["messages", "updates"],
                                                     config={"recursion_limit": 12}):
                if mode == "messages":
                    chunk, metadata = payload
                    if metadata.get("langgraph_node") == "agent" and isinstance(chunk.content, str) and chunk.content:
                        yield event("text", delta=chunk.content)
                elif "agent" in payload:
                    answer = payload["agent"]["messages"][-1]
                    if isinstance(answer, AIMessage) and answer.tool_calls:
                        yield event("reset")
                    elif isinstance(answer, AIMessage):
                        final = answer.content if isinstance(answer.content, str) else ""
                elif "tools" in payload:
                    for result in payload["tools"]["messages"]:
                        yield event("tool", name=result.name, ok=result.status != "error")
            yield event("done", text=final)
        except Exception as exc:
            logger.warning("LangGraph turn failed: %s", type(exc).__name__)
            # Credentials and model provider responses must stay in server logs, not in the browser stream.
            yield event("error", message="LangGraph turn failed")

    return StreamingResponse(run(), media_type="application/x-ndjson", headers={"Cache-Control": "no-store"})


@app.post("/spring/turns")
async def spring_turns(turn: SpringTurn, authorization: str | None = Header(default=None)):
    authorize(authorization)
    if len(set(turn.tools)) != len(turn.tools):
        raise HTTPException(400, "Duplicate tools are unsupported")
    if turn.messages[-1].role != "user":
        raise HTTPException(400, "Last message must be from the user")
    messages: list[SystemMessage | HumanMessage | AIMessage] = [SystemMessage(content=turn.system)]
    for item in turn.messages:
        messages.append(HumanMessage(content=item.content) if item.role == "user"
                        else AIMessage(content=item.content))
    return stream_graph(turn, messages)
