"""Evaluation tooling: dataset integrity, metric math and an end-to-end run."""
import importlib.util
import json

import pytest

pytest.importorskip("faiss")
pytest.importorskip("langchain_community")

from conftest import BACKEND_DIR  # noqa: E402
from fakes import FakeEmbeddings, load_vector_store_module  # noqa: E402

DATASET = BACKEND_DIR / "eval" / "retrieval_eval.jsonl"


def _load(name, relative):
    spec = importlib.util.spec_from_file_location(name, BACKEND_DIR / relative)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


ev = _load("evaluate_retrieval_under_test", "scripts/evaluate_retrieval.py")
ingest = _load("ingest_for_eval_test", "scripts/ingest_data.py")


def _ranking(expect, scores_and_relevance):
    return {
        "case": {"id": "x", "question": "q", "expect": expect},
        "query": "q",
        "mode": "rerank",
        "ranked": [
            {"gate_score": s, "text": "t", "relevant": rel} for s, rel in scores_and_relevance
        ],
    }


# ------------------------------------------------------------------ #
# Shipped dataset
# ------------------------------------------------------------------ #
def test_dataset_is_well_formed():
    cases = ev.load_cases(DATASET)
    ids = [c["id"] for c in cases]

    assert len(ids) == len(set(ids)), "duplicate case ids"
    assert {c["category"] for c in cases} == {"in_scope", "follow_up", "out_of_scope"}
    assert all(c["expect"] for c in cases if c["category"] != "out_of_scope")
    assert all(c["expect"] is None for c in cases if c["category"] == "out_of_scope")
    assert all(c["history"] for c in cases if c["category"] == "follow_up")


def test_every_expectation_exists_in_the_placeholder_data():
    """Guards against the dataset drifting away from the shipped placeholder passages."""
    docs = ingest.collect_documents(BACKEND_DIR / "data", include_placeholder=True, log=lambda *_: None)
    corpus = [d["text"].lower() for d in docs if d["metadata"].get("placeholder")]

    for case in ev.load_cases(DATASET):
        if case["expect"]:
            assert any(case["expect"].lower() in text for text in corpus), case["id"]


def test_load_cases_rejects_rows_without_a_question(tmp_path):
    bad = tmp_path / "bad.jsonl"
    bad.write_text(json.dumps({"id": "a"}) + "\n", encoding="utf-8")
    with pytest.raises(ValueError):
        ev.load_cases(bad)


# ------------------------------------------------------------------ #
# Metric math
# ------------------------------------------------------------------ #
def test_in_scope_metrics_depend_on_the_threshold():
    rankings = [_ranking("x", [(5.0, False), (3.0, True)])]  # relevant passage is ranked 2nd

    low = ev.evaluate_at(rankings, 0.0)
    assert low["recall_at_k"] == 1.0
    assert low["hit_at_1"] == 0.0
    assert low["mrr"] == 0.5

    gated_out = ev.evaluate_at(rankings, 4.0)  # only the irrelevant passage survives
    assert gated_out["recall_at_k"] == 0.0
    assert gated_out["mrr"] == 0.0


def test_out_of_scope_refusal_needs_every_passage_gated_out():
    rankings = [_ranking(None, [(-1.0, False)])]

    assert ev.evaluate_at(rankings, -2.0)["out_of_scope_refusal"] == 0.0
    assert ev.evaluate_at(rankings, 0.0)["out_of_scope_refusal"] == 1.0


def test_balanced_score_averages_recall_and_refusal():
    rankings = [
        _ranking("x", [(2.0, True)]),
        _ranking(None, [(2.0, False)]),
    ]
    row = ev.evaluate_at(rankings, 0.0)   # recall 1.0, refusal 0.0
    assert row["balanced"] == 0.5


def test_recommendation_is_the_middle_of_the_best_plateau():
    rows = [
        {"threshold": 0.0, "balanced": 0.6},
        {"threshold": 1.0, "balanced": 0.9},
        {"threshold": 2.0, "balanced": 0.9},
        {"threshold": 3.0, "balanced": 0.9},
        {"threshold": 4.0, "balanced": 0.4},
    ]
    assert ev.recommend(rows)["threshold"] == 2.0


def test_refusing_everything_is_flagged_as_degenerate():
    # The right passage scores below unrelated junk: no threshold can separate them
    rankings = [
        _ranking("x", [(-5.0, True)]),
        _ranking(None, [(2.0, False)]),
    ]
    report = ev.build_report(rankings, "rerank")

    assert report["degenerate"] is True


def test_a_separable_dataset_is_not_degenerate():
    rankings = [
        _ranking("x", [(4.0, True)]),
        _ranking(None, [(-6.0, False)]),
    ]
    report = ev.build_report(rankings, "rerank")

    assert report["degenerate"] is False
    assert report["recommended"]["recall_at_k"] == 1.0
    assert report["recommended"]["out_of_scope_refusal"] == 1.0


def test_metrics_are_none_when_a_category_is_absent():
    row = ev.evaluate_at([_ranking("x", [(1.0, True)])], 0.0)
    assert row["out_of_scope_refusal"] is None
    assert row["balanced"] == 1.0


# ------------------------------------------------------------------ #
# End to end (real FAISS + BM25, fake embeddings)
# ------------------------------------------------------------------ #
def test_end_to_end_report_over_the_shipped_dataset(monkeypatch, tmp_path):
    from app.rag.retriever import Retriever

    vs = load_vector_store_module(monkeypatch)
    store = vs.VectorStore(embeddings=FakeEmbeddings(), path=tmp_path / "index")
    docs = ingest.collect_documents(BACKEND_DIR / "data", include_placeholder=True, log=lambda *_: None)
    store.upsert_documents([d for d in docs if d["metadata"].get("placeholder")])

    retriever = Retriever(store=store)
    retriever._rerank_failed = True          # force the similarity path: no model download
    cases = ev.load_cases(DATASET)

    rankings = ev.collect_rankings(retriever, cases)
    report = ev.build_report(rankings, rankings[0]["mode"])

    assert len(rankings) == len(cases)
    assert report["mode"] == "similarity"
    assert report["recommended"]["threshold"] in [r["threshold"] for r in report["rows"]]
    # The injected store was used (not the module singleton) and ranking is ungated
    assert any(r["ranked"] for r in rankings)
    assert all(0.0 <= x["gate_score"] <= 1.0 for r in rankings for x in r["ranked"])


def test_follow_up_rewrite_hook_changes_the_query(monkeypatch, tmp_path):
    from app.rag.retriever import Retriever

    vs = load_vector_store_module(monkeypatch)
    store = vs.VectorStore(embeddings=FakeEmbeddings(), path=tmp_path / "index")
    store.upsert_documents([{"text": "Question: third-party cover\nAnswer: x", "metadata": {"source": "s"}}])
    retriever = Retriever(store=store)
    retriever._rerank_failed = True

    case = {"id": "f", "question": "and that one?", "expect": "third-party", "category": "follow_up",
            "history": [{"role": "user", "content": "motor?"}]}
    rankings = ev.collect_rankings(retriever, [case], rewrite=lambda q, h: "third-party cover")

    assert rankings[0]["query"] == "third-party cover"
    assert rankings[0]["ranked"][0]["relevant"] is True
