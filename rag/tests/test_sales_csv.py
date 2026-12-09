"""Uvoz CSV-a iz kase: formati, validacija redova, primjer podataka."""
from decimal import Decimal

import sales


def write(tmp_path, text, encoding="utf-8"):
    p = tmp_path / "kasa.csv"
    p.write_bytes(text.encode(encoding))
    return p


def test_semicolon_decimal_comma(tmp_path):
    p = write(tmp_path, "Datum;Vrijeme;Racun;Artikl;Kolicina;Cijena;Iznos;Placanje\n"
                        "01.12.2026;08:15;R1;Kava;2;1,60;3,20;Gotovina\n")
    rows, errors = sales.read_csv(p)
    assert errors == []
    r = rows[0]
    assert (r.racun, r.artikl, r.kolicina, r.cijena, r.iznos, r.placanje) == ("R1", "Kava", 2, Decimal("1.60"), Decimal("3.20"), "gotovina")
    assert r.ts.isoformat() == "2026-12-01T08:15:00"


def test_english_headers_and_cp1250(tmp_path):
    # Windows kase cesto spremaju u cp1250; zarez u nazivu mora biti u navodnicima
    p = write(tmp_path, 'date,receipt,item,qty,total\n2026-12-01 21:40,R9,"Ožujsko 0,5",2,"7,00"\n', "cp1250")
    rows, errors = sales.read_csv(p)
    assert errors == []
    r = rows[0]
    assert (r.artikl, r.kolicina, r.cijena, r.iznos) == ("Ožujsko 0,5", 2, Decimal("3.50"), Decimal("7.00"))
    assert r.ts.isoformat() == "2026-12-01T21:40:00"


def test_price_derived_from_total(tmp_path):
    p = write(tmp_path, "datum;racun;artikl;kolicina;iznos\n01.12.2026;R1;Kava;2;3,20\n")
    rows, errors = sales.read_csv(p)
    assert errors == [] and rows[0].cijena == Decimal("1.60")


def test_bad_rows_reported_not_imported(tmp_path):
    p = write(tmp_path, "datum;racun;artikl;kolicina;cijena;iznos\n"
                        "01.12.2026;R1;Kava;1;1,60;1,60\n"     # ok
                        "xx;R2;Kava;1;1,60;1,60\n"             # los datum
                        "01.12.2026;R3;;1;1,60;1,60\n"         # prazan artikl
                        "01.12.2026;R4;Kava;0;1,60;0\n"        # kolicina 0
                        "01.12.2026;R5;Kava;2;1,60;9,99\n")    # iznos != cijena x kolicina
    rows, errors = sales.read_csv(p)
    assert [r.racun for r in rows] == ["R1"]
    assert len(errors) == 4
    assert all(e.startswith("red ") for e in errors)


def test_missing_required_column(tmp_path):
    p = write(tmp_path, "datum;artikl;kolicina;cijena\n01.12.2026;Kava;1;1,60\n")
    try:
        sales.read_csv(p)
    except ValueError as e:
        assert "racun" in str(e)
    else:
        raise AssertionError("trebao je javiti da nedostaje stupac racun")


def test_sample_is_valid_and_reproducible(tmp_path):
    a, b = tmp_path / "a.csv", tmp_path / "b.csv"
    n = sales.make_sample(a, days=7)
    sales.make_sample(b, days=7)
    assert a.read_bytes() == b.read_bytes(), "isti seed mora dati iste podatke"
    rows, errors = sales.read_csv(a)
    assert errors == [] and len(rows) == n > 0
