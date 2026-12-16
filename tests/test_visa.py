from __future__ import annotations

import csv
import json

import pytest
from test_sheet_cli import NOW, TARGETS, FakeSheet, fake_guard, job

from jobbot import candidate, visa
from jobbot import jobqueue as q
from jobbot.flags import tag, visa_status
from scripts import dashboard, h1b_data, rating_tools


@pytest.fixture(autouse=True)
def _clock(monkeypatch):
    monkeypatch.setattr(q, "now", lambda: NOW)
    q._visa_profile.cache_clear()


STUDENT = {"work_authorization": {"us": {"authorized": False, "needs_sponsorship_now": True}}}
CITIZEN = {"work_authorization": {"us": {"authorized": True, "needs_sponsorship": False}}}


def with_profile(monkeypatch, profile):
    monkeypatch.setattr(q, "_visa_profile", lambda: profile)


# ── detection ────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("text", [
    "Visa sponsorship is available for the right candidate.",
    "We will sponsor H-1B visas for qualified hires.",
    "We can sponsor work visas.",
    "We do sponsor visas.",
    "H-1B sponsorship available.",
    "Sponsorship available",
    "We provide visa sponsorship.",
    "STEM OPT students welcome to apply",
    "OPT/CPT candidates are welcome",
    "We welcome candidates on OPT",
])
def test_sponsors_positive(text):
    assert "sponsors" in tag(text) and visa_status(",".join(tag(text))) == "sponsors"


@pytest.mark.parametrize("text", [
    "We will not sponsor visas.",
    "No visa sponsorship available.",
    "Unable to offer H-1B sponsorship.",
    "H-1B sponsorship is not available.",
    "We do not sponsor. Visa sponsorship is available for some roles.",   # negative wins
    "Candidates must not now or in the future require H-1B sponsorship.",
    "We do not require sponsorship.",
    "No OPT or CPT accepted",
    "Sponsored content and sponsorship of events",
    "",
])
def test_sponsors_negative_or_absent(text):
    assert "sponsors" not in tag(text)


def test_negative_wins_in_text():
    t = tag("Visa sponsorship is available. However, we cannot sponsor visas for this role.")
    assert "no_sponsorship" in t and "sponsors" not in t


@pytest.mark.parametrize("flags,expected", [
    ("no_sponsorship", "no"), ("citizenship", "no"), ("clearance_active", "no"), ("sponsorship:no", "no"),
    ("sponsors", "sponsors"), ("sponsorship:yes", "sponsors"),
    ("sponsors,citizenship", "no"), ("sponsorship:yes,no_sponsorship", "no"), ("sponsors,clearance_active", "no"),
    ("clearance", "unknown"), ("phd_required", "unknown"), ("", "unknown"), (None, "unknown"),
    ("phd_required, sponsors", "sponsors"), (["sponsorship:yes"], "sponsors"),
])
def test_visa_status(flags, expected):
    assert visa_status(flags) == expected


# ── H-1B data ────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("a,b", [("Stripe, Inc.", "STRIPE INC"), ("Google LLC", "Google"),
                                 ("Amazon.com Services LLC", "Amazon"), ("Meta Platforms, Inc.", "Meta")])
def test_norm_employer_same(a, b):
    assert visa.norm_employer(a) == visa.norm_employer(b)


def test_norm_employer_stays_conservative():
    assert visa.norm_employer("Apple Inc") != visa.norm_employer("Applebee's")
    assert visa.norm_employer("Acme Technologies LLC") == "acme technologies"
    assert visa.employer_keys("110 HOLDINGS DBA AS LAUNCH CONSULTING") == ["110 holdings", "launch consulting"]


FIXTURE = ('"Fiscal Year",Employer,"Initial Approval","Initial Denial","Continuing Approval","Continuing Denial",'
           'NAICS,"Tax ID",State,City,ZIP\n'
           '2023,"ACME ROBOTICS INC",2,0,3,0,54,1111,CA,SAN JOSE,95112\n'
           '2023,"ACME ROBOTICS, INC.",1,0,0,0,54,1111,CA,PALO ALTO,94301\n'
           '2023,"ZERO CORP",0,1,0,1,54,2222,NY,NEW YORK,10001\n'
           '2023,,1,0,0,0,51,8070,DE,WILMINGTON,19801\n'
           '2023,"BIG CO LLC DBA BIGGY",0,0,10,0,54,3333,TX,AUSTIN,78701\n')
PAGE = ('<a href="/sites/default/files/document/data/h1b_datahubexport-2023.csv">x</a>'
        '<a href="/sites/default/files/document/data/h1b_datahubexport-2022.csv">y</a>'
        '<a href="/sites/default/files/document/data/h1b_datahubexport-2021.csv">z</a>')


