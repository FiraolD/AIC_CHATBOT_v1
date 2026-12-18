# Retrieval evaluation

`retrieval_eval.jsonl` holds labeled questions. `scripts/evaluate_retrieval.py`
uses them to measure retrieval and to suggest values for `RERANK_MIN_SCORE` /
`SIMILARITY_THRESHOLD`.

```bash
cd backend
python scripts/evaluate_retrieval.py --with-placeholder          # demo data
python scripts/evaluate_retrieval.py --dataset eval/my_cases.jsonl   # your own cases, your real data
python scripts/evaluate_retrieval.py --with-placeholder --rewrite    # also exercise follow-up rewriting
```

Each line is one JSON object:

| Field | Meaning |
| --- | --- |
| `id` | Unique name |
| `category` | `in_scope`, `follow_up` (needs `history`) or `out_of_scope` |
| `question` | What the user asks |
| `expect` | Text a relevant passage contains (case-insensitive), or `null` if the bot should have no answer |
| `history` | Optional earlier turns: `[{"role": "user", "content": "..."}]` |

For real data, write cases from real customer questions and pick `expect`
strings that identify the correct passage. Include out-of-scope questions so the
threshold is not tuned to answer everything. The shipped cases only match the
placeholder data, and a few dozen questions give a rough guide, not a guarantee.
