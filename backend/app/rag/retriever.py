"""Hybrid retriever: semantic (FAISS) + keyword (BM25), reranked, relevance-gated.

Candidates from both searches are merged, ranked by a cross-encoder (falling
back to semantic similarity if the reranker cannot load), and then filtered by
a relevance gate. If nothing passes the gate the result has an empty context,
which the generator treats as "no verified knowledge" rather than guessing.

All blocking work runs via asyncio.to_thread so the event loop stays free.
"""
import asyncio
import logging
import re
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional

import numpy as np
from rank_bm25 import BM25Okapi

from ..core.config import settings
from ..core.monitoring import (
    Timer,
    retrieval_duration_seconds,
    retrieval_no_context_total,
)
from .vector_store import vector_store

logger = logging.getLogger(__name__)

SEMANTIC_CANDIDATES = 10
BM25_CANDIDATES = 5

# Unicode-aware word tokens (handles punctuation, and scripts such as Ethiopic).
_TOKEN_RE = re.compile(r"\w+", re.UNICODE)


def tokenize(text: str) -> List[str]:
    return _TOKEN_RE.findall(text.lower())


@dataclass
class RetrievalResult:
    context: str
    sources: List[Dict[str, Any]] = field(default_factory=list)


class Retriever:
    def __init__(self, store=None):
        # Evaluation tooling can pass its own store; the app uses the singleton.
        self._custom_store = store
        self.bm25: Optional[BM25Okapi] = None
        self.documents: List[Dict[str, Any]] = []
        self._corpus_version: Optional[int] = None
        self._rerank_failed = False

    def _store(self):
        return self._custom_store if self._custom_store is not None else vector_store

    # ------------------------------------------------------------------ #
    # Corpus management
    # ------------------------------------------------------------------ #
    def _ensure_bm25_corpus(self) -> None:
        """(Re)build the BM25 corpus whenever the vector store content changed."""
        version = getattr(self._store(), "version", None)
        if self._corpus_version is not None and self._corpus_version == version:
            return
        try:
            docs = list(self._store().iter_documents())
            self.documents = docs
            self.bm25 = BM25Okapi([tokenize(d["text"]) for d in docs]) if docs else None
            self._corpus_version = version
            logger.info(f"BM25 corpus built from {len(docs)} documents")
        except Exception as e:
            logger.warning(f"Could not build BM25 corpus: {e}")

    # ------------------------------------------------------------------ #
    # Candidate generation
    # ------------------------------------------------------------------ #
    def _keyword_candidates(self, query: str) -> List[Dict[str, Any]]:
        self._ensure_bm25_corpus()
        if self.bm25 is None or not self.documents:
            return []
        try:
            scores = self.bm25.get_scores(tokenize(query))
            top_idx = np.argsort(scores)[::-1][:BM25_CANDIDATES]
            return [
                {
                    "text": self.documents[i]["text"],
                    "score": 0.0,  # no semantic similarity computed for keyword-only hits
                    "metadata": self.documents[i]["metadata"],
                }
                for i in top_idx
                if i < len(self.documents) and scores[i] > 0
            ]
        except Exception as e:
            logger.warning(f"BM25 scoring failed: {e}")
            return []

    # ------------------------------------------------------------------ #
    # Ranking + relevance gate
    # ------------------------------------------------------------------ #
    def _rank(self, query: str, candidates: List[Dict[str, Any]]):
        """Order candidates best-first. Returns (ranked, mode).

        Each item gets "gate_score", the number the relevance gate compares:
        - mode "rerank": the cross-encoder score (gate: rerank_min_score).
        - mode "similarity": semantic cosine similarity (gate: similarity_threshold),
          used when the reranker is unavailable. Keyword-only hits have no
          similarity (0.0) and therefore never pass in this mode.
        """
        if not self._rerank_failed:
            try:
                from .reranker import get_reranker

                ranked = get_reranker().rerank(query, [c["text"] for c in candidates])
                items = []
                for idx, rerank_score in ranked[: settings.top_k]:
                    item = dict(candidates[idx])
                    item["rerank_score"] = rerank_score
                    item["gate_score"] = rerank_score
                    items.append(item)
                return items, "rerank"
            except Exception as e:
                self._rerank_failed = True
                logger.warning(f"Reranker unavailable, using semantic order: {e}")

        ordered = sorted(candidates, key=lambda c: c["score"], reverse=True)[: settings.top_k]
        items = []
        for c in ordered:
            item = dict(c)
            item["gate_score"] = c["score"]
            items.append(item)
        return items, "similarity"

    @staticmethod
    def _gate_threshold(mode: str) -> float:
        return settings.rerank_min_score if mode == "rerank" else settings.similarity_threshold

    def _rank_and_gate(
        self, query: str, candidates: List[Dict[str, Any]]
    ) -> List[Dict[str, Any]]:
        """Rank candidates and drop those below the relevance gate."""
        ranked, mode = self._rank(query, candidates)
        threshold = self._gate_threshold(mode)
        for item in ranked:
            logger.debug(
                f"{mode}={item['gate_score']:.2f} passed={item['gate_score'] >= threshold} "
                f"src={item['metadata'].get('source')} text={item['text'][:60]!r}"
            )
        return [item for item in ranked if item["gate_score"] >= threshold]

    def _candidates(self, query: str) -> List[Dict[str, Any]]:
        """Merge semantic + keyword candidates, de-duplicated by text."""
        merged: Dict[str, Dict[str, Any]] = {}
        for r in self._store().search(query, limit=SEMANTIC_CANDIDATES):
            merged.setdefault(r["text"], {
                "text": r["text"],
                "score": r["score"],
                "metadata": r.get("metadata", {}),
            })
        for c in self._keyword_candidates(query):
            merged.setdefault(c["text"], c)
        return list(merged.values())

    def inspect(self, query: str):
        """Ranked, UNGATED candidates plus the ranking mode.

        For evaluation tooling that sweeps the relevance thresholds offline.
        """
        candidates = self._candidates(query)
        if not candidates:
            return [], ("similarity" if self._rerank_failed else "rerank")
        return self._rank(query, candidates)

    # ------------------------------------------------------------------ #
    # Sync pipeline (runs in a worker thread)
    # ------------------------------------------------------------------ #
    def _retrieve_sync(self, query: str) -> RetrievalResult:
        candidates = self._candidates(query)
        selected = self._rank_and_gate(query, candidates) if candidates else []

        if not selected:
            retrieval_no_context_total.inc()
            return RetrievalResult(context="", sources=[])

        context_parts = []
        sources = []
        for i, c in enumerate(selected, 1):
            context_parts.append(f"[Relevant Info #{i}]\n{c['text']}")
            sources.append({
                "text": c["text"][:300],
                "score": round(float(c.get("rerank_score", c["score"])), 4),
                "source": c["metadata"].get("source", "knowledge-base"),
            })

        return RetrievalResult(context="\n\n".join(context_parts), sources=sources)

    # ------------------------------------------------------------------ #
    # Async API
    # ------------------------------------------------------------------ #
    async def get_result(self, query: str) -> RetrievalResult:
        try:
            with Timer(retrieval_duration_seconds):
                return await asyncio.to_thread(self._retrieve_sync, query)
        except Exception as e:
            logger.error(f"Retrieval error: {e}")
            return RetrievalResult(context="", sources=[])

    async def get_context(self, query: str) -> str:
        """Backwards-compatible helper returning only the context string."""
        result = await self.get_result(query)
        return result.context or "No relevant information found."

    async def get_sources(self, query: str) -> List[Dict]:
        result = await self.get_result(query)
        return result.sources


retriever = Retriever()
