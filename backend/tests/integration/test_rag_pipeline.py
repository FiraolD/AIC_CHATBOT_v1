"""End-to-end RAG wiring with the REAL VectorStore, FAISS and BM25.

Only the embedding model is replaced, by a deterministic bag-of-words hash
embedding (unit length, like all-MiniLM-L6-v2), so no model download is needed.
This verifies ingestion -> persistence -> search -> hybrid retrieval -> gating.
It does not measure semantic quality; calibrate thresholds on real data.
"""
import importlib.util
import re
import sys
import types
import zlib

import pytest

np = pytest.importorskip("numpy")
pytest.importorskip("faiss")
pytest.importorskip("langchain_community")
from langchain_core.embeddings import Embeddings  # noqa: E402

import app.rag.retriever as retriever_module  # noqa: E402
from app.core.config import settings  # noqa: E402
from conftest import BACKEND_DIR  # noqa: E402

DIM = 1024


def _embed(text: str):
    vec = np.zeros(DIM, dtype="float32")
    for token in re.findall(r"\w+", text.lower()):
        vec[zlib.crc32(token.encode()) % DIM] += 1.0
    norm = np.linalg.norm(vec)
    return (vec / norm if norm else vec).tolist()


class FakeEmbeddings(Embeddings):
    def embed_documents(self, texts):
        return [_embed(t) for t in texts]

    def embed_query(self, text):
        return _embed(text)


@pytest.fixture
def vs_module(monkeypatch):
    """Load the real vector_store module with the HF embedding class faked."""
    fake_hf = types.ModuleType("langchain_huggingface")
    fake_hf.HuggingFaceEmbeddings = lambda **kwargs: FakeEmbeddings()
    monkeypatch.setitem(sys.modules, "langchain_huggingface", fake_hf)

    spec = importlib.util.spec_from_file_location(
        "app.rag._vector_store_under_test",
        BACKEND_DIR / "app" / "rag" / "vector_store.py",
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture
def store(vs_module, tmp_path):
    return vs_module.VectorStore(embeddings=FakeEmbeddings(), path=tmp_path / "index")


def _ingest_module():
    spec = importlib.util.spec_from_file_location(
        "ingest_for_pipeline_test", BACKEND_DIR / "scripts" / "ingest_data.py"
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _doc(text, source="a.csv"):
    return {"text": text, "metadata": {"source": source, "type": "t"}}


# ------------------------------------------------------------------ #
# VectorStore
# ------------------------------------------------------------------ #
def test_distance_to_similarity_maps_unit_vector_distances(vs_module):
    f = vs_module.distance_to_similarity
    assert f(0.0) == 1.0   # identical
    assert f(1.0) == 0.5
    assert f(2.0) == 0.0   # orthogonal
    assert f(4.0) == 0.0   # opposite, clamped


def test_upsert_search_and_system_doc_is_hidden(store):
    store.upsert_documents([
        _doc("motor claim documents police report"),
        _doc("health insurance hospital cover"),
        _doc("travel insurance baggage"),
    ])

    assert store.count() == 3
    results = store.search("what documents for a motor claim", limit=3)

    assert results[0]["text"] == "motor claim documents police report"
    assert all(0.0 <= r["score"] <= 1.0 for r in results)
    assert all(r["metadata"].get("type") != "system" for r in results)
    assert len(results) <= 3


def test_index_persists_and_reloads(vs_module, tmp_path):
    path = tmp_path / "index"
    first = vs_module.VectorStore(embeddings=FakeEmbeddings(), path=path)
    first.upsert_documents([_doc("alpha beta"), _doc("gamma delta")])

    reloaded = vs_module.VectorStore(embeddings=FakeEmbeddings(), path=path)

    assert reloaded.count() == 2


def test_version_increments_when_content_changes(store):
    before = store.version
    store.upsert_documents([_doc("one")])
    assert store.version > before


def test_delete_collection_empties_the_store(store):
    store.upsert_documents([_doc("one"), _doc("two")])
    store.delete_collection()
    assert store.count() == 0
    assert store.search("one") == []


def test_upsert_of_nothing_is_a_noop(store):
    assert store.upsert_documents([]) == 0


# ------------------------------------------------------------------ #
# Hybrid retrieval over the shipped placeholder data
# ------------------------------------------------------------------ #
@pytest.fixture
def placeholder_retriever(store, monkeypatch):
    docs = _ingest_module().collect_documents(
        BACKEND_DIR / "data", include_placeholder=True, log=lambda *_: None
    )
    store.upsert_documents([d for d in docs if d["metadata"].get("placeholder")])

    monkeypatch.setattr(retriever_module, "vector_store", store)
    # Force the no-reranker path so the test never downloads a model
    broken = types.ModuleType("app.rag.reranker")

    def _raise():
        raise RuntimeError("reranker disabled in tests")

    broken.get_reranker = _raise
    monkeypatch.setitem(sys.modules, "app.rag.reranker", broken)
    monkeypatch.setattr(settings, "similarity_threshold", 0.2)
    return retriever_module.Retriever()


def test_relevant_question_retrieves_matching_placeholder_passage(placeholder_retriever):
    result = placeholder_retriever._retrieve_sync(
        "What documents are needed for a motor insurance claim?"
    )

    assert result.context != ""
    assert result.sources[0]["source"] == "placeholder_claims.csv"
    assert "police report" in result.sources[0]["text"].lower()


def test_unrelated_gibberish_gets_no_context(placeholder_retriever):
    result = placeholder_retriever._retrieve_sync("xqzvk wplkm zzyx")

    assert result.context == ""
    assert result.sources == []
