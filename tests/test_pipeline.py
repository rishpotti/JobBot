from __future__ import annotations

import pytest

from jobbot import config, pipeline
from jobbot.companies import CompanyMatcher
from jobbot.sinks import digest_email, sheet, supabase
from jobbot.sources import greenhouse, jobspy_src
from jobbot.sources.common import make_job

MATCHER = CompanyMatcher([{"name": "Acme", "category": "x", "priority": "1"}])


def gh(**kw):
    base = dict(source="greenhouse", company="Acme", title="Machine Learning Engineer",  # noqa: C408
                location="Boston, MA", url="https://boards.greenhouse.io/acme/jobs/111",
                native_key="greenhouse:111", ats="greenhouse", board="acme",
                description="Build models. Pay range $120,000 - $150,000. Must be a U.S. citizen.")
    base.update(kw)
    return make_job(**base)


def li(**kw):
    base = dict(source="linkedin", company="Zeta Labs", title="Machine Learning Engineer",  # noqa: C408
                location="Boston, MA", url="https://www.linkedin.com/jobs/view/222",
                native_key="linkedin:222", description="Entry level role.")
    base.update(kw)
    return make_job(**base)


RAW = [
    gh(),
    li(company="Acme", url="https://www.linkedin.com/jobs/view/333", native_key="linkedin:333",
       description=""),                                          # duplicate of the Greenhouse row
    li(),                                                        # unlisted company, kept
    li(company="Tokyo Co", location="Tokyo, Japan", native_key="linkedin:444",
       url="https://www.linkedin.com/jobs/view/444"),            # outside US/Europe
    li(title="Senior Machine Learning Engineer", native_key="linkedin:555",
       url="https://www.linkedin.com/jobs/view/555"),            # seniority
]


class FakeSheet:
    def __init__(self):
        self.appended: list[dict] = []
        self.runs: list[dict] = []
        self.ensured = False


