"""Build the vector index from the knowledge sources under settings.data_path.

Sources (all optional except that at least one document must be found):
  data/insurance_knowledge.csv        general Q&A (columns: type, category, question, answer)
  data/departments/*.csv              per-department Q&A (see data/templates/)
  data/docs/policy_documents/*.pdf    policy PDFs  (chunked, cited by file + page)
  data/docs/claim_guides/*.pdf        claim guide PDFs
  data/placeholder/*.csv              demo data, loaded only with --with-placeholder

Usage (from the backend/ directory):
  python scripts/ingest_data.py                     # real data only
  python scripts/ingest_data.py --with-placeholder  # real data + demo placeholders

The existing index is replaced only after documents were collected successfully.
Restart the API afterwards so it loads the new index.
"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent))

import argparse
import csv
import logging
from typing import Dict, List, Optional

logger = logging.getLogger(__name__)

# PDF source directories scanned relative to <data_path>/docs
PDF_DIRS = {
    "policy_documents": "policy",
    "claim_guides": "claim",
}


def load_pdf_data(pdf_dir: Path, doc_type: str, chunk_size: int = 512, chunk_overlap: int = 50):
    """Extract text from every PDF in a directory and chunk it.

    Returns documents with metadata {source, page, type} so retrieval can
    cite the originating file and page.
    """
    from langchain_text_splitters import RecursiveCharacterTextSplitter
    from pypdf import PdfReader

    splitter = RecursiveCharacterTextSplitter(
        chunk_size=chunk_size,
        chunk_overlap=chunk_overlap,
        separators=["\n\n", "\n", ". ", " "],
    )

    documents = []
    for pdf_path in sorted(pdf_dir.glob("*.pdf")):
        try:
            reader = PdfReader(str(pdf_path))
            for page_number, page in enumerate(reader.pages, start=1):
                text = (page.extract_text() or "").strip()
                if not text:
                    continue
                for chunk in splitter.split_text(text):
                    chunk = chunk.strip()
                    if chunk:
                        documents.append({
                            "text": chunk,
                            "metadata": {
                                "source": pdf_path.name,
                                "page": page_number,
                                "type": doc_type,
                            },
                        })
        except Exception as e:
            logger.error(f"Error loading PDF {pdf_path}: {e}")
    return documents


def load_department_csv(csv_path: Path, extra_metadata: Optional[Dict] = None):
    """Load one department knowledge CSV in the standard QA format.

    Expected columns: department, category, question, answer
    Optional columns: keywords, last_reviewed, owner.
    Rows missing a question or answer are skipped.
    """
    documents = []
    try:
        # utf-8-sig tolerates the BOM Excel adds when saving CSVs
        with open(csv_path, "r", encoding="utf-8-sig", newline="") as f:
            reader = csv.DictReader(f)
            for row in reader:
                question = (row.get("question") or "").strip()
                answer = (row.get("answer") or "").strip()
                if not question or not answer:
                    continue

                text_parts = [f"Question: {question}", f"Answer: {answer}"]
                keywords = (row.get("keywords") or "").strip()
                if keywords:
                    text_parts.append(f"Keywords: {keywords}")

                metadata = {
                    "type": (row.get("department") or "general").strip(),
                    "category": (row.get("category") or "insurance").strip(),
                    "source": csv_path.name,
                }
                metadata.update(extra_metadata or {})
                documents.append({"text": "\n".join(text_parts), "metadata": metadata})
        return documents
    except Exception as e:
        logger.error(f"Error loading department CSV {csv_path}: {e}")
        return []


def load_csv_data(csv_path: Path):
    """Load the general knowledge CSV (one document per row)."""
    documents = []
    try:
        with open(csv_path, "r", encoding="utf-8-sig", newline="") as f:
            reader = csv.DictReader(f)
            for row in reader:
                text_parts = []
                metadata = {
                    "type": row.get("type", "general"),
                    "category": row.get("category", "insurance"),
                    "source": str(csv_path.name),
                }

                for key, value in row.items():
                    if value and isinstance(value, str) and value.strip():
                        text_parts.append(f"{key}: {value.strip()}")

                if text_parts:
                    documents.append({
                        "text": "\n".join(text_parts),
                        "metadata": metadata,
                    })
        return documents
    except Exception as e:
        logger.error(f"Error loading CSV {csv_path}: {e}")
        return []


def _is_real_department_file(path: Path) -> bool:
    name = path.name.lower()
    return "sample" not in name and "template" not in name


def collect_documents(
    data_path: Path,
    include_placeholder: bool = False,
    chunk_size: int = 512,
    chunk_overlap: int = 50,
    log=print,
) -> List[Dict]:
    """Gather documents from every source without touching the vector store."""
    all_docs: List[Dict] = []

    kb_path = data_path / "insurance_knowledge.csv"
    if kb_path.exists():
        docs = load_csv_data(kb_path)
        all_docs.extend(docs)
        log(f"Loaded {len(docs)} documents from {kb_path.name}")
    else:
        log(f"Skipping {kb_path.name} (not found)")

    dept_dir = data_path / "departments"
    if dept_dir.is_dir():
        dept_files = [p for p in sorted(dept_dir.glob("*.csv")) if _is_real_department_file(p)]
        for csv_path in dept_files:
            docs = load_department_csv(csv_path)
            if docs:
                all_docs.extend(docs)
                log(f"Loaded {len(docs)} Q&A entries from departments/{csv_path.name}")
            else:
                log(f"No usable rows in departments/{csv_path.name}")
        if not dept_files:
            log("No department CSV files found in data/departments")

    for dir_name, doc_type in PDF_DIRS.items():
        pdf_dir = data_path / "docs" / dir_name
        if not pdf_dir.is_dir():
            log(f"Skipping missing PDF directory: docs/{dir_name}")
            continue
        docs = load_pdf_data(pdf_dir, doc_type, chunk_size, chunk_overlap)
        if docs:
            all_docs.extend(docs)
            log(f"Loaded {len(docs)} chunks from docs/{dir_name}")
        else:
            log(f"No PDF documents found in docs/{dir_name}")

    if include_placeholder:
        placeholder_dir = data_path / "placeholder"
        placeholder_files = sorted(placeholder_dir.glob("*.csv")) if placeholder_dir.is_dir() else []
        for csv_path in placeholder_files:
            docs = load_department_csv(csv_path, extra_metadata={"placeholder": True})
            all_docs.extend(docs)
            log(f"Loaded {len(docs)} PLACEHOLDER entries from placeholder/{csv_path.name}")
        if not placeholder_files:
            log("No placeholder CSV files found in data/placeholder")

    return all_docs


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="Ingest knowledge into the vector store.")
    parser.add_argument(
        "--with-placeholder",
        action="store_true",
        help="also load demo data from data/placeholder/ (never use in production)",
    )
    args = parser.parse_args(argv)

    from app.core.config import settings

    print("Starting data ingestion...")
    all_docs = collect_documents(
        settings.data_path,
        include_placeholder=args.with_placeholder,
        chunk_size=settings.chunk_size,
        chunk_overlap=settings.chunk_overlap,
    )

    # Abort BEFORE touching the existing index so a bad run cannot wipe it.
    if not all_docs:
        print("No documents found. Existing index left untouched.")
        print("Add data (see backend/data/README.md) or pass --with-placeholder for demo data.")
        return 1

    from app.rag.vector_store import vector_store

    vector_store.delete_collection()
    count = vector_store.upsert_documents(all_docs)
    print(f"Ingested {count} documents into {vector_store.vector_store_path}")
    print(f"Collection: {vector_store.get_collection_info()}")
    print("Restart the API so it loads the new index.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