def test_find_links_and_aggregate():
    links = h1b_data.find_links(PAGE)
    assert sorted(links, reverse=True) == [2023, 2022, 2021] and links[2023].startswith("https://www.uscis.gov/")
    agg = h1b_data.aggregate(FIXTURE)
    assert agg[("acme robotics", 2023)]["initial"] == 3 and agg[("acme robotics", 2023)]["continuing"] == 3
    assert ("zero", 2023) in agg and ("big", 2023) in agg and ("biggy", 2023) in agg


def test_run_writes_small_csv_and_lookup(tmp_path):
    out = tmp_path / "h1b.csv"

    def fetch(url):
        return PAGE if url == h1b_data.PAGE_URL else FIXTURE

    assert h1b_data.run(1, out, True, fetch)["written"] is False and not out.exists()
    res = h1b_data.run(1, out, False, fetch)
    assert res["years"] == [2023]
    rows = list(csv.DictReader(out.read_text(encoding="utf-8").splitlines()))
    assert list(rows[0]) == visa.COLUMNS
    assert {r["employer_norm"] for r in rows} == {"acme robotics", "big", "biggy"}  # zero approvals dropped
    visa.load_records.cache_clear()
    assert visa.h1b_record("Acme Robotics, Inc.", out) == 6
    assert visa.h1b_record("Biggy", out) == 10
    assert visa.h1b_record("Acme", out) is None and visa.h1b_record("Zero Corp", out) is None
    visa.load_records.cache_clear()


def test_committed_data_file_loads():
    assert visa.H1B_FILE.exists()
    assert (visa.h1b_record("Microsoft") or 0) > 100
    assert visa.h1b_record("Applebee's Neighborhood Grill") is None


def test_missing_data_file_gives_none(tmp_path):
    assert visa.h1b_record("Anything", tmp_path / "nope.csv") is None


# ── policy ───────────────────────────────────────────────────────────────────

def rows_for(sh):
    sh.add("Jobs", **job("no", description="Python LLM agents RAG. We will not sponsor visas.", flags="no_sponsorship"))
    sh.add("Jobs", **job("cit", description="Python LLM agents RAG. Must be a U.S. citizen.", flags="citizenship"))
    sh.add("Jobs", **job("yes", description="Python LLM agents RAG. Visa sponsorship is available.", flags="sponsors"))
    sh.add("Jobs", **job("unk", description="Python LLM agents RAG."))
    sh.add("Jobs", **job("untagged", description="Python LLM agents RAG. No visa sponsorship."))
    sh.add("Jobs", **job("done", status="ready", description="We will not sponsor.", flags="no_sponsorship"))


def test_filter_on_skips_no_and_keeps_unknown(tmp_path, monkeypatch):
    with_profile(monkeypatch, STUDENT)
    sh = FakeSheet()
    rows_for(sh)
    res = q.export_new(sh, 60, tmp_path / "o.jsonl", False, targets=TARGETS, guard=fake_guard)
    jobs = sh.jobs()
    for k in ("no", "cit", "untagged"):
        assert jobs[k]["status"] == "skip" and "filter:visa (no sponsorship)" in jobs[k]["fit_notes"]
    assert jobs["done"]["status"] == "ready"  # never touches ready rows
    got = {r["job_key"]: r for r in res["exported"]}
    assert set(got) == {"yes", "unk"} and got["yes"]["visa"] == "sponsors" and "visa" not in got["unk"]
    assert json.loads((tmp_path / "o.jsonl").read_text(encoding="utf-8").splitlines()[0])["job_key"] in got


def test_owner_pipeline_unchanged_when_not_needed(tmp_path, monkeypatch):
    with_profile(monkeypatch, CITIZEN)
    sh = FakeSheet()
    rows_for(sh)
    res = q.export_new(sh, 60, tmp_path / "o.jsonl", False, targets=TARGETS, guard=fake_guard)
    assert {r["job_key"] for r in res["exported"]} == {"no", "cit", "yes", "unk", "untagged"}
    assert all("visa" not in r for r in res["exported"]) and not res["skipped"]
    row = job("x", flags="sponsors", company="Microsoft")
    assert q.priority(8, row, TARGETS) == q.priority(8, {**row, "flags": ""}, TARGETS)


def test_filter_modes(monkeypatch):
    row = job("a")
    with_profile(monkeypatch, CITIZEN)
    assert q.visa_filter_on(row, {**TARGETS, "visa_filter": "on"}) is True
    assert q.visa_filter_on(row, {**TARGETS, "visa_filter": "auto"}) is False
    with_profile(monkeypatch, STUDENT)
    assert q.visa_filter_on(row, {**TARGETS, "visa_filter": "off"}) is False
    assert q.visa_filter_on(row, {**TARGETS, "visa_filter": False}) is False  # YAML's bare `off`
    assert q.visa_filter_on(row, TARGETS) is True
    with_profile(monkeypatch, {})
    assert q.visa_filter_on(row, TARGETS) is False  # no profile: unchanged behavior


