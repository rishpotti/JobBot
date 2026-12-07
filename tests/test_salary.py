from __future__ import annotations

import pytest

from jobbot import salary


def test_yearly():
    r = salary.normalize(120000, 150000, "yearly", "USD", "jobspy")
    assert r == {"salary_min": 120000, "salary_max": 150000, "salary_currency": "USD",
                 "salary_interval": "yearly", "salary_source": "jobspy"}


@pytest.mark.parametrize("interval,mult", [
    ("1 YEAR", 1), ("per-year-salary", 1), ("annual", 1), ("year", 1),
    ("monthly", 12), ("weekly", 52), ("daily", 260),
    ("hourly", 2080), ("hour", 2080), ("per-hour-wage", 2080),
])
def test_intervals(interval, mult):
    r = salary.normalize(10, 20, interval, "USD", "x")
    assert (r["salary_min"], r["salary_max"]) == (10 * mult, 20 * mult)
    assert r["salary_interval"] == "yearly"


def test_missing_currency_and_one_sided_and_swap():
    r = salary.normalize(None, 100000, "yearly", "", "ashby")
    assert (r["salary_min"], r["salary_max"], r["salary_currency"]) == (100000, 100000, "USD")
    r = salary.normalize(200000, 100000, "yearly", "USD", "x")
    assert (r["salary_min"], r["salary_max"]) == (100000, 200000)


def test_non_usd_kept_and_rounding():
    r = salary.normalize(50.5, 60.25, "hourly", "CAD", "lever")
    assert r["salary_currency"] == "CAD"
    assert r["salary_min"] == round(50.5 * 2080)


def test_empty_and_nan():
    empty = {"salary_min": None, "salary_max": None, "salary_currency": "",
             "salary_interval": "", "salary_source": ""}
    assert salary.normalize(None, None, "yearly", "USD", "x") == empty
    assert salary.normalize(float("nan"), float("nan"), "yearly", "USD", "x") == empty


def test_unconvertible_interval_kept():
    r = salary.normalize(100, 200, "fortnight", "USD", "x")
    assert (r["salary_min"], r["salary_interval"]) == (100, "fortnight")


@pytest.mark.parametrize("text", [
    "Pay: $120,000 - $150,000 per year",
    "Range $120,000—$150,000.",
    "Range $120k–150k",
    "Range $120K - $150K",
    "Range $120,000 to $150,000",
])
def test_from_text_annual(text):
    r = salary.from_text(text)
    assert (r["salary_min"], r["salary_max"]) == (120000, 150000)
    assert r["salary_source"] == "jd_text" and r["salary_interval"] == "yearly"


def test_from_text_hourly():
    for t in ("$45 - $60 per hour", "$45 - $60/hr"):
        r = salary.from_text(t)
        assert (r["salary_min"], r["salary_max"]) == (45 * 2080, 60 * 2080)


def test_from_text_multiple_and_ignored():
    r = salary.from_text("CA: $100,000 - $130,000. NY: $110,000 - $160,000. Bonus $5,000 - $10,000")
    assert (r["salary_min"], r["salary_max"]) == (100000, 160000)
    assert salary.from_text("no pay info") == salary.normalize(None, None, "", "", "")
    assert salary.from_text("$2,000,000 - $3,000,000")["salary_min"] is None


def test_has_salary():
    assert salary.has_salary({"salary_min": 1000, "salary_max": None})
    assert not salary.has_salary({"salary_min": None, "salary_max": None})
    assert not salary.has_salary({})
