from __future__ import annotations

import pytest
from test_sheet_cli import NOW, TARGETS, FakeSheet, job

from jobbot import details
from scripts import backfill_text as b

LONG = ("About the role: you will build Python services and own responsibilities across the stack. "
        "Requirements include experience with APIs, testing and clear communication. ") * 4


class Resp:
    def __init__(self, text="", status=200, url="https://x.test/p"):
        self.text, self.status_code, self.url = text, status, url


@pytest.fixture(autouse=True)
def _env(monkeypatch, tmp_path):
    monkeypatch.setattr(b.q, "now", lambda: NOW)
    monkeypatch.setattr(b, "_sleep", lambda s: None)
    monkeypatch.setattr(b, "HOST_DELAY", 0)
    monkeypatch.setattr(b, "STATE_FILE", tmp_path / "state.json")


class FakeFetcher:
    def __init__(self, desc="Posting text " * 50, **extra):
        self.desc, self.extra, self.calls = desc, extra, []

    def fetch_detail(self, j):
        self.calls.append(j["url"])
        j["description"] = self.desc
        j.update(self.extra)
        return True


def sheet_with(*rows):
    sh = FakeSheet()
    for r in rows:
        sh.add("Jobs", **r)
    return sh


def new(key, url, **kw):
    return job(key, url=url, description="", **kw)


def go(sh, **kw):
    return b.run(sh, targets=TARGETS, **kw)


def test_routes_by_host(monkeypatch):
    wd, gh = FakeFetcher(), FakeFetcher()
    monkeypatch.setitem(details.FETCHERS, "workday", wd)
    monkeypatch.setitem(details.FETCHERS, "greenhouse", gh)
    monkeypatch.setattr(b, "http_get", lambda u, **k: Resp(
        '<div id="job-detail-body"><p>' + LONG + "</p></div>"))
    sh = sheet_with(
        new("1", "https://acme.wd5.myworkdayjobs.com/en-US/Site/job/NY/Eng_R1"),
        new("2", "https://boards.greenhouse.io/acme/jobs/55"),
        new("3", "https://www.amazon.jobs/en/jobs/123/sde"))
    res = go(sh)
    assert res["filled"] == {"myworkdayjobs.com": 1, "boards.greenhouse.io": 1, "amazon.jobs": 1}
    assert len(wd.calls) == 1 and len(gh.calls) == 1
    assert all(r["description"] for r in sh.jobs().values())


def test_follow_out_link_from_aggregator(monkeypatch):
    gh = FakeFetcher(desc="From greenhouse " * 40)
    monkeypatch.setitem(details.FETCHERS, "greenhouse", gh)
    page = '<html><body><a href="https://boards.greenhouse.io/acme/jobs/77">Apply</a></body></html>'
    monkeypatch.setattr(b, "http_get", lambda u, **k: Resp(page))
    sh = sheet_with(new("1", "https://agg.example/jobs/1", company="Acme"))
    res = go(sh)
    assert res["filled"] == {"agg.example": 1}
    assert gh.calls == ["https://boards.greenhouse.io/acme/jobs/77"]
    assert sh.jobs()["1"]["description"].startswith("From greenhouse")


def test_readable_text_threshold():
    assert b.extract_readable("<main>" + LONG + "</main>").startswith("About the role")
    assert b.extract_readable("<main>Requirements: experience. short.</main>") == ""
    assert b.extract_readable("<main>" + "lorem ipsum dolor " * 60 + "</main>") == ""  # no posting words
    assert b.extract_readable("<nav>" + LONG + "</nav><main>tiny</main>") == ""


def test_generic_page_uses_text_and_short_page_fails(monkeypatch):
    pages = {"https://a.example/1": "<main>" + LONG + "</main>", "https://b.example/2": "<main>too short</main>"}
    monkeypatch.setattr(b, "http_get", lambda u, **k: Resp(pages[u]))
    sh = sheet_with(new("1", "https://a.example/1"), new("2", "https://b.example/2"))
    res = go(sh)
    assert res["filled"] == {"a.example": 1} and res["failed"] == {"b.example": 1}
    assert sh.jobs()["2"]["description"] == ""


def test_writeback_fills_only_empty_fields_and_never_status(monkeypatch):
    wd = FakeFetcher(posted_at="2026-06-09", salary_min=100000.0, salary_max=150000.0,
                     salary_currency="USD", salary_interval="year", salary_source="ats")
    monkeypatch.setitem(details.FETCHERS, "workday", wd)
    url = "https://acme.wd5.myworkdayjobs.com/en-US/Site/job/NY/Eng_R1"
    sh = sheet_with(new("1", url, posted_at="", status="new"),
                    new("2", url + "2", posted_at="2026-06-01", salary_min="190000", salary_max="195000"))
    go(sh)
    rows = sh.jobs()
    assert rows["1"]["posted_at"] == "2026-06-09" and rows["1"]["salary_min"] == 100000.0
    assert rows["2"]["posted_at"] == "2026-06-01" and rows["2"]["salary_min"] == "190000"
    assert rows["2"]["description"]
    assert {r["status"] for r in rows.values()} == {"new"}
    status_col = sh.ws("Jobs").rows[0].index("status")
    touched = {u["range"] for batch in sh.ws("Jobs").batches for u in batch}
    assert not any(r.startswith(chr(65 + status_col)) for r in touched)


