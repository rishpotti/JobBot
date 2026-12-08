"""Offline tests for the Workable poller (HTTP is monkeypatched)."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from jobbot import dedup
from jobbot.sources import workable

FIX = Path(__file__).parent / "fixtures"
BOARD = {"company": "Rokt", "ats": "workable", "slug_or_tenant": "rokt"}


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


def test_url_keys():
    url = "https://apply.workable.com/rokt/j/A7490BC927/"
    assert dedup.ats_key_from_url(url) == "workable:rokt:A7490BC927"
    assert dedup.ats_key_from_url("https://apply.workable.com/Rokt/j/a7490bc927/apply") == "workable:rokt:A7490BC927"
    assert dedup.ats_key_from_url("https://apply.workable.com/rokt/") == ""
    assert dedup.detect_ats(url) == "workable"
    assert dedup.job_key({"native_key": "workable:rokt:A7490BC927", "url": url}) == "workable:rokt:A7490BC927"


def test_fetch_pages_with_token(monkeypatch):
    first = load("workable_list.json")
    second = {"results": [], "total": 3}
    calls = []

    def post(url, **kw):
        calls.append((url, kw["json"]))
        return Resp(first if "token" not in kw["json"] else second)

    monkeypatch.setattr(workable, "http_post", post)
    jobs = workable.fetch(BOARD)
    assert len(jobs) == 3 and len(calls) == 2
    assert calls[0][0] == "https://apply.workable.com/api/v3/accounts/rokt/jobs"
    assert calls[1][1]["token"] == "TOKEN2"
    j = jobs[0]
    assert j["source"] == "workable" and j["ats"] == "workable" and j["board"] == "rokt"
    assert j["company"] == "Rokt" and j["title"] == "Senior Solutions Engineer"
    assert j["url"] == "https://apply.workable.com/rokt/j/A7490BC927/"
    assert j["native_key"] == "workable:rokt:A7490BC927"
    assert j["location"] == "New York, New York, United States"
    assert j["posted_at"] == "2026-11-25" and j["job_type"] == "Full-time"


def test_fetch_detail_fills_description_and_pay(monkeypatch):
    monkeypatch.setattr(workable, "http_get", lambda url, **kw: Resp(load("workable_detail.json")))
    job = workable._to_job(load("workable_list.json")["results"][0], BOARD)
    assert workable.fetch_detail(job) is True
    assert "Rokt" in job["description"] and "<p>" not in job["description"]
    assert (job["salary_min"], job["salary_max"], job["salary_currency"]) == (174000, 188000, "USD")
    assert job["salary_source"] == "workable"


def test_fetch_detail_failure_is_quiet(monkeypatch):
    monkeypatch.setattr(workable, "http_get", lambda url, **kw: Resp(None, 404))
    job = workable._to_job(load("workable_list.json")["results"][0], BOARD)
    assert workable.fetch_detail(job) is False and job["description"] == ""


@pytest.fixture(autouse=True)
def _reset_cooloff():
    workable._blocked_until = 0.0
    yield
    workable._blocked_until = 0.0
