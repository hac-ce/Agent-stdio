"""Token counting with the target model's tokenizer, used to fit history into the context budget.

The old budget used UTF-8 bytes / 3. For Chinese that is roughly one token per character, while
DeepSeek's tokenizer averages well under one token per character, so most of the budget was wasted.
evaluate_context_budget.py measures the difference on fixture conversations.

Tokenizer choice (AGENT_TOKENIZER overrides: deepseek | o200k | estimate):
- model names containing "deepseek" -> DeepSeek-V3 tokenizer.json (Hugging Face, loaded from local cache only)
- otherwise -> tiktoken o200k_base (OpenAI GPT-4o family)
- anything unavailable -> the conservative byte estimate, so a missing file never breaks a turn.
"""

import logging
import os
from functools import lru_cache
from pathlib import Path

logger = logging.getLogger(__name__)

MESSAGE_OVERHEAD = 4  # role and separator tokens added by chat templates


def estimate(text: str) -> int:
    return (len(text.encode("utf-8")) + 2) // 3


def _cache_dir() -> str:
    root = Path(os.environ.get("XDG_CACHE_HOME", str(Path(__file__).resolve().parent.parent / ".cache")))
    return os.environ.get("TOKENIZER_CACHE_DIR") or str(root / "tokenizers")


@lru_cache(maxsize=1)
def _deepseek():
    from huggingface_hub import hf_hub_download
    from tokenizers import Tokenizer
    # Never download while handling a chat turn; the deploy step pre-fetches this file.
    path = hf_hub_download("deepseek-ai/DeepSeek-V3", "tokenizer.json", cache_dir=_cache_dir(), local_files_only=True)
    tokenizer = Tokenizer.from_file(path)
    return lambda text: len(tokenizer.encode(text, add_special_tokens=False).ids)


@lru_cache(maxsize=1)
def _o200k():
    import tiktoken
    encoding = tiktoken.get_encoding("o200k_base")
    return lambda text: len(encoding.encode(text, disallowed_special=()))


@lru_cache(maxsize=32)
def counter_for(model: str):
    """Return (name, count_fn) for a gateway model name."""
    choice = os.environ.get("AGENT_TOKENIZER", "").strip().lower()
    if not choice:
        choice = "deepseek" if "deepseek" in model.lower() else "o200k"
    loaders = {"deepseek": _deepseek, "o200k": _o200k}
    if choice in loaders:
        try:
            return choice, loaders[choice]()
        except Exception as exc:
            logger.warning("Tokenizer %s unavailable, using byte estimate: %s", choice, type(exc).__name__)
    return "estimate", estimate


def count(model: str, text: str) -> int:
    return counter_for(model)[1](text)


def message_tokens(model: str, text: str) -> int:
    return count(model, text) + MESSAGE_OVERHEAD


def fit_history(model: str, contents: list[str], available: int) -> int:
    """How many of the most recent messages fit in `available` tokens (at least the latest one)."""
    used = kept = 0
    for content in reversed(contents):
        cost = message_tokens(model, content)
        if kept and used + cost > available:
            break
        used += cost
        kept += 1
    return kept
