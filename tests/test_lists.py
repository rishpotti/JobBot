"""List sources: Simplify, speedyapply, zapply, HN, landed.jobs (offline, trimmed real fixtures)."""

from __future__ import annotations

import json
from datetime import date
from pathlib import Path

from jobbot.runlog import RunLog
from jobbot.sources import hn, landedjobs, simplify, speedyapply, zapply

FIX = Path(__file__).parent / "fixtures"
TODAY = date(2026, 12, 7)


def _text(name: str) -> str:
    return (FIX / name).read_text(encoding="utf-8")


def _json(name: str):
    return json.loads(_text(name))


class Resp:
    def __init__(self, status=200, text="", data=None):
        self.status_code, self.text, self._data = status, text, data

    def json(self):
        return self._data

    def raise_for_status(self):
        if self.status_code >= 400:
            raise RuntimeError(self.status_code)


def _log() -> RunLog:
    return RunLog("test", "all")


# ── Simplify ──────────────────────────────────────────────────────────────────
def test_simplify_filters_and_maps():
    jobs = simplify.parse(_json("simplify_listings.json"))
    assert [j["company"] for j in jobs] == ["ReliaQuest", "Invisible Technologies AI", "Squarepoint Capital", "KBR"]
    by = {j["company"]: j for j in jobs}
    rq = by["ReliaQuest"]
    assert rq["native_key"] == "workday:reliaquest:R15047" and rq["ats"] == "workday"
    assert rq["posted_at"] == "2026-04-13" and rq["location"] == "Tampa, FL"
    assert by["Squarepoint Capital"]["location"] == "Montreal, QC, Canada | London, UK"
    assert by["Squarepoint Capital"]["native_key"] == "greenhouse:7918610"
    assert "degree:bachelors" in by["Squarepoint Capital"]["flags"]
    assert by["KBR"]["flags"] == ["sponsorship:citizenship_required"]


def test_simplify_falls_back_to_id_key():
    row = {"id": "abc", "category": "Software", "active": True, "is_visible": True,
           "title": "SWE", "company_name": "X", "url": "https://example.com/j/1", "locations": []}
    (job,) = simplify.parse([row])
    assert job["native_key"] == "simplify:abc"


def test_simplify_fetch_tries_main_after_dev(monkeypatch):
    calls = []

    def fake_get(url, **kw):
        calls.append(url)
        return Resp(404) if "/dev/" in url else Resp(data=_json("simplify_listings.json"))

    monkeypatch.setattr("jobbot.sources.common.http_get", fake_get)
    log = _log()
    assert len(simplify.fetch(log)) == 4
    assert "/dev/" in calls[0] and "/main/" in calls[1]


# ── speedyapply ───────────────────────────────────────────────────────────────
def test_speedyapply_age_and_salary():
    assert speedyapply.parse_age("2d", TODAY) == "2026-12-05"
    assert speedyapply.parse_age("3w", TODAY) == "2026-11-16"
    assert speedyapply.parse_age("1mo", TODAY) == "2026-11-07"
    assert speedyapply.parse_age("5h", TODAY) == "2026-12-07"
    assert speedyapply.parse_age("Age", TODAY) == ""
    s = speedyapply.parse_salary("$186k/yr")
    assert (s["salary_min"], s["salary_max"], s["salary_interval"]) == (186000, 186000, "yearly")
    assert speedyapply.parse_salary("$50/hr")["salary_min"] == 104000
    assert speedyapply.parse_salary("")["salary_min"] is None


def test_speedyapply_tables_with_and_without_salary():
    jobs = speedyapply.parse(_text("speedyapply_usa.md"), TODAY)
    by = {j["company"]: j for j in jobs}
    assert by["Amazon"]["salary_min"] == 186000 and by["Amazon"]["native_key"] == ""
    snap = by["Snap"]
    assert snap["native_key"] == "workday:snapchat:R0047694" and snap["posted_at"] == "2026-12-05"
    assert by["IMC Trading"]["native_key"] == "greenhouse:5039502101"
    assert by["Invesco"]["salary_min"] is None            # "Other" table has no salary column
    assert by["Invesco"]["native_key"] == "workday:invesco:R-15991"
    assert by["JerseySTEM"]["ats"] == "icims"


def test_speedyapply_intl_and_fetch(monkeypatch):
    intl = speedyapply.parse(_text("speedyapply_intl.md"), TODAY)
    assert any("Israel" in j["location"] for j in intl)
    assert any(j["native_key"].startswith("smartrecruiters:") for j in intl)
    pages = {"NEW_GRAD_USA.md": _text("speedyapply_usa.md"), "NEW_GRAD_INTL.md": _text("speedyapply_intl.md")}

    def fake_get(url, **kw):
        return Resp(text=pages[url.rsplit("/", 1)[1]])

    monkeypatch.setattr("jobbot.sources.common.http_get", fake_get)
    monkeypatch.setattr("jobbot.config.TARGET_REGIONS", ("us", "europe"))
    log = _log()
    jobs = speedyapply.fetch(log)
    assert len(jobs) == sum(len(speedyapply.parse(t)) for t in pages.values())
    assert log._sources["speedyapply"] == len(jobs)


def test_speedyapply_skips_intl_when_us_only(monkeypatch):
    seen = []

    def fake_get(url, **kw):
        seen.append(url.rsplit("/", 1)[1])
        return Resp(text=_text("speedyapply_usa.md"))

    monkeypatch.setattr("jobbot.sources.common.http_get", fake_get)
    speedyapply.fetch(_log())
    assert seen == ["NEW_GRAD_USA.md"]


