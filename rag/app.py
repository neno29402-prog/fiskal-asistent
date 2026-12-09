"""
Fiskal Asistent - RAG API (FastAPI).

Endpointi:
    GET  /health          provjera baze i Ollame
    POST /ask             cijeli odgovor odjednom (JSON)
    POST /ask/stream      odgovor token po token (Server-Sent Events)

Pokretanje:
    uvicorn app:app --reload --port 8000
    -> http://localhost:8000/docs  (Swagger, za testiranje)
"""

import asyncio
import json
import os
import re
from contextlib import asynccontextmanager

import httpx
import numpy as np
from dotenv import load_dotenv
from fastapi import Depends, FastAPI, HTTPException
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import StreamingResponse
from pgvector.psycopg import register_vector
from psycopg_pool import ConnectionPool
from pydantic import BaseModel, Field

load_dotenv()

DATABASE_URL = os.getenv("DATABASE_URL", "postgresql://fiskal:fiskal@localhost:5432/fiskal")
OLLAMA_URL = os.getenv("OLLAMA_URL", "http://localhost:11434")
EMBED_MODEL = os.getenv("EMBED_MODEL", "bge-m3")
LLM_PROVIDER = os.getenv("LLM_PROVIDER", "ollama").lower()   # ollama | anthropic | openai
LLM_MODEL = os.getenv("LLM_MODEL", "qwen2.5:7b")               # za ollama
ANTHROPIC_API_KEY = os.getenv("ANTHROPIC_API_KEY", "").strip()
ANTHROPIC_MODEL = os.getenv("ANTHROPIC_MODEL", "claude-haiku-5-5")
MAX_TOKENS = int(os.getenv("MAX_TOKENS", "800"))
# "openai" = bilo koji OpenAI-kompatibilan servis: Groq, Gemini, OpenAI, OpenRouter...
OPENAI_BASE_URL = os.getenv("OPENAI_BASE_URL", "https://api.groq.com/openai/v1").rstrip("/")
OPENAI_API_KEY = os.getenv("OPENAI_API_KEY", "").strip()
OPENAI_MODEL = os.getenv("OPENAI_MODEL", "openai/gpt-oss-120b")
ACTIVE_MODEL = {"anthropic": ANTHROPIC_MODEL, "openai": OPENAI_MODEL}.get(LLM_PROVIDER, LLM_MODEL)
TOP_K = int(os.getenv("TOP_K", "5"))
KEEP_ALIVE = os.getenv("KEEP_ALIVE", "30m")   # koliko dugo model ostaje u RAM-u
CANDIDATES = 20          # koliko kandidata uzima svaka metoda prije spajanja
RRF_K = 60               # konstanta za Reciprocal Rank Fusion

SYSTEM_PROMPT = """Ti si Fiskal Asistent, strucnjak za fiskalizaciju u Republici Hrvatskoj.
Odgovaraj ISKLJUCIVO na temelju priloženih izvora. Odgovaraj na hrvatskom, jasno i sažeto.
Iza svake tvrdnje navedi BROJ izvora u uglatim zagradama, npr. [1] ili [2][3].
U uglate zagrade stavljaj SAMO brojeve izvora, nikad pojmove ni kratice.
Kratice objasni punim nazivom tocno kako pise u izvoru.
Ako odgovor nije u izvorima, reci: "Ne mogu pronaći odgovor u dostupnim dokumentima."
Ne izmišljaj članke zakona, rokove ni iznose."""


# ---------- infrastruktura ----------

# Sinkroni pool: async psycopg ne radi s Windowsovim ProactorEventLoopom,
# pa upite izvrsavamo u threadpoolu (run_in_threadpool).
pool: ConnectionPool | None = None
http: httpx.AsyncClient | None = None


def _configure(conn):
    register_vector(conn)


@asynccontextmanager
async def lifespan(_: FastAPI):
    global pool, http
    pool = ConnectionPool(DATABASE_URL, min_size=1, max_size=5, configure=_configure, open=False)
    pool.open()
    try:
        pool.wait(timeout=10)  # odmah javi ako baza nije dostupna
    except Exception as e:
        print(f"[UPOZORENJE] Baza nije dostupna ({DATABASE_URL}): {e}")
    # read=None: na CPU-u prvi token moze stici i za nekoliko minuta
    http = httpx.AsyncClient(timeout=httpx.Timeout(connect=5, read=None, write=30, pool=10))
    warm = asyncio.create_task(_warm_up())
    yield
    warm.cancel()
    await http.aclose()
    pool.close()


