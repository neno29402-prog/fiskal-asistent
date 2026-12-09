"""Testovi RAG API-ja bez baze i bez pravog AI servisa (sve vanjsko je zamijenjeno).

Pokrivaju: obradu upita (kratice, full-text), endpoint /ask, odbijanje nesigurnog SQL-a,
ponavljanje kod HTTP 429, prelazak na rezervni model i circuit breaker.
"""
import asyncio
import json

import pytest

pytest.importorskip("fastapi")
pytest.importorskip("psycopg")
import httpx  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

import app as rag  # noqa: E402

HITS = [{"chunk_id": 1, "filename": "NN - 2025 - 89 - 1233.pdf", "page": 2, "score": 0.033,
         "content": "17. jedinstveni identifikator računa (JIR) ..."}]


@pytest.fixture(autouse=True)
def isolate(monkeypatch, tmp_path):
    """Trace u privremenu mapu i cist circuit breaker prije svakog testa."""
    monkeypatch.setattr(rag, "TRACE_FILE", tmp_path / "traces.jsonl")
    rag._model_down_until.clear()


@pytest.fixture
def client():
    rag.app.dependency_overrides[rag.get_http] = lambda: None
    yield TestClient(rag.app)          # bez "with": lifespan (baza, Ollama) se ne pokrece
    rag.app.dependency_overrides.clear()


# ---------- obrada upita ----------

def test_glossary_expands_acronyms():
    q = rag.expand_query("Što je JIR, a što ZKI?")
    assert "jedinstveni identifikator računa" in q and "zaštitni kod izdavatelja" in q


def test_or_tsquery_drops_stopwords():
    assert rag.to_or_tsquery("Što je JIR, a što ZKI?") == "jir | zki"
    assert rag.to_or_tsquery("a je li") is None


def test_build_messages_numbers_sources():
    msgs = rag.build_messages("Što je JIR?", HITS)
    assert msgs[0]["role"] == "system"
    assert "[1] (NN - 2025 - 89 - 1233.pdf, str. 2)" in msgs[1]["content"]


# ---------- /ask ----------

def test_ask_returns_answer_with_sources(client, monkeypatch):
    async def fake_search(_client, question, top_k):
        return HITS

    async def fake_generate(_client, _messages):
        for t in ["JIR je jedinstveni ", "identifikator računa [1]."]:
            yield t

    monkeypatch.setattr(rag, "hybrid_search", fake_search)
    monkeypatch.setattr(rag, "generate", fake_generate)
    r = client.post("/ask", json={"question": "Što je JIR?"})
    assert r.status_code == 200
    body = r.json()
    assert body["answer"] == "JIR je jedinstveni identifikator računa [1]."
    assert body["sources"][0]["filename"] == HITS[0]["filename"]


def test_ask_validates_input(client):
    assert client.post("/ask", json={"question": "a"}).status_code == 422


def test_ask_empty_index_is_404(client, monkeypatch):
    async def empty(*_):
        return []
    monkeypatch.setattr(rag, "hybrid_search", empty)
    assert client.post("/ask", json={"question": "Što je JIR?"}).status_code == 404


# ---------- /sales/ask ----------

def test_sales_rejects_unsafe_sql(client, monkeypatch):
    async def fake_complete(_c, _system, _user):
        return "DELETE FROM sales"
    called = []
    monkeypatch.setattr(rag, "complete", fake_complete)
    monkeypatch.setattr(rag, "run_readonly", lambda sql: called.append(sql) or ([], []))
    r = client.post("/sales/ask", json={"question": "Obriši sve račune"})
    assert r.status_code == 422
    assert called == [], "nesiguran SQL se nikad ne smije izvrsiti"


def test_sales_answers_with_table(client, monkeypatch):
    replies = iter(["SELECT artikl, sum(kolicina) AS kolicina FROM sales GROUP BY 1",
                    "Najviše se prodaje **Kava** (448 komada)."])

    async def fake_complete(_c, _system, _user):
        return next(replies)
    monkeypatch.setattr(rag, "complete", fake_complete)
    monkeypatch.setattr(rag, "run_readonly", lambda sql: (["artikl", "kolicina"], [["Kava", 448]]))
    r = client.post("/sales/ask", json={"question": "Što se najviše prodaje?"})
    assert r.status_code == 200
    body = r.json()
    assert body["rows"] == [["Kava", 448]] and "Kava" in body["answer"]


def test_sales_unrelated_question(client, monkeypatch):
    async def fake_complete(_c, _system, _user):
        return "SELECT 'NEPOVEZANO' AS greska"
    monkeypatch.setattr(rag, "complete", fake_complete)
    r = client.post("/sales/ask", json={"question": "Tko je osvojio prvenstvo?"})
    assert r.status_code == 200 and r.json()["sql"] is None


# ---------- pouzdanost: 429, rezervni model, circuit breaker ----------

def sse_body(*tokens):
    lines = [f"data: {json.dumps({'choices': [{'delta': {'content': t}}]})}" for t in tokens]
    return ("\n\n".join(lines + ["data: [DONE]"]) + "\n\n").encode()


def run_stream(handler):
    async def go():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as c:
            return [t async for t in rag.stream_openai(c, [{"role": "user", "content": "x"}])]
    return asyncio.run(go())


@pytest.fixture
def openai_cfg(monkeypatch):
    monkeypatch.setattr(rag, "OPENAI_API_KEY", "test")
    monkeypatch.setattr(rag, "OPENAI_BASE_URL", "https://ai.test/v1")
    monkeypatch.setattr(rag, "OPENAI_MODEL", "glavni")
    monkeypatch.setattr(rag, "OPENAI_FALLBACK_MODEL", "rezervni")
    monkeypatch.setattr(rag, "OPENAI_REASONING_EFFORT", "")
    monkeypatch.setattr(rag, "RETRY_DELAYS", [0, 0, 0])
    real_sleep = asyncio.sleep

    async def no_sleep(_):                  # bez cekanja izmedju pokusaja
        await real_sleep(0)
    monkeypatch.setattr(rag.asyncio, "sleep", no_sleep)


def test_fallback_and_circuit_breaker(openai_cfg):
    calls = []

    def handler(request):
        model = json.loads(request.content)["model"]
        calls.append(model)
        if model == "glavni":
            return httpx.Response(429, text="quota")
        return httpx.Response(200, content=sse_body("Bok", "!"))

    assert run_stream(handler) == ["Bok", "!"]
    assert calls == ["glavni", "glavni", "rezervni"], "glavni: 2 pokusaja, zatim rezervni"
    assert "glavni" in rag._model_down_until

    calls.clear()
    assert run_stream(handler) == ["Bok", "!"]
    assert calls == ["rezervni"], "circuit breaker: pali model se preskace"


def test_retry_then_success(openai_cfg, monkeypatch):
    monkeypatch.setattr(rag, "OPENAI_FALLBACK_MODEL", "")
    attempts = {"n": 0}

    def handler(request):
        attempts["n"] += 1
        if attempts["n"] < 3:
            return httpx.Response(503, text="busy")
        return httpx.Response(200, content=sse_body("OK"))

    assert run_stream(handler) == ["OK"]
    assert attempts["n"] == 3


def test_all_models_down_raises(openai_cfg):
    with pytest.raises(RuntimeError, match="preopterecen"):
        run_stream(lambda request: httpx.Response(429, text="quota"))
