from datetime import datetime

from app.normalize import (
    CanonicalMapper, company_key, parse_date, parse_number, clean_text,
)


def test_numbers():
    assert parse_number("₹1,20,000") == 120000
    assert parse_number("$1.2M") == 1_200_000
    assert parse_number("250k") == 250_000
    assert parse_number("3.5 lakh") == 350_000
    assert parse_number("2 Cr") == 20_000_000
    assert parse_number("(5,000)") == -5000
    assert parse_number("N/A") is None
    assert parse_number("") is None
    assert parse_number(42) == 42.0


def test_dates():
    assert parse_date("2025-08-05").date().isoformat() == "2025-08-05"
    assert parse_date("05/08/2025").date().isoformat() == "2025-08-05"   # dayfirst
    assert parse_date("Aug 5, 2025").date().isoformat() == "2025-08-05"
    assert parse_date("5th Aug 2025").date().isoformat() == "2025-08-05"
    assert parse_date(45874).year == 2025                                 # excel serial
    assert parse_date("TBD") is None
    assert parse_date(None) is None


def test_canonical_mapper():
    m = CanonicalMapper()
    a = m.map("closed won")
    assert m.map("Closed-Won ") == a
    assert m.map("CLOSED WON") == a
    b = m.map("Negotiation")
    assert m.map("negotation") == b        # typo fuzzy-matched
    assert m.map(None) is None


def test_company_key():
    assert company_key("Acme Pvt Ltd.") == company_key("ACME")
    assert company_key("Tata Solutions") == company_key("Tata")
    assert company_key("  ") is None


def test_clean_text():
    assert clean_text("  hello   world ") == "hello world"
    assert clean_text("n/a") is None
