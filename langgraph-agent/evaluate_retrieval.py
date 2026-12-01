"""Compare retrieval stages on labelled fixture documents; no model answers are scored."""

import asyncio
import argparse
import json
import re
import time
from pathlib import Path

from app import embed_texts, extract_document, local_embedder
from rag_pipeline import chunk_document
from rag_rerank import rerank, tokens
from rank_bm25 import BM25Okapi


ROOT = Path(__file__).resolve().parent
CASES = json.loads((ROOT / "eval_cases.json").read_text(encoding="utf-8"))
DOCUMENTS = sorted((ROOT / "eval_docs").glob("*.md"))


def identifiers(text):
    return re.findall(r"(?<![\w.])(?:\d+(?:\.\d+)+|[A-Za-z]+-\d+)(?![\w.])", text)


def has_identifier(text, identifier):
    return re.search(r"(?<![\w.])" + re.escape(identifier) + r"(?![\w.])", text, re.I) is not None


def metrics(ranks, gold):
    return {f"recall@{k}": sum(any(i in gold[j] for i in order[:k]) for j, order in enumerate(ranks))
            for k in (1, 3, 5, 15)}


async def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--chunk-tokens", type=int, default=120)
    parser.add_argument("--cross-encoder", action="store_true",
                        help="Download and evaluate FastEmbed multilingual INT8 reranker; can take minutes on CPU")
    parser.add_argument("--candidate-k", type=int, default=15,
                        help="Candidate count per vector/lexical branch in offline fusion")
    args = parser.parse_args()
    if not 60 <= args.chunk_tokens <= 400:
        parser.error("--chunk-tokens must be between 60 and 400")
    if not 1 <= args.candidate_k <= 30:
        parser.error("--candidate-k must be between 1 and 30")
    tokenizer = local_embedder().model.tokenizer.__class__.from_str(local_embedder().model.tokenizer.to_str())
    tokenizer.no_truncation()
    passages = [(path.name, piece) for path in DOCUMENTS
                for piece in chunk_document(path.name, extract_document(path.name, path.read_bytes()), tokenizer,
                                            token_chunk_size=args.chunk_tokens)]
    questions = [case["question"] for case in CASES["answerable"]]
    started = time.monotonic()
    model, vectors = await embed_texts([text for _, text in passages])
    _, queries = await embed_texts(questions + CASES["unanswerable"])
    embed_seconds = time.monotonic() - started
    corpus = [tokens(text) or ["_"] for _, text in passages]
    bm25 = BM25Okapi(corpus)
    gold = [{i for i, (name, text) in enumerate(passages)
             if name == case["document"] and case["evidence"] in text}
            for case in CASES["answerable"]]
    if any(not group for group in gold):
        missing = [i + 1 for i, group in enumerate(gold) if not group]
        raise AssertionError(f"Gold evidence lost during parsing or chunking: {missing}")
    results = {key: [] for key in ("vector", "lexical", "production_approx", "candidate_union",
                                    "rrf_experiment", "rrf_bm25_experiment")}
    cross_encoder = None
    if args.cross_encoder:
        from fastembed.rerank.cross_encoder import TextCrossEncoder
        cross_encoder = TextCrossEncoder("BAAI/bge-reranker-v2-m3-int8",
                                         cache_dir=str(ROOT.parent / ".cache" / "fastembed"), threads=4)
        results["cross_encoder_experiment"] = []
    rank_seconds = 0.0
    gold_scores = []
    for case, query in zip(CASES["answerable"], queries):
        vector_scores = [sum(a * b for a, b in zip(query, vector)) for vector in vectors]
        vector_order = sorted(range(len(passages)), key=lambda i: -vector_scores[i])
        lexical_scores = bm25.get_scores(tokens(case["question"]))
        lexical_order = sorted(range(len(passages)), key=lambda i: -lexical_scores[i])
        gold_scores.append(max(vector_scores[i] for i in gold[len(gold_scores)]))
        # Candidate union comes before final reranking, so lexical hits absent from vector top 15 can enter.
        lexical_hits = [i for i in lexical_order if lexical_scores[i] > 0][:args.candidate_k]
        candidates = set(vector_order[:args.candidate_k]) | set(lexical_hits)
        ids = identifiers(case["question"])
        candidates.update(i for i, (_, text) in enumerate(passages)
                          if any(has_identifier(text, identifier) for identifier in ids))
        vpos = {value: index for index, value in enumerate(vector_order)}
        lpos = {value: index for index, value in enumerate(lexical_order)}
        # A recall-oriented union retains the original vector ranking; lexical hits are appended.
        union = [i for i in vector_order[:args.candidate_k] if i in candidates]
        union += [i for i in lexical_hits if i not in union]
        union += [i for i in sorted(candidates) if i not in union]
        hybrid = sorted(candidates, key=lambda i: (
            -sum(has_identifier(passages[i][1], identifier) for identifier in ids),
            -(1 / (60 + vpos[i]) + 1 / (60 + lpos[i])), vpos[i]))
        lexical_ranks = rerank(case["question"], [passages[i][1] for i in hybrid[:30]])
        local_rank = {index: rank for rank, index in enumerate(lexical_ranks)}
        reranked = [hybrid[i] for i in sorted(range(min(30, len(hybrid))),
                                             key=lambda i: (i + 0.25 * local_rank[i]))]
        if ids:
            reranked.sort(key=lambda i: -sum(has_identifier(passages[i][1], identifier)
                                             for identifier in ids))
        if cross_encoder is not None:
            start_rank = time.monotonic()
            scored = list(cross_encoder.rerank(case["question"],
                                               [passages[i][1][:1500] for i in union[:30]], batch_size=8))
            rank_seconds += time.monotonic() - start_rank
            cross_order = sorted(union[:30], key=lambda i: -scored[union.index(i)])
            if ids:
                cross_order.sort(key=lambda i: -sum(has_identifier(passages[i][1], identifier)
                                                    for identifier in ids))
            results["cross_encoder_experiment"].append(cross_order)
        # Mirrors the current Spring ranking logic on these small fixtures. Database filtering,
        # HTTP failure fallback and citation generation are exercised by the integration test.
        prod_candidates = {i: vector_scores[i] for i in vector_order[:15] if vector_scores[i] >= 0.28}
        for i, (_, text) in enumerate(passages):
            if any(has_identifier(text, identifier) for identifier in ids):
                prod_candidates[i] = 1.0
        prod = sorted(prod_candidates, key=lambda i: (
            -(prod_candidates[i] + sum(has_identifier(passages[i][1], identifier) for identifier in ids)),
            -prod_candidates[i]))[:30]
        prod_lexical_order = rerank(case["question"], [passages[i][1] for i in prod])
        prod_lexical_rank = {index: rank for rank, index in enumerate(prod_lexical_order)}
        prod = [prod[i] for i in sorted(range(len(prod)), key=lambda i: i + 0.25 * prod_lexical_rank[i])]
        prod.sort(key=lambda i: -sum(has_identifier(passages[i][1], identifier) for identifier in ids))
        results["vector"].append(vector_order)
        results["lexical"].append(lexical_order)
        results["production_approx"].append(prod)
        results["candidate_union"].append(union)
        results["rrf_experiment"].append(hybrid)
        results["rrf_bm25_experiment"].append(reranked)
    print(f"documents={len(DOCUMENTS)} chunk_tokens={args.chunk_tokens} candidate_k={args.candidate_k} "
          f"chunks={len(passages)} answerable={len(gold)} "
          f"unanswerable={len(CASES['unanswerable'])} model={model} embed_seconds={embed_seconds:.2f}")
    for name, ranks in results.items():
        print(name, metrics(ranks, gold))
    if cross_encoder is not None:
        print(f"cross_encoder_total_seconds={rank_seconds:.2f} average_seconds={rank_seconds / len(gold):.2f}")
    print("candidate_union_coverage", sum(any(i in group for i in order)
                                          for order, group in zip(results["candidate_union"], gold)), "/", len(gold))
    for number, case in enumerate(CASES["answerable"], 1):
        positions = {name: next((index for index, item in enumerate(ranks[number - 1], 1)
                                 if item in gold[number - 1]), None) for name, ranks in results.items()}
        print(f"{number:02d} {case['kind']} gold_vector_score={gold_scores[number - 1]:.3f} "
              f"{case['question']} {positions}")
    for kind in sorted({case["kind"] for case in CASES["answerable"]}):
        indices = [i for i, case in enumerate(CASES["answerable"]) if case["kind"] == kind]
        print(f"kind={kind} n={len(indices)} " + " ".join(
            f"{name}_recall@5={sum(any(item in gold[i] for item in ranks[i][:5]) for i in indices)}/{len(indices)}"
            for name, ranks in results.items()))
    no_answer = []
    for question, query in zip(CASES["unanswerable"], queries[len(gold):]):
        score = max(sum(a * b for a, b in zip(query, vector)) for vector in vectors)
        no_answer.append(score)
        print(f"NO_ANSWER score={score:.3f} threshold_pass={score >= 0.28} {question}")
    print(f"no_answer_threshold_admission={sum(score >= 0.28 for score in no_answer)}/{len(no_answer)}")
    print("This benchmark scores evidence retrieval only; it does not score final answers or citation faithfulness.")
    print("Production approximate is an in-memory ranking simulation, not an HTTP/database test.")
    print("Candidate union and RRF are offline experiments, not production retrieval paths.")


if __name__ == "__main__":
    asyncio.run(main())
