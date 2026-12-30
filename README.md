# Fiskal Asistent

[![CI](https://github.com/neno29402-prog/fiskal-asistent/actions/workflows/ci.yml/badge.svg)](https://github.com/neno29402-prog/fiskal-asistent/actions/workflows/ci.yml)

**LLM-powered RAG assistant for Croatian fiscalization law** — ask questions in Croatian about
receipt fiscalization (JIR, ZKI, e-invoicing, deadlines) and get answers grounded in the official
regulations, with clickable citations to the source document and page.

![screenshot](docs/screenshot.png)

**Demo video (1 min):** [docs/demo.mp4](docs/demo.mp4)

| Sales analytics (text-to-SQL) | Built into a Tauri POS (demo data) |
| --- | --- |
| ![sales](docs/screenshot-sales.png) | ![pos](docs/screenshot-pos.png) |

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
  or any **OpenAI-compatible** API (Google Gemini, Groq, OpenAI, OpenRouter), with retry/backoff,
  model fallback and a circuit breaker.
- **End-to-end streaming** — tokens stream FastAPI → Node gateway → browser over SSE; upstream
  requests are cancelled when the user closes the tab.
- **Natural-language analytics over POS sales** — "Which item sells best on Fridays?" → the LLM writes
  SQL, which is statically validated (single SELECT, no DDL/DML/system catalogs) and executed as a
  **read-only DB role** inside a READ ONLY transaction with a statement timeout; one automatic
  self-correction on SQL errors. CSV import with schema validation (`;`/`,`, decimal comma, cp1250,
  per-row error report, idempotent re-import).
- **Offline evaluation** — `eval.py` runs a labelled question set and reports retrieval hit@k,
  keyword correctness, citation validity, abstention on out-of-scope questions and latency
  (`rag/evals/report.md`). Every request is traced to `logs/traces.jsonl`.
- **Production-minded gateway** — input validation (zod), per-IP rate limiting, structured JSON logs
  with request id, time-to-first-token and token counts.

## Architecture

```mermaid
flowchart LR
    U[Browser chat UI] -- "POST /api/ask · SSE" --> G["Gateway<br/>Node.js / TypeScript<br/>validation · rate limit · access key · logs"]
    A[AI agent<br/>Claude Desktop, IDE] -- MCP stdio --> M[MCP server]
    G -- "POST /ask/stream · SSE" --> R["RAG API<br/>FastAPI"]
    M --> R
    R -- "hybrid search (RRF)" --> P[("PostgreSQL<br/>pgvector + full-text")]
    R -- embeddings --> O["Ollama<br/>bge-m3 (local)"]
    R -- "answers · text-to-SQL" --> L["LLM<br/>Gemini / Claude / Ollama<br/>retry · fallback · circuit breaker"]
    R -- "read-only role, READ ONLY tx" --> S[("POS sales<br/>CSV import or POS database view")]
```

| Layer | Tech |
|---|---|
| Ingestion | Python, pypdf, chunking on paragraph/sentence boundaries, SHA-256 change detection |
| Storage | PostgreSQL 16 + pgvector (HNSW, cosine) + GIN full-text index |
| RAG API | FastAPI, psycopg 3 connection pool, httpx async streaming |
| Gateway | Node.js 20+, TypeScript, Express, zod |
| UI | Vanilla JS chat with SSE parser, clickable citations, dark mode |
| Analytics | text-to-SQL with static validation, read-only role, READ ONLY tx, timeouts |
| Quality | offline eval harness (hit@k, citations, abstention), JSONL traces |
| Agents | MCP server exposing the assistant as tools (`pitaj_propise`, `pitaj_prodaju`, `stanje`) |
| Testing | pytest (API with mocked LLM/DB, SQL guard, CSV, evals, MCP), GitHub Actions CI |
| Infra | Docker Compose (DB or whole app), non-root images, healthchecks, one-click Windows scripts |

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
| `POST /sales/ask` | question → validated SQL → rows + natural-language answer |

## POS sales analytics

```bash
python sales.py sample                       # demo data: café, 3 months, ~13k line items
python sales.py import ../data/prodaja_primjer.csv
python sales.py import my_pos_export.csv --dry-run   # validate only
```

Recognised columns: `datum, vrijeme, racun, artikl, kolicina, cijena|iznos, kategorija, placanje`
(Croatian or English names). In the UI switch to the **📊 Prodaja** tab.

## Evaluation

```bash
python eval.py            # needs the API running; ~13 questions
```

Metrics: retrieval hit@k · expected keywords · valid `[n]` citations · abstention on
out-of-scope questions · p50 latency. Add cases to `rag/evals/questions.jsonl`.

**Latest results** (`gemini-flash-lite-latest`, 13 questions — full report in
[`rag/evals/report.md`](rag/evals/report.md)):

| Metric | Result |
|---|---|
| Overall pass rate | **100%** |
| Retrieval hit@k | 100% |
| Valid citations | 100% |
| Abstention on out-of-scope questions | 100% |
| Latency p50 | **3.4 s** (down from 21 s) |

## Tests & CI

```bash
pip install -r rag/requirements-dev.txt
pytest                         # API (mocked LLM + DB), SQL guard, CSV import, evals, MCP
cd gateway && npm run typecheck
```

Every push runs the same in [GitHub Actions](.github/workflows/ci.yml), plus a Docker build of
both images. The API tests cover retry on HTTP 429/503, fallback to the reserve model and the
circuit breaker, and assert that unsafe LLM-generated SQL is never executed.

## Docker (whole app)

```bash
docker compose --profile app up -d --build     # db + RAG API + gateway -> http://localhost:3000
```

Ollama for embeddings stays on the host (`host.docker.internal`); the answer LLM comes from
`rag/.env`. Images run as non-root users and have healthchecks.

## MCP server (use it from AI agents)

`rag/mcp_server.py` exposes the assistant over the Model Context Protocol, so Claude Desktop,
Claude Code or any MCP-capable agent can call it as tools:

| Tool | What it does |
|---|---|
| `pitaj_propise(pitanje)` | grounded answer about fiscalization law, with sources |
| `pitaj_prodaju(pitanje)` | POS sales analytics, answer + markdown table |
| `stanje()` | readiness: DB, indexed chunks, sales rows, active model |

```json
{ "mcpServers": { "fiskal-asistent": {
    "command": "<repo>/rag/.venv/Scripts/python.exe",
    "args": ["<repo>/rag/mcp_server.py"],
    "env": { "FISKAL_API_URL": "http://localhost:8000" } } } }
```

## Lessons learned

- **Croatian needs multilingual embeddings** — an English-centric embedding model retrieved
  irrelevant chunks; switching to `bge-m3` fixed recall.
- **Full-text query semantics matter** — `websearch_to_tsquery` ANDs every word, so natural
  questions matched nothing; an OR query of non-stopword terms fixed it.
- **psycopg async does not work with Windows' ProactorEventLoop** — DB access runs on a sync pool
  in a threadpool instead.
- **Resilience matters on free tiers** — the eval showed a constant 21 s latency; logs revealed the
  primary model returned HTTP 429 on every call and a fallback answered after ~17 s of retries.
  Fix: retry with backoff, fast fallback, and a circuit breaker that skips a failing model for
  5 minutes → p50 3.4 s with the same accuracy.
- **Evaluate the evaluator** — two "failures" were correct answers rejected by exact keyword matching
  (Croatian inflection: *Porezna/Porezne uprave*); matching on word stems and alternatives fixed it.
- **Small local models hallucinate in Croatian** — a 3B model invented expansions of JIR/ZKI;
  grounding rules + a stronger hosted model produce correct, cited answers.

## Roadmap

- [x] PDF ingestion, hybrid search, cited answers
- [x] Node/TS gateway with SSE streaming and chat UI
- [x] Pluggable LLM providers (Ollama / Claude / OpenAI-compatible)
- [x] POS sales CSV import with schema validation + natural-language analytics (text-to-SQL)
- [x] Offline evaluation set + JSONL request tracing
- [x] pytest suite + GitHub Actions CI, Docker images for the whole app
- [x] MCP server for AI agents
- [ ] LLM-as-judge faithfulness grading, Langfuse export
