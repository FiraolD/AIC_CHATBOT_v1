"""Ingestion script: source discovery, placeholder handling, no-wipe safety."""
import importlib.util
from pathlib import Path

import pytest

from app.core.config import settings
from conftest import BACKEND_DIR


def _load_ingest_module():
    spec = importlib.util.spec_from_file_location(
        "ingest_data_under_test", BACKEND_DIR / "scripts" / "ingest_data.py"
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


ingest = _load_ingest_module()

DEPT_HEADER = "department,category,question,answer,keywords,last_reviewed,owner\n"


def _write(path: Path, text: str, encoding="utf-8"):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding=encoding)


@pytest.fixture
def data_dir(tmp_path):
    _write(
        tmp_path / "insurance_knowledge.csv",
        "type,question,answer\nClaims,How to claim?,Call support.\n",
    )
    _write(
        tmp_path / "departments" / "claims.csv",
        DEPT_HEADER + "Claims,Filing,How do I file?,Fill the form.,claim; form,2026-01-01,Ana\n",
    )
    # Must be skipped: sample and template files are documentation, not data
    _write(
        tmp_path / "departments" / "claims.sample.csv",
        DEPT_HEADER + "Claims,Filing,Sample q?,Sample a.,,,\n",
    )
    _write(
        tmp_path / "departments" / "department_knowledge_template.csv",
        DEPT_HEADER + "<Dept>,<Topic>,<Question>,<Answer>,,,\n",
    )
    _write(
        tmp_path / "placeholder" / "placeholder_demo.csv",
        DEPT_HEADER + "General,Basics,What is a premium?,The price of cover.,premium,PLACEHOLDER,PLACEHOLDER\n",
    )
    return tmp_path


def test_collects_real_sources_and_skips_samples_templates_and_placeholders(data_dir):
    docs = ingest.collect_documents(data_dir, log=lambda *_: None)

    texts = [d["text"] for d in docs]
    assert any("How to claim?" in t for t in texts)
    assert any("How do I file?" in t for t in texts)
    assert not any("Sample q?" in t for t in texts)
    assert not any("<Question>" in t for t in texts)
    assert not any("premium" in t.lower() and "price of cover" in t for t in texts)
    assert not any(d["metadata"].get("placeholder") for d in docs)


def test_placeholder_data_is_included_only_on_request_and_is_tagged(data_dir):
    docs = ingest.collect_documents(data_dir, include_placeholder=True, log=lambda *_: None)

    placeholders = [d for d in docs if d["metadata"].get("placeholder")]
    assert len(placeholders) == 1
    assert placeholders[0]["metadata"]["source"] == "placeholder_demo.csv"
    assert "price of cover" in placeholders[0]["text"]


def test_department_csv_with_excel_bom_is_read(tmp_path):
    _write(
        tmp_path / "departments" / "life.csv",
        DEPT_HEADER + "Life,Basics,What is term life?,Cover for a fixed period.,,,\n",
        encoding="utf-8-sig",
    )
    docs = ingest.collect_documents(tmp_path, log=lambda *_: None)
    assert len(docs) == 1
    assert docs[0]["metadata"]["type"] == "Life"


def test_rows_missing_question_or_answer_are_skipped(tmp_path):
    _write(
        tmp_path / "departments" / "x.csv",
        DEPT_HEADER + "A,B,,No question here,,,\nA,B,No answer here,,,,\nA,B,Good?,Yes.,,,\n",
    )
    docs = ingest.collect_documents(tmp_path, log=lambda *_: None)
    assert len(docs) == 1
    assert "Good?" in docs[0]["text"]


def test_empty_data_dir_collects_nothing(tmp_path):
    assert ingest.collect_documents(tmp_path, include_placeholder=True, log=lambda *_: None) == []


def test_main_with_no_data_aborts_before_touching_the_index(tmp_path, monkeypatch, capsys):
    """Regression: the old script wiped the existing index before checking for data.

    conftest replaces app.rag.vector_store with a stub that has no
    delete_collection, so reaching it would raise AttributeError.
    """
    monkeypatch.setattr(settings, "data_path", tmp_path)

    assert ingest.main([]) == 1
    assert "left untouched" in capsys.readouterr().out


def test_shipped_placeholder_data_parses_and_is_complete():
    docs = ingest.collect_documents(
        BACKEND_DIR / "data", include_placeholder=True, log=lambda *_: None
    )
    placeholders = [d for d in docs if d["metadata"].get("placeholder")]

    assert len(placeholders) >= 24
    assert all(d["metadata"]["source"].startswith("placeholder_") for d in placeholders)
    assert all("Answer:" in d["text"] and "Question:" in d["text"] for d in placeholders)
