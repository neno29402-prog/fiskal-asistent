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
import time
from datetime import datetime, timezone
from pathlib import Path
from contextlib import asynccontextmanager

import httpx
import numpy as np
import psycopg
from dotenv import load_dotenv
from psycopg.conninfo import make_conninfo
from fastapi import Depends, FastAPI, HTTPException
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import StreamingResponse
from pgvector.psycopg import register_vector
from psycopg_pool import ConnectionPool
from pydantic import BaseModel, Field

import sales_sql

load_dotenv()

DATABASE_URL = os.getenv("DATABASE_URL", "postgresql://fiskal:fiskal@localhost:5432/fiskal")
OLLAMA_URL = os.getenv("OLLAMA_URL", "http://localhost:11434")
EMBED_MODEL = os.getenv("EMBED_MODEL", "bge-m3")
LLM_PROVIDER = os.getenv("LLM_PROVIDER", "ollama").lower()   # ollama | anthropic | openai
LLM_MODEL = os.getenv("LLM_MODEL", "qwen2.5:7b")               # za ollama
ANTHROPIC_API_KEY = os.getenv("ANTHROPIC_API_KEY", "").strip()
ANTHROPIC_MODEL = os.getenv("ANTHROPIC_MODEL", "claude-haiku-5-5")
MAX_TOKENS = int(os.getenv("MAX_TOKENS", "800"))
# Prodaja: AI-generirani SQL se izvrsava kao korisnik koji smije samo citati tablicu sales
RO_DSN = make_conninfo(DATABASE_URL, user=os.getenv("SALES_RO_USER", "fiskal_ro"),
                       password=os.getenv("SALES_RO_PASSWORD", "fiskal_ro"))
