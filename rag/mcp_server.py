"""
Fiskal Asistent kao MCP server (Model Context Protocol).

Bilo koji AI agent koji podrzava MCP (Claude Desktop, Claude Code, IDE agenti...) moze kao
alate koristiti:
  - pitaj_propise(pitanje)  -> odgovor iz zakona/pravilnika o fiskalizaciji, s izvorima
  - pitaj_prodaju(pitanje)  -> analiza prodaje iz kase (text-to-SQL), s tablicom
  - stanje()                -> je li servis spreman, koliko dokumenata i prodaje ima

MCP server je tanki sloj nad postojecim RAG API-jem, pa vrijede ista pravila
(odgovori samo iz izvora, SQL samo za citanje, pristupni kod).

Pokretanje (stdio, kako ga pokrece MCP klijent):
    pip install -r requirements-mcp.txt
    python mcp_server.py

Primjer za Claude Desktop (claude_desktop_config.json):
    {
      "mcpServers": {
        "fiskal-asistent": {
          "command": "C:\\\\Users\\\\<ti>\\\\Documents\\\\fiskal-asistent\\\\rag\\\\.venv\\\\Scripts\\\\python.exe",
          "args": ["C:\\\\Users\\\\<ti>\\\\Documents\\\\fiskal-asistent\\\\rag\\\\mcp_server.py"],
          "env": {"FISKAL_API_URL": "http://localhost:8000"}
        }
      }
    }
"""

import os

import httpx
from mcp.server.fastmcp import FastMCP

API_URL = os.getenv("FISKAL_API_URL", "http://localhost:8000").rstrip("/")
TIMEOUT = httpx.Timeout(120, connect=5)

mcp = FastMCP("fiskal-asistent")


def _post(path: str, question: str) -> dict:
    try:
        r = httpx.post(f"{API_URL}{path}", json={"question": question}, timeout=TIMEOUT)
    except httpx.HTTPError as e:
        raise RuntimeError(f"Fiskal Asistent API nije dostupan na {API_URL} ({e}). Pokreni start.bat.") from e
    if r.status_code != 200:
        try:
            detail = r.json().get("detail", r.text)
        except ValueError:
            detail = r.text
        raise RuntimeError(f"Greska {r.status_code}: {detail}")
    return r.json()


def format_docs_answer(data: dict) -> str:
    """Odgovor + popis izvora (agent moze citirati dokument i stranicu)."""
    lines = [data.get("answer", "").strip(), "", "Izvori:"]
    for s in data.get("sources", []):
        where = f"{s['filename']}, str. {s['page']}" if s.get("page") else s["filename"]
        lines.append(f"[{s['id']}] {where}")
    return "\n".join(lines).strip()


def format_sales_answer(data: dict, max_rows: int = 25) -> str:
    """Odgovor + rezultat kao markdown tablica."""
    out = [data.get("answer", "").strip()]
    cols, rows = data.get("columns") or [], data.get("rows") or []
    if cols and rows:
        out += ["", "| " + " | ".join(cols) + " |", "|" + "---|" * len(cols)]
        out += ["| " + " | ".join("" if v is None else str(v) for v in r) + " |" for r in rows[:max_rows]]
        if len(rows) > max_rows:
            out.append(f"… (+{len(rows) - max_rows} redova)")
    return "\n".join(out).strip()


@mcp.tool()
def pitaj_propise(pitanje: str) -> str:
    """Odgovara na pitanja o hrvatskoj fiskalizaciji (JIR, ZKI, eRacun, rokovi, obveze)
    iskljucivo iz Zakona o fiskalizaciji, Pravilnika i uputa Porezne uprave, s izvorima [n].
    Ako odgovora nema u dokumentima, to jasno kaze."""
    return format_docs_answer(_post("/ask", pitanje))


@mcp.tool()
def pitaj_prodaju(pitanje: str) -> str:
    """Analizira prodaju iz kase na hrvatskom: artikli, dani u tjednu, sati, operateri,
    nacini placanja, promet po razdobljima. Vraca kratak odgovor i tablicu s brojkama."""
    return format_sales_answer(_post("/sales/ask", pitanje))


@mcp.tool()
def stanje() -> str:
    """Provjerava je li Fiskal Asistent spreman: baza, broj dokumenata i stavki prodaje, model."""
    try:
        h = httpx.get(f"{API_URL}/health", timeout=10).json()
    except httpx.HTTPError as e:
        return f"Nije dostupan na {API_URL}: {e}"
    return (f"Baza: {'da' if h.get('db') else 'ne'} · dokumenata (dijelova): {h.get('chunks', 0)} · "
            f"stavki prodaje: {h.get('sales', 0)} ({h.get('sales_source', '?')}) · model: {h.get('llm', '?')}")


if __name__ == "__main__":
    mcp.run()
