# Architecture

## Components

```
Browser (React + Vite + Tailwind)
   |  HTTPS/HTTP, X-API-Key header, SSE for streaming
   v
nginx (edge)  --/-->  frontend (static files)
   |
   +--/api/-->  FastAPI backend (uvicorn)
                  |-- middleware: trusted hosts, CORS, request tracing (X-Request-ID),
                  |   request logging, security headers, Prometheus metrics, rate limiting
                  |-- /api/v1 routes: chat, chat/stream, history, feedback, quote, health
                  |-- RAG: hybrid retriever -> relevance gate -> LLM generator
                  |-- persistence: SQLite (dev) or PostgreSQL (prod) via SQLAlchemy
                  `-- optional Redis: shared rate-limit counters / cache
Prometheus scrapes GET /metrics on the backend.
```

## Chat request flow

1. `POST /api/v1/chat` (or `/chat/stream` for Server-Sent Events) is authenticated by the `X-API-Key` header and validated (message length, session id format).
2. The last `MEMORY_WINDOW` (default 6) messages of the session are loaded from the database.
3. **Query rewriting** (`app/rag/query_rewriter.py`): if the session has history and the message looks like a follow-up ("and for third party?"), a small LLM call turns it into a standalone search query using the recent conversation. Standalone questions skip the call. On error or timeout it falls back to prefixing the previous user message. Only the retrieval query is rewritten; the generator still answers the original message.
4. **Retrieval** (`app/rag/retriever.py`) runs in a worker thread:
   - semantic search over FAISS (top 10, cosine similarity from normalized embeddings),
   - BM25 keyword search (top 5) over the same documents,
   - results are merged and de-duplicated, then ranked by a cross-encoder reranker (`ms-marco-MiniLM-L-6-v2`),
   - the **relevance gate** drops passages below `RERANK_MIN_SCORE`. If the reranker cannot load, ranking falls back to semantic similarity gated by `SIMILARITY_THRESHOLD`.
5. **Generation** (`app/rag/generator.py`): the retrieved passages go into the prompt. If nothing passed the gate, a different prompt tells the model it has no verified information and must not answer coverage, price, claim or policy questions from general knowledge; it may handle greetings and refer the user to customer service. The client retries transient errors and falls back across `LLM_FALLBACK_MODELS`.
6. The exchange is saved, and the answer plus up to 3 sources is returned (or streamed as `start`, `sources`, `token`, `end` / `error` events).

## Knowledge ingestion

`backend/scripts/ingest_data.py` reads CSV Q&A files and PDFs from `backend/data/` (see `backend/data/README.md`), chunks PDFs, embeds everything and writes a FAISS index to `backend/vector_store/`. The existing index is replaced only after documents were found. The API loads the index at startup, so restart it after ingesting. BM25 is rebuilt automatically whenever the loaded index changes.

## Configuration

All settings live in `backend/app/core/config.py` and can be set through environment variables or `backend/.env` (see `.env.example`). Notable ones:

| Setting | Purpose |
| --- | --- |
| `LLM_PROVIDER`, `GROQ_API_KEY` / `OPENAI_API_KEY`, `LLM_MODEL`, `LLM_FALLBACK_MODELS` | LLM access |
| `API_KEY` | Shared key checked on API calls. Must be changed when `ENVIRONMENT=production` |
| `DATABASE_URL`, `REDIS_URL` | Persistence and shared rate limiting |
| `TOP_K`, `RERANK_MIN_SCORE`, `SIMILARITY_THRESHOLD` | Retrieval size and relevance gates |
| `QUERY_REWRITE_ENABLED`, `REWRITE_MODEL`, `REWRITE_TIMEOUT` | Follow-up query rewriting (model defaults to the first fallback model) |
| `RATE_LIMIT_CHAT`, `RATE_LIMIT_DEFAULT` | Requests per minute per client |

## Evaluating retrieval

`backend/scripts/evaluate_retrieval.py` scores retrieval against labeled questions (`backend/eval/`) and sweeps the relevance thresholds, reporting recall, MRR and how often out-of-scope questions are correctly refused. It builds a throwaway index, so the real one is untouched. See `backend/eval/README.md`. Metrics to watch in Prometheus: `retrieval_no_context_total` and `query_rewrites_total{outcome}`.

## Known limitations

- **Gate thresholds are untuned.** The defaults are starting points. Run the evaluation script on your real data and questions to choose values, and use `LOG_LEVEL=DEBUG` to see each passage's score.
- **Rewriting adds latency on follow-ups.** One extra LLM round trip (bounded by `REWRITE_TIMEOUT`) before the first token, only when a message looks like a follow-up.
- **The API key is not a secret.** The browser bundle contains it, so it identifies the app but does not authenticate a person. Abuse protection rests on rate limiting; real user authentication would be needed for personal data.
- **Chat history is stored as typed.** Users may enter personal details; decide on retention and access rules before production use.
- **One index per process.** FAISS is loaded in memory by each worker; re-ingesting needs a restart.