def test_existing_description_and_other_status_untouched(monkeypatch):
    wd = FakeFetcher()
    monkeypatch.setitem(details.FETCHERS, "workday", wd)
    url = "https://acme.wd5.myworkdayjobs.com/en-US/Site/job/NY/Eng_R"
    sh = sheet_with(job("1", url=url), new("2", url + "2", status="rated"))
    res = go(sh)
    assert res["attempted"] == 0 and not wd.calls


def test_description_trimmed(monkeypatch):
    monkeypatch.setattr(b.config, "DESCRIPTION_MAX_CHARS", 100)
    monkeypatch.setitem(details.FETCHERS, "workday", FakeFetcher(desc="x" * 500))
    sh = sheet_with(new("1", "https://acme.wd5.myworkdayjobs.com/en-US/Site/job/NY/Eng_R1"))
    go(sh)
    assert len(sh.jobs()["1"]["description"]) == 100


def test_dry_run_writes_nothing(monkeypatch, tmp_path):
    monkeypatch.setitem(details.FETCHERS, "workday", FakeFetcher())
    sh = sheet_with(new("1", "https://acme.wd5.myworkdayjobs.com/en-US/Site/job/NY/Eng_R1"))
    res = go(sh, dry_run=True)
    assert res["filled"] == {"myworkdayjobs.com": 1}
    assert sh.jobs()["1"]["description"] == "" and not sh.ws("Jobs").batches
    assert not b.STATE_FILE.exists()


def test_consecutive_failures_stop_host(monkeypatch):
    calls = []
    monkeypatch.setattr(b, "http_get", lambda u, **k: calls.append(u) or Resp("<main>nope</main>"))
    sh = sheet_with(*[new(str(i), f"https://dead.example/{i}") for i in range(9)])
    res = go(sh)
    assert len(calls) == b.HOST_FAIL_STOP
    assert "dead.example" in res["blocked"] and res["failed"] == {"dead.example": b.HOST_FAIL_STOP}


def test_forbidden_stops_host_and_marks_nothing(monkeypatch):
    calls = []
    monkeypatch.setattr(b, "http_get", lambda u, **k: calls.append(u) or Resp("", status=403))
    sh = sheet_with(new("1", "https://zapply.jobs/l/d/1"), new("2", "https://zapply.jobs/l/d/2"))
    res = go(sh)
    assert len(calls) == 1 and "zapply.jobs" in res["blocked"]
    assert not res["failed"] and not b.load_state(b.STATE_FILE)


def test_failed_rows_are_not_retried_right_away(monkeypatch):
    monkeypatch.setattr(b, "http_get", lambda u, **k: Resp("<main>nope</main>"))
    sh = sheet_with(new("1", "https://dead.example/1"))
    assert go(sh)["attempted"] == 1
    assert go(sh)["attempted"] == 0


def test_in_grace_rows_ranked_by_tier(monkeypatch):
    rows = [new("1", "https://a.example/1", company="Tiny Co"),
            new("2", "https://a.example/2", company="Google"),
            new("3", "https://a.example/3", company="Old Co", scraped_at="2026-05-01T00:00:00Z",
                posted_at="2026-06-08")]
    order = [r["job_key"] for r in b.select_rows([dict(r) for r in rows], TARGETS, {}, NOW)]
    assert order == ["2", "1", "3"]


def test_linkedin_uses_scraper_fetch_and_cap(monkeypatch):
    from jobbot.sources import jobspy_src

    def fake(j):
        j["description"] = "LinkedIn text " * 40
        return True
    monkeypatch.setattr(jobspy_src, "fetch_linkedin_details", fake)
    monkeypatch.setattr(b.config, "LINKEDIN_DETAIL_MAX", 2)
    sh = sheet_with(*[new(str(i), f"https://www.linkedin.com/jobs/view/{i}0000") for i in range(1, 5)])
    res = go(sh)
    assert res["filled"] == {"linkedin.com": 2}


def test_main_prints_summary(monkeypatch, capsys):
    monkeypatch.setattr(b.q, "get_targets", lambda: TARGETS)
    assert b.main(["--max", "5", "--dry-run"], sh=FakeSheet()) == 0
    assert "backfill_text: attempted 0" in capsys.readouterr().out


def test_follow_out_requires_company_name():
    from scripts import backfill_text as bt
    job = {"company": "Acme Robotics, Inc.", "url": "https://zapply.jobs/x"}
    assert bt._mentions_company(job, {"description": "Join Acme to build robots", "url": "https://boards.greenhouse.io/x/1"})
    assert bt._mentions_company(job, {"description": "We build things", "url": "https://jobs.lever.co/acmerobotics/1"})
    assert not bt._mentions_company(job, {"description": "Globex is hiring", "url": "https://boards.greenhouse.io/globex/1"})
    assert bt._mentions_company({"company": ""}, {"description": "x", "url": ""})
