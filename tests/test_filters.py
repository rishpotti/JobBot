from __future__ import annotations

import pytest

from jobbot import config, filters
from jobbot.companies import CompanyMatcher
from jobbot.runlog import RunLog

MATCHER = CompanyMatcher([
    {"name": "Google", "category": "big_tech", "priority": True},
    {"name": "Ramp", "category": "yc", "priority": False},
])


def job(**kw):
    base = dict(  # noqa: C408
        company="Google", title="Machine Learning Engineer", location="Remote",
                description="", job_type="", company_num_employees="", company_revenue="")
    base.update(kw)
    return base


def run(jobs):
    log = RunLog("test", "all")
    return filters.filter_jobs(jobs, log, MATCHER), log


def test_match_types():
    out, _ = run([
        job(company="Google"),
        job(company="Ramp"),
        job(company="Acme Widgets", company_num_employees="10,000+"),
        job(company="Tiny Startup"),
    ])
    assert [j["match_type"] for j in out] == ["list", "yc", "size", "unlisted"]


def test_unlisted_linkedin_company_survives():
    out, _ = run([job(company="Obscure Labs")])
    assert len(out) == 1 and out[0]["match_type"] == "unlisted"


def test_unlisted_institution_dropped():
    out, log = run([job(company="University of X"), job(company="Google")])
    assert [j["company"] for j in out] == ["Google"]
    assert "institution=-1" in log.runs_row(0)["filters"]


def test_indeed_size_label():
    assert filters.match_type(job(company="Acme", company_num_employees="10,000+"), MATCHER) == "size"
    assert filters.match_type(job(company="Acme", company_num_employees="11 to 50"), MATCHER) == "unlisted"
    assert filters.match_type(job(company="Acme", company_revenue="$1B to $5B (USD)"), MATCHER) == "size"


@pytest.mark.parametrize("title", [
    "Senior Software Engineer", "Staff Machine Learning Engineer", "Software Engineer III",
    "Software Engineer 4", "Machine Learning Engineer Intern", "ML Engineer Manager",
])
def test_titles_dropped(title):
    out, _ = run([job(title=title)])
    assert out == []


@pytest.mark.parametrize("title", ["Software Engineer II", "ML Engineer, 3D Vision", "Data Scientist"])
def test_titles_kept(title):
    out, _ = run([job(title=title)])
    assert len(out) == 1


def test_off_topic_and_job_type():
    out, log = run([job(title="Accountant"), job(job_type="internship"), job(job_type=["fulltime"])])
    assert len(out) == 1
    f = log.runs_row(0)["filters"]
    assert "off_topic_title=-1" in f and "not_full_time=-1" in f and "after_filters=1" in f


@pytest.mark.parametrize("loc,expected", [
    ("Zürich | San Francisco, CA", True),
    ("Taipei", False),
    ("Kuwait City", False),
    ("Toronto, Ontario, Canada", False),
    ("Bengaluru, India | Tel Aviv", False),
    ("Remote", True),
    ("", True),
    # Europe is a target region
    ("Belgrade, Serbia", True),
    ("London, United Kingdom", True),
    ("Greater Paris Metropolitan Region", True),
    ("Lisboa, Lisbon, Portugal", True),
    ("Remote - EMEA", True),
    ("Istanbul, Turkey", False),
    ("Moscow, Russia", False),
])
def test_locations(loc, expected, monkeypatch):
    monkeypatch.setattr(config, "TARGET_REGIONS", ("us", "europe"))
    assert filters._is_target_location(loc) is expected


@pytest.mark.parametrize("loc,expected", [
    ("San Francisco, CA", True), ("Remote", True), ("", True), ("Zürich | San Francisco, CA", True),
    ("London, United Kingdom", False), ("Berlin", False), ("Remote - EMEA", False), ("Taipei", False),
])
def test_locations_us_only_default(loc, expected):
    assert config.TARGET_REGIONS == ("us",)
    assert filters._is_target_location(loc) is expected


@pytest.mark.parametrize("loc,region", [
    ("San Francisco, CA", "us"),
    ("Dublin, OH", "us"),
    ("Paris, TX", "us"),
    ("Dublin, Ireland", "europe"),
    ("London | New York, NY", "us, europe"),
    ("Berlin", "europe"),
    ("Remote", ""),
    ("Toronto, Canada | Zürich", "europe"),
])
def test_location_region(loc, region):
    assert filters.location_region(loc) == region


def test_experience():
    assert not filters.passes_experience(job(description="Requires 5+ years of experience"))
    assert filters.passes_experience(job(description="1-3 years of experience with Python"))
    assert filters.passes_experience(job(description="No requirement stated"))
    assert filters.passes_experience(job(description="Must be at least 18 years of age"))