# Ako je postavljen, prodaja se cita izravno iz baze kase (npr. FortisKasa, pogled ai.sales)
# umjesto iz uvezenog CSV-a. Korisnik u DSN-u mora imati SAMO SELECT na tom pogledu.
SALES_DSN = os.getenv("SALES_DSN", "").strip() or None
SALES_SOURCE = "kasa" if SALES_DSN else "csv"
TRACE_FILE = Path(__file__).resolve().parent.parent / "logs" / "traces.jsonl"
# "openai" = bilo koji OpenAI-kompatibilan servis: Groq, Gemini, OpenAI, OpenRouter...
OPENAI_BASE_URL = os.getenv("OPENAI_BASE_URL", "https://api.groq.com/openai/v1").rstrip("/")
OPENAI_API_KEY = os.getenv("OPENAI_API_KEY", "").strip()
OPENAI_MODEL = os.getenv("OPENAI_MODEL", "openai/gpt-oss-120b")
# Rezervni model ako je glavni preopterecen (503) ili je potrosen limit (429)
OPENAI_FALLBACK_MODEL = os.getenv("OPENAI_FALLBACK_MODEL", "").strip()
# Manje "razmisljanja" = brzi odgovor (Gemini/OpenAI reasoning modeli). Prazno = zadano ponasanje.
OPENAI_REASONING_EFFORT = os.getenv("OPENAI_REASONING_EFFORT", "").strip()
RETRY_STATUSES = {429, 500, 502, 503, 504}
RETRY_DELAYS = [2, 5, 10]
# Circuit breaker: model koji je upravo pao preskacemo neko vrijeme umjesto da svaki put cekamo 17 s
MODEL_COOLDOWN_S = int(os.getenv("MODEL_COOLDOWN_S", "300"))
_model_down_until: dict[str, float] = {}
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
    """OpenAI-kompatibilan /chat/completions (Groq, Gemini, OpenAI, OpenRouter...).
    Kod 429/5xx ponavlja s pauzom, a zatim proba rezervni model (OPENAI_FALLBACK_MODEL)."""
    if not OPENAI_API_KEY:
        raise RuntimeError("OPENAI_API_KEY nije upisan u rag/.env")
    global OPENAI_REASONING_EFFORT
    models = [OPENAI_MODEL] + ([OPENAI_FALLBACK_MODEL] if OPENAI_FALLBACK_MODEL else [])
    last_err = ""
    now = time.monotonic()
    healthy = [m for m in models if _model_down_until.get(m, 0) <= now]
    if healthy and len(healthy) < len(models):
        skipped = [m for m in models if m not in healthy]
        print(f"[LLM] preskacem {', '.join(skipped)} (nedavno nedostupan)")
    for model in healthy or models:
        is_last = model == (healthy or models)[-1]
        delays = [0] + (RETRY_DELAYS if is_last else [2])   # brzo na rezervni, strpljivo na zadnjem
        for attempt, delay in enumerate(delays):
            if delay:
                await asyncio.sleep(delay)
            payload = {"model": model, "messages": messages, "stream": True,
                       "temperature": 0.1, "max_tokens": MAX_TOKENS}
            if OPENAI_REASONING_EFFORT:
                payload["reasoning_effort"] = OPENAI_REASONING_EFFORT
            async with client.stream("POST", f"{OPENAI_BASE_URL}/chat/completions",
                headers={"Authorization": f"Bearer {OPENAI_API_KEY}", "Content-Type": "application/json"},
                json=payload,
            ) as r:
                if r.status_code == 400 and OPENAI_REASONING_EFFORT:
                    body = (await r.aread()).decode(errors="replace")
                    if "reasoning" in body.lower():
                        print(f"[LLM] {model} ne podrzava reasoning_effort={OPENAI_REASONING_EFFORT}, iskljucujem")
                        OPENAI_REASONING_EFFORT = ""
                        continue
                    raise RuntimeError(f"{OPENAI_BASE_URL} 400: {body[:300]}")
                if r.status_code in RETRY_STATUSES:
                    body = (await r.aread()).decode(errors="replace")
                    last_err = f"{model} {r.status_code}: {body[:200]}"
                    print(f"[LLM] {model} vratio {r.status_code}, pokusaj {attempt + 1}/{len(delays)}")
                    if attempt == len(delays) - 1:
                        _model_down_until[model] = time.monotonic() + MODEL_COOLDOWN_S
                    continue
                if r.status_code != 200:
                    body = (await r.aread()).decode(errors="replace")
                    raise RuntimeError(f"{OPENAI_BASE_URL} {r.status_code}: {body[:300]}")
                _model_down_until.pop(model, None)
                if model != OPENAI_MODEL:
                    print(f"[LLM] koristim rezervni model {model}")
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
                return
    raise RuntimeError(f"AI servis je preopterecen, pokusaj za minutu. ({last_err})")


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


# ---------- pomocno: cijeli odgovor odjednom + trace log ----------

async def complete(client: httpx.AsyncClient, system: str, user: str) -> str:
    msgs = [{"role": "system", "content": system}, {"role": "user", "content": user}]
    return "".join([t async for t in generate(client, msgs)]).strip()


def trace(kind: str, **data) -> None:
    """Svaki upit u logs/traces.jsonl (pitanje, izvori/SQL, odgovor, trajanje, model)."""
    try:
        TRACE_FILE.parent.mkdir(exist_ok=True)
        rec = {"ts": datetime.now(timezone.utc).isoformat(), "kind": kind,
               "model": f"{LLM_PROVIDER}:{ACTIVE_MODEL}", **data}
        with TRACE_FILE.open("a", encoding="utf-8") as f:
            f.write(json.dumps(rec, ensure_ascii=False, default=str) + "\n")
    except OSError:
        pass


# ---------- endpointi ----------

