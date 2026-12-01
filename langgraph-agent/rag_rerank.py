"""Bounded BM25 reranking of already tenant-filtered RAG candidates."""

import re
import os
import logging
from functools import lru_cache
from pathlib import Path
from rank_bm25 import BM25Okapi

logger = logging.getLogger(__name__)


def tokens(text: str) -> list[str]:
    words = re.findall(r"[a-z]+(?:[-/.][a-z0-9]+)*|\d+(?:\.\d+)*|[\u4e00-\u9fff]+", text.lower())
    result = []
    for word in words:
        if re.fullmatch(r"[\u4e00-\u9fff]+", word):
            result.extend(word[i:i + 2] for i in range(max(1, len(word) - 1)))
        else:
            result.append(word)
    return result


def rerank(question: str, passages: list[str]) -> list[int]:
    if not passages:
        return []
    query = tokens(question[:2000])
    if not query:
        return list(range(len(passages)))
    corpus = [tokens(passage[:1500]) or ["_"] for passage in passages[:30]]
    scores = BM25Okapi(corpus).get_scores(query)
    return sorted(range(len(corpus)), key=lambda index: (-scores[index], index))


@lru_cache(maxsize=1)
def local_cross_encoder():
    from fastembed.rerank.cross_encoder import TextCrossEncoder
    cache_root = Path(os.environ.get("XDG_CACHE_HOME", str(Path(__file__).resolve().parent.parent / ".cache")))
    cache = os.environ.get("RAG_RERANK_CACHE_DIR") or str(cache_root / "fastembed")
    # Model installation is explicit. Never start a network download while handling a chat turn.
    return TextCrossEncoder("BAAI/bge-reranker-v2-m3-int8", cache_dir=cache,
                            threads=4, local_files_only=True)


def rerank_with_mode(question: str, passages: list[str], mode: str = "bm25") -> tuple[list[int], str]:
    if mode == "cross_encoder":
        try:
            scores = list(local_cross_encoder().rerank(question[:2000],
                          [passage[:1500] for passage in passages[:30]], batch_size=8))
            if len(scores) == len(passages):
                return sorted(range(len(scores)), key=lambda i: (-float(scores[i]), i)), "cross_encoder"
        except Exception as exc:
            logger.warning("Cross-encoder unavailable, using BM25: %s", type(exc).__name__)
    return rerank(question, passages), "bm25"
