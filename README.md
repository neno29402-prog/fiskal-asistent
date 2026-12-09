# Fiskal Asistent

**LLM-powered RAG assistant for Croatian fiscalization law** — ask questions in Croatian about
receipt fiscalization (JIR, ZKI, e-invoicing, deadlines) and get answers grounded in the official
regulations, with clickable citations to the source document and page.

![screenshot](docs/screenshot.png)

## Highlights

- **Hybrid retrieval** — pgvector semantic search + PostgreSQL full-text search, merged with
  Reciprocal Rank Fusion (RRF). Vectors catch meaning, full-text catches exact terms (JIR, ZKI, OIB).
- **Domain query expansion** — acronym glossary expands `ZKI` → *zaštitni kod izdavatelja*, because
  the regulations mostly use the full term.
- **Multilingual embeddings** — `bge-m3` via Ollama (local, free). The ingest pipeline detects an
  embedding-dimension change and migrates the vector column automatically.
- **Grounded answers with citations** — the model must answer only from retrieved sources and cite
  them as `[n]`; it says so when the answer is not in the documents instead of hallucinating.
- **Pluggable LLM providers** — one `.env` switch between local **Ollama**, **Anthropic Claude**,
  or any **OpenAI-compatible** API (Google Gemini, Groq, OpenAI, OpenRouter).
- **End-to-end streaming** — tokens stream FastAPI → Node gateway → browser over SSE; upstream
  requests are cancelled when the user closes the tab.
- **Production-minded gateway** — input validation (zod), per-IP rate limiting, structured JSON logs
  with request id, time-to-first-token and token counts.

## Architecture

```
Browser ──POST /api/ask──▶ Node.js/TypeScript gateway :3000 ──POST /ask/stream──▶ FastAPI :8000
        ◀──── SSE ───────   (validation, rate limit, logs)  ◀──── SSE ──────────   │
                                                                                   ├─ PostgreSQL + pgvector
                                                                                   │   hybrid search (RRF)
                                                                                   ├─ Ollama: bge-m3 embeddings
                                                                                   └─ LLM: Ollama | Claude | Gemini/Groq
```

| Layer | Tech |
|---|---|
| Ingestion | Python, pypdf, chunking on paragraph/sentence boundaries, SHA-256 change detection |
| Storage | PostgreSQL 16 + pgvector (HNSW, cosine) + GIN full-text index |
| RAG API | FastAPI, psycopg 3 connection pool, httpx async streaming |
| Gateway | Node.js 20+, TypeScript, Express, zod |
| UI | Vanilla JS chat with SSE parser, clickable citations, dark mode |
| Infra | Docker Compose, one-click Windows setup scripts |

## Quick start (Windows)

1. Put fiscalization PDFs into `docs/` (Zakon o fiskalizaciji NN 89/25, Pravilnik NN 153/25, Porezna uprava guides).
2. Run `setup.bat` — installs Docker Desktop, Python, Node.js and Ollama if missing, starts the DB,
   pulls models, installs packages and imports the documents.
3. Copy `.env.example` to `rag/.env` and set the LLM provider + API key (see below).
4. Run `start.bat` → opens http://localhost:3000

Manual (any OS):

```bash
docker compose up -d db
ollama pull bge-m3
cd rag && python -m venv .venv && . .venv/bin/activate && pip install -r requirements.txt
cp ../.env.example .env && python ingest.py ../docs
uvicorn app:app --port 8000
cd ../gateway && npm install && npm run dev
```

## LLM provider configuration (`rag/.env`)

```ini
# Free: Google Gemini via OpenAI-compatible endpoint
LLM_PROVIDER=openai
OPENAI_BASE_URL=https://generativelanguage.googleapis.com/v1beta/openai
OPENAI_MODEL=gemini-flash-latest
OPENAI_API_KEY=...

# Or: Anthropic Claude
LLM_PROVIDER=anthropic
ANTHROPIC_MODEL=claude-haiku-5-5
ANTHROPIC_API_KEY=...

# Or: fully local, no API key (slow on CPU)
LLM_PROVIDER=ollama
LLM_MODEL=qwen2.5:7b
```

## API

| Endpoint | Description |
|---|---|
| `GET /health` | DB, Ollama, chunk count, active LLM |
| `POST /ask` | `{"question": "..."}` → answer + sources (JSON) |
| `POST /ask/stream` | SSE events: `sources` → `token`… → `done` / `error` |

## Lessons learned

- **Croatian needs multilingual embeddings** — an English-centric embedding model retrieved
  irrelevant chunks; switching to `bge-m3` fixed recall.
- **Full-text query semantics matter** — `websearch_to_tsquery` ANDs every word, so natural
  questions matched nothing; an OR query of non-stopword terms fixed it.
- **psycopg async does not work with Windows' ProactorEventLoop** — DB access runs on a sync pool
  in a threadpool instead.
- **Small local models hallucinate in Croatian** — a 3B model invented expansions of JIR/ZKI;
  grounding rules + a stronger hosted model produce correct, cited answers.

## Roadmap

- [x] PDF ingestion, hybrid search, cited answers
- [x] Node/TS gateway with SSE streaming and chat UI
- [x] Pluggable LLM providers (Ollama / Claude / OpenAI-compatible)
- [ ] POS sales CSV import with schema validation + natural-language analytics
- [ ] Evaluation set + Langfuse tracing (offline evals, answer grading)