@pytest.fixture
def env(monkeypatch):
    fake = FakeSheet()
    monkeypatch.setattr(pipeline, "get_matcher", lambda: MATCHER)
    monkeypatch.setattr(pipeline, "scrape", lambda modes, slot, log, ats=None: [dict(j) for j in RAW])
    monkeypatch.setattr(pipeline.time, "sleep", lambda s: None)
    monkeypatch.setattr(greenhouse, "fetch_detail", lambda job: False)
    monkeypatch.setattr(jobspy_src, "fetch_linkedin_details", lambda job: False)
    monkeypatch.setattr(sheet, "open_sheet", lambda: fake)
    monkeypatch.setattr(sheet, "existing_keys", lambda sh: set())
    monkeypatch.setattr(sheet, "drop_known_roles", lambda sh, jobs, matcher, dry_run=False: (jobs, 0))
    monkeypatch.setattr(sheet, "ensure_tabs", lambda sh: setattr(sh, "ensured", True))
    monkeypatch.setattr(sheet, "append_jobs", lambda sh, jobs: sh.appended.extend(jobs) or len(jobs))
    monkeypatch.setattr(sheet, "append_run", lambda sh, row: sh.runs.append(row))
    sent: list = []
    monkeypatch.setattr(digest_email, "send_digest", lambda jobs, title_date=None: sent.append(jobs) or True)
    for name in ("SUPABASE_URL", "SUPABASE_SERVICE_KEY"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("JOBS_SHEET_ID", "sheet")
    monkeypatch.setenv("GOOGLE_SERVICE_ACCOUNT_FILE", "key.json")
    fake.sent = sent
    return fake


def test_end_to_end_writes_filtered_rows(env):
    assert pipeline.run(["boards"], email=False) == 0
    keys = {j["job_key"] for j in env.appended}
    assert keys == {"greenhouse:111", "linkedin:222"}
    gh_row = next(j for j in env.appended if j["job_key"] == "greenhouse:111")
    assert gh_row["status"] == "new"
    assert gh_row["salary_min"] == 120000 and gh_row["salary_max"] == 150000
    assert "citizenship" in gh_row["flags"]
    assert gh_row["is_priority"] is True
    assert gh_row["region"] == "us"
    assert gh_row["match_type"] == "list"
    li_row = next(j for j in env.appended if j["job_key"] == "linkedin:222")
    assert li_row["match_type"] == "unlisted"
    assert env.ensured and len(env.runs) == 1 and env.runs[0]["rows_written"] == 2


def test_dry_run_writes_nothing(env, capsys):
    assert pipeline.run(["boards"], dry_run=True, email=True) == 0
    assert env.appended == [] and env.runs == [] and env.sent == []
    assert "DRY RUN" in capsys.readouterr().out


def test_history_failure_is_fatal_and_writes_nothing(env, monkeypatch):
    monkeypatch.setenv("SUPABASE_URL", "https://x.supabase.co")
    monkeypatch.setenv("SUPABASE_SERVICE_KEY", "k")
    wrote = []
    monkeypatch.setattr(supabase, "get_client", lambda: object())

    def boom(client, matcher):
        raise RuntimeError("down")

    monkeypatch.setattr(supabase, "load_history", boom)
    monkeypatch.setattr(supabase, "write_history", lambda c, j: wrote.append(j))
    assert pipeline.run(["boards"]) == 1
    assert env.appended == [] and wrote == []


def test_no_sheet_without_email_refuses_to_write_history(env, monkeypatch):
    monkeypatch.delenv("JOBS_SHEET_ID")
    monkeypatch.setenv("SUPABASE_URL", "https://x.supabase.co")
    monkeypatch.setenv("SUPABASE_SERVICE_KEY", "k")
    wrote = []
    monkeypatch.setattr(supabase, "get_client", lambda: object())
    monkeypatch.setattr(supabase, "load_history", lambda c, m: supabase.History())
    monkeypatch.setattr(supabase, "write_history", lambda c, j: wrote.append(j))
    assert pipeline.run(["boards"], email=False) == 1
    assert wrote == []
    assert pipeline.run(["boards"], email=True) == 0     # email-only fallback
    assert len(wrote) == 1 and len(env.sent) == 1


def test_parse_modes():
    assert pipeline.parse_modes("boards,lists") == ["boards", "lists"]
    assert pipeline.parse_modes("all") == ["ats", "boards", "lists"]
    with pytest.raises(ValueError):
        pipeline.parse_modes("nope")


def test_linkedin_rate_limit_stops_fetching(monkeypatch):
    calls = []

    def fetch(job):
        calls.append(job["native_key"])
        raise jobspy_src.RateLimited("x")

    monkeypatch.setattr(jobspy_src, "fetch_linkedin_details", fetch)
    monkeypatch.setattr(pipeline.time, "sleep", lambda s: None)
    from jobbot.runlog import RunLog
    log = RunLog("t", "all")
    jobs = [li(description="", native_key=f"linkedin:{i}") for i in range(3)]
    assert len(pipeline.enrich_linkedin(jobs, log)) == 3
    assert len(calls) == 1 and len(log.errors) == 1
    assert config.LINKEDIN_DETAIL_SLEEP


def test_is_fresh_drops_only_known_old_dates():
    from datetime import date

    from jobbot import pipeline
    today = date(2026, 12, 7)
    assert pipeline.is_fresh({"posted_at": "2026-11-20"}, today)
    assert not pipeline.is_fresh({"posted_at": "2026-10-01"}, today)
    assert pipeline.is_fresh({"posted_at": ""}, today)
    assert pipeline.is_fresh({"posted_at": "garbage"}, today)


def test_digest_shows_top_rows_and_mentions_the_rest():
    from jobbot.sinks import digest_email
    jobs = [{"company": f"C{i}", "title": "ML Engineer", "match_type": "unlisted", "posted_at": "2026-12-01"}
            for i in range(10)]
    jobs.append({"company": "Prio", "title": "ML Engineer", "match_type": "list", "is_priority": "TRUE",
                 "posted_at": "2026-11-01"})
    top = digest_email.top_rows(jobs, 3)
    assert top[0]["company"] == "Prio" and len(top) == 3
    html = digest_email.build_html(top, "Dec 7", total=len(jobs))
    assert "11 new roles" in html and "other 8 are in the Sheet" in html


# ── where the scraper records its run (JOBBOT_STORE_RUNS) ─────────────────────

_RUN_ROW = {"run_at": "2026-12-27T06:16:32Z", "mode": "ats", "slot": "all", "sources": "greenhouse=5",
            "filters": "raw=5", "rows_written": 2, "errors": "", "duration_s": 30}


def test_record_run_on_sheet_appends_the_row_unchanged(monkeypatch):
    got: list = []
    monkeypatch.setattr(sheet, "append_run", lambda sh, row: got.append((sh, row)))
    pipeline.record_run("SH", dict(_RUN_ROW))
    assert got == [("SH", _RUN_ROW)]


@pytest.mark.parametrize("errors, status", [("", "ok"), ("ashby/x: 404", "error")])
def test_record_run_off_sheet_goes_to_the_run_store(monkeypatch, errors, status):
    from jobbot.store import make_store, reset_memory

    monkeypatch.setenv("JOBBOT_STORE_RUNS", "memory")
    monkeypatch.setattr(sheet, "append_run", lambda sh, row: pytest.fail("wrote to the Sheet"))
    reset_memory()
    row = dict(_RUN_ROW, errors=errors)
    pipeline.record_run(None, row)
    pipeline.record_run(None, row)                       # same run twice: stored once
    runs = make_store("runs", "memory").recent(5)
    assert len(runs) == 1
    r = runs[0]
    assert (r.mode, r.status, r.run_at, r.slot, r.sources, r.errors, r.rows_written, r.duration_s) == (
        "ats", status, "2026-12-27T06:16:32Z", "all", "greenhouse=5", errors, 2, 30)
