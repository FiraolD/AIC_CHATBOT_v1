"""Shared test doubles: deterministic embeddings and the real vector-store module.

FakeEmbeddings is a unit-length bag-of-words hash embedding (like
all-MiniLM-L6-v2 in being normalized), so tests need no model download. It
checks wiring, not semantic quality.
"""
import importlib.util
import re
import sys
import types
import zlib

import numpy as np
from langchain_core.embeddings import Embeddings

from conftest import BACKEND_DIR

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


def load_vector_store_module(monkeypatch):
    """Load the REAL app/rag/vector_store.py (conftest stubs the importable one)."""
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
