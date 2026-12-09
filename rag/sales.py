"""
Fiskal Asistent - prodaja iz kase (CSV).

    python sales.py sample                  # napravi primjer: ../data/prodaja_primjer.csv
    python sales.py import ../data/prodaja_primjer.csv
    python sales.py import moja_kasa.csv --dry-run   # samo provjeri, ne upisuj

CSV moze biti s ';' ili ',' kao separatorom i s decimalnim zarezom (1,60).
Prepoznati stupci (velika/mala slova svejedno):
    datum | date                 (obavezno)  01.12.2026 ili 2026-12-01, moze i s vremenom
    vrijeme | time               (opcionalno, npr. 08:15)
    racun | broj_racuna | receipt (obavezno)
    artikl | naziv | item        (obavezno)
    kolicina | qty               (obavezno)
    cijena | price               (opcionalno ako postoji iznos)
    iznos | ukupno | total       (opcionalno ako postoji cijena)
    kategorija | grupa           (opcionalno)
    placanje | nacin_placanja    (opcionalno: gotovina, kartica, transakcijski)
"""

import argparse
import csv
import io
import os
import random
import sys
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from decimal import Decimal, InvalidOperation
from pathlib import Path

from dotenv import load_dotenv

load_dotenv()
DATABASE_URL = os.getenv("DATABASE_URL", "postgresql://fiskal:fiskal@localhost:5432/fiskal")
RO_USER = os.getenv("SALES_RO_USER", "fiskal_ro")
RO_PASSWORD = os.getenv("SALES_RO_PASSWORD", "fiskal_ro")

SCHEMA_SQL = f"""
CREATE TABLE IF NOT EXISTS sales (
    id          SERIAL PRIMARY KEY,
    racun       TEXT NOT NULL,
    ts          TIMESTAMP NOT NULL,
    artikl      TEXT NOT NULL,
    kategorija  TEXT,
    kolicina    NUMERIC(12,3) NOT NULL,
    cijena      NUMERIC(12,2) NOT NULL,
    iznos       NUMERIC(12,2) NOT NULL,
    placanje    TEXT,
    source_file TEXT,
    imported_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    UNIQUE (racun, ts, artikl)
);
CREATE INDEX IF NOT EXISTS sales_ts_idx ON sales (ts);
CREATE INDEX IF NOT EXISTS sales_artikl_idx ON sales (artikl);

-- Korisnik samo za citanje: AI-generirani SQL se izvrsava kao on
DO $$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = '{RO_USER}') THEN
        CREATE ROLE {RO_USER} LOGIN PASSWORD '{RO_PASSWORD}';
    END IF;
END $$;
REVOKE ALL ON ALL TABLES IN SCHEMA public FROM {RO_USER};
GRANT USAGE ON SCHEMA public TO {RO_USER};
GRANT SELECT ON sales TO {RO_USER};
"""

ALIASES = {
    "datum": {"datum", "date", "dan"},
    "vrijeme": {"vrijeme", "time", "sat"},
    "racun": {"racun", "račun", "broj_racuna", "broj računa", "br_racuna", "receipt", "invoice"},
    "artikl": {"artikl", "naziv", "proizvod", "item", "product"},
    "kolicina": {"kolicina", "količina", "kol", "qty", "quantity"},
    "cijena": {"cijena", "jed_cijena", "price", "unit_price"},
    "iznos": {"iznos", "ukupno", "total", "amount"},
    "kategorija": {"kategorija", "grupa", "category"},
    "placanje": {"placanje", "plaćanje", "nacin_placanja", "način plaćanja", "payment"},
}
REQUIRED = ["datum", "racun", "artikl", "kolicina"]
DATE_FORMATS = ["%d.%m.%Y", "%d.%m.%Y.", "%Y-%m-%d", "%d/%m/%Y"]
TIME_FORMATS = ["%H:%M", "%H:%M:%S"]


@dataclass
class Row:
    racun: str
    ts: datetime
    artikl: str
    kategorija: str | None
    kolicina: Decimal
    cijena: Decimal
    iznos: Decimal
    placanje: str | None


# ---------- parsiranje ----------

def parse_decimal(s: str) -> Decimal:
    s = (s or "").strip().replace(" ", "").replace("€", "").replace("EUR", "")
    if "," in s and "." in s:          # 1.234,56 -> 1234.56
        s = s.replace(".", "").replace(",", ".")
    else:
        s = s.replace(",", ".")
    return Decimal(s)


