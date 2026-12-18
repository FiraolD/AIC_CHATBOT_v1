"""Turn a follow-up message into a standalone retrieval query.

Retrieval only sees the text it is given, so "and for third party?" finds
nothing on its own. When the conversation has history and the latest message
looks like a follow-up, a small LLM call rewrites it using that history
("What does third-party motor insurance cover?"). Standalone questions skip
the call entirely. If the call fails or times out we fall back to prefixing
the previous user message, so chat never breaks because of rewriting.

Only the retrieval query is rewritten; the user's original message is still
what the generator answers.
"""
import asyncio
import logging
import re
from typing import Any, Callable, Dict, List, Optional

from ..core.config import settings
from ..core.monitoring import query_rewrites_total
from .generator import generator
from .retriever import tokenize

logger = logging.getLogger(__name__)

HISTORY_TURNS = 4          # most recent messages shown to the rewriter
TURN_CHARS = 300           # per-message truncation
MAX_QUERY_CHARS = 300

_FOLLOW_UP_START = re.compile(
    r"^\s*(and|but|also|so|then|ok|okay|what about|how about|what if|why|"
    r"how much|is it|does it|can it|do they|does that|is that)\b",
    re.IGNORECASE,
)
_REFERENCE_WORDS = {"it", "its", "that", "this", "those", "these", "they", "them", "there", "same"}

REWRITE_SYSTEM_PROMPT = (
    "You rewrite the user's latest message into a standalone search query for an "
    "insurance knowledge base, using the conversation for context. Resolve pronouns "
    "and omitted subjects. Do not answer the question. Output only the query, on one "
    "line. If the message is already standalone, output it unchanged."
)


def needs_rewrite(message: str) -> bool:
    """Cheap check: does this message depend on earlier turns?"""
    tokens = tokenize(message)
    if not tokens:
        return False
    if len(tokens) <= 4:
        return True
    if _FOLLOW_UP_START.match(message):
        return True
    return len(tokens) <= 12 and any(t in _REFERENCE_WORDS for t in tokens)


def _clean(text: str) -> str:
    """Normalize model output into a single plain query line."""
    line = (text or "").strip().splitlines()[0] if (text or "").strip() else ""
    line = line.strip().strip("\"'`").strip()
    line = re.sub(r"^(query|search query|rewritten query)\s*:\s*", "", line, flags=re.IGNORECASE)
    return line[:MAX_QUERY_CHARS].strip()


def _last_user_message(history: List[Dict[str, Any]]) -> Optional[str]:
    for turn in reversed(history):
        if turn.get("role") == "user" and (turn.get("content") or "").strip():
            return turn["content"].strip()
    return None


class QueryRewriter:
    def __init__(self, client_provider: Optional[Callable[[], Any]] = None):
        self._client_provider = client_provider or (lambda: generator.client)

    @staticmethod
    def _model() -> str:
        if settings.rewrite_model:
            return settings.rewrite_model
        # Prefer a smaller fallback model: rewriting needs speed, not depth
        return settings.llm_fallback_models[0] if settings.llm_fallback_models else settings.llm_model

    @staticmethod
    def _fallback(message: str, history: List[Dict[str, Any]]) -> str:
        previous = _last_user_message(history)
        combined = f"{previous} {message}" if previous else message
        return combined[:MAX_QUERY_CHARS]

    async def _llm_rewrite(self, message: str, history: List[Dict[str, Any]]) -> str:
        client = self._client_provider()
        if client is None:
            raise RuntimeError("no LLM client configured")

        convo = "\n".join(
            f"{turn['role']}: {(turn.get('content') or '')[:TURN_CHARS]}"
            for turn in history[-HISTORY_TURNS:]
            if turn.get("role") in ("user", "assistant")
        )
        response = await asyncio.wait_for(
            client.chat.completions.create(
                model=self._model(),
                messages=[
                    {"role": "system", "content": REWRITE_SYSTEM_PROMPT},
                    {
                        "role": "user",
                        "content": f"Conversation so far:\n{convo}\n\nLatest message: {message}\n\nStandalone query:",
                    },
                ],
                temperature=0,
                max_tokens=80,
            ),
            timeout=settings.rewrite_timeout,
        )
        return _clean(response.choices[0].message.content)

    async def rewrite(self, message: str, history: Optional[List[Dict[str, Any]]]) -> str:
        """Return the query to use for retrieval."""
        history = history or []
        if not settings.query_rewrite_enabled or not history or not needs_rewrite(message):
            query_rewrites_total.labels(outcome="skipped").inc()
            return message

        try:
            rewritten = await self._llm_rewrite(message, history)
            if rewritten:
                query_rewrites_total.labels(outcome="llm").inc()
                logger.debug(f"Rewrote {message!r} -> {rewritten!r}")
                return rewritten
            logger.warning("Query rewriter returned an empty query; using fallback")
        except Exception as e:
            logger.warning(f"Query rewrite failed ({type(e).__name__}: {e}); using fallback")

        query_rewrites_total.labels(outcome="fallback").inc()
        return self._fallback(message, history)


query_rewriter = QueryRewriter()
