"""FAISS-backed vector store.

Embeddings are explicitly L2-normalized so FAISS's squared-L2 distance maps
exactly to cosine similarity (see distance_to_similarity). Changing the
embedding model (or this normalization) requires re-running scripts/ingest_data.py.
"""
import logging
from pathlib import Path
from typing import Any, Dict, Iterator, List, Optional

from langchain_community.vectorstores import FAISS
from langchain_core.documents import Document

try:
    from langchain_huggingface import HuggingFaceEmbeddings
except ImportError:  # pragma: no cover - older environments without the package
    from langchain_community.embeddings import HuggingFaceEmbeddings

from ..core.config import settings

logger = logging.getLogger(__name__)

SYSTEM_DOC_TEXT = "Initialize vector store"


def distance_to_similarity(distance: float) -> float:
    """Convert FAISS squared-L2 distance between unit vectors to cosine similarity.

    For unit vectors, ||a - b||^2 = 2 - 2*cos(a, b), hence cos = 1 - d/2.
    The result is clamped to [0, 1]; anti-correlated passages score 0.
    """
    return max(0.0, min(1.0, 1.0 - distance / 2.0))


def _build_embeddings():
    kwargs = dict(
        model_name=settings.embedding_model,
        encode_kwargs={"normalize_embeddings": True},
    )
    try:
        return HuggingFaceEmbeddings(
            model_kwargs={"device": settings.embedding_device}, **kwargs
        )
    except Exception as e:
        logger.warning(f"Failed to load embeddings on '{settings.embedding_device}': {e}. Using CPU.")
        return HuggingFaceEmbeddings(model_kwargs={"device": "cpu"}, **kwargs)


class VectorStore:
    def __init__(self, embeddings=None, path: Optional[Path] = None):
        self.embeddings = embeddings if embeddings is not None else _build_embeddings()
        self.vector_store = None
        self.vector_store_path = Path(path) if path else settings.vector_store_path
        # Incremented whenever the index content changes, so dependent caches
        # (the retriever's BM25 corpus) know to rebuild.
        self.version = 0

        self.vector_store_path.mkdir(parents=True, exist_ok=True)
        self._init_vector_store()

    # ------------------------------------------------------------------ #
    # Lifecycle
    # ------------------------------------------------------------------ #
    def _init_vector_store(self):
        """Load the persisted FAISS index, or start an empty one."""
        index_path = self.vector_store_path / "index.faiss"
        config_path = self.vector_store_path / "index.pkl"

        if index_path.exists() and config_path.exists():
            try:
                self.vector_store = FAISS.load_local(
                    str(self.vector_store_path),
                    self.embeddings,
                    allow_dangerous_deserialization=True,  # index.pkl is our own file
                )
                self.version += 1
                logger.info(f"Loaded vector store from {self.vector_store_path} ({self.count()} documents)")
                return
            except Exception as e:
                logger.warning(f"Failed to load vector store: {e}. Creating a new one.")
        self._create_new_vector_store()

    def _create_new_vector_store(self):
        """Create an empty store (FAISS cannot be built with zero vectors)."""
        try:
            self.vector_store = FAISS.from_texts(
                [SYSTEM_DOC_TEXT],
                self.embeddings,
                metadatas=[{"type": "system", "source": "system"}],
            )
            self.version += 1
            logger.info("Created new empty vector store")
        except Exception as e:
            logger.error(f"Failed to create vector store: {e}")
            raise

    # ------------------------------------------------------------------ #
    # Content
    # ------------------------------------------------------------------ #
    def iter_documents(self) -> Iterator[Dict[str, Any]]:
        """Yield every real (non-system) document as {"text", "metadata"}."""
        if self.vector_store is None:
            return
        for doc in self.vector_store.docstore._dict.values():
            if doc.metadata.get("type") == "system":
                continue
            yield {"text": doc.page_content, "metadata": doc.metadata}

    def count(self) -> int:
        """Number of real (non-system) documents."""
        return sum(1 for _ in self.iter_documents())

    def upsert_documents(self, documents: List[Dict[str, Any]]) -> int:
        """Add documents ({"text", "metadata"}) and persist the index."""
        if not documents:
            return 0
        try:
            langchain_docs = [
                Document(page_content=doc["text"], metadata=doc["metadata"])
                for doc in documents
            ]

            if self.vector_store is None:
                self.vector_store = FAISS.from_documents(langchain_docs, self.embeddings)
            else:
                self.vector_store.add_documents(langchain_docs)

            self.vector_store.save_local(str(self.vector_store_path))
            self.version += 1

            logger.info(f"Added {len(documents)} documents to vector store")
            return len(documents)
        except Exception as e:
            logger.error(f"Error adding documents: {e}")
            raise

    def search(self, query: str, limit: int = 5) -> List[Dict[str, Any]]:
        """Semantic search. "score" is cosine similarity in [0, 1]."""
        try:
            if self.vector_store is None:
                self._init_vector_store()

            # +1 so the placeholder system document can never crowd out a real hit
            results = self.vector_store.similarity_search_with_score(query, k=limit + 1)

            formatted = []
            for doc, distance in results:
                if doc.metadata.get("type") == "system":
                    continue
                formatted.append({
                    "text": doc.page_content,
                    "score": distance_to_similarity(float(distance)),
                    "metadata": doc.metadata,
                })
            return formatted[:limit]
        except Exception as e:
            logger.error(f"Search error: {e}")
            return []

    def delete_collection(self):
        """Remove the persisted index and start empty (used before re-ingesting)."""
        try:
            for file in self.vector_store_path.glob("*"):
                if file.is_file():
                    file.unlink()
            self._create_new_vector_store()
            logger.info(f"Deleted and recreated vector store at {self.vector_store_path}")
        except Exception as e:
            logger.error(f"Collection deletion error: {e}")
            raise

    def get_collection_info(self) -> Dict[str, Any]:
        try:
            return {
                "vectors_count": self.count(),
                "status": "ready",
                "vector_size": getattr(self.vector_store.index, "d", None),
            }
        except Exception as e:
            logger.error(f"Collection info error: {e}")
            return {"error": str(e)}


vector_store = VectorStore()
