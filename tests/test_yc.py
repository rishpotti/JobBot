"""Offline tests for YC company data, exact-name matching, and Work at a Startup parsing."""

from __future__ import annotations

import csv
import json
from datetime import date
from pathlib import Path

from jobbot.companies import CompanyMatcher
from jobbot.filters import match_type
from jobbot.runlog import RunLog
from jobbot.sources import yc

FIX = Path(__file__).parent / "fixtures"
CO = {"name": "CircuitHub", "slug": "circuithub", "batch": "Winter 2012", "team_size": "58"}


class Resp:
    def __init__(self, data=None, text="", status=200):
        self._d, self.text, self.status_code = data, text, status

    def json(self):
        return self._d

    def raise_for_status(self):
        pass


def test_parse_companies_region_filter():
    data = json.loads((FIX / "yc_hiring.json").read_text(encoding="utf-8"))
    rows = yc.parse_companies(data)
    names = [r["name"] for r in rows]
    assert "CircuitHub" in names and "Rescale" in names       # Europe; US
    assert "Razorpay" not in names                             # India + Remote is not a target
    ch = next(r for r in rows if r["name"] == "CircuitHub")
    assert ch["batch"] == "Winter 2012" and ch["team_size"] == 58 and "Robotics" in ch["tags"]


def test_region_rules():
    assert yc.region_ok(["Fully Remote"]) and yc.region_ok(["Remote", "Partly Remote"])
    assert not yc.region_ok(["India", "Remote"]) and not yc.region_ok(["Singapore"])
    assert yc.is_us_region(["United States of America"]) and not yc.is_us_region(["Europe"])


def test_refresh_writes_csv(tmp_path, monkeypatch):
    data = json.loads((FIX / "yc_hiring.json").read_text(encoding="utf-8"))
    monkeypatch.setattr(yc, "http_get", lambda url, **kw: Resp(data))
    out = tmp_path / "yc.csv"
    counts = yc.refresh_companies(out)
    assert counts["hiring_total"] == len(data) and counts["kept"] == 2 and counts["us_region"] == 1
    rows = list(csv.DictReader(out.open(encoding="utf-8", newline="")))
    assert [r["name"] for r in rows] == ["CircuitHub", "Rescale"]
    assert list(rows[0]) == yc.YC_COLUMNS


def test_yc_exact_match_only_and_match_type():
    m = CompanyMatcher([{"name": "Acme", "category": "big", "priority": False}],
                       [{"name": "Arc", "batch": "Winter 2020"}, {"name": "Scale AI", "batch": "Summer 2016"}])
    assert m.yc_batch("Arc") == "Winter 2020" and m.yc_batch("scale ai") == "Summer 2016"
    assert m.yc_batch("Arcadia") == "" and m.yc_batch("Scale") == "" and m.yc_batch("Arc Technologies") == ""
    assert match_type({"company": "Arc", "description": ""}, m) == "yc"
    assert match_type({"company": "Acme", "description": ""}, m) == "list"
    assert match_type({"company": "Arcadia", "description": ""}, m) == "unlisted"


def test_yc_wins_over_list():
    m = CompanyMatcher([{"name": "Ramp", "category": "big", "priority": False}], [{"name": "Ramp", "batch": "W19"}])
    assert match_type({"company": "Ramp", "description": ""}, m) == "yc"


def test_parse_salary_range_and_age():
    s = yc.parse_salary_range("\u00a380K - \u00a3150K GBP")
    assert (s["salary_min"], s["salary_max"], s["salary_currency"]) == (80000, 150000, "GBP")
    s = yc.parse_salary_range("$120K - $180K")
    assert (s["salary_min"], s["salary_max"], s["salary_currency"]) == (120000, 180000, "USD")
    assert yc.parse_salary_range("")["salary_min"] is None
    today = date(2026, 12, 7)
    assert yc.parse_age("3 days", today) == "2026-12-04"
    assert yc.parse_age("about 1 year", today) == "2025-12-07"
    assert yc.parse_age("about 2 months", today) == "2026-10-08"
    assert yc.parse_age("", today) == ""


def test_parse_jobs_page():
    page = (FIX / "yc_jobs_page.html").read_text(encoding="utf-8")
    jobs = yc.parse_jobs_page(page, CO, date(2026, 12, 7))
    assert len(jobs) == 3
    j = jobs[0]
    assert j["source"] == "yc" and j["apply_channel"] == "waas" and j["match_type"] == "yc"
    assert j["native_key"] == "yc:81917" and j["yc_batch"] == "Winter 2012"
    assert j["url"].startswith("https://www.ycombinator.com/companies/circuithub/jobs/")
    assert j["company"] == "CircuitHub" and j["title"] == "Computer Vision Engineer"
    assert "yc_team:58" in j["flags"] and j["job_type"] == "Full-time"
    assert (j["salary_min"], j["salary_currency"]) == (80000, "GBP") and j["salary_source"] == "yc"
    assert "New grads welcome" in j["description"]
    assert yc.parse_jobs_page("<html></html>", CO) == []


def test_fetch_waas_jobs_uses_given_companies(monkeypatch):
    page = (FIX / "yc_jobs_page.html").read_text(encoding="utf-8")
    urls = []
    monkeypatch.setattr(yc, "http_get", lambda url, **kw: urls.append(url) or Resp(text=page))
    log = RunLog("t", "x")
    jobs = yc.fetch_waas_jobs(log, [CO, {**CO, "slug": "other"}], max_companies=1)
    assert len(jobs) == 3 and urls == ["https://www.ycombinator.com/companies/circuithub/jobs"]
    assert "yc=3" in log.runs_row(0)["sources"]


def test_companies_without_board():
    cos = [{"name": "CircuitHub"}, {"name": "Rescale"}]
    boards_rows = [{"company": "Circuithub", "active": "1"}, {"company": "Rescale", "active": "0"}]
    assert [c["name"] for c in yc.companies_without_board(cos, boards_rows)] == ["Rescale"]
