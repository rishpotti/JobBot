"""Offline tests for the SmartRecruiters poller (HTTP is monkeypatched)."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from jobbot.sources import common, smartrecruiters

FIX = Path(__file__).parent / "fixtures"
BOARD = {"company": "Western Digital", "ats": "smartrecruiters", "slug_or_tenant": "WesternDigital"}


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


def test_fetch_maps_fields(monkeypatch):
    calls = []
    data = {**load("smartrecruiters_list.json"), "totalFound": 3}
    monkeypatch.setattr(smartrecruiters, "http_get", lambda url, **kw: calls.append((url, kw)) or Resp(data))
    jobs = smartrecruiters.fetch(BOARD)
    assert len(jobs) == 3 and len(calls) == 1
    assert calls[0][0] == "https://api.smartrecruiters.com/v1/companies/WesternDigital/postings"
    assert calls[0][1]["params"] == {"limit": 100, "offset": 0}
    j = jobs[0]
    assert j["title"] == "Staff Engineer, Wafer Quality Assurance"
    assert j["url"] == "https://jobs.smartrecruiters.com/WesternDigital/744000165834639"
    assert j["native_key"] == "smartrecruiters:744000165834639"
    assert j["source"] == j["ats"] == "smartrecruiters" and j["board"] == "WesternDigital"
    assert j["company"] == "Western Digital" and j["location"] == "San Jose, CA, United States"
    assert j["posted_at"] == "2026-12-07" and j["job_type"] == "Full-time"


def test_fetch_pages_by_total_found(monkeypatch):
    offsets = []

    def fake(url, **kw):
        off = kw["params"]["offset"]
        offsets.append(off)
        n = 100 if off < 200 else 50
        return Resp({"totalFound": 250, "content": [{"id": str(off + i), "name": "T"} for i in range(n)]})
    monkeypatch.setattr(smartrecruiters, "http_get", fake)
    assert len(smartrecruiters.fetch(BOARD)) == 250
    assert offsets == [0, 100, 200]


def test_fetch_empty_and_rate_limited(monkeypatch):
    monkeypatch.setattr(smartrecruiters, "http_get", lambda *a, **k: Resp({"totalFound": 0, "content": []}))
    assert smartrecruiters.fetch(BOARD) == []
    monkeypatch.setattr(smartrecruiters, "http_get", lambda *a, **k: Resp(status=429))
    with pytest.raises(common.RateLimited):
        smartrecruiters.fetch(BOARD)


def test_location_remote():
    assert smartrecruiters._location({"remote": True, "country": "de"}) == "Remote, Germany"
    assert smartrecruiters._location({}) == ""


def test_fetch_detail(monkeypatch):
    calls = []
    monkeypatch.setattr(smartrecruiters, "http_get",
                        lambda url, **kw: calls.append(url) or Resp(load("smartrecruiters_detail.json")))
    job = common.make_job(source="smartrecruiters", board="WesternDigital",
                          native_key="smartrecruiters:744000165834639")
    assert smartrecruiters.fetch_detail(job) is True
    assert calls == ["https://api.smartrecruiters.com/v1/companies/WesternDigital/postings/744000165834639"]
    assert job["description"] and "<" not in job["description"]
    assert job["job_type"] == "Full-time"
    assert (job["salary_min"], job["salary_max"]) == (102500, 136600)
    assert job["salary_source"] == "smartrecruiters" and job["posted_at"] == "2026-12-07"


def test_fetch_detail_failures(monkeypatch):
    job = common.make_job(board="X", native_key="smartrecruiters:1")
    monkeypatch.setattr(smartrecruiters, "http_get", lambda *a, **k: Resp(status=404))
    assert smartrecruiters.fetch_detail(job) is False

    def boom(*a, **k):
        raise OSError("down")
    monkeypatch.setattr(smartrecruiters, "http_get", boom)
    assert smartrecruiters.fetch_detail(job) is False
    assert smartrecruiters.fetch_detail(common.make_job(board="X", native_key="lever:abc")) is False
    monkeypatch.setattr(smartrecruiters, "http_get", lambda *a, **k: Resp(status=429))
    with pytest.raises(common.RateLimited):
        smartrecruiters.fetch_detail(job)


def test_country_codes_become_names_so_filters_classify_them():
    from jobbot import filters
    from jobbot.sources.smartrecruiters import _location
    india = _location({"city": "Bengaluru", "region": "KA", "country": "in"})
    vietnam = _location({"city": "Ho Chi Minh", "country": "vn"})
    assert india == "Bengaluru, KA, India" and not filters._is_target_location(india)
    assert not filters._is_target_location(vietnam)
    assert filters._is_target_location(_location({"city": "Austin", "region": "TX", "country": "us"}))
