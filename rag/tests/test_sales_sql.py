"""Provjera AI-generiranog SQL-a: samo jedan SELECT, bez DML/DDL i sistemskih tablica."""
import pytest

from sales_sql import UnsafeSQL, clean_sql, format_rows_for_llm, limited, to_json_value


@pytest.mark.parametrize("raw, expected", [
    ("SELECT artikl FROM sales", "SELECT artikl FROM sales"),
    ("```sql\nSELECT 1;\n```", "SELECT 1"),
    ("WITH x AS (SELECT * FROM sales) SELECT count(*) FROM x", "WITH x AS (SELECT * FROM sales) SELECT count(*) FROM x"),
    # rijeci unutar stringova su dozvoljene
    ("SELECT 'drop table; set' AS t", "SELECT 'drop table; set' AS t"),
])
def test_valid_sql_passes(raw, expected):
    assert clean_sql(raw) == expected


@pytest.mark.parametrize("raw", [
    "DELETE FROM sales",
    "SELECT 1; DROP TABLE sales",
    "SELECT * FROM pg_catalog.pg_user",
    "SELECT pg_sleep(10)",
    "SELECT 1 -- komentar",
    "SELECT 1 /* skriveno */",
    "WITH d AS (DELETE FROM sales RETURNING *) SELECT * FROM d",
    "SELECT set_config('a', 'b', false)",
    "SELECT * FROM information_schema.tables",
    "Evo upita koji trazite",
])
def test_unsafe_sql_rejected(raw):
    with pytest.raises(UnsafeSQL):
        clean_sql(raw)


def test_limited_wraps_query():
    assert limited("SELECT 1", 10) == "SELECT * FROM (SELECT 1) AS q LIMIT 10"


def test_json_values():
    from datetime import date, datetime
    from decimal import Decimal
    assert to_json_value(Decimal("1.50")) == 1.5
    assert to_json_value(date(2026, 12, 9)) == "2026-12-09"
    assert to_json_value(datetime(2026, 12, 9, 8, 15)) == "2026-12-09 08:15:00"
    assert to_json_value("x") == "x"


def test_rows_for_llm_truncates():
    text = format_rows_for_llm(["a"], [[i] for i in range(50)], max_rows=5)
    assert text.splitlines()[0] == "a"
    assert "+45 redova" in text
    assert format_rows_for_llm(["a"], []) == "(prazan rezultat)"
