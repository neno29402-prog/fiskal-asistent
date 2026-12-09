"""
Fiskal Asistent - evaluacija kvalitete (offline eval set).

Za svako pitanje iz evals/questions.jsonl poziva pokrenuti RAG API (/ask) i mjeri:
  - retrieval hit@k : je li medju izvorima barem jedan ocekivani dokument
  - keywords        : sadrzi li odgovor ocekivane kljucne rijeci
  - citations       : ima li odgovor citate [n] koji postoje medju izvorima
  - abstain         : za pitanja izvan dokumenata - je li model odbio odgovoriti (ne izmislja)
  - latency         : trajanje odgovora

    python eval.py                       # svi testovi, API na localhost:8000
    python eval.py --only jir-def,zki-def
    python eval.py --delay 13            # pauza izmedju pitanja (besplatni Gemini: 5/min)

Rezultat: evals/report.md (tablica) + evals/results-<vrijeme>.json
"""

import argparse
import json
import re
import sys
import time
from datetime import datetime
from pathlib import Path

import httpx

HERE = Path(__file__).resolve().parent
ABSTAIN = re.compile(r"ne mogu (pronaći|pronaci|naći|naci)|nema (podataka|informacija)|nije (navedeno|spomenuto)"
                     r"|izvori ne sadrže|izvori ne sadrze|ne sadrže (informacij|podat)", re.I)


def norm(s: str) -> str:
    return s.lower()


def evaluate_one(case: dict, resp: dict, ms: int) -> dict:
    answer = resp.get("answer", "")
    sources = resp.get("sources", [])
    files = [s["filename"] for s in sources]
    abstained = bool(ABSTAIN.search(answer))
    cited = {int(n) for n in re.findall(r"\[(\d+)\]", answer)}
    valid_ids = {s["id"] for s in sources}
    res = {"id": case["id"], "type": case["type"], "ms": ms, "answer": answer, "sources": files}

    if case["type"] == "unanswerable":
        res["abstain"] = abstained
        res["passed"] = abstained
        return res

    hit = any(any(exp.lower() in f.lower() for f in files) for exp in case["expect_docs"])
    # svaka kljucna rijec moze imati alternative odvojene s "|" (hrvatski padezi, sinonimi)
    kw = all(any(norm(alt) in norm(answer) for alt in k.split("|")) for k in case["expect_keywords"])
    cites_ok = bool(cited) and cited <= valid_ids
    res.update(hit=hit, keywords=kw, citations=cites_ok, abstain=abstained,
               passed=hit and kw and cites_ok and not abstained)
    return res


def ask(client: httpx.Client, url: str, question: str, retries: int = 3) -> tuple[dict, int]:
    for attempt in range(retries):
        t0 = time.perf_counter()
        r = client.post(f"{url}/ask", json={"question": question})
        ms = round((time.perf_counter() - t0) * 1000)
        if r.status_code == 200:
            return r.json(), ms
        if "429" in r.text and attempt < retries - 1:        # limit besplatnog plana
            print("    (limit API-ja, cekam 30 s)")
            time.sleep(30)
            continue
        return {"answer": f"HTTP {r.status_code}: {r.text[:200]}", "sources": []}, ms
    return {"answer": "", "sources": []}, 0


def write_report(results: list[dict], model: str) -> Path:
    ans = [r for r in results if r["type"] == "answerable"]
    una = [r for r in results if r["type"] == "unanswerable"]
    pct = lambda n, d: f"{100 * n / d:.0f}%" if d else "-"
    lat = sorted(r["ms"] for r in results)
    p50 = lat[len(lat) // 2] if lat else 0

    lines = [
        f"# Eval report - {datetime.now():%Y-%m-%d %H:%M}",
        "",
        f"Model: `{model}` · pitanja: {len(results)}",
        "",
        "| Metrika | Rezultat |",
        "|---|---|",
        f"| **Ukupno prolazi** | **{pct(sum(r['passed'] for r in results), len(results))}** |",
        f"| Retrieval hit@k (ocekivani dokument medju izvorima) | {pct(sum(r['hit'] for r in ans), len(ans))} |",
        f"| Kljucne rijeci u odgovoru | {pct(sum(r['keywords'] for r in ans), len(ans))} |",
        f"| Ispravni citati [n] | {pct(sum(r['citations'] for r in ans), len(ans))} |",
        f"| Odbijanje pitanja izvan dokumenata | {pct(sum(r['abstain'] for r in una), len(una))} |",
        f"| Latencija p50 | {p50 / 1000:.1f} s |",
        "",
        "| ID | Tip | Prolazi | Hit | Kljucne | Citati | Odbio | ms |",
        "|---|---|---|---|---|---|---|---|",
    ]
    mark = lambda v: "✅" if v else ("❌" if v is False else "")
    for r in results:
        lines.append(f"| {r['id']} | {r['type']} | {mark(r['passed'])} | {mark(r.get('hit'))} | "
                     f"{mark(r.get('keywords'))} | {mark(r.get('citations'))} | "
                     f"{mark(r.get('abstain')) if r['type'] == 'unanswerable' else ''} | {r['ms']} |")
    lines += ["", "## Neuspjeli odgovori", ""]
    for r in results:
        if not r["passed"]:
            lines += [f"**{r['id']}** - izvori: {', '.join(r['sources']) or '-'}", "", f"> {r['answer'][:500]}", ""]
    out = HERE / "evals" / "report.md"
    out.write_text("\n".join(lines), encoding="utf-8")
    return out


def main() -> None:
    ap = argparse.ArgumentParser(description="Evaluacija Fiskal Asistenta")
    ap.add_argument("--url", default="http://localhost:8000")
    ap.add_argument("--only", help="ID-jevi odvojeni zarezom")
    ap.add_argument("--delay", type=float, default=13.0, help="sekunde izmedju pitanja (default 13 za besplatni Gemini)")
    args = ap.parse_args()

    cases = [json.loads(l) for l in (HERE / "evals" / "questions.jsonl").read_text(encoding="utf-8").splitlines() if l.strip()]
    if args.only:
        keep = set(args.only.split(","))
        cases = [c for c in cases if c["id"] in keep]

    with httpx.Client(timeout=300) as client:
        try:
            health = client.get(f"{args.url}/health").json()
        except httpx.HTTPError:
            sys.exit(f"RAG API nije dostupan na {args.url} - prvo pokreni start.bat")
        model = health.get("llm", "?")
        print(f"Model: {model} · {len(cases)} pitanja · pauza {args.delay:.0f} s\n")

        results = []
        for i, c in enumerate(cases, 1):
            resp, ms = ask(client, args.url, c["question"])
            r = evaluate_one(c, resp, ms)
            results.append(r)
            print(f"[{i:2}/{len(cases)}] {'PASS' if r['passed'] else 'FAIL'}  {c['id']:<16} {ms / 1000:5.1f} s")
            if i < len(cases):
                time.sleep(args.delay)

    stamp = datetime.now().strftime("%Y%m%d-%H%M")
    (HERE / "evals" / f"results-{stamp}.json").write_text(
        json.dumps({"model": model, "results": results}, ensure_ascii=False, indent=2), encoding="utf-8")
    report = write_report(results, model)
    passed = sum(r["passed"] for r in results)
    print(f"\nProslo {passed}/{len(results)}. Izvjestaj: {report}")


if __name__ == "__main__":
    main()