app = FastAPI(title="Fiskal Asistent RAG API", version="0.2.0", lifespan=lifespan)


async def _warm_up():
    """Ucitaj oba modela u memoriju odmah pri pokretanju, da prvo pitanje ne ceka."""
    try:
        await http.post(f"{OLLAMA_URL}/api/embed",
                        json={"model": EMBED_MODEL, "input": ["warm"], "keep_alive": KEEP_ALIVE})
        if LLM_PROVIDER == "ollama":
            await http.post(f"{OLLAMA_URL}/api/generate",
                            json={"model": LLM_MODEL, "prompt": "", "keep_alive": KEEP_ALIVE})
        elif LLM_PROVIDER == "anthropic" and not ANTHROPIC_API_KEY:
            print("[UPOZORENJE] LLM_PROVIDER=anthropic, ali ANTHROPIC_API_KEY nije upisan u .env")
        elif LLM_PROVIDER == "openai" and not OPENAI_API_KEY:
            print("[UPOZORENJE] LLM_PROVIDER=openai, ali OPENAI_API_KEY nije upisan u .env")
        print(f"[OK] Modeli ucitani: embeddingi={EMBED_MODEL}, odgovori={LLM_PROVIDER}:{ACTIVE_MODEL}")
    except Exception as e:
        print(f"[UPOZORENJE] Zagrijavanje modela nije uspjelo: {e}")


def get_http() -> httpx.AsyncClient:
    return http


# ---------- modeli ----------

class AskRequest(BaseModel):
    question: str = Field(..., min_length=3, max_length=1000,
                          examples=["Što ako fiskalizacija računa ne uspije?"])
    top_k: int = Field(TOP_K, ge=1, le=15)


class Source(BaseModel):
    id: int                # broj koji LLM koristi u citatu [n]
    filename: str
    page: int | None
    score: float
    excerpt: str


class AskResponse(BaseModel):
    answer: str
    sources: list[Source]
    model: str


# ---------- retrieval ----------

# Cesti hrvatski "prazni" izrazi - ne nose znacenje za pretragu
STOPWORDS = {
    "sto", "što", "je", "a", "i", "u", "na", "se", "da", "li", "od", "do", "za", "s", "sa", "o",
    "koji", "koja", "koje", "kako", "kada", "kad", "ako", "ili", "su", "biti", "mora", "moraju",
    "to", "ta", "taj", "te", "ti", "mi", "vi", "oni", "ga", "ju", "im", "po", "pri", "kod", "iz",
    "the", "what", "is", "an", "of",
}


# Rjecnik kratica iz fiskalizacije: dokumenti cesto koriste puni naziv, a korisnik kraticu
GLOSSARY = {
    "jir": "jedinstveni identifikator računa",
    "zki": "zaštitni kod izdavatelja",
    "oib": "osobni identifikacijski broj",
    "pdv": "porez na dodanu vrijednost",
    "b2c": "krajnja potrošnja građani",
    "b2b": "poslovanje između poreznih obveznika eRačun",
    "b2g": "javna tijela eRačun",
    "fina": "Financijska agencija digitalni certifikat",
    "ams": "adresar metapodatkovnih servisa",
}


def expand_query(question: str) -> str:
    """'Sto je ZKI?' -> 'Sto je ZKI? (zastitni kod izdavatelja)' - pomaze i vektorskoj i full-text pretrazi."""
    extra = [GLOSSARY[w.lower()] for w in re.findall(r"\w+", question) if w.lower() in GLOSSARY]
    return f"{question} ({'; '.join(extra)})" if extra else question


def to_or_tsquery(question: str) -> str | None:
    """'Sto je JIR, a sto ZKI?' -> 'jir | zki'  (bilo koja bitna rijec, ne sve odjednom)."""
    words = {w.lower() for w in re.findall(r"\w+", question) if len(w) >= 2}
    words -= STOPWORDS
    return " | ".join(sorted(words)) or None


def query_prefix() -> str:
    # nomic-embed-text trazi prefikse; bge-m3 i vecina drugih ne
    return "search_query: " if "nomic" in EMBED_MODEL else ""


async def embed_query(client: httpx.AsyncClient, text: str) -> np.ndarray:
    r = await client.post(f"{OLLAMA_URL}/api/embed",
                          json={"model": EMBED_MODEL, "input": [query_prefix() + text], "keep_alive": KEEP_ALIVE})
    r.raise_for_status()
    return np.array(r.json()["embeddings"][0])


