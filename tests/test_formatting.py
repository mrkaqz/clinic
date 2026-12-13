from datetime import date, datetime

import pytest

from app.formatting import baht, baht_plain, bp_to_pct, parse_baht, parse_percent_bp, thaidate


def test_baht():
    assert baht(123450) == "1,234.50"
    assert baht(0) == "0.00"
    assert baht(5) == "0.05"
    assert baht(-123450) == "-1,234.50"
    assert baht(100000000) == "1,000,000.00"
    assert baht(None) == ""
    assert baht_plain(3000000) == "30000.00"


def test_thaidate():
    assert thaidate(date(2026, 8, 1)) == "1 ส.ค. 2569"
    assert thaidate(datetime(2025, 12, 31, 10, 0)) == "31 ธ.ค. 2568"
    assert thaidate(date(2026, 1, 5), full_month=True) == "5 มกราคม 2569"
    assert thaidate(None) == ""


def test_parse_baht():
    assert parse_baht("1,234.50") == 123450
    assert parse_baht("30000") == 3000000
    assert parse_baht("") == 0
    assert parse_baht("0.5") == 50
    assert parse_baht("-20", allow_negative=True) == -2000
    for bad in ["abc", "1.234", "-5", "1e3"]:
        with pytest.raises(ValueError):
            parse_baht(bad)


def test_percent():
    assert parse_percent_bp("70") == 7000
    assert parse_percent_bp("12.5") == 1250
    assert parse_percent_bp("") == 0
    assert parse_percent_bp("100") == 10000
    for bad in ["101", "-1", "x", "1.234"]:
        with pytest.raises(ValueError):
            parse_percent_bp(bad)
    assert bp_to_pct(7000) == "70"
    assert bp_to_pct(1250) == "12.5"
    assert bp_to_pct(1205) == "12.05"
    assert bp_to_pct(0) == "0"
