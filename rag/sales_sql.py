"""
Text-to-SQL za prodaju iz kase: pitanje na hrvatskom -> SQL -> rezultat -> odgovor.

Sigurnost (AI-generirani SQL nikad se ne vjeruje):
  1. statička provjera: samo jedan SELECT/WITH, bez DML/DDL i sistemskih tablica
  2. izvrsava se kao korisnik fiskal_ro koji ima SAMO SELECT na tablici sales
  3. READ ONLY transakcija + statement_timeout + LIMIT
"""

import re
from datetime import date, datetime
from decimal import Decimal

SCHEMA_DOC = """Tablica sales (PostgreSQL), jedan red = jedna stavka na racunu u kaficu:
  racun      TEXT       broj racuna (vise stavki moze imati isti racun)
  ts         TIMESTAMP  datum i vrijeme prodaje
  artikl     TEXT       naziv artikla, npr. 'Kava', 'Ožujsko 0,5', 'Cappuccino'
  kategorija TEXT       npr. 'Topli napici', 'Pivo', 'Sokovi', 'Vino', 'Hrana', 'Žestoka pića'
  kolicina   NUMERIC    prodana kolicina
  cijena     NUMERIC    jedinicna cijena u EUR
  iznos      NUMERIC    kolicina * cijena u EUR
  placanje   TEXT       'gotovina', 'kartica', 'transakcijski' ili 'ostalo'
  operater   TEXT       ime konobara/operatera (postoji samo kad je spojena baza kase)"""

SQL_SYSTEM = f"""Ti pretvaras pitanja na hrvatskom u JEDAN PostgreSQL SELECT upit.
{SCHEMA_DOC}

Pravila:
- Vrati SAMO SQL, bez objasnjenja, bez ```.
- Samo SELECT (ili WITH ... SELECT). Nikad INSERT/UPDATE/DELETE/DDL.
- Dan u tjednu: extract(isodow from ts) -> 1=ponedjeljak ... 5=petak, 6=subota, 7=nedjelja.
- Sat: extract(hour from ts). Mjesec: date_trunc('month', ts).
- Za trazenje artikla koristi ILIKE, npr. artikl ILIKE '%kava%'.
- Promet = sum(iznos). Broj racuna = count(DISTINCT racun).
- Zaokruzi novac na 2 decimale: round(sum(iznos), 2).
- Daj stupcima citljive hrvatske nazive (AS promet_eur, AS broj_racuna...).
- Ograniči rezultat na najvise 50 redova.
- Ako pitanje nema veze s prodajom, vrati tocno: SELECT 'NEPOVEZANO' AS greska"""

ANSWER_SYSTEM = """Ti si analiticar prodaje za kafic. Na temelju pitanja, SQL upita i rezultata
odgovori kratko i jasno na hrvatskom (2-5 recenica). Navedi konkretne brojeve iz rezultata,
iznose u EUR s dvije decimale, a kolicine bez decimala ako su cijeli brojevi (448, ne 448,0). Ne izmisljaj podatke kojih nema u rezultatu.
Ako je rezultat prazan, reci da za to nema podataka."""

FORBIDDEN = re.compile(
    r"\b(insert|update|delete|merge|drop|alter|create|truncate|grant|revoke|copy|call|do|"
    r"execute|vacuum|analyze|lock|listen|notify|set|reset|comment|security|set_config|"
    r"lo_import|lo_export|dblink)\b|\bpg_\w*|information_schema|;\s*\S",
    re.IGNORECASE,
)


class UnsafeSQL(ValueError):
    pass


def clean_sql(text: str) -> str:
    """Izvuci SQL iz odgovora modela i provjeri da je siguran."""
    s = text.strip()
    m = re.search(r"```(?:sql)?\s*(.*?)```", s, re.S | re.I)
    if m:
        s = m.group(1).strip()
    s = s.rstrip().rstrip(";").strip()
    if not re.match(r"^(select|with)\b", s, re.I):
        raise UnsafeSQL("upit ne pocinje sa SELECT/WITH")
    # komentari mogu sakriti naredbe
    if "--" in s or "/*" in s:
        raise UnsafeSQL("komentari nisu dozvoljeni")
    stripped = re.sub(r"'(?:[^']|'')*'", "''", s)      # ignoriraj sadrzaj stringova
    bad = FORBIDDEN.search(stripped)
    if bad:
        raise UnsafeSQL(f"zabranjena konstrukcija: {bad.group(0).strip()}")
    return s


def limited(sql: str, limit: int = 200) -> str:
    return f"SELECT * FROM ({sql}) AS q LIMIT {limit}"


def to_json_value(v):
    if isinstance(v, Decimal):
        return float(v)
    if isinstance(v, (datetime, date)):
        return v.isoformat(sep=" ") if isinstance(v, datetime) else v.isoformat()
    return v


def format_rows_for_llm(columns: list[str], rows: list[list], max_rows: int = 40) -> str:
    if not rows:
        return "(prazan rezultat)"
    lines = [" | ".join(columns)]
    lines += [" | ".join("" if v is None else str(v) for v in r) for r in rows[:max_rows]]
    if len(rows) > max_rows:
        lines.append(f"... (+{len(rows) - max_rows} redova)")
    return "\n".join(lines)
