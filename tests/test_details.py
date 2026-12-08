"""URL -> detail routing, Lever/Ashby detail fetches, JSON-LD extraction, blocked hosts."""

from __future__ import annotations

import json

from jobbot import config, details, pipeline
from jobbot.companies import CompanyMatcher
from jobbot.runlog import RunLog
from jobbot.sources import ashby, lever
from jobbot.sources.common import make_job

UUID = "0a1b2c3d-1111-2222-3333-444455556666"
MATCHER = CompanyMatcher([{"name": "Stripe", "category": "x", "priority": ""}], [])
GH = {"stripe": "stripe"}


def _job(url="", url_direct="", **kw):
    return make_job(source="simplify", company="Stripe", title="SWE", url=url, url_direct=url_direct, **kw)


def _route(job):
    name, probe = details.route(job, MATCHER, GH)
    return name, probe


class Resp:
    def __init__(self, status=200, payload=None, text=""):
        self.status_code, self._p, self.text = status, payload, text

    def json(self):
        return self._p

    def raise_for_status(self):
        if self.status_code >= 400:
            raise RuntimeError(self.status_code)


def test_route_greenhouse_shapes():
    for url, board, jid in [
        ("https://boards.greenhouse.io/acme/jobs/123?gh_src=x", "acme", "123"),
        ("https://job-boards.greenhouse.io/acme/jobs/123", "acme", "123"),
        ("https://job-boards.eu.greenhouse.io/acme/jobs/123", "acme", "123"),
    ]:
        name, probe = _route(_job(url))
        assert name == "greenhouse" and probe["board"] == board and probe["native_key"] == f"greenhouse:{jid}"


def test_route_greenhouse_gh_jid_uses_board_lookup():
    name, probe = _route(_job("https://stripe.com/jobs/search?gh_jid=555"))
    assert name == "greenhouse" and probe["board"] == "stripe" and probe["native_key"] == "greenhouse:555"
    other = make_job(source="simplify", company="Unknown Co", url="https://x.com/c?gh_jid=5")
    assert details.route(other, MATCHER, GH)[0] == "none" or details.route(other, MATCHER, GH)[0] == "jsonld"


def test_route_other_ats():
    assert _route(_job(f"https://jobs.lever.co/acme/{UUID}"))[1]["board"] == "acme"
    name, probe = _route(_job(f"https://jobs.ashbyhq.com/acme/{UUID}?utm=1"))
    assert name == "ashby" and probe["native_key"] == f"ashby:{UUID}"
    name, probe = _route(_job("https://jobs.smartrecruiters.com/Acme/743999-swe"))
    assert (name, probe["board"], probe["native_key"]) == ("smartrecruiters", "Acme", "smartrecruiters:743999")
    name, probe = _route(_job("https://apply.workable.com/acme/j/abc123/"))
    assert (name, probe["board"], probe["native_key"]) == ("workable", "acme", "workable:acme:ABC123")
    wd = "https://nvidia.wd5.myworkdayjobs.com/en-US/Site/job/US-CA/Eng_JR1"
    assert _route(_job(wd))[0] == "workday"


def test_route_generic_skips_and_url_direct():
    name, probe = _route(_job("https://careers.example.com/jobs/1"))
    assert name == "jsonld" and probe["url"] == "https://careers.example.com/jobs/1"
    for skip in ("https://www.linkedin.com/jobs/view/1", "https://www.indeed.com/viewjob?jk=1",
                 "https://zapply.jobs/l/d/workday-x-y"):
        assert _route(_job(skip)) == ("none", None)
    name, probe = _route(_job("https://zapply.jobs/l/d/ashby-acme", f"https://jobs.ashbyhq.com/acme/{UUID}"))
    assert name == "ashby" and probe["board"] == "acme"


def test_route_rows_with_description_only_for_pay_routes():
    desc = "x" * 50
    assert _route(_job(f"https://jobs.lever.co/acme/{UUID}", description=desc))[0] == "lever"
    assert _route(_job("https://careers.example.com/1", description=desc)) == ("none", None)