def parse_ts(d: str, t: str | None) -> datetime:
    d = d.strip()
    if " " in d and not t:             # "01.12.2026 08:15"
        d, t = d.split(" ", 1)
    for f in DATE_FORMATS:
        try:
            day = datetime.strptime(d, f).date()
            break
        except ValueError:
            continue
    else:
        raise ValueError(f"neispravan datum '{d}'")
    if not t or not t.strip():
        return datetime.combine(day, datetime.min.time())
    for f in TIME_FORMATS:
        try:
            return datetime.combine(day, datetime.strptime(t.strip(), f).time())
        except ValueError:
            continue
    raise ValueError(f"neispravno vrijeme '{t}'")


def map_columns(header: list[str]) -> dict[str, int]:
    norm = [h.strip().lower().lstrip("﻿") for h in header]
    mapping = {}
    for field, names in ALIASES.items():
        for i, h in enumerate(norm):
            if h in names:
                mapping[field] = i
                break
    missing = [f for f in REQUIRED if f not in mapping]
    if "cijena" not in mapping and "iznos" not in mapping:
        missing.append("cijena ili iznos")
    if missing:
        raise ValueError(f"CSV nema obavezne stupce: {', '.join(missing)}. Pronadeni stupci: {header}")
    return mapping


def read_csv(path: Path) -> tuple[list[Row], list[str]]:
    """Vraca (ispravni redovi, greske). Jedan los red ne rusi cijeli uvoz."""
    raw = path.read_bytes()
    for enc in ("utf-8-sig", "cp1250", "latin-1"):     # Windows kase cesto spremaju u cp1250
        try:
            text = raw.decode(enc)
            break
        except UnicodeDecodeError:
            continue
    dialect = csv.Sniffer().sniff(text[:4096], delimiters=";,\t")
    reader = csv.reader(io.StringIO(text), dialect)
    header = next(reader)
    m = map_columns(header)
    get = lambda r, k: r[m[k]].strip() if k in m and m[k] < len(r) else ""

    rows, errors = [], []
    for n, r in enumerate(reader, start=2):
        if not any(c.strip() for c in r):
            continue
        try:
            qty = parse_decimal(get(r, "kolicina"))
            price = parse_decimal(get(r, "cijena")) if get(r, "cijena") else None
            total = parse_decimal(get(r, "iznos")) if get(r, "iznos") else None
            if price is None:
                price = (total / qty).quantize(Decimal("0.01")) if qty else Decimal(0)
            if total is None:
                total = (price * qty).quantize(Decimal("0.01"))
            if not get(r, "artikl"):
                raise ValueError("prazan artikl")
            if not get(r, "racun"):
                raise ValueError("prazan broj racuna")
            if qty == 0:
                raise ValueError("kolicina je 0")
            if abs(price * qty - total) > Decimal("0.05"):
                raise ValueError(f"iznos {total} != cijena {price} x kolicina {qty}")
            rows.append(Row(
                racun=get(r, "racun"), ts=parse_ts(get(r, "datum"), get(r, "vrijeme") or None),
                artikl=get(r, "artikl"), kategorija=get(r, "kategorija") or None,
                kolicina=qty, cijena=price, iznos=total,
                placanje=(get(r, "placanje") or None) and get(r, "placanje").lower(),
            ))
        except (ValueError, InvalidOperation, ZeroDivisionError) as e:
            errors.append(f"red {n}: {e}")
    return rows, errors


# ---------- baza ----------

def ensure_schema(conn) -> None:
    conn.execute(SCHEMA_SQL)


def import_rows(conn, rows: list[Row], source: str) -> int:
    with conn.transaction():
        with conn.cursor() as cur:
            before = conn.execute("SELECT count(*) FROM sales").fetchone()[0]
            cur.executemany(
                "INSERT INTO sales (racun, ts, artikl, kategorija, kolicina, cijena, iznos, placanje, source_file) "
                "VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s) ON CONFLICT (racun, ts, artikl) DO NOTHING",
                [(r.racun, r.ts, r.artikl, r.kategorija, r.kolicina, r.cijena, r.iznos, r.placanje, source)
                 for r in rows],
            )
            after = conn.execute("SELECT count(*) FROM sales").fetchone()[0]
    return after - before


# ---------- primjer podataka (kafic) ----------

