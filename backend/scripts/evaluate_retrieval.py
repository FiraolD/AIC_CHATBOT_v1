"""Measure retrieval quality and find good relevance-gate thresholds.

For every labeled question the retriever's candidates are ranked WITHOUT the
gate, then each possible threshold is applied offline. A threshold is good if it
keeps the right passage for in-scope questions and keeps nothing for
out-of-scope ones (so the bot declines instead of guessing).

Usage, from the backend/ directory:
    python scripts/evaluate_retrieval.py --with-placeholder
    python scripts/evaluate_retrieval.py --dataset eval/my_cases.jsonl
    python scripts/evaluate_retrieval.py --with-placeholder --rewrite   # also test follow-up rewriting
    python scripts/evaluate_retrieval.py --no-rerank                    # evaluate the similarity fallback
    python scripts/evaluate_retrieval.py --json report.json

Dataset format, one JSON object per line (see eval/README.md):
    {"id": "...", "category": "in_scope|follow_up|out_of_scope",
     "question": "...", "expect": "text a relevant passage contains" | null,
     "history": [{"role": "user", "content": "..."}]}      # optional

A throwaway index is built from the configured data, so your real index is
never touched. Needs the embedding model (downloaded on first use).
"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent))

import argparse
import asyncio
import json
import tempfile
from typing import Any, Callable, Dict, List, Optional, Sequence

DEFAULT_DATASET = Path(__file__).parent.parent / "eval" / "retrieval_eval.jsonl"


# ---------------------------------------------------------------------- #
# Data
# ---------------------------------------------------------------------- #
def load_cases(path: Path) -> List[Dict[str, Any]]:
    cases = []
    with open(path, "r", encoding="utf-8-sig") as f:
        for line_no, line in enumerate(f, 1):
            line = line.strip()
            if not line or line.startswith("#"):
                continue
            case = json.loads(line)
            for key in ("id", "question"):
                if not case.get(key):
                    raise ValueError(f"{path}:{line_no}: missing '{key}'")
            case.setdefault("expect", None)
            case.setdefault("category", "in_scope" if case["expect"] else "out_of_scope")
            cases.append(case)
    return cases


def _matches(text: str, expect: Optional[str]) -> bool:
    return bool(expect) and expect.lower() in text.lower()


# ---------------------------------------------------------------------- #
# Ranking and metrics
# ---------------------------------------------------------------------- #
def collect_rankings(
    retriever,
    cases: Sequence[Dict[str, Any]],
    rewrite: Optional[Callable[[str, list], str]] = None,
) -> List[Dict[str, Any]]:
    """Rank candidates (ungated) for every case."""
    rankings = []
    for case in cases:
        query = case["question"]
        if rewrite is not None and case.get("history"):
            query = rewrite(query, case["history"])
        ranked, mode = retriever.inspect(query)
        rankings.append({
            "case": case,
            "query": query,
            "mode": mode,
            "ranked": [
                {
                    "gate_score": float(item["gate_score"]),
                    "text": item["text"],
                    "relevant": _matches(item["text"], case.get("expect")),
                }
                for item in ranked
            ],
        })
    return rankings


def evaluate_at(rankings: Sequence[Dict[str, Any]], threshold: float) -> Dict[str, Any]:
    """Metrics if the gate were set to `threshold`."""
    hit_k = hit_1 = rr_sum = 0.0
    refusals = 0
    n_in = n_out = 0
    for r in rankings:
        kept = [x for x in r["ranked"] if x["gate_score"] >= threshold]
        if r["case"]["expect"]:
            n_in += 1
            first = next((i for i, x in enumerate(kept, 1) if x["relevant"]), None)
            if first is not None:
                hit_k += 1
                rr_sum += 1.0 / first
                hit_1 += 1 if first == 1 else 0
        else:
            n_out += 1
            refusals += 1 if not kept else 0

    recall = hit_k / n_in if n_in else None
    refusal = refusals / n_out if n_out else None
    parts = [v for v in (recall, refusal) if v is not None]
    return {
        "threshold": threshold,
        "recall_at_k": recall,
        "hit_at_1": hit_1 / n_in if n_in else None,
        "mrr": rr_sum / n_in if n_in else None,
        "out_of_scope_refusal": refusal,
        "balanced": sum(parts) / len(parts) if parts else 0.0,
        "n_in_scope": n_in,
        "n_out_of_scope": n_out,
    }


def threshold_grid(mode: str) -> List[float]:
    if mode == "rerank":  # cross-encoder logits, roughly -11..+10
        return [round(-8 + 0.5 * i, 2) for i in range(0, 28)]  # -8.0 .. 5.5
    return [round(0.05 * i, 2) for i in range(1, 19)]          # 0.05 .. 0.90


def sweep(rankings: Sequence[Dict[str, Any]], thresholds: Sequence[float]) -> List[Dict[str, Any]]:
    return [evaluate_at(rankings, t) for t in thresholds]


def recommend(rows: Sequence[Dict[str, Any]]) -> Dict[str, Any]:
    """Pick the middle of the plateau of best balanced scores (more robust than an edge)."""
    best = max(r["balanced"] for r in rows)
    plateau = [r for r in rows if abs(r["balanced"] - best) < 1e-9]
    return plateau[len(plateau) // 2]


def is_degenerate(row: Dict[str, Any]) -> bool:
    """True if the row answers (almost) nothing or (almost) everything.

    Refusing every question still scores 0.5 on the balanced metric, so a high
    balanced score alone does not prove the retriever separates good matches
    from bad ones.
    """
    values = [v for v in (row["recall_at_k"], row["out_of_scope_refusal"]) if v is not None]
    return len(values) == 2 and min(values) < 0.5


def build_report(rankings, mode: str) -> Dict[str, Any]:
    rows = sweep(rankings, threshold_grid(mode))
    recommended = recommend(rows)
    return {
        "mode": mode,
        "rows": rows,
        "recommended": recommended,
        "degenerate": is_degenerate(recommended),
    }


# ---------------------------------------------------------------------- #
# Output
# ---------------------------------------------------------------------- #
def _score(value) -> str:
    return "n/a" if value is None else f"{value:.2f}"


def _fmt(value) -> str:
    return "  -  " if value is None else f"{value:5.2f}"


def print_report(report, rankings, current_threshold: float) -> None:
    mode = report["mode"]
    setting = "RERANK_MIN_SCORE" if mode == "rerank" else "SIMILARITY_THRESHOLD"
    print(f"\nRanking mode: {mode}  (gate setting: {setting}, currently {current_threshold})")
    print(f"{'threshold':>9} {'recall@k':>9} {'hit@1':>6} {'MRR':>6} {'refuse OOS':>11} {'balanced':>9}")
    rec = report["recommended"]["threshold"]
    for r in report["rows"]:
        marks = ""
        if r["threshold"] == rec:
            marks += "  <- recommended"
        if abs(r["threshold"] - current_threshold) < 1e-9:
            marks += "  <- current"
        print(
            f"{r['threshold']:9.2f} {_fmt(r['recall_at_k']):>9} {_fmt(r['hit_at_1']):>6} "
            f"{_fmt(r['mrr']):>6} {_fmt(r['out_of_scope_refusal']):>11} {r['balanced']:9.2f}{marks}"
        )

    if report["degenerate"]:
        print(
            "\nWARNING: no threshold both keeps the right passages and rejects unrelated questions "
            "(the best one answers almost nothing or almost everything). Retrieval itself is weak for "
            "this data and model: improve the knowledge data, the embedding model or the labels "
            "before relying on a threshold."
        )

    # Questions the recommended gate gets wrong, to guide data fixes
    print(f"\nMisses at threshold {rec}:")
    misses = 0
    shown = 0
    max_shown = 15
    for r in rankings:
        kept = [x for x in r["ranked"] if x["gate_score"] >= rec]
        case = r["case"]
        if case["expect"] and not any(x["relevant"] for x in kept):
            misses += 1
            best = r["ranked"][0]["gate_score"] if r["ranked"] else None
            why = "no candidate" if not r["ranked"] else (
                "right passage ranked but gated out" if any(x["relevant"] for x in r["ranked"])
                else "right passage not retrieved"
            )
            line = f"  [missed]   {case['id']}: {case['question']!r} -> {why} (top score {_score(best)})"
        elif not case["expect"] and kept:
            misses += 1
            line = f"  [answered] {case['id']}: {case['question']!r} -> kept {len(kept)} passage(s), top {kept[0]['gate_score']:.2f}"
        else:
            continue
        if shown < max_shown:
            print(line)
            shown += 1
    if misses > shown:
        print(f"  ... and {misses - shown} more (use --json for the full report)")
    if not misses:
        print("  none")
    n = report["recommended"]["n_in_scope"] + report["recommended"]["n_out_of_scope"]
    print(f"\nBased on {n} labeled questions: treat the recommendation as a starting point, "
          f"and add cases from real user questions before trusting it.")


# ---------------------------------------------------------------------- #
# CLI
# ---------------------------------------------------------------------- #
def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--dataset", type=Path, default=DEFAULT_DATASET)
    parser.add_argument("--with-placeholder", action="store_true", help="include data/placeholder/ in the index")
    parser.add_argument("--no-rerank", action="store_true", help="skip the cross-encoder (evaluate the similarity fallback)")
    parser.add_argument("--rewrite", action="store_true", help="rewrite follow-ups with the LLM (needs an API key)")
    parser.add_argument("--json", type=Path, help="also write the full report as JSON")
    args = parser.parse_args(argv)

    from app.core.config import settings
    from scripts.ingest_data import collect_documents  # noqa: E402

    cases = load_cases(args.dataset)
    docs = collect_documents(
        settings.data_path, include_placeholder=args.with_placeholder,
        chunk_size=settings.chunk_size, chunk_overlap=settings.chunk_overlap, log=lambda *_: None,
    )
    if not docs:
        print("No documents to evaluate against. Add data or pass --with-placeholder.")
        return 1

    from app.rag import vector_store as vs_module
    from app.rag.retriever import Retriever

    with tempfile.TemporaryDirectory() as tmp:
        store = vs_module.VectorStore(embeddings=vs_module.vector_store.embeddings, path=Path(tmp) / "index")
        store.upsert_documents(docs)
        retriever = Retriever(store=store)
        if args.no_rerank:
            retriever._rerank_failed = True

        rewrite_fn = None
        if args.rewrite:
            from app.rag.query_rewriter import query_rewriter

            def rewrite_fn(question, history):
                return asyncio.run(query_rewriter.rewrite(question, history))

        print(f"Evaluating {len(cases)} questions against {len(docs)} passages...")
        rankings = collect_rankings(retriever, cases, rewrite_fn)

    mode = rankings[0]["mode"] if rankings else "similarity"
    report = build_report(rankings, mode)
    current = settings.rerank_min_score if mode == "rerank" else settings.similarity_threshold
    print_report(report, rankings, current)

    if args.json:
        args.json.write_text(json.dumps(report, indent=2), encoding="utf-8")
        print(f"Wrote {args.json}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
