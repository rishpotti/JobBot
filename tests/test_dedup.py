from __future__ import annotations

import pytest

from jobbot import dedup
from jobbot.companies import CompanyMatcher

UUID = "123e4567-e89b-12d3-a456-426614174000"
MATCHER = CompanyMatcher([{"name": "Acme", "category": "big", "priority": False},
                          {"name": "Amazon", "category": "big", "priority": True}])


def J(**kw):
    base = dict(  # noqa: C408
        source="greenhouse", company="Acme", title="Software Engineer", location="",
                url="", url_direct="", native_key="", description="", posted_at="", ats="",
                job_type="", company_num_employees="", company_revenue="",
                salary_min=None, salary_max=None, salary_currency="", salary_interval="",
                salary_source="")
    base.update(kw)
    return base


def test_canonical_url():
    u = "HTTPS://Boards.Greenhouse.io/acme/jobs/1/?utm_source=x&b=2&a=1&gh_src=z&ref=q#frag"
    assert dedup.canonical_url(u) == "https://boards.greenhouse.io/acme/jobs/1?a=1&b=2"
    assert dedup.canonical_url("") == ""


@pytest.mark.parametrize("url,expected", [
    ("https://boards.greenhouse.io/acme/jobs/4012345", "greenhouse:4012345"),
    ("https://job-boards.greenhouse.io/acme/jobs/4012345?gh_src=x", "greenhouse:4012345"),
    ("https://boards.greenhouse.io/embed/job_app?for=acme&token=4012345", "greenhouse:4012345"),
    ("https://www.acme.com/careers?gh_jid=777", "greenhouse:777"),
    (f"https://jobs.lever.co/acme/{UUID}/apply", f"lever:{UUID}"),
    (f"https://jobs.ashbyhq.com/acme/{UUID}/application", f"ashby:{UUID}"),
    ("https://jobs.smartrecruiters.com/Acme/744000012345-ml-engineer", "smartrecruiters:744000012345"),
    ("https://acme.wd5.myworkdayjobs.com/en-US/External/job/Austin-TX/ML-Engineer_R-1234-1",
     "workday:acme:R-1234"),
    ("https://acme.wd1.myworkdayjobs.com/Site/job/Remote/Data-Scientist_jr99", "workday:acme:JR99"),
    # real Workday shapes seen in SimplifyJobs links
    ("https://fiserv.wd5.myworkdayjobs.com/ext/job/Washington-District-of-Columbia/Data-Science-Analyst_R-10385822",
     "workday:fiserv:R-10385822"),
    ("https://q2ebanking.wd5.myworkdayjobs.com/Q2/job/Austin-TX/Associate-Data-Migration-Engineer_REQ-12456",
     "workday:q2ebanking:REQ-12456"),
    ("https://globalhr.wd5.myworkdayjobs.com/fr-CA/Private/job/US-IA-CEDAR-RAPIDS/Software-Engineer-II_01830547-1",
     "workday:globalhr:01830547"),
    ("https://mmc.wd1.myworkdayjobs.com/en-US/MMC/job/Dublin/Graduate-Analyst_R_345697", "workday:mmc:R_345697"),
    ("https://wellington.wd5.myworkdayjobs.com/external/job/Technology-Associate-Programme_R92580-2",
     "workday:wellington:R92580"),
    ("https://busey.wd503.myworkdayjobs.com/busey/job/Tomahawk/Data-Analyst_JR102185", "workday:busey:JR102185"),
    ("https://accenture.wd103.myworkdayjobs.com/AccentureCareers/job/Leeds/Data---AI-Engineer_R00355262",
     "workday:accenture:R00355262"),
    ("https://wd5.myworkdaysite.com/recruiting/microchiphr/External/job/NY---Hauppauge/Engineer-I_R1632-26",
     "workday:microchiphr:R1632"),
    ("https://acme.wd5.myworkdayjobs.com/S/job/L/Foo_REQ-2026-17966", "workday:acme:REQ-2026-17966"),
    ("https://acme.wd5.myworkdayjobs.com/S/job/L/Foo_R-15991", "workday:acme:R-15991"),
    ("https://acme.wd5.myworkdayjobs.com/S/job/L/Foo_R0047694-1", "workday:acme:R0047694"),
    ("https://wd5.myworkdaysite.com/en-US/recruiting/guidewire/external/job/US-Exton-PA/Senior-SWE_JR_14101",
     "workday:guidewire:JR_14101"),
    ("https://wd1.myworkdaysite.com/recruiting/wf/WellsFargoJobs/job/CITY-OF-LONDON/Trading-Associate_R-540211",
     "workday:wf:R-540211"),
    ("https://acme.wd5.myworkdayjobs.com/External/job/Some-Title-Without-Req", ""),
    ("https://www.linkedin.com/jobs/view/3812345678/?trk=x", "linkedin:3812345678"),
    ("https://www.linkedin.com/jobs/view/ml-engineer-at-acme-3812345678", "linkedin:3812345678"),
    ("https://www.indeed.com/viewjob?jk=abc123def", "indeed:abc123def"),
    ("https://example.com/jobs/1", ""),
    ("", ""),
])
def test_ats_key_from_url(url, expected):
    assert dedup.ats_key_from_url(url) == expected