HYBRID_SQL = """
WITH vec AS (
    SELECT id, row_number() OVER (ORDER BY embedding <=> %(qvec)s) AS rnk
    FROM chunks
    ORDER BY embedding <=> %(qvec)s
    LIMIT %(cand)s
),
txt AS (
    SELECT id, row_number() OVER (ORDER BY ts_rank_cd(tsv, q) DESC) AS rnk
    FROM chunks, to_tsquery('simple', coalesce(%(qtext)s::text, '')) q
    WHERE %(qtext)s::text IS NOT NULL AND tsv @@ q
    ORDER BY ts_rank_cd(tsv, q) DESC
    LIMIT %(cand)s
),
fused AS (
    SELECT id, sum(1.0 / (%(rrf_k)s + rnk)) AS score
    FROM (SELECT * FROM vec UNION ALL SELECT * FROM txt) u
    GROUP BY id
)
SELECT c.id, d.filename, c.page, c.content, f.score
FROM fused f
JOIN chunks c ON c.id = f.id
JOIN documents d ON d.id = c.document_id
ORDER BY f.score DESC
LIMIT %(top_k)s;
"""


async def hybrid_search(client: httpx.AsyncClient, question: str, top_k: int) -> list[dict]:
    """Vektorska + full-text pretraga spojena Reciprocal Rank Fusionom.
    Vektori hvataju znacenje, full-text hvata tocne pojmove (JIR, ZKI, OIB...)."""
    question = expand_query(question)
    qvec = await embed_query(client, question)

    def query():
        with pool.connection() as conn:
            return conn.execute(HYBRID_SQL, {
                "qvec": qvec, "qtext": to_or_tsquery(question), "cand": CANDIDATES,
                "rrf_k": RRF_K, "top_k": top_k,
            }).fetchall()

    rows = await run_in_threadpool(query)
    return [{"chunk_id": r[0], "filename": r[1], "page": r[2], "content": r[3], "score": float(r[4])}
            for r in rows]


# ---------- generiranje ----------

def build_messages(question: str, hits: list[dict]) -> list[dict]:
    blocks = []
    for i, h in enumerate(hits, 1):
        where = f"{h['filename']}, str. {h['page']}" if h["page"] else h["filename"]
        blocks.append(f"[{i}] ({where})\n{h['content']}")
    context = "\n\n---\n\n".join(blocks)
    return [
        {"role": "system", "content": SYSTEM_PROMPT},
        {"role": "user", "content": f"IZVORI:\n\n{context}\n\nPITANJE: {question}"},
    ]


# ---------- LLM provideri (jedno sucelje: async generator tokena) ----------

async def stream_ollama(client: httpx.AsyncClient, messages: list[dict]):
    async with client.stream("POST", f"{OLLAMA_URL}/api/chat", json={
        "model": LLM_MODEL, "messages": messages, "stream": True,
        "keep_alive": KEEP_ALIVE, "options": {"temperature": 0.1},
    }) as r:
        if r.status_code != 200:
            raise RuntimeError(f"Ollama {r.status_code}: {(await r.aread())[:200]!r}")
        async for line in r.aiter_lines():
            if not line:
                continue
            part = json.loads(line)
            token = part.get("message", {}).get("content", "")
            if token:
                yield token
            if part.get("done"):
                break


async def stream_anthropic(client: httpx.AsyncClient, messages: list[dict]):
    if not ANTHROPIC_API_KEY:
        raise RuntimeError("ANTHROPIC_API_KEY nije upisan u rag/.env")
    system = next(m["content"] for m in messages if m["role"] == "system")
    convo = [m for m in messages if m["role"] != "system"]
    async with client.stream("POST", "https://api.anthropic.com/v1/messages",
        headers={"x-api-key": ANTHROPIC_API_KEY, "anthropic-version": "2023-06-01",
                 "content-type": "application/json"},
        json={"model": ANTHROPIC_MODEL, "max_tokens": MAX_TOKENS, "temperature": 0.1,
              "system": system, "messages": convo, "stream": True},
    ) as r:
        if r.status_code != 200:
            body = (await r.aread()).decode(errors="replace")
            raise RuntimeError(f"Anthropic API {r.status_code}: {body[:300]}")
        async for line in r.aiter_lines():
            if not line.startswith("data: "):
                continue
            ev = json.loads(line[6:])
            if ev.get("type") == "content_block_delta":
                text = ev.get("delta", {}).get("text", "")
                if text:
                    yield text
            elif ev.get("type") == "error":
                raise RuntimeError(f"Anthropic: {ev.get('error')}")


