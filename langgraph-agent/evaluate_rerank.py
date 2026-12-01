"""Compare bounded lexical reranking with the existing vector order on fixed facts."""

import asyncio
from evaluate_rag import DOCUMENTS, QUESTIONS, ROOT, chunk_document, embed_texts, extract_document, local_embedder
from rag_rerank import rerank


async def main():
    tokenizer = local_embedder().model.tokenizer.__class__.from_str(local_embedder().model.tokenizer.to_str())
    tokenizer.no_truncation()
    passages = []
    for path in DOCUMENTS:
        text = extract_document(path.name, path.read_bytes())
        passages.extend((path.name, piece) for piece in chunk_document(path.name, text, tokenizer))
    _, vectors = await embed_texts([piece for _, piece in passages])
    _, queries = await embed_texts([item[0] for item in QUESTIONS])
    base = reranked = recall = 0
    for (question, name, fact), query in zip(QUESTIONS, queries):
        candidates = sorted(range(len(passages)), key=lambda i: sum(a*b for a,b in zip(query,vectors[i])), reverse=True)[:15]
        gold = lambda i: passages[i][0] == name and fact in passages[i][1]
        base += gold(candidates[0])
        recall += any(gold(i) for i in candidates)
        order = rerank(question,[passages[i][1] for i in candidates])
        fusion = sorted(range(len(candidates)), key=lambda i: i + 0.25 * order.index(i))
        reranked += gold(candidates[fusion[0]])
        print(f"{question}: vector={gold(candidates[0])} reranked={gold(candidates[fusion[0]])}")
    print(f"candidate_recall={recall}/{len(QUESTIONS)} vector_top1={base}/{len(QUESTIONS)} reranked_top1={reranked}/{len(QUESTIONS)}")
    if reranked < base:
        raise AssertionError("Reranking regressed on fixed evaluation cases")


if __name__ == "__main__":
    asyncio.run(main())