def test_detect_ats():
    assert dedup.detect_ats("https://boards.greenhouse.io/a/jobs/1") == "greenhouse"
    assert dedup.detect_ats("https://jobs.lever.co/a/b") == "lever"
    assert dedup.detect_ats("https://a.wd1.myworkdayjobs.com/x") == "workday"
    assert dedup.detect_ats("https://wd5.myworkdaysite.com/recruiting/t/s/job/x_R1") == "workday"
    assert dedup.detect_ats("https://example.com/x?gh_jid=5") == "greenhouse"
    assert dedup.detect_ats("https://example.com/x") == ""
    assert dedup.detect_ats("") == ""


def test_job_key_priority():
    assert dedup.job_key(J(native_key="greenhouse:9", url="https://x.com")) == "greenhouse:9"
    assert dedup.job_key(J(native_key="linkedin:5", url="https://www.linkedin.com/jobs/view/5",
                           url_direct="https://boards.greenhouse.io/a/jobs/9")) == "greenhouse:9"
    assert dedup.job_key(J(native_key="linkedin:5", url="https://example.com/a")) == "linkedin:5"
    assert dedup.job_key(J(url="https://Example.com/a/?utm_x=1")) == "url:https://example.com/a"


def test_first_city():
    assert dedup.first_city("Zürich, CH | San Francisco, CA") == "zurich"
    assert dedup.first_city("  New  York , NY") == "new york"
    assert dedup.first_city("") == ""


def test_merge_key():
    j = J(company="Amazon.com", title="  ML   Engineer ", location="Seattle, WA")
    assert dedup.merge_key(j, MATCHER) == ("amazon", "ml engineer", "seattle")


def test_condense_same_job_across_sources():
    gh = J(source="greenhouse", native_key="greenhouse:42", url="https://boards.greenhouse.io/acme/jobs/42",
           location="Austin, TX")
    li = J(source="linkedin", native_key="linkedin:7", url="https://www.linkedin.com/jobs/view/7",
           url_direct="https://boards.greenhouse.io/acme/jobs/42", description="desc",
           salary_min=100000, salary_max=120000, salary_currency="USD",
           salary_interval="yearly", salary_source="jobspy", posted_at="2026-12-01")
    out = dedup.condense([li, gh], MATCHER)
    assert len(out) == 1
    r = out[0]
    assert r["source"] == "greenhouse" and r["job_key"] == "greenhouse:42"
    assert r["description"] == "desc" and r["posted_at"] == "2026-12-01"
    assert (r["salary_min"], r["salary_max"], r["salary_source"]) == (100000, 120000, "jobspy")


def test_condense_by_merge_key_prefers_indeed_over_linkedin():
    li = J(source="linkedin", native_key="linkedin:1", location="Austin, TX", description="li desc")
    ind = J(source="indeed", native_key="indeed:a", location="Austin, TX", company_num_employees="10,000+")
    out = dedup.condense([li, ind], MATCHER)
    assert len(out) == 1
    assert out[0]["job_key"] == "indeed:a" and out[0]["description"] == "li desc"


def test_two_greenhouse_reqs_same_title_different_cities_stay_two():
    a = J(native_key="greenhouse:1", location="Austin, TX")
    b = J(native_key="greenhouse:2", location="New York, NY")
    out = dedup.condense([a, b], MATCHER)
    assert [r["job_key"] for r in out] == ["greenhouse:1", "greenhouse:2"]


def test_same_ats_different_native_ids_both_kept():
    a = J(native_key="greenhouse:1", location="Austin, TX")
    b = J(native_key="greenhouse:2", location="Austin, TX")
    assert [r["job_key"] for r in dedup.condense([a, b], MATCHER)] == ["greenhouse:1", "greenhouse:2"]


def test_cross_source_or_missing_native_id_still_merges():
    a = J(native_key="greenhouse:1", location="Austin, TX", source="greenhouse")
    b = J(native_key="lever:" + "a" * 8 + "-aaaa-aaaa-aaaa-" + "a" * 12, location="Austin, TX", source="lever")
    assert len(dedup.condense([a, b], MATCHER)) == 1
    c = J(native_key="linkedin:99", location="Austin, TX", source="linkedin", url="https://www.linkedin.com/jobs/view/99")
    d = J(native_key="greenhouse:7", location="Austin, TX")
    assert len(dedup.condense([c, d], MATCHER)) == 1
    e = J(native_key="greenhouse:8", location="Austin, TX")
    # linkedin row merges into one greenhouse req only; the other greenhouse req stays separate
    assert len(dedup.condense([c, d, e], MATCHER)) == 2
