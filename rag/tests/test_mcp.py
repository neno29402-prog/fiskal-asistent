"""MCP server: formatiranje odgovora za AI agente i registrirani alati."""
import asyncio

import pytest

pytest.importorskip("mcp")
import mcp_server  # noqa: E402


def test_docs_answer_lists_sources():
    text = mcp_server.format_docs_answer({
        "answer": "JIR je jedinstveni identifikator računa [1].",
        "sources": [{"id": 1, "filename": "NN - 2025 - 89 - 1233.pdf", "page": 2},
                    {"id": 2, "filename": "Vodic.pdf", "page": None}],
    })
    assert "[1] NN - 2025 - 89 - 1233.pdf, str. 2" in text and "[2] Vodic.pdf" in text


def test_sales_answer_markdown_table():
    text = mcp_server.format_sales_answer({
        "answer": "Najviše se prodaje Kava.",
        "columns": ["artikl", "kolicina"],
        "rows": [["Kava", 448], ["Čaj", None]] + [["x", i] for i in range(30)],
    }, max_rows=3)
    assert "| artikl | kolicina |" in text and "| Kava | 448 |" in text and "| Čaj |  |" in text
    assert "(+29 redova)" in text


def test_tools_registered():
    tools = asyncio.run(mcp_server.mcp.list_tools())
    assert {t.name for t in tools} == {"pitaj_propise", "pitaj_prodaju", "stanje"}
