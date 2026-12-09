"""Offline tests for the job sources (HTTP is monkeypatched)."""

from __future__ import annotations

import csv
import json
from datetime import UTC, date, datetime
from pathlib import Path

import pandas as pd
import pytest

from jobbot.sources import ashby, common, greenhouse, jobspy_src, lever

FIX = Path(__file__).parent / "fixtures"


def load(name: str):
    return json.loads((FIX / name).read_text(encoding="utf-8"))


class FakeResp:
    def __init__(self, data=None, status=200, text=""):
        self._data, self.status_code, self.text = data, status, text

    def json(self):
        return self._data

    def raise_for_status(self):
        if self.status_code >= 400:
            raise RuntimeError(f"HTTP {self.status_code}")


def patch_get(monkeypatch, module, resp, calls=None):
    def fake(url, **kw):
        if calls is not None:
            calls.append((url, kw))
        return resp
    monkeypatch.setattr(module, "http_get", fake)


# ── common ───────────────────────────────────────────────────────────────────

def test_make_job_defaults_and_strip():
    j = common.make_job(company="  Acme ", title=" Dev\n", source="lever")
    assert j["company"] == "Acme" and j["title"] == "Dev"
    assert j["apply_channel"] == "ats" and j["flags"] == [] and j["salary_min"] is None
    assert j["is_priority"] is False and j["board"] == ""
    assert common.make_job()["flags"] is not common.make_job()["flags"]


def test_load_boards_filters_active_and_ats(tmp_path):
    p = tmp_path / "b.csv"
    p.write_text(
        "company,ats,slug_or_tenant,site,verified_date,source,active,fail_count\n"
        "A,greenhouse,a,,,seed,1,0\nB,lever,b,,,seed,0,3\nC,ashby,c,,,seed,1,0\n",
        encoding="utf-8")
    assert [b["company"] for b in common.load_boards(p)] == ["A", "C"]
    assert [b["company"] for b in common.load_boards(p, ats="ashby")] == ["C"]


def test_seed_boards_file_is_valid():
    with open(common.config.ATS_BOARDS_FILE, encoding="utf-8") as f:
        rows = list(csv.DictReader(f))
    assert len(rows) >= 22
    assert set(common.BOARD_COLUMNS) == set(rows[0])
    assert {r["ats"] for r in rows} <= {"greenhouse", "lever", "ashby", "workday", "smartrecruiters", "workable"}
    assert common.load_boards(ats="greenhouse")


# ── greenhouse ───────────────────────────────────────────────────────────────

def test_greenhouse_fetch(monkeypatch):
    calls = []
    patch_get(monkeypatch, greenhouse, FakeResp(load("greenhouse_list.json")), calls)
    jobs = greenhouse.fetch({"company": "Anthropic", "slug_or_tenant": "anthropic"})
    assert calls[0][0].endswith("/boards/anthropic/jobs")
    assert "params" not in calls[0][1]          # light list: no content=true
    raw = load("greenhouse_list.json")["jobs"]
    assert len(jobs) == len(raw)
    j = jobs[0]
    assert j["native_key"] == f"greenhouse:{raw[0]['id']}"
    assert j["source"] == j["ats"] == "greenhouse" and j["board"] == "anthropic"
    assert j["company"] == "Anthropic" and j["location"] == raw[0]["location"]["name"]
    assert j["posted_at"] == raw[0]["first_published"][:10]
    assert j["url"] == raw[0]["absolute_url"]
    assert j["description"] == ""               # filled later by fetch_detail


def test_greenhouse_posted_at_falls_back_to_updated():
    data = {"jobs": [{"id": 1, "title": "X", "updated_at": "2026-01-02T03:04:05-05:00",
                      "first_published": None, "location": {"name": "Y"}}]}
    import jobbot.sources.greenhouse as gh
    orig = gh.http_get
    gh.http_get = lambda *a, **k: FakeResp(data)
    try:
        assert gh.fetch({"company": "C", "slug_or_tenant": "c"})[0]["posted_at"] == "2026-01-02"
    finally:
        gh.http_get = orig