MENU = [  # artikl, kategorija, cijena, tezina radnim danom, tezina vikendom
    ("Kava", "Topli napici", "1.60", 30, 20),
    ("Kava s mlijekom", "Topli napici", "1.90", 22, 16),
    ("Cappuccino", "Topli napici", "2.20", 14, 14),
    ("Čaj", "Topli napici", "1.80", 6, 5),
    ("Topla čokolada", "Topli napici", "2.50", 4, 6),
    ("Coca-Cola 0,25", "Sokovi", "3.00", 8, 10),
    ("Cedevita", "Sokovi", "2.20", 6, 7),
    ("Prirodni sok naranča", "Sokovi", "3.20", 5, 7),
    ("Mineralna voda", "Sokovi", "2.20", 9, 9),
    ("Ožujsko 0,5", "Pivo", "3.20", 8, 18),
    ("Karlovačko 0,5", "Pivo", "3.20", 6, 14),
    ("Gemišt", "Vino", "2.00", 5, 12),
    ("Pelinkovac", "Žestoka pića", "2.50", 2, 6),
    ("Kroasan", "Hrana", "1.80", 7, 5),
]


def make_sample(path: Path, start: date = date(2026, 9, 1), days: int = 91, seed: int = 42) -> int:
    rnd = random.Random(seed)
    path.parent.mkdir(parents=True, exist_ok=True)
    n_rows, receipt = 0, 1000
    with path.open("w", newline="", encoding="utf-8") as f:
        w = csv.writer(f, delimiter=";")
        w.writerow(["Datum", "Vrijeme", "Racun", "Artikl", "Kategorija", "Kolicina", "Cijena", "Iznos", "Placanje"])
        for d in range(days):
            day = start + timedelta(days=d)
            weekend = day.weekday() >= 4                     # pet, sub, ned
            n_receipts = rnd.randint(90, 130) if weekend else rnd.randint(55, 85)
            weights = [m[4] if weekend else m[3] for m in MENU]
            for _ in range(n_receipts):
                hour = rnd.choices(range(7, 24), weights=[6, 9, 9, 7, 5, 5, 4, 4, 4, 5, 6, 7, 8, 8, 7, 5, 3])[0]
                if not weekend and hour >= 22:
                    hour = rnd.randint(7, 21)
                t = f"{hour:02d}:{rnd.randint(0, 59):02d}"
                receipt += 1
                pay = "kartica" if rnd.random() < (0.55 if weekend else 0.45) else "gotovina"
                for item in dict.fromkeys(rnd.choices(MENU, weights=weights, k=rnd.choice([1, 1, 2, 2, 3]))):  # bez duplikata, stabilan redoslijed
                    qty = rnd.choices([1, 2, 3, 4], weights=[70, 20, 7, 3])[0]
                    price = Decimal(item[2])
                    w.writerow([day.strftime("%d.%m.%Y"), t, f"{receipt}/1/1", item[0], item[1], qty,
                                str(price).replace(".", ","), str(price * qty).replace(".", ","), pay])
                    n_rows += 1
    return n_rows


# ---------- CLI ----------

def main() -> None:
    import psycopg
    ap = argparse.ArgumentParser(description="Uvoz prodaje iz kase (CSV)")
    sub = ap.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("sample", help="napravi primjer CSV-a (kafic, 3 mjeseca)")
    s.add_argument("--out", type=Path, default=Path(__file__).parent.parent / "data" / "prodaja_primjer.csv")
    i = sub.add_parser("import", help="uvezi CSV u bazu")
    i.add_argument("csv", type=Path)
    i.add_argument("--dry-run", action="store_true", help="samo provjeri datoteku")
    args = ap.parse_args()

    if args.cmd == "sample":
        n = make_sample(args.out)
        print(f"Napravljen {args.out} ({n} stavki)")
        return

    rows, errors = read_csv(args.csv)
    print(f"{args.csv.name}: {len(rows)} ispravnih stavki, {len(errors)} gresaka")
    for e in errors[:20]:
        print("  !", e)
    if len(errors) > 20:
        print(f"  ... i jos {len(errors) - 20}")
    if args.dry_run or not rows:
        return
    with psycopg.connect(DATABASE_URL, autocommit=True) as conn:
        ensure_schema(conn)
        added = import_rows(conn, rows, args.csv.name)
        total, first, last = conn.execute("SELECT count(*), min(ts), max(ts) FROM sales").fetchone()
    print(f"Uvezeno novih: {added} (duplikati preskoceni: {len(rows) - added})")
    print(f"U bazi ukupno {total} stavki, od {first:%d.%m.%Y} do {last:%d.%m.%Y}")


if __name__ == "__main__":
    main()
