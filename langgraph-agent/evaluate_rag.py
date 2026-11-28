"""Evaluate real repository documents with the local model and production chunker.

This tests retrieval and passage-to-source mapping, not answer generation.
"""

import asyncio
import os
from pathlib import Path

from app import embed_texts, extract_document, local_embedder
from rag_pipeline import chunk_document


ROOT = Path(__file__).resolve().parent
DOCUMENTS = [
    ROOT / "eval_docs/bot-readme.md",
    ROOT / "eval_docs/gateway-readme.md",
    ROOT / "eval_docs/nginx-readme.md",
]

# The passage must contain this literal fact. A match on document name alone is insufficient.
QUESTIONS = [
    ("原项目 Bot 的单文件大小和切块数量限制是什么？", "bot-readme.md", "12 MB and 120 chunks"),
    ("What does the Bot side panel call the place for importing documents?", "bot-readme.md", "History and memory"),
    ("What is the gateway's default global request rate?", "gateway-readme.md", "20 QPS / 20"),
    ("网关出现可重试错误后会怎样？", "gateway-readme.md", "Existing retry machinery"),
    ("Nginx 对 Bot 路径设置了多少连接上限？", "nginx-readme.md", "512 connection cap"),
    ("Nginx 代理的 Web 登录需要保留什么协议升级？", "nginx-readme.md", "WebSocket upgrade"),
]

NO_ANSWER = [
    "这个项目的年度预算是多少？",
    "What is the CEO's phone number?",
    "Nginx 的 TLS 证书什么时候过期？",
    "Bot 的每月收费是多少？",
    "网关管理员的邮箱地址是什么？",
    "Does the gateway support Gemini image generation?",
    "What is the project's exact launch date?",
    "Which city hosts the primary database?",
    "Bot 支持多少种语言？",
    "网关默认的 Docker 镜像标签是什么？",
]


async def main():
    if os.environ.get("RAG_EMBEDDING_BASE_URL"):
        raise SystemExit("Unset RAG_EMBEDDING_BASE_URL to evaluate the local model")
    passages = []
    tokenizer = local_embedder().model.tokenizer.__class__.from_str(
        local_embedder().model.tokenizer.to_str())
    tokenizer.no_truncation()
    for path in DOCUMENTS:
        body = extract_document(path.name, path.read_bytes())
        for ordinal, text in enumerate(chunk_document(path.name, body, tokenizer), 1):
            passages.append((path.relative_to(ROOT).as_posix(), ordinal, text))
    model, vectors = await embed_texts([text for _, _, text in passages])
    _, queries = await embed_texts([q for q, _, _ in QUESTIONS] + NO_ANSWER)
    counts = {1: 0, 3: 0, 5: 0}
    citation_ok = 0
    for (question, expected, phrase), query in zip(QUESTIONS, queries):
        ranked = sorted(enumerate(vectors), key=lambda pair: sum(a * b for a, b in zip(query, pair[1])), reverse=True)
        hits = [(passages[index], sum(a * b for a, b in zip(query, vector))) for index, vector in ranked]
        for k in counts:
            counts[k] += any(name.endswith(expected) and phrase in text
                             for (name, _, text), _ in hits[:k])
        gold_rank = next((i for i, ((name, _, text), _) in enumerate(hits, 1)
                          if name.endswith(expected) and phrase in text), None)
        (name, ordinal, text), score = hits[0]
        citation_ok += name.endswith(expected) and phrase in text and ordinal > 0
        gold_ordinal = hits[gold_rank - 1][0][1] if gold_rank else None
        print(f"{question} | top={name}#{ordinal} score={score:.3f}"
              f" | gold_rank={gold_rank} gold_ordinal={gold_ordinal} | expected={expected}")
    for question, query in zip(NO_ANSWER, queries[len(QUESTIONS):]):
        ranked = sorted(((sum(a * b for a, b in zip(query, vector)), name)
                         for (name, _, _), vector in zip(passages, vectors)), reverse=True)
        print(f"NO_ANSWER {question} | top={ranked[0][1]} score={ranked[0][0]:.3f}"
              f" | passes_current_0.28_threshold={ranked[0][0] >= 0.28}"
              f" | passes_0.5_threshold={ranked[0][0] >= 0.5}")
    print(f"model={model} dimensions={len(vectors[0])} passages={len(passages)}")
    print(" ".join(f"EvidenceRecall@{k}={count}/{len(QUESTIONS)}" for k, count in counts.items()))
    print(f"top1 citation passage contains gold fact={citation_ok}/{len(QUESTIONS)}")
    if counts[3] != len(QUESTIONS):
        raise AssertionError("Evidence recall regressed on the fixed document set")


if __name__ == "__main__":
    asyncio.run(main())