def test_greenhouse_fetch_detail(monkeypatch):
    calls = []
    patch_get(monkeypatch, greenhouse, FakeResp(load("greenhouse_detail_pay.json")), calls)
    job = common.make_job(source="greenhouse", board="anthropic", native_key="greenhouse:5471539008")
    assert greenhouse.fetch_detail(job) is True
    assert job["description"] and "<" not in job["description"] and "&lt;" not in job["description"]
    assert job["posted_at"] == "2026-11-04"
    assert calls[0][0].endswith("/boards/anthropic/jobs/5471539008")
    assert calls[0][1]["params"] == {"pay_transparency": "true"}
    assert (job["salary_min"], job["salary_max"]) == (270000, 345000)
    assert job["salary_currency"] == "USD" and job["salary_interval"] == "yearly"
    assert job["salary_source"] == "greenhouse"


def test_greenhouse_parse_pay_prefers_usd_and_hourly():
    d = {"pay_input_ranges": [
        {"min_cents": 5000000, "max_cents": 6000000, "currency_type": "CAD", "title": "Annual"},
        {"min_cents": 4500, "max_cents": 6000, "currency_type": "USD", "title": "Hourly Rate"},
        {"min_cents": 4000, "max_cents": 7000, "currency_type": "USD", "title": "Hourly Rate 2"},
    ]}
    p = greenhouse.parse_pay(d)
    assert p["salary_currency"] == "USD"
    assert p["salary_min"] == 40 * 2080 and p["salary_max"] == 70 * 2080
    assert greenhouse.parse_pay({"pay_input_ranges": []}) == {}


def test_greenhouse_fetch_detail_failure_is_silent(monkeypatch):
    patch_get(monkeypatch, greenhouse, FakeResp(status=404))
    job = common.make_job(board="x", native_key="greenhouse:1")
    assert greenhouse.fetch_detail(job) is False
    assert job["salary_min"] is None
    greenhouse.enrich_pay(job)                  # deprecated alias

    def boom(*a, **k):
        raise OSError("down")
    monkeypatch.setattr(greenhouse, "http_get", boom)
    assert greenhouse.fetch_detail(job) is False
    assert job["salary_min"] is None
    monkeypatch.setattr(greenhouse, "http_get", lambda *a, **k: FakeResp(status=429))
    with pytest.raises(common.RateLimited):
        greenhouse.fetch_detail(job)


# ── fetch_boards / throttle ──────────────────────────────────────────────────

class _Log:
    def __init__(self):
        self.sources, self.errors = {}, []

    def source(self, name, n):
        self.sources[name] = self.sources.get(name, 0) + n

    def error(self, msg):
        self.errors.append(msg)


class _Mod:
    def __init__(self, fn):
        self.fetch = fn


def test_fetch_boards_collects_errors_and_counts():
    def gh(board):
        if board["slug_or_tenant"] == "bad":
            raise RuntimeError("boom")
        return [common.make_job(title=board["slug_or_tenant"])]
    boards = [{"ats": "greenhouse", "slug_or_tenant": s} for s in ("a", "bad", "c")]
    boards += [{"ats": "lever", "slug_or_tenant": "l"}, {"ats": "icims", "slug_or_tenant": "z"}]
    log = _Log()
    mods = {"greenhouse": _Mod(gh), "lever": _Mod(lambda b: [common.make_job(title="L")])}
    rows = common.fetch_boards(boards, mods, log)
    assert [r["title"] for r in rows] == ["a", "c", "L"]       # board order preserved
    assert log.sources == {"greenhouse": 2, "lever": 1}
    assert len(log.errors) == 1 and "greenhouse/bad" in log.errors[0] and "boom" in log.errors[0]


def test_fetch_boards_empty():
    log = _Log()
    assert common.fetch_boards([], {}, log) == []
    assert log.sources == {}


