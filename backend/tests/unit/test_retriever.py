"""Retriever: relevance gate, keyword search and BM25 refresh (no models needed).

The vector store and the cross-encoder reranker are replaced with small fakes,
so these tests check our logic (merging, gating, fallbacks), not model quality.
"""
import sys
import types

import pytest
from prometheus_client import REGISTRY

import app.rag.retriever as retriever_module
from app.core.config import settings
from app.rag.retriever import Retriever, tokenize


class FakeVectorStore:
    """Mimics the parts of VectorStore the retriever uses."""

    def __init__(self, docs=None, semantic=None):
        self.version = 1
        self.vector_store = object()
        self.docs = list(docs or [])
        self.semantic = list(semantic or [])

    def iter_documents(self):
        return iter(self.docs)

    def search(self, query, limit=5):
        return self.semantic[:limit]


def _doc(text, source="kb.csv"):
    return {"text": text, "metadata": {"source": source}}


def _hit(text, score, source="kb.csv"):
    return {"text": text, "score": score, "metadata": {"source": source}}


def _install_reranker(monkeypatch, scorer=None, fail=False):
    """Install a fake app.rag.reranker. scorer(query, text) -> float logit."""

    class _Reranker:
        def rerank(self, query, documents):
            scored = [(i, float(scorer(query, d))) for i, d in enumerate(documents)]
            return sorted(scored, key=lambda p: p[1], reverse=True)

    def get_reranker():
        if fail:
            raise RuntimeError("model unavailable")
        return _Reranker()

    module = types.ModuleType("app.rag.reranker")
    module.get_reranker = get_reranker
    monkeypatch.setitem(sys.modules, "app.rag.reranker", module)


@pytest.fixture
def use_store(monkeypatch):
    def _use(store):
        monkeypatch.setattr(retriever_module, "vector_store", store)
        return store

    return _use


def _no_context_count():
    return REGISTRY.get_sample_value("retrieval_no_context_total") or 0.0


# ------------------------------------------------------------------ #
# Tokenizer
# ------------------------------------------------------------------ #
def test_tokenize_strips_punctuation_and_lowercases():
    assert tokenize("Claims, MOTOR! (third-party)") == ["claims", "motor", "third", "party"]


def test_tokenize_handles_ethiopic_script():
    assert tokenize("ሰላም, ኢንሹራንስ") == ["ሰላም", "ኢንሹራንስ"]


# ------------------------------------------------------------------ #
# Relevance gate (reranker available)
# ------------------------------------------------------------------ #
def test_reranker_gate_keeps_relevant_and_drops_irrelevant(monkeypatch, use_store):
    use_store(FakeVectorStore(semantic=[
        _hit("Motor claims need a police report.", 0.8),
        _hit("Our office has a garden.", 0.5),
    ]))
    _install_reranker(
        monkeypatch, lambda q, t: 5.0 if "police" in t else -9.0
    )

    result = Retriever()._retrieve_sync("what do I need for a motor claim")

    assert "police report" in result.context
    assert "garden" not in result.context
    assert len(result.sources) == 1
    assert result.sources[0]["score"] == 5.0


def test_nothing_passing_the_gate_yields_empty_context(monkeypatch, use_store):
    use_store(FakeVectorStore(semantic=[_hit("Unrelated text.", 0.6)]))
    _install_reranker(monkeypatch, lambda q, t: -9.0)
    before = _no_context_count()

    result = Retriever()._retrieve_sync("what is the weather")

    assert result.context == ""
    assert result.sources == []
    assert _no_context_count() == before + 1


def test_gate_threshold_is_configurable(monkeypatch, use_store):
    use_store(FakeVectorStore(semantic=[_hit("Borderline text.", 0.6)]))
    _install_reranker(monkeypatch, lambda q, t: -1.0)

    monkeypatch.setattr(settings, "rerank_min_score", -2.0)
    assert Retriever()._retrieve_sync("q").context != ""

    monkeypatch.setattr(settings, "rerank_min_score", 0.0)
    assert Retriever()._retrieve_sync("q").context == ""


def test_empty_store_returns_empty_context(monkeypatch, use_store):
    use_store(FakeVectorStore())
    _install_reranker(monkeypatch, lambda q, t: 9.0)

    result = Retriever()._retrieve_sync("anything")

    assert result.context == ""
    assert result.sources == []


# ------------------------------------------------------------------ #
# Fallback when the reranker cannot load
# ------------------------------------------------------------------ #
def test_fallback_gates_on_semantic_similarity(monkeypatch, use_store):
    use_store(FakeVectorStore(semantic=[
        _hit("Strong match.", 0.9),
        _hit("Weak match.", 0.1),
    ]))
    _install_reranker(monkeypatch, fail=True)
    monkeypatch.setattr(settings, "similarity_threshold", 0.35)

    retriever = Retriever()
    result = retriever._retrieve_sync("q")

    assert retriever._rerank_failed is True
    assert "Strong match." in result.context
    assert "Weak match." not in result.context


def test_fallback_drops_keyword_only_hits(monkeypatch, use_store):
    use_store(FakeVectorStore(docs=[_doc("Garage repairs are policy specific.")]))
    _install_reranker(monkeypatch, fail=True)

    result = Retriever()._retrieve_sync("garage")

    assert result.context == ""


# ------------------------------------------------------------------ #
# Keyword (BM25) candidates
# ------------------------------------------------------------------ #
# BM25Okapi scores are <= 0 on corpora of one or two documents (an IDF artifact),
# so keyword tests use a few filler documents like a real knowledge base would.
FILLER_DOCS = [
    _doc("Premiums are paid yearly.", source="placeholder_general.csv"),
    _doc("Health plans list their benefits in a table.", source="placeholder_products.csv"),
    _doc("Travel cover includes lost baggage.", source="placeholder_products.csv"),
    _doc("Life insurance pays a beneficiary.", source="placeholder_products.csv"),
]


def test_keyword_hit_is_returned_with_its_source(monkeypatch, use_store):
    use_store(FakeVectorStore(docs=[
        _doc("Garage repairs depend on your policy terms.", source="placeholder_claims.csv"),
        *FILLER_DOCS,
    ]))
    _install_reranker(monkeypatch, lambda q, t: 4.0)

    result = Retriever()._retrieve_sync("Can I choose a garage?")

    assert result.sources[0]["source"] == "placeholder_claims.csv"
    assert "Garage repairs" in result.context


def test_bm25_rebuilds_when_vector_store_changes(monkeypatch, use_store):
    store = use_store(FakeVectorStore(docs=list(FILLER_DOCS)))
    _install_reranker(monkeypatch, lambda q, t: 4.0)
    retriever = Retriever()

    assert retriever._retrieve_sync("refund").context == ""

    store.docs.append(_doc("A refund may apply when a policy is cancelled."))
    store.version += 1

    assert "refund" in retriever._retrieve_sync("refund").context.lower()
