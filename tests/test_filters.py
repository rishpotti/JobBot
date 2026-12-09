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


GOOD_TITLES = [
    "AI Engineer", "Research Engineer, Live Experiment Analysis",
    "Forward Deployed Solution Engineer \u2013 Applied AI FDE", "Software Engineer - Trading Applications",
    "Machine Learning Engineer I - Semantics", "Full Stack Software Engineer, Evaluation Tools",
    "Founding AI Engineer", "Software Development Engineer", "2027 University Graduate - Research Scientist/Engineer",
    "Software Engineer I - AV Labs - Platform", "Data and Applied Scientist", "Backend Engineer",
]
BAD_TITLES = [
    "Counsel - Cyber, SCRM & AI", "Commercial Counsel, AI Content Acquisition",
    "Platform Security Engineering \u2013 Robotics Security Researcher", "AI Data Trainer & Reviewer",
    "Semiconductor Research Engineer, Wet Etch and Cleans", "Hardware Design Engineer, AI for Chip Design",
    "Wireless Software Engineer", "Product Designer, Design AI", "Computational Chemist \u2013 AI Chemistry Platform",
    "Former Founder, AI", "Cybersecurity, Privacy and Forensics - Agentic AI Engineer", "Software Engineering AMTS",
    "Software Engineering PMTS", "Mgr, Software Engineer", "Senio Software Engineer", "Incubation Software Engineer",
    "Home Energy Software Engineer", "Machine Learning Systems Engineer, Networking",
    "Software Engineer, Infrastructure Security", "Design Engineer, Design AI",
]


@pytest.mark.parametrize("title", GOOD_TITLES)
def test_good_titles_pass_title_filter(title):
    assert filters.title_reject_reason(title) is None
    out, _ = run([job(title=title)])
    assert len(out) == 1


@pytest.mark.parametrize("title", BAD_TITLES)
def test_bad_titles_fail_title_filter(title):
    assert filters.title_reject_reason(title) is not None
    out, _ = run([job(title=title)])
    assert out == []


def test_title_reject_reasons_and_role_noun():
    assert filters.title_reject_reason("Machine Learning Researcher") == "no_role_noun"
    assert filters.title_reject_reason("Accountant") == "off_domain_title"
    assert filters.title_reject_reason("Senior Software Engineer") == "excluded_title"
    assert filters.title_reject_reason("Machine Learning Engineering Lead") == "excluded_title"
    assert filters.title_reject_reason("ML Engineer, iOS") == "excluded_title"
    assert filters.title_reject_reason("Software Engineer, Android") == "excluded_title"
    assert filters.title_reject_reason("AI Engineer, Wireless") == "excluded_title"
    assert filters.title_reject_reason("Software Engineer II") is None  # level II stays allowed


def test_experience_limit_is_two_years():
    assert filters.MAX_YEARS_EXPERIENCE == 2
    assert not filters.passes_experience(job(description="3+ years of experience"))
    assert not filters.passes_experience(job(description="Minimum of 3 years of experience in Python"))
    assert filters.passes_experience(job(description="2+ years of experience with Python"))
    assert filters.passes_experience(job(description="0-2 years of experience"))
