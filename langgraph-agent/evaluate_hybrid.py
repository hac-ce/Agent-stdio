"""Evaluate the production hybrid retrieval pipeline on labelled fixture documents.

Mirrors KnowledgeService.retrieve step by step, using the production Python code for
parsing, chunking, embedding, lexical terms and reranking:

  vector top 20  +  lexical top 20  +  exact identifiers   (one user/Bot scope = all fixture docs)
  -> cross-encoder rerank (BM25 fallback)  -> drop scores below threshold unless identifier match
  -> identifier matches first  -> top 5 passages

Differences from the database path: PostgreSQL ts_rank over a position-less tsvector is
approximated by the number of distinct query terms a chunk contains (ties keep corpus order),
and there is no HTTP timeout. Final answers and citation faithfulness are not scored here.

  python evaluate_hybrid.py                                      # dev set: eval_cases.json + eval_docs
  python evaluate_hybrid.py --cases eval_cases_test.json --docs eval_docs eval_docs_test   # held-out
"""

import argparse
import asyncio
import json
import re
import time
from pathlib import Path

from app import embed_texts, extract_document, local_embedder, LOCAL_EMBEDDING_MODEL
from rag_lexical import lexical_terms, query_terms
from rag_pipeline import chunk_document
from rag_rerank import rerank_with_mode

ROOT = Path(__file__).resolve().parent
VECTOR_K, LEXICAL_K, RERANK_K, FINAL_K = 20, 20, 40, 5
ID = re.compile(r"(?i)(?<![a-z0-9.])(?:[a-z]{1,12}[/\-][a-z0-9]+(?:[/\-.][a-z0-9]+)*|[0-9]+(?:\.[0-9]+)+)(?![a-z0-9.])")


def identifiers(text):
    return [m.group().lower() for m in ID.finditer(text)][:5]


def has_identifier(text, identifier):
    return re.search(r"(?i)(?<![a-z0-9.])" + re.escape(identifier) + r"(?![a-z0-9.])", text) is not None


def retrieve(question, qvec, passages, vectors, lexicon, mode, threshold):
    scores = [sum(a * b for a, b in zip(qvec, v)) for v in vectors]
    vector_hits = sorted(range(len(passages)), key=lambda i: -scores[i])[:VECTOR_K]
    terms = set(query_terms(question))
    overlap = [len(terms & lexicon[i]) for i in range(len(passages))]
    lexical_hits = [i for i in sorted(range(len(passages)), key=lambda i: -overlap[i]) if overlap[i] > 0][:LEXICAL_K]
    ids = identifiers(question)
    id_hits = [i for i, text in enumerate(passages) if any(has_identifier(text, x) for x in ids)][:50]
    union = list(dict.fromkeys(vector_hits + lexical_hits + id_hits))[:RERANK_K]
    order, method, rerank_scores = rerank_with_mode(question, [passages[i][:1500] for i in union], mode)
    if method == "cross_encoder":
        ranked = [union[j] for j in order
                  if rerank_scores[j] >= threshold or any(has_identifier(passages[union[j]], x) for x in ids)]
    else:
        rank = {j: r for r, j in enumerate(order)}
        ranked = [union[j] for j in sorted(range(len(union)), key=lambda j: j + 0.25 * rank[j])]
    ranked.sort(key=lambda i: -sum(has_identifier(passages[i], x) for x in ids))
    return ranked, union, method


async def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--cases", default="eval_cases.json")
    parser.add_argument("--docs", nargs="+", default=["eval_docs"])
    parser.add_argument("--mode", choices=["cross_encoder", "bm25"], default="cross_encoder")
    parser.add_argument("--threshold", type=float, default=-3.0)
    parser.add_argument("--detail", action="store_true")
    args = parser.parse_args()
    cases = json.loads((ROOT / args.cases).read_text(encoding="utf-8"))
    tokenizer = local_embedder().model.tokenizer.__class__.from_str(local_embedder().model.tokenizer.to_str())
    tokenizer.no_truncation()
    paths = sorted(p for d in args.docs for p in (ROOT / d).glob("*.md"))
    chunks = [(p.name, piece) for p in paths
              for piece in chunk_document(p.name, extract_document(p.name, p.read_bytes()), tokenizer)]
    passages = [text for _, text in chunks]
    answerable = cases["answerable"]
    gold = [{i for i, (name, text) in enumerate(chunks) if name == c["document"] and c["evidence"] in text}
            for c in answerable]
    lost = [c["question"] for c, g in zip(answerable, gold) if not g]
    if lost:
        raise AssertionError(f"Gold evidence lost during chunking: {lost}")
    started = time.monotonic()
    model, vectors = await embed_texts(passages)
    index_seconds = time.monotonic() - started
    lexicon = [set(lexical_terms(text)) for text in passages]
    questions = [c["question"] for c in answerable] + cases["unanswerable"]
    results, candidates, methods, latency = [], [], set(), []
    for question in questions:
        t0 = time.monotonic()
        _, (qvec,) = await embed_texts([question])
        ranked, union, method = retrieve(question, qvec, passages, vectors, lexicon, args.mode, args.threshold)
        latency.append(time.monotonic() - t0)
        results.append(ranked); candidates.append(union); methods.add(method)
    n = len(answerable)
    hit = lambda k: sum(any(i in g for i in r[:k]) for r, g in zip(results[:n], gold))
    mrr = sum(next((1 / (p + 1) for p, i in enumerate(r) if i in g), 0) for r, g in zip(results[:n], gold)) / n
    coverage = sum(any(i in g for i in u) for u, g in zip(candidates[:n], gold))
    rejected = sum(not r for r in results[n:])
    dropped = sum(not r for r in results[:n])
    latency.sort()
    print(f"docs={len(paths)} chunks={len(passages)} model={model} method={'/'.join(sorted(methods))} "
          f"threshold={args.threshold} index_seconds={index_seconds:.1f}")
    print(f"answerable={n}  top1={hit(1)}/{n}  top3={hit(3)}/{n}  top5={hit(5)}/{n}  MRR={mrr:.3f}  "
          f"candidate_coverage={coverage}/{n}  answerable_with_no_passage={dropped}/{n}")
    print(f"unanswerable={len(cases['unanswerable'])}  returned_no_passage={rejected}/{len(cases['unanswerable'])}")
    print(f"latency_per_query_seconds p50={latency[len(latency)//2]:.2f} p95={latency[int(len(latency)*0.95)-1]:.2f} "
          f"(local CPU embedding + rerank)")
    for kind in sorted({c["kind"] for c in answerable}):
        idx = [i for i, c in enumerate(answerable) if c["kind"] == kind]
        print(f"  kind={kind:15s} n={len(idx):2d} top1={sum(any(x in gold[i] for x in results[i][:1]) for i in idx)} "
              f"top5={sum(any(x in gold[i] for x in results[i][:5]) for i in idx)}")
    if args.detail:
        for i, c in enumerate(answerable):
            pos = next((p + 1 for p, x in enumerate(results[i]) if x in gold[i]), None)
            print(f"  {i+1:02d} rank={pos} {c['kind']:12s} {c['question']}")
    print("Scores evidence retrieval only; final answer correctness is measured separately.")


if __name__ == "__main__":
    asyncio.run(main())