@app.get("/health")
async def health(client: httpx.AsyncClient = Depends(get_http)):
    status = {"db": False, "ollama": False, "chunks": 0,
              "llm": f"{LLM_PROVIDER}:{ACTIVE_MODEL}", "embed": EMBED_MODEL, "sales_source": SALES_SOURCE}
    try:
        def count():
            with pool.connection(timeout=5) as conn:
                return conn.execute("SELECT count(*) FROM chunks").fetchone()[0]
        status["chunks"] = await run_in_threadpool(count)
        status["db"] = True

        def sales_count():
            if SALES_DSN:
                with psycopg.connect(SALES_DSN, connect_timeout=5) as c:
                    return c.execute("SELECT count(*) FROM sales").fetchone()[0]
            with pool.connection(timeout=5) as conn:
                return conn.execute("SELECT count(*) FROM sales").fetchone()[0]
        try:
            status["sales"] = await run_in_threadpool(sales_count)
        except Exception:
            status["sales"] = 0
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
        t0, parts, err = time.perf_counter(), [], None
        sources = to_sources(hits)
        yield sse("sources", [s.model_dump() for s in sources])
        try:
            async for token in generate(client, build_messages(req.question, hits)):
                parts.append(token)
                yield sse("token", token)
            yield sse("done", {"model": f"{LLM_PROVIDER}:{ACTIVE_MODEL}"})
        except Exception as e:
            err = str(e)
            yield sse("error", err)
        finally:
            trace("docs", question=req.question, answer="".join(parts), error=err,
                  sources=[f"{s.filename}:{s.page}" for s in sources],
                  ms=round((time.perf_counter() - t0) * 1000))

    return StreamingResponse(gen(), media_type="text/event-stream",
                             headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})


# ---------- prodaja iz kase: pitanje -> SQL -> rezultat -> odgovor ----------

class SalesAnswer(BaseModel):
    answer: str
    sql: str | None
    columns: list[str]
    rows: list[list]
    row_count: int
    model: str
    ms: int


def run_readonly(sql: str) -> tuple[list[str], list[list]]:
    with psycopg.connect(SALES_DSN or RO_DSN, connect_timeout=5) as conn:
        conn.read_only = True                       # READ ONLY transakcija
        conn.execute("SET LOCAL statement_timeout = 5000")
        cur = conn.execute(sales_sql.limited(sql))
        cols = [d.name for d in cur.description]
        rows = [[sales_sql.to_json_value(v) for v in r] for r in cur.fetchall()]
        conn.rollback()
    return cols, rows


@app.post("/sales/ask", response_model=SalesAnswer)
async def sales_ask(req: AskRequest, client: httpx.AsyncClient = Depends(get_http)):
    t0 = time.perf_counter()
    sql, cols, rows, last_err = None, [], [], None
    prompt = req.question
    try:
        for attempt in range(2):                    # 1 popravak ako SQL pukne
            raw = await complete(client, sales_sql.SQL_SYSTEM, prompt)
            try:
                sql = sales_sql.clean_sql(raw)
            except sales_sql.UnsafeSQL as e:
                last_err = f"Odbijen nesiguran SQL ({e})"
                break
            if "NEPOVEZANO" in sql:
                ans = "To pitanje nije vezano uz prodaju. Za propise o fiskalizaciji prebaci se na karticu Propisi."
                trace("sales", question=req.question, sql=sql, answer=ans)
                return SalesAnswer(answer=ans, sql=None, columns=[], rows=[], row_count=0,
                                   model=ACTIVE_MODEL, ms=round((time.perf_counter() - t0) * 1000))
            try:
                cols, rows = await run_in_threadpool(run_readonly, sql)
                last_err = None
                break
            except psycopg.Error as e:
                last_err = str(e).split("\n")[0]
                prompt = (f"{req.question}\n\nPrethodni SQL:\n{sql}\n\nje vratio gresku:\n{last_err}\n"
                          "Ispravi upit.")
    except Exception as e:
        raise HTTPException(502, f"LLM greska: {e}")

    if last_err:
        trace("sales", question=req.question, sql=sql, error=last_err)
        raise HTTPException(422, f"Ne mogu izvrsiti upit: {last_err}")

    try:
        answer = await complete(client, sales_sql.ANSWER_SYSTEM,
                                f"Pitanje: {req.question}\n\nSQL:\n{sql}\n\nRezultat:\n"
                                f"{sales_sql.format_rows_for_llm(cols, rows)}")
    except Exception as e:
        answer = f"(Sazetak nije dostupan: {e})"
    ms = round((time.perf_counter() - t0) * 1000)
    trace("sales", question=req.question, sql=sql, rows=len(rows), answer=answer, ms=ms)
    return SalesAnswer(answer=answer, sql=sql, columns=cols, rows=rows[:200], row_count=len(rows),
                       model=ACTIVE_MODEL, ms=ms)