# ── zapply ────────────────────────────────────────────────────────────────────
def test_zapply_decode():
    assert zapply.decode("workday-zebra-zebra-careers-JR104265")[0:2] == ("workday", "zebra")
    assert zapply.decode("greenhouse-lucidmotors-5290758007")[1:] == (
        "lucidmotors", "https://boards.greenhouse.io/lucidmotors/jobs/5290758007")
    assert zapply.decode("sr-solidigm-744000165085689")[0] == "smartrecruiters"
    ats, board, url = zapply.decode("ashby-mercor-2b1a4fd9-300d-4ae9-b5c8-eacba99bf4ae")
    assert (ats, board) == ("ashby", "mercor") and url.endswith("2b1a4fd9-300d-4ae9-b5c8-eacba99bf4ae")
    assert zapply.decode("deshaw-5894") == ("deshaw", "", "")
    assert zapply.decode("workday-weird") == ("workday", "", "")


def test_zapply_keys_flags_dates():
    jobs = zapply.parse(_text("zapply_swe.md"), TODAY)
    by_key = {j["native_key"]: j for j in jobs if j["native_key"]}
    z = by_key["workday:zebra:JR104265"]
    assert z["url"].startswith("https://zapply.jobs/l/d/workday-zebra") and z["company"] == "Zebra"
    assert z["ats"] == "workday" and z["board"] == "zebra"
    assert by_key["greenhouse:5502405008"]["flags"] == ["sponsorship:yes"]
    assert by_key["smartrecruiters:744000165830379"]["board"] == "Intuitive"
    assert any(not j["native_key"] and j["ats"] in ("bytedance", "google") for j in jobs)
    assert any(j["posted_at"] == "2026-12-07" for j in jobs)


def test_zapply_data_science_and_iso_dates():
    jobs = zapply.parse(_text("zapply_ds.md"), TODAY)
    assert jobs and any(j["posted_at"] == "2026-12-04" for j in jobs)         # "3d"
    assert any(j["flags"] == ["sponsorship:yes"] for j in jobs)
    swe = zapply.parse(_text("zapply_swe.md"), TODAY)
    assert any(j["posted_at"] == "2026-11-23" for j in swe)                    # literal ISO date
    assert all(j["source"] == "zapply" for j in jobs)


def test_zapply_fetch_dedups_across_readmes(monkeypatch):
    text = _text("zapply_swe.md")
    monkeypatch.setattr("jobbot.sources.common.http_get", lambda url, **kw: Resp(text=text))
    log = _log()
    jobs = zapply.fetch(log)
    assert 0 < len(jobs) <= len(zapply.parse(text))
    assert len({j["native_key"] or j["url"] for j in jobs}) == len(jobs)


# ── HN ────────────────────────────────────────────────────────────────────────
def test_hn_latest_story():
    assert hn.latest_story_id(_json("hn_search.json")) == "50716606"


def test_hn_comment_filtering_and_titles(monkeypatch):
    monkeypatch.setattr("jobbot.config.TARGET_REGIONS", ("us", "europe"))
    jobs = {j["native_key"]: j for j in hn.parse_story(_json("hn_item.json"))}
    assert set(jobs) == {"hn:50717722", "hn:50726907", "hn:50743008"}
    j = jobs["hn:50717722"]
    assert j["company"] == "Synteq" and j["title"] == "SWE"
    assert j["url"] == "https://news.ycombinator.com/item?id=50717722"
    assert j["posted_at"] == "2026-12-01" and "junior" in j["description"].lower()
    assert "Austin, TX" in j["location"]
    assert jobs["hn:50726907"]["title"] == "Software Developer (Python / JavaScript)"


def test_hn_rejects_non_target_or_untitled():
    base = {"id": 1, "created_at": "2026-12-01T00:00:00Z"}
    assert hn.parse_comment({**base, "text": "Acme | Office Manager | Austin, TX<p>entry level"}) is None
    assert hn.parse_comment({**base, "text": "Acme | ML Engineer | Toronto, Canada<p>entry level ok"}) is None
    assert hn.parse_comment({**base, "text": "Acme | ML Engineer | Austin, TX<p>five years required"}) is None
    ok = hn.parse_comment({**base, "text": "Acme | Senior/Junior ML Engineer | Austin, TX<p>entry level ok"})
    assert ok and ok["title"] == "Junior ML Engineer"


def test_hn_fetch(monkeypatch):
    monkeypatch.setattr("jobbot.config.TARGET_REGIONS", ("us", "europe"))
    def fake_get(url, **kw):
        return Resp(data=_json("hn_search.json") if "search_by_date" in url else _json("hn_item.json"))

    monkeypatch.setattr("jobbot.sources.common.http_get", fake_get)
    log = _log()
    assert len(hn.fetch(log)) == 3 and log._sources["hn"] == 3


# ── landed.jobs ───────────────────────────────────────────────────────────────
def test_landedjobs_parse():
    jobs = landedjobs.parse(_json("landedjobs.json"))
    assert len(jobs) == 3                                  # the senior row is dropped
    j = jobs[0]
    assert j["source"] == "landedjobs" and j["native_key"].startswith("landed:")
    assert "utm_source" not in j["url"] and j["posted_at"] == "2026-12-01"
    assert j["location"] == "Remote (US)"
