# Knowledge data

Everything the chatbot knows comes from this folder. The index is built by
`scripts/ingest_data.py` and the API only answers product, coverage, claims and
policy questions from what was ingested.

```
data/
  insurance_knowledge.csv        general Q&A         (columns: type, category, question, answer)
  departments/*.csv              per-department Q&A  (columns: see templates/)
  docs/policy_documents/*.pdf    policy PDFs         (chunked, cited by file name + page)
  docs/claim_guides/*.pdf        claim guide PDFs
  placeholder/*.csv              DEMO DATA, loaded only with --with-placeholder
  templates/                     blank CSV templates to copy from
```

## Loading data

From the `backend/` directory:

```bash
python scripts/ingest_data.py                      # real data only
python scripts/ingest_data.py --with-placeholder   # real data + demo placeholders
```

Then restart the API so it loads the new index. Ingestion replaces the existing
index only after documents were found, so a run with no data changes nothing.

## Adding real data

- **Q&A from a department:** copy `templates/department_knowledge_template.csv`
  to `departments/<name>.csv` and fill it in. One row per customer question,
  with an authoritative 2-4 sentence answer. Files with `sample` or `template`
  in the name are skipped.
- **PDFs:** drop them in `docs/policy_documents/` or `docs/claim_guides/`.
  Scanned PDFs without a text layer produce nothing; run OCR first.
- **Placeholder data:** the files in `placeholder/` are generic explanations
  written for demos and testing. Do not ship them to customers. Every ingested
  placeholder passage is tagged `placeholder: true` and its source name starts
  with `placeholder_`, so it is visible in citations.

## Keep real data out of git

This repository may be public. `.gitignore` excludes `departments/*.csv`
(except `*.sample.csv`), `docs/**/*.pdf`, the generated `vector_store/` index
and the SQLite database (which stores chat history). Remove those rules only
if you are sure the material is safe to publish.

## After changing data

Re-run ingestion. If you change `EMBEDDING_MODEL` you must re-ingest, because
the index stores vectors from the old model.
