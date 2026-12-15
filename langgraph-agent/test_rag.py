import unittest

from rag_lexical import MAX_QUERY_TERMS, lexical_terms, query_terms
from rag_rerank import rerank_with_mode


class LexicalTermTest(unittest.TestCase):
    def test_chinese_words_not_bigrams(self):
        terms = lexical_terms("网关遇到可重试的上游错误时会切换供应商")
        self.assertIn("网关", terms)
        self.assertIn("供应商", terms)
        self.assertNotIn("关遇", terms)  # a character bigram that is not a word

    def test_stop_words_and_punctuation_removed(self):
        terms = lexical_terms("What is the 网关 的 默认速率？")
        self.assertNotIn("what", terms)
        self.assertNotIn("的", terms)
        self.assertNotIn("？", terms)

    def test_identifiers_and_mixed_case_kept(self):
        terms = lexical_terms("Set GATEWAY_RATE_LIMIT_MODE to redis, see clause 7.3 and A-102")
        self.assertIn("gateway_rate_limit_mode", terms)
        self.assertIn("7.3", terms)
        self.assertIn("redis", terms)

    def test_terms_are_distinct_and_bounded(self):
        self.assertEqual(lexical_terms("网关 网关 网关"), ["网关"])
        self.assertLessEqual(len(query_terms(" ".join(f"word{i}" for i in range(100)))), MAX_QUERY_TERMS)

    def test_terms_are_safe_for_sql_arrays(self):
        for term in lexical_terms("x'); DROP TABLE rag_chunks; -- 注入 \\ \"quoted\""):
            self.assertRegex(term, r"^[\w.\-/一-鿿]{1,40}$")


class RerankTest(unittest.TestCase):
    def test_bm25_fallback_returns_scores_for_every_passage(self):
        passages = ["Nginx 连接上限 512", "网关默认速率 20 QPS", "无关内容"]
        order, method, scores = rerank_with_mode("网关的默认速率", passages, "bm25")
        self.assertEqual(method, "bm25")
        self.assertEqual(sorted(order), [0, 1, 2])
        self.assertEqual(len(scores), 3)
        self.assertEqual(order[0], 1)



class TokenBudgetTest(unittest.TestCase):
    def test_estimate_fallback_when_tokenizer_missing(self):
        import os
        import token_budget
        token_budget.counter_for.cache_clear()
        os.environ["AGENT_TOKENIZER"] = "estimate"
        try:
            self.assertEqual(token_budget.counter_for("deepseek-chat")[0], "estimate")
            self.assertEqual(token_budget.count("deepseek-chat", "abc" * 10), 10)
        finally:
            del os.environ["AGENT_TOKENIZER"]
            token_budget.counter_for.cache_clear()

    def test_fit_keeps_latest_and_respects_budget(self):
        import token_budget
        messages = ["x" * 3000, "y" * 3000, "z" * 30]
        kept = token_budget.fit_history("unknown-model", messages, 200)
        self.assertEqual(kept, 1)  # only the latest message fits, and it is always kept
        self.assertEqual(token_budget.fit_history("unknown-model", messages, 100_000), 3)

    def test_fit_endpoint_reserves_summary_only_when_compacting(self):
        import os
        from fastapi.testclient import TestClient
        os.environ.setdefault("AGENT_SERVICE_TOKEN", "mcp-test-token")
        from app import app
        headers = {"Authorization": "Bearer " + os.environ["AGENT_SERVICE_TOKEN"]}
        with TestClient(app) as client:
            short = client.post("/internal/context/fit", headers=headers, json={
                "model": "gpt-4o", "fixed": ["rules"], "messages": [{"role": "user", "content": "hi"}] * 3})
            self.assertEqual(short.json()["kept"], 3)
            long = client.post("/internal/context/fit", headers=headers, json={
                "model": "gpt-4o", "fixed": ["rules"],
                "messages": [{"role": "user", "content": "word " * 2500}] * 6})
            body = long.json()
            self.assertLess(body["kept"], 6)
            self.assertLessEqual(body["available"], 12000 - 4000)


if __name__ == "__main__":
    unittest.main()
