"""M2 integration: cross-source dedup, YC matching, detail cap, lists-mode error isolation."""

from __future__ import annotations

import pytest

from jobbot import config, dedup, filters, pipeline
from jobbot.companies import CompanyMatcher
from jobbot.runlog import RunLog
from jobbot.sources import common, workday
from jobbot.sources.common import make_job

URL = ("https://nvidia.wd5.myworkdayjobs.com/en-US/NVIDIAExternalCareerSite"
       "/job/US-CA-Santa-Clara/Machine-Learning-Systems-Engineer--Networking_JR2018261")
MATCHER = CompanyMatcher(
    [{"name": "NVIDIA", "category": "x", "priority": ""}],
    [{"name": "Arc", "batch": "Winter 2020"}, {"name": "Scale", "batch": "Summer 2016"}])


def test_workday_req_from_simplify_and_poll_is_one_row():
    poll = make_job(source="workday", ats="workday", company="NVIDIA", board="nvidia.wd5",
                    title="Machine Learning Systems Engineer, Networking",
                    location="US, CA, Santa Clara", url=URL, native_key=dedup.ats_key_from_url(URL))
    listed = make_job(source="simplify", ats="workday", company="NVIDIA",
                      title="Machine Learning Systems Engineer, Networking",
                      location="Santa Clara, CA", url=URL, native_key=dedup.ats_key_from_url(URL))
    assert poll["native_key"] == "workday:nvidia:JR2018261"
    out = dedup.condense([poll, listed], MATCHER)
    assert len(out) == 1


def test_yc_exact_name_only():
    assert MATCHER.yc_batch("Arc") == "Winter 2020"
    assert MATCHER.yc_batch("Arc Technologies") == "" and MATCHER.yc_batch("Scale Insurance") == ""
    jobs = [make_job(company="Arc", title="ML Engineer", location="Boston, MA"),
            make_job(company="Scale Insurance Group", title="ML Engineer", location="Boston, MA")]
    out = pipeline.enrich(jobs, RunLog("t", "all"), MATCHER)
    assert [j["yc_batch"] for j in out] == ["Winter 2020", ""]
    assert filters.match_type(jobs[0], MATCHER) == "yc"
    assert filters.match_type(jobs[1], MATCHER) == "unlisted"


def _gh_jobs(n):
    return [make_job(source="workday", company="NVIDIA", title=f"ML Engineer {i}", location="Boston, MA",
                     url=f"{URL}{i}", native_key=f"workday:nvidia:JR{i}", job_type="") for i in range(n)]


def test_detail_cap_respected(monkeypatch):
    monkeypatch.setattr(config, "DETAIL_FETCH_MAX", 5)
    calls = []

    def fake(job):
        calls.append(job["native_key"])
        job["description"] = "Entry level."
        return True
    monkeypatch.setattr(workday, "fetch_detail", fake)
    out = pipeline.enrich_details(_gh_jobs(12), RunLog("t", "all"))
    assert len(calls) == 5 and len(out) == 12


def test_detail_rate_limit_stops_ats(monkeypatch):
    monkeypatch.setattr(config, "DETAIL_FETCH_MAX", 50)
    monkeypatch.setattr(pipeline, "ThreadPoolExecutor", _Serial)
    calls = []

    def fake(job):
        calls.append(1)
        raise common.RateLimited("x")
    monkeypatch.setattr(workday, "fetch_detail", fake)
    log = RunLog("t", "all")
    pipeline.enrich_details(_gh_jobs(10), log)
    assert len(calls) == 1 and any("rate limited" in e for e in log.errors)


def test_detail_drops_part_time(monkeypatch):
    def fake(job):
        job["job_type"] = "Part time" if job["title"].endswith("0") else "Full time"
        return True
    monkeypatch.setattr(workday, "fetch_detail", fake)
    out = pipeline.enrich_details(_gh_jobs(3), RunLog("t", "all"))
    assert [j["title"] for j in out] == ["ML Engineer 1", "ML Engineer 2"]


class _Serial:
    def __init__(self, max_workers=1):
        pass

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def map(self, fn, it):
        return [fn(x) for x in it]


def test_lists_errors_do_not_stop_run(monkeypatch):
    class Boom:
        @staticmethod
        def fetch(log):
            raise RuntimeError("down")

    class Ok:
        @staticmethod
        def fetch(log):
            log.source("ok", 1)
            return [make_job(source="ok", company="A", title="B")]
    monkeypatch.setattr(pipeline, "LIST_SOURCES", {"simplify": Boom, "zapply": Ok})
    monkeypatch.setattr(pipeline.yc, "load_companies", lambda: (_ for _ in ()).throw(OSError("no csv")))
    log = RunLog("lists", "1")
    jobs = pipeline.scrape_lists("1", log)
    assert len(jobs) == 1
    assert len(log.errors) == 2 and log.errors[0].startswith("simplify:")


def test_yc_slice_rotation_covers_everyone():
    cos = [{"slug": f"c{i:03d}"} for i in range(10)]
    parts = [pipeline.yc_slice(cos, s) for s in "123"]
    assert sorted(c["slug"] for p in parts for c in p) == sorted(c["slug"] for c in cos)
    assert not set(map(id, parts[0])) & set(map(id, parts[1]))
    assert len(pipeline.yc_slice(cos, "all")) == 10


def test_parse_ats_filter():
    assert pipeline.parse_ats_filter("workday, lever") == {"workday", "lever"}
    assert pipeline.parse_ats_filter(None) is None
    with pytest.raises(ValueError):
        pipeline.parse_ats_filter("taleo")


def test_scrape_ats_filters_boards(monkeypatch):
    seen = []
    monkeypatch.setattr(pipeline, "load_boards", lambda: [
        {"ats": "workday", "slug_or_tenant": "a"}, {"ats": "lever", "slug_or_tenant": "b"}])
    monkeypatch.setattr(pipeline, "fetch_boards", lambda boards, mods, log: seen.extend(boards) or [])
    pipeline.scrape_ats(RunLog("ats", "all"), {"workday"})
    assert [b["ats"] for b in seen] == ["workday"]
