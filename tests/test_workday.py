"""Offline tests for the Workday poller (HTTP is monkeypatched)."""

from __future__ import annotations

import json
from datetime import date
from pathlib import Path

import pytest

from jobbot import config
from jobbot.sources import common, workday

FIX = Path(__file__).parent / "fixtures"
BOARD = {"company": "NVIDIA", "ats": "workday", "slug_or_tenant": "nvidia.wd5",
         "site": "NVIDIAExternalCareerSite"}


def load(name: str):
    return json.loads((FIX / name).read_text(encoding="utf-8"))


class Resp:
    def __init__(self, data=None, status=200):
        self._d, self.status_code = data, status

    def json(self):
        return self._d

    def raise_for_status(self):
        if self.status_code >= 400:
            raise RuntimeError(f"HTTP {self.status_code}")


@pytest.mark.parametrize("text,expected", [
    ("Posted Today", "2026-12-07"),
    ("Posted Yesterday", "2026-12-06"),
    ("Posted 3 Days Ago", "2026-12-04"),
    ("Posted 30+ Days Ago", "2026-11-07"),
    ("", ""),
    ("whatever", ""),
])
def test_parse_posted(text, expected):
    assert workday.parse_posted(text, today=date(2026, 12, 7)) == expected


def test_fetch_maps_and_dedups_across_terms(monkeypatch):
    monkeypatch.setattr(config, "WORKDAY_SEARCH_TERMS", ["machine learning", "data scientist"])
    calls = []

    def fake_post(url, **kw):
        calls.append((url, kw["json"]))
        return Resp(load("workday_list.json"))     # same 3 postings for both terms
    monkeypatch.setattr(workday, "http_post", fake_post)
    jobs = workday.fetch(BOARD)
    assert len(jobs) == 3                          # deduped by externalPath
    assert len(calls) == 2                         # 3 < 20 results: no second page
    assert calls[0][0] == "https://nvidia.wd5.myworkdayjobs.com/wday/cxs/nvidia/NVIDIAExternalCareerSite/jobs"
    assert calls[0][1] == {"appliedFacets": {}, "limit": 20, "offset": 0, "searchText": "machine learning"}
    j = jobs[1]
    assert j["url"] == ("https://nvidia.wd5.myworkdayjobs.com/en-US/NVIDIAExternalCareerSite"
                        "/job/US-CA-Santa-Clara/Machine-Learning-Systems-Engineer--Networking_JR2018261")
    assert j["native_key"] == "workday:nvidia:JR2018261"
    assert j["source"] == j["ats"] == "workday" and j["company"] == "NVIDIA"
    assert j["board"] == "nvidia.wd5" and j["location"] == "US, CA, Santa Clara"
    assert j["posted_at"] and j["description"] == ""


def test_fetch_pages_up_to_cap(monkeypatch):
    monkeypatch.setattr(config, "WORKDAY_SEARCH_TERMS", ["x"])
    monkeypatch.setattr(config, "WORKDAY_MAX_PAGES_PER_TERM", 3)
    offsets = []

    def fake_post(url, **kw):
        off = kw["json"]["offset"]
        offsets.append(off)
        return Resp({"jobPostings": [
            {"title": f"T{off + i}", "externalPath": f"/job/L/T{off + i}_R{off + i}",
             "locationsText": "L", "postedOn": "Posted Today"} for i in range(20)]})
    monkeypatch.setattr(workday, "http_post", fake_post)
    assert len(workday.fetch(BOARD)) == 60
    assert offsets == [0, 20, 40]


def test_fetch_rate_limited_and_http_error(monkeypatch):
    monkeypatch.setattr(workday, "http_post", lambda *a, **k: Resp(status=429))
    with pytest.raises(common.RateLimited):
        workday.fetch(BOARD)
    monkeypatch.setattr(workday, "http_post", lambda *a, **k: Resp(status=500))
    with pytest.raises(RuntimeError):
        workday.fetch(BOARD)


def _job():
    return common.make_job(
        source="workday", ats="workday", board="nvidia.wd5",
        url=("https://nvidia.wd5.myworkdayjobs.com/en-US/NVIDIAExternalCareerSite"
             "/job/China-Shanghai/Machine-Learning-Engineer---Humanoid-Robotics_JR2016809"),
        native_key="workday:nvidia:JR2016809")


def test_fetch_detail(monkeypatch):
    calls = []
    monkeypatch.setattr(workday, "http_get", lambda url, **kw: calls.append(url) or Resp(load("workday_detail.json")))
    job = _job()
    assert workday.fetch_detail(job) is True
    assert calls == ["https://nvidia.wd5.myworkdayjobs.com/wday/cxs/nvidia/NVIDIAExternalCareerSite"
                     "/job/China-Shanghai/Machine-Learning-Engineer---Humanoid-Robotics_JR2016809"]
    assert job["job_type"] == "Full time"
    assert job["posted_at"] == "2026-04-24" and job["location"] == "China, Shanghai"
    assert "NVIDIA is seeking" in job["description"] and "<" not in job["description"]
    assert (job["salary_min"], job["salary_max"]) == (184000, 287500)
    assert job["salary_source"] == "jd_text"


def test_fetch_detail_failures(monkeypatch):
    job = _job()
    monkeypatch.setattr(workday, "http_get", lambda *a, **k: Resp(status=404))
    assert workday.fetch_detail(job) is False

    def boom(*a, **k):
        raise OSError("down")
    monkeypatch.setattr(workday, "http_get", boom)
    assert workday.fetch_detail(job) is False
    assert workday.fetch_detail(common.make_job(url="https://example.com/x")) is False
    monkeypatch.setattr(workday, "http_get", lambda *a, **k: Resp(status=429))
    with pytest.raises(common.RateLimited):
        workday.fetch_detail(job)
