"""Bodovanje evaluacije: hit, kljucne rijeci s alternativama, citati, odbijanje."""
import json
from pathlib import Path

import pytest

pytest.importorskip("httpx")
import eval as ev  # noqa: E402

SOURCES = [{"id": 1, "filename": "NN - 2025 - 89 - 1233.pdf", "page": 2},
           {"id": 2, "filename": "Vodic_Fiskalizacija 2.0.pdf", "page": 1}]


def case(**kw):
    base = {"id": "t", "type": "answerable", "expect_docs": ["89 - 1233"], "expect_keywords": ["jedinstven"]}
    return {**base, **kw}


def test_pass_with_citation():
    r = ev.evaluate_one(case(), {"answer": "JIR je Jedinstveni identifikator računa [1].", "sources": SOURCES}, 100)
    assert r["passed"] and r["hit"] and r["citations"]


def test_keyword_alternatives_handle_inflection():
    c = case(expect_keywords=["porezna uprava|porezne uprave"])
    r = ev.evaluate_one(c, {"answer": "Određuje ga sustav Porezne uprave [1].", "sources": SOURCES}, 100)
    assert r["keywords"]


def test_invalid_citation_fails():
    r = ev.evaluate_one(case(), {"answer": "Jedinstveni identifikator [7].", "sources": SOURCES}, 100)
    assert not r["citations"] and not r["passed"]


def test_unanswerable_needs_abstention():
    c = case(type="unanswerable", expect_docs=[], expect_keywords=[])
    ok = ev.evaluate_one(c, {"answer": "Ne mogu pronaći odgovor u dostupnim dokumentima.", "sources": SOURCES}, 100)
    bad = ev.evaluate_one(c, {"answer": "Francuska je osvojila prvenstvo.", "sources": SOURCES}, 100)
    assert ok["passed"] and not bad["passed"]


def test_question_file_is_valid():
    lines = (Path(ev.HERE) / "evals" / "questions.jsonl").read_text(encoding="utf-8").splitlines()
    cases = [json.loads(l) for l in lines if l.strip()]
    assert len({c["id"] for c in cases}) == len(cases), "ID-jevi moraju biti jedinstveni"
    for c in cases:
        assert c["type"] in {"answerable", "unanswerable"}
        if c["type"] == "answerable":
            assert c["expect_docs"] and c["expect_keywords"]