async def stream_openai(client: httpx.AsyncClient, messages: list[dict]):
    """OpenAI-kompatibilan /chat/completions (Groq, Gemini, OpenAI, OpenRouter...)."""
    if not OPENAI_API_KEY:
        raise RuntimeError("OPENAI_API_KEY nije upisan u rag/.env")
    async with client.stream("POST", f"{OPENAI_BASE_URL}/chat/completions",
        headers={"Authorization": f"Bearer {OPENAI_API_KEY}", "Content-Type": "application/json"},
        json={"model": OPENAI_MODEL, "messages": messages, "stream": True,
              "temperature": 0.1, "max_tokens": MAX_TOKENS},
    ) as r:
        if r.status_code != 200:
            body = (await r.aread()).decode(errors="replace")
            hint = " (limit besplatnog plana - pricekaj minutu)" if r.status_code == 429 else ""
            raise RuntimeError(f"{OPENAI_BASE_URL} {r.status_code}{hint}: {body[:300]}")
        async for line in r.aiter_lines():
            if not line.startswith("data: "):
                continue
            data = line[6:].strip()
            if data == "[DONE]":
                break
            ev = json.loads(data)
            choices = ev.get("choices") or []
            if choices:
                text = (choices[0].get("delta") or {}).get("content") or ""
                if text:
                    yield text


def generate(client: httpx.AsyncClient, messages: list[dict]):
    if LLM_PROVIDER == "anthropic":
        return stream_anthropic(client, messages)
    if LLM_PROVIDER == "openai":
        return stream_openai(client, messages)
    return stream_ollama(client, messages)


def to_sources(hits: list[dict]) -> list[Source]:
    return [Source(id=i, filename=h["filename"], page=h["page"], score=round(h["score"], 4),
                   excerpt=h["content"][:300]) for i, h in enumerate(hits, 1)]


async def retrieve_or_404(client, req: AskRequest) -> list[dict]:
    try:
        hits = await hybrid_search(client, req.question, req.top_k)
    except httpx.HTTPError as e:
        raise HTTPException(502, f"Ollama nije dostupna: {e}")
    except Exception as e:
        raise HTTPException(500, f"Greska pretrage ({type(e).__name__}): {e}")
    if not hits:
        raise HTTPException(404, "Baza je prazna - prvo pokreni ingest.py")
    return hits


# ---------- endpointi ----------

@app.get("/health")
async def health(client: httpx.AsyncClient = Depends(get_http)):
    status = {"db": False, "ollama": False, "chunks": 0,
              "llm": f"{LLM_PROVIDER}:{ACTIVE_MODEL}", "embed": EMBED_MODEL}
    try:
        def count():
            with pool.connection(timeout=5) as conn:
                return conn.execute("SELECT count(*) FROM chunks").fetchone()[0]
        status["chunks"] = await run_in_threadpool(count)
        status["db"] = True
    except Exception as e:
        status["db_error"] = str(e)
    try:
        status["ollama"] = (await client.get(f"{OLLAMA_URL}/api/tags")).status_code == 200
    except httpx.HTTPError as e:
        status["ollama_error"] = str(e)
    if LLM_PROVIDER == "anthropic" and not ANTHROPIC_API_KEY:
        status["llm_error"] = "ANTHROPIC_API_KEY nije postavljen"
    if LLM_PROVIDER == "openai" and not OPENAI_API_KEY:
        status["llm_error"] = "OPENAI_API_KEY nije postavljen"
    return status


@app.post("/ask", response_model=AskResponse)
async def ask(req: AskRequest, client: httpx.AsyncClient = Depends(get_http)):
    hits = await retrieve_or_404(client, req)
    try:
        parts = [t async for t in generate(client, build_messages(req.question, hits))]
    except Exception as e:
        raise HTTPException(502, f"LLM greska: {e}")
    return AskResponse(answer="".join(parts), sources=to_sources(hits), model=ACTIVE_MODEL)


def sse(event: str, data) -> str:
    return f"event: {event}\ndata: {json.dumps(data, ensure_ascii=False)}\n\n"


@app.post("/ask/stream")
async def ask_stream(req: AskRequest, client: httpx.AsyncClient = Depends(get_http)):
    """SSE dogadaji redom: sources -> token (vise puta) -> done (ili error)."""
    hits = await retrieve_or_404(client, req)

    async def gen():
        yield sse("sources", [s.model_dump() for s in to_sources(hits)])
        try:
            async for token in generate(client, build_messages(req.question, hits)):
                yield sse("token", token)
            yield sse("done", {"model": f"{LLM_PROVIDER}:{ACTIVE_MODEL}"})
        except Exception as e:
            yield sse("error", str(e))

    return StreamingResponse(gen(), media_type="text/event-stream",
                             headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})
