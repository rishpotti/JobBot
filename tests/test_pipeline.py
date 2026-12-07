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
    monkeypatch.setattr(pipeline, "scrape", lambda modes, slot, log: [dict(j) for j in RAW])
    monkeypatch.setattr(pipeline.time, "sleep", lambda s: None)
    monkeypatch.setattr(greenhouse, "enrich_pay", lambda job: None)
    monkeypatch.setattr(jobspy_src, "fetch_linkedin_details", lambda job: False)
    monkeypatch.setattr(sheet, "open_sheet", lambda: fake)
    monkeypatch.setattr(sheet, "existing_keys", lambda sh: set())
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
