"""Lexical terms shared by document indexing, query parsing and offline evaluation.

Chinese has no spaces, so plain substring search or character bigrams match many unrelated
passages. jieba's search mode emits both whole words and their sub-words, which gives the
PostgreSQL term index useful Chinese terms. Spring stores the terms as a tsvector built with
array_to_tsvector, so PostgreSQL's own text parser never re-splits them.
"""

import re

import jieba

jieba.setLogLevel(60)

MAX_TERMS = 400
MAX_QUERY_TERMS = 32
_TERM = re.compile(r"^[\w.\-/一-鿿]{1,40}$")
_IDENTIFIER = re.compile(r"(?<![\w.\-/])[a-z0-9]+(?:[_\-./][a-z0-9]+)+(?![\w\-/])")
STOP_WORDS = frozenset("""
的 了 是 在 和 与 或 及 什么 哪些 哪个 多少 如何 怎么 怎样 为什么 吗 呢 么 一个 这个 那个 会 有 对 把 被 将 由 用
可以 需要 应该 时候 如果 我们 你们 他们 它 其 并 也 都 就 还 但 而 中 上 下 之 等 能 要 让 给 从 到 为 以 于
the a an of to in is are was were be been what which who how why does do did for on and or with by as at
it its this that these those from can should would will not no yes if then than into about
""".split())


def lexical_terms(text: str, limit: int = MAX_TERMS) -> list[str]:
    """Distinct, lower-cased index terms in first-seen order."""
    seen: dict[str, None] = {}
    lowered = text.lower()
    # Keep identifiers such as GATEWAY_RATE_LIMIT_MODE, A-102 or v1.2.3 whole; jieba splits them apart.
    words = _IDENTIFIER.findall(lowered) + jieba.lcut_for_search(lowered)
    for word in words:
        word = word.strip().strip(".-/")
        if (not word or word in STOP_WORDS or not _TERM.match(word)
                or (len(word) == 1 and not word.isdigit() and not re.match(r"[一-鿿]", word))):
            continue
        seen.setdefault(word, None)
        if len(seen) >= limit:
            break
    return list(seen)


def query_terms(text: str) -> list[str]:
    return lexical_terms(text[:2000], MAX_QUERY_TERMS)