def test_boost_for_sponsors_and_h1b_capped(monkeypatch):
    with_profile(monkeypatch, STUDENT)
    base = q.priority(8, job("a", company="Nobody Labs"), TARGETS)
    assert q.priority(8, job("a", company="Nobody Labs", flags="sponsors"), TARGETS) == pytest.approx(base + 0.1)
    assert q.priority(8, job("a", company="Microsoft"), TARGETS) > q.priority(
        8, job("a", company="Microsoft"), {**TARGETS, "sponsor_boost": 0})
    assert q.sponsor_boost(job("a", flags="sponsors"), {**TARGETS, "sponsor_boost": 5}) == q.MAX_SPONSOR_BOOST
    assert q.sponsor_boost(job("a", flags="sponsors,no_sponsorship"), TARGETS) == 0


def test_visa_pill(monkeypatch):
    with_profile(monkeypatch, STUDENT)
    assert q.visa_pill(job("a", flags="no_sponsorship"), TARGETS) == "no visa"
    assert q.visa_pill(job("a", flags="sponsors"), TARGETS) == "sponsors"
    assert q.visa_pill(job("a", company="Microsoft"), TARGETS).startswith("H-1B: ")
    assert q.visa_pill(job("a", company="Nobody Labs"), TARGETS) == ""
    with_profile(monkeypatch, CITIZEN)
    assert q.visa_pill(job("a", flags="no_sponsorship"), TARGETS) == ""


def test_dashboard_shows_pill(monkeypatch):
    with_profile(monkeypatch, STUDENT)
    monkeypatch.setattr(dashboard, "_visa_targets", lambda: TARGETS)
    html = dashboard.job_table([job("a", flags="sponsors")])
    assert 'class="pill visa">sponsors<' in html
    with_profile(monkeypatch, CITIZEN)
    assert "pill visa" not in dashboard.job_table([job("a", flags="sponsors")])


# ── targets validation, brief ────────────────────────────────────────────────

def test_targets_keys(tmp_path, monkeypatch):
    monkeypatch.setenv(candidate.ENV_VAR, str(tmp_path))
    assert candidate.load_targets()["visa_filter"] == "auto"
    (tmp_path / "targets.yaml").write_text("visa_filter: on\nsponsor_boost: 0.2\n", encoding="utf-8")
    t = candidate.load_targets()
    assert t["visa_filter"] == "on" and t["sponsor_boost"] == 0.2
    (tmp_path / "targets.yaml").write_text("visa_filter: off\n", encoding="utf-8")
    assert candidate.load_targets()["visa_filter"] == "off"
    for bad in ("visa_filter: maybe", "sponsor_boost: 2", "sponsor_boost: -1", "sponsor_boost: lots"):
        (tmp_path / "targets.yaml").write_text(bad + "\n", encoding="utf-8")
        with pytest.raises(candidate.CandidateError):
            candidate.load_targets()


def test_brief_states_sponsorship_need():
    text = rating_tools.build_brief({"name": "A", **STUDENT}, {}, {}, {"regions": ["us"]})
    assert "Needs visa sponsorship ONLY for jobs located in: us" in text
    text = rating_tools.build_brief({"name": "A", **CITIZEN}, {}, {}, {"regions": ["us"]})
    assert "Needs visa sponsorship: no." in text


def test_brief_sponsorship_is_per_region():
    """Needing a visa for Europe must not make a US "no sponsorship" posting a disqualifier."""
    p = {"work_authorization": {"us": {"authorized": True, "needs_sponsorship_now": False},
                                "europe": {"authorized": False, "needs_sponsorship": True}}}
    text = rating_tools.build_brief({"name": "A", **p}, {}, {}, {"regions": ["us", "europe"]})
    assert "ONLY for jobs located in: europe" in text and 'For jobs in us, "no sponsorship" is NOT' in text


def test_auto_needs_a_visa_in_every_region_of_the_job(monkeypatch):
    us_ok_eu_not = {"work_authorization": {"us": {"authorized": True, "needs_sponsorship_now": False},
                                           "europe": {"authorized": False, "needs_sponsorship": True}}}
    with_profile(monkeypatch, us_ok_eu_not)
    assert q.visa_filter_on(job("a", region="us,europe"), TARGETS) is False  # can take it in the US
    assert q.visa_filter_on(job("b", region="us"), TARGETS) is False
    assert q.visa_filter_on(job("c", region="europe"), TARGETS) is True