def test_lever_fetch_detail(monkeypatch):
    payload = {"descriptionPlain": "About", "lists": [{"text": "Req", "content": "<li>Python</li>"}],
               "additionalPlain": "Perks", "createdAt": 1700000000000,
               "categories": {"commitment": "Full-time"},
               "salaryRange": {"min": 100000, "max": 150000, "interval": "per-year-salary", "currency": "USD"}}
    seen = []
    monkeypatch.setattr(lever, "http_get", lambda url, **kw: (seen.append(url), Resp(200, payload))[1])
    job = make_job(board="acme", native_key=f"lever:{UUID}")
    assert lever.fetch_detail(job) is True
    assert seen == [f"https://api.lever.co/v0/postings/acme/{UUID}"]
    assert "About" in job["description"] and "Python" in job["description"] and "Perks" in job["description"]
    assert job["salary_min"] == 100000 and job["job_type"] == "Full-time" and job["posted_at"]
    monkeypatch.setattr(lever, "http_get", lambda url, **kw: Resp(404))
    assert lever.fetch_detail(make_job(board="acme", native_key=f"lever:{UUID}")) is False


def test_ashby_fetch_detail_caches_board(monkeypatch):
    ashby.clear_cache()
    calls = []
    other = "99999999-1111-2222-3333-444455556666"
    payload = {"jobs": [
        {"id": UUID, "title": "A", "descriptionPlain": "Desc A", "employmentType": "FullTime",
         "compensation": {"summaryComponents": [{"compensationType": "Salary", "minValue": 90000,
                                                 "maxValue": 120000, "currencyCode": "USD", "interval": "1 YEAR"}]}},
        {"id": other, "title": "B", "descriptionPlain": "Desc B"}]}
    monkeypatch.setattr(ashby, "http_get", lambda url, **kw: (calls.append(url), Resp(200, payload))[1])
    a = make_job(board="acme", native_key=f"ashby:{UUID}")
    b = make_job(board="acme", native_key=f"ashby:{other}")
    assert ashby.fetch_detail(a) and ashby.fetch_detail(b)
    assert len(calls) == 1
    assert a["description"] == "Desc A" and a["salary_min"] == 90000 and b["description"] == "Desc B"
    assert ashby.fetch_detail(make_job(board="acme", native_key="ashby:missing")) is False
    ashby.clear_cache()


def _page(*blocks):
    return "<html>" + "".join(f'<script type="application/ld+json">{json.dumps(b)}</script>' for b in blocks)


POSTING = {"@type": "JobPosting", "description": "&lt;p&gt;Build things&lt;/p&gt;", "datePosted": "2026-11-30T00:00",
           "employmentType": ["FULL_TIME"],
           "baseSalary": {"@type": "MonetaryAmount", "currency": "USD",
                          "value": {"minValue": 50, "maxValue": 60, "unitText": "HOUR"}}}


def test_jsonld_plain_list_and_graph():
    pages = (_page(POSTING), _page([{"@type": "Org"}, POSTING]),
             _page({"@graph": [{"@type": "WebSite"}, POSTING]}))
    for page in pages:
        node = details.extract_jobposting(page)
        job = _job()
        assert details.fill_from_jobposting(job, node) is True
        assert job["description"] == "Build things" and job["posted_at"] == "2026-11-30"
        assert job["job_type"] == "FULL_TIME" and job["salary_min"] == 50 * 2080
    assert details.extract_jobposting("<html>no ld</html>") is None
    assert details.extract_jobposting('<script type="application/ld+json">{bad</script>') is None


def test_blocked_host_skipped_after_403(monkeypatch):
    details.reset()
    calls = []

    def get(url, **kw):
        calls.append(url)
        return Resp(403)
    monkeypatch.setattr(details, "http_get", get)
    assert details.fetch_jsonld(_job("https://careers.example.com/a")) is False
    assert details.fetch_jsonld(_job("https://careers.example.com/b")) is False
    assert details.fetch_jsonld(_job("https://other.example.com/c")) is False
    assert calls == ["https://careers.example.com/a", "https://other.example.com/c"]
    details.reset()


def test_pipeline_routes_and_merges(monkeypatch):
    details.reset()
    monkeypatch.setattr(config, "DETAIL_FETCH_MAX", 50)
    monkeypatch.setattr(details, "http_get", lambda url, **kw: Resp(200, text=_page(POSTING)))
    job = _job("https://careers.example.com/jobs/1", native_key="simplify:1", location="Boston, MA")
    skipped = _job("https://www.linkedin.com/jobs/view/1")
    out = pipeline.enrich_details([job, skipped], RunLog("t", "lists"))
    assert len(out) == 2 and job["description"] == "Build things" and job["native_key"] == "simplify:1"
    assert not skipped["description"]
    details.reset()


def test_zapply_url_direct():
    from jobbot.sources import zapply
    md = f"| **Acme** | SWE | NYC | 2026-12-01 | | x | [Apply](https://zapply.jobs/l/d/ashby-acme-{UUID}) |"
    j = zapply.parse(md)[0]
    assert j["url_direct"] == f"https://jobs.ashbyhq.com/acme/{UUID}"