def test_host_throttle_caps_in_flight_and_spaces_requests(monkeypatch):
    import threading
    import time

    monkeypatch.setattr(common.config, "HTTP_MIN_INTERVAL", 0.05)
    common._next_slot.clear()
    common._host_sems.clear()
    state = {"now": 0, "peak": 0}
    stamps = []
    lock = threading.Lock()

    def fake_request(self, method, url, **kw):
        with lock:
            state["now"] += 1
            state["peak"] = max(state["peak"], state["now"])
            stamps.append(time.monotonic())
        time.sleep(0.2)
        with lock:
            state["now"] -= 1
        return object()
    monkeypatch.setattr(common.requests.Session, "request", fake_request)
    threads = [threading.Thread(target=common.http_get, args=("https://h.example/x",)) for _ in range(6)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert state["peak"] == 2
    stamps.sort()
    assert all(b - a >= 0.04 for a, b in zip(stamps, stamps[1:], strict=False))


# ── lever ────────────────────────────────────────────────────────────────────

def test_lever_fetch(monkeypatch):
    calls = []
    raw = load("lever.json")
    patch_get(monkeypatch, lever, FakeResp(raw), calls)
    jobs = lever.fetch({"company": "Zoox", "slug_or_tenant": "zoox"})
    assert calls[0][0].endswith("/postings/zoox") and calls[0][1]["params"] == {"mode": "json"}
    assert len(jobs) == len(raw)
    j = jobs[0]
    assert j["native_key"] == f"lever:{raw[0]['id']}" and j["ats"] == "lever"
    assert j["title"] == raw[0]["text"] and j["url"] == raw[0]["hostedUrl"]
    assert j["job_type"] == raw[0]["categories"]["commitment"]
    # requirements live in lists[], which descriptionPlain omits
    assert raw[0]["lists"][0]["text"] in j["description"]
    assert raw[0]["additionalPlain"][:40] in j["description"]
    assert (j["salary_min"], j["salary_max"]) == (raw[0]["salaryRange"]["min"], raw[0]["salaryRange"]["max"])
    assert j["salary_interval"] == "yearly" and j["salary_source"] == "lever"
    assert j["posted_at"] == datetime.fromtimestamp(
        raw[0]["createdAt"] / 1000, tz=UTC).strftime("%Y-%m-%d")
    assert any("ntern" in x["job_type"] for x in jobs)


def test_lever_locations_joined():
    p = {"id": "u1", "text": "T", "categories": {"allLocations": ["A, CA", "B, NY"], "location": "A, CA"}}
    assert lever._to_job(p, {"company": "Z", "slug_or_tenant": "z"})["location"] == "A, CA | B, NY"
    p["categories"] = {"location": "Only, TX"}
    assert lever._to_job(p, {"company": "Z", "slug_or_tenant": "z"})["location"] == "Only, TX"


# ── ashby ────────────────────────────────────────────────────────────────────

def test_ashby_fetch(monkeypatch):
    calls = []
    raw = load("ashby.json")
    patch_get(monkeypatch, ashby, FakeResp(raw), calls)
    jobs = ashby.fetch({"company": "OpenAI", "slug_or_tenant": "openai"})
    assert calls[0][1]["params"] == {"includeCompensation": "true"}
    assert len(jobs) == len(raw["jobs"]) - 1          # the unlisted one is skipped
    assert all(j["title"] != "Hidden role" for j in jobs)
    j = jobs[0]
    assert j["native_key"] == f"ashby:{raw['jobs'][0]['id']}" and j["ats"] == "ashby"
    assert j["location"].split(" | ")[0] == "San Francisco, California, United States"
    assert "Seattle, Washington, United States" in j["location"]
    assert j["job_type"] == "FullTime" and j["posted_at"] == "2024-06-27"
    assert (j["salary_min"], j["salary_max"]) == (266000, 445000)
    assert j["salary_interval"] == "yearly" and j["salary_source"] == "ashby"
    assert j["url"] == raw["jobs"][0]["jobUrl"]


def test_ashby_comp_prefers_usd_then_summary():
    comp = {"compensationTiers": [
        {"components": [{"compensationType": "Salary", "interval": "1 YEAR", "currencyCode": "EUR",
                         "minValue": 90000, "maxValue": 100000}]},
        {"components": [{"compensationType": "Salary", "interval": "1 YEAR", "currencyCode": "USD",
                         "minValue": 100000, "maxValue": 120000}]},
        {"components": [{"compensationType": "Salary", "interval": "1 YEAR", "currencyCode": "USD",
                         "minValue": 110000, "maxValue": 140000}]},
    ]}
    p = ashby.parse_comp(comp)
    assert (p["salary_min"], p["salary_max"], p["salary_currency"]) == (100000, 140000, "USD")
    only_summary = {"compensationTiers": [], "summaryComponents": [
        {"compensationType": "Salary", "interval": "1 YEAR", "currencyCode": "GBP",
         "minValue": 70000, "maxValue": 80000}]}
    p = ashby.parse_comp(only_summary)
    assert p["salary_currency"] == "GBP" and p["salary_min"] == 70000
    assert ashby.parse_comp(None) == {}


# ── jobspy ───────────────────────────────────────────────────────────────────

def test_keywords_for_slot():
    from jobbot import config
    assert jobspy_src.keywords_for_slot("all") == config.KEYWORDS
    slots = [jobspy_src.keywords_for_slot(str(i)) for i in (1, 2, 3)]
    assert slots[0][0] == config.KEYWORDS[0] and slots[1][0] == config.KEYWORDS[1]
    assert sorted(x for s in slots for x in s) == sorted(config.KEYWORDS)
    with pytest.raises(ValueError):
        jobspy_src.keywords_for_slot("9")


def _df():
    nan = float("nan")
    return pd.DataFrame([
        {"id": "li-123", "site": "linkedin", "job_url": "https://www.linkedin.com/jobs/view/123",
         "job_url_direct": None, "title": "ML Engineer", "company": "Acme", "location": "Austin, TX, US",
         "date_posted": date(2026, 12, 5), "job_type": "fulltime", "salary_source": None,
         "interval": None, "min_amount": nan, "max_amount": nan, "currency": None,
         "description": None, "company_num_employees": None, "company_revenue": None},
        {"id": "in-abc", "site": "indeed", "job_url": "https://www.indeed.com/viewjob?jk=abc",
         "job_url_direct": "https://boards.greenhouse.io/acme/jobs/999", "title": "Data Scientist",
         "company": "Acme", "location": "Remote", "date_posted": pd.NaT, "job_type": "fulltime",
         "salary_source": "description", "interval": "hourly", "min_amount": 50.0, "max_amount": 60.0,
         "currency": "USD", "description": "Great job", "company_num_employees": "1,001 to 5,000",
         "company_revenue": "$1B to $5B (USD)"},
        {"id": "go-x", "site": "google", "job_url": "https://google.com/j/x", "job_url_direct": nan,
         "title": "AI Engineer", "company": nan, "location": nan, "date_posted": nan, "job_type": nan,
         "salary_source": "direct_data", "interval": "yearly", "min_amount": 100000.0,
         "max_amount": 120000.0, "currency": "USD", "description": nan,
         "company_num_employees": nan, "company_revenue": nan},
    ])


def test_df_to_jobs_mapping():
    li, indeed, goog = jobspy_src.df_to_jobs(_df())
    assert li["native_key"] == "linkedin:123" and li["posted_at"] == "2026-12-05"
    assert li["url_direct"] == "" and li["ats"] == "" and li["salary_min"] is None
    assert li["description"] == "" and li["job_type"] == "fulltime"
    assert indeed["native_key"] == "indeed:abc" and indeed["posted_at"] == ""
    assert indeed["ats"] == "greenhouse"
    assert (indeed["salary_min"], indeed["salary_max"]) == (50 * 2080, 60 * 2080)
    assert indeed["salary_source"] == "jd_text" and indeed["salary_interval"] == "yearly"
    assert indeed["company_num_employees"] == "1,001 to 5,000"
    assert goog["native_key"] == "google:x" and goog["company"] == "" and goog["location"] == ""
    assert goog["salary_source"] == "jobspy" and goog["salary_min"] == 100000


def _fake_jobspy(monkeypatch, fn):
    import sys
    import types
    monkeypatch.setitem(sys.modules, "jobspy", types.SimpleNamespace(scrape_jobs=fn))
    monkeypatch.setattr(jobspy_src.time, "sleep", lambda s: None)


def test_plan_queries_indeed_all_keywords_linkedin_capped(monkeypatch):
    from datetime import date

    from jobbot import config
    monkeypatch.setattr(config, "KEYWORDS", ["A", "B", "C", "D", "E"])
    monkeypatch.setattr(config, "LINKEDIN_MAX_QUERIES", 3)
    monkeypatch.setattr(config, "JOBSPY_GOOGLE", False)
    monkeypatch.setattr(config, "JOBSPY_EUROPE_LOCATION", "Europe")
    monkeypatch.setattr(config, "TARGET_REGIONS", ("us", "europe"))
    plan = jobspy_src.plan_queries("all", date(2026, 12, 7))
    indeed = [q for q in plan if q["sites"] == ["indeed"]]
    linkedin = [q for q in plan if q["sites"] == ["linkedin"]]
    assert [q["kw"] for q in indeed] == ["A", "B", "C", "D", "E"]
    assert all(q["where"] == "United States" for q in indeed)
    assert len(linkedin) == 3
    assert {q["where"] for q in linkedin} == {"United States", "Europe"}
    assert all(q["results"] == config.LINKEDIN_RESULTS_WANTED for q in linkedin)
    # Rotation: a different day starts LinkedIn on a different keyword.
    other = [q["kw"] for q in jobspy_src.plan_queries("all", date(2026, 12, 8)) if q["sites"] == ["linkedin"]]
    assert other != [q["kw"] for q in linkedin]


def test_plan_queries_us_only_skips_europe(monkeypatch):
    from datetime import date

    from jobbot import config
    monkeypatch.setattr(config, "KEYWORDS", ["A", "B", "C"])
    monkeypatch.setattr(config, "JOBSPY_EUROPE_LOCATION", "Europe")
    plan = jobspy_src.plan_queries("all", date(2026, 12, 7))
    assert {q["where"] for q in plan} == {"United States"}


def test_plan_queries_google_flag(monkeypatch):
    from jobbot import config
    monkeypatch.setattr(config, "KEYWORDS", ["A"])
    monkeypatch.setattr(config, "JOBSPY_GOOGLE", True)
    assert jobspy_src.plan_queries("all")[0]["sites"] == ["indeed", "google"]


def test_scrape_logs_errors_and_continues(monkeypatch):
    from jobbot import config
    from jobbot.runlog import RunLog
    monkeypatch.setattr(config, "KEYWORDS", ["A", "B", "C"])
    monkeypatch.setattr(config, "LINKEDIN_MAX_QUERIES", 0)
    seen = []

    def fake(**kw):
        seen.append(kw)
        if len(seen) == 2:
            raise RuntimeError("blocked")
        return _df()

    _fake_jobspy(monkeypatch, fake)
    log = RunLog("test", "all")
    jobs = jobspy_src.scrape("all", log)
    assert [k["search_term"] for k in seen] == ["A", "B", "C"]
    assert seen[0]["job_type"] == "fulltime" and seen[0]["fetch_description"] is False
    assert "google_search_term" not in seen[0]
    assert len(jobs) == 2 * len(_df())
    assert "blocked" in log.runs_row(0)["errors"]


def test_scrape_stops_linkedin_after_consecutive_failures(monkeypatch):
    import pandas as pd

    from jobbot import config
    from jobbot.runlog import RunLog
    monkeypatch.setattr(config, "KEYWORDS", ["A", "B", "C", "D", "E"])
    monkeypatch.setattr(config, "LINKEDIN_MAX_QUERIES", 5)
    monkeypatch.setattr(config, "LINKEDIN_STOP_AFTER_ERRORS", 2)
    calls = []

    def fake(**kw):
        calls.append(kw["site_name"])
        df = pd.DataFrame()
        if kw["site_name"] == ["linkedin"]:
            df.attrs = {"errors": {"linkedin": "429"}}
        return df

    _fake_jobspy(monkeypatch, fake)
    log = RunLog("test", "all")
    jobspy_src.scrape("all", log)
    assert calls.count(["indeed"]) == 5
    assert calls.count(["linkedin"]) == 2
    assert log.runs_row(0)["errors"].count("skipped") == 3


# ── LinkedIn detail ──────────────────────────────────────────────────────────

def _html():
    return (FIX / "linkedin_job.html").read_text(encoding="utf-8")


def test_parse_linkedin_detail():
    d = jobspy_src.parse_linkedin_detail(_html())
    assert "Build models." in d["description"] and "1-3 years" in d["description"]
    assert d["job_type"] == "Full-time"
    assert "$120,000" in d["salary_text"]


def test_fetch_linkedin_details(monkeypatch):
    job = common.make_job(source="linkedin", native_key="linkedin:123")
    calls = []
    patch_get(monkeypatch, jobspy_src, FakeResp(text=_html()), calls)
    assert jobspy_src.fetch_linkedin_details(job) is True
    assert calls[0][0] == "https://www.linkedin.com/jobs/view/123"
    assert job["job_type"] == "Full-time" and "Python" in job["description"]
    assert (job["salary_min"], job["salary_max"]) == (120000, 150000)


def test_fetch_linkedin_details_failures(monkeypatch):
    job = common.make_job(source="linkedin", native_key="linkedin:123")
    patch_get(monkeypatch, jobspy_src, FakeResp(status=302))
    assert jobspy_src.fetch_linkedin_details(job) is False
    patch_get(monkeypatch, jobspy_src, FakeResp(status=429))
    with pytest.raises(jobspy_src.RateLimited):
        jobspy_src.fetch_linkedin_details(job)
    assert jobspy_src.fetch_linkedin_details(common.make_job(source="indeed")) is False
