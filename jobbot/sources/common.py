"""Shared helpers for job sources: the job record, polite HTTP, board list."""

from __future__ import annotations

import csv
import threading
import time
from pathlib import Path
from urllib.parse import urlparse

import requests

from .. import config

_session = requests.Session()
_session.headers.update({"User-Agent": config.USER_AGENT})
_last_request: dict[str, float] = {}
_lock = threading.Lock()


def make_job(**fields) -> dict:
    """The job record every source produces, with defaults filled in."""
    job = {
        "source": "", "company": "", "title": "", "location": "",
        "url": "", "url_direct": "", "ats": "", "native_key": "",
        "posted_at": "", "description": "", "job_type": "",
        "company_num_employees": "", "company_revenue": "",
        "salary_min": None, "salary_max": None, "salary_currency": "",
        "salary_interval": "", "salary_source": "",
        "flags": [], "apply_channel": "ats", "match_type": "",
        "is_priority": False, "yc_batch": "", "board": "",
    }
    job.update(fields)
    for k in ("company", "title"):
        job[k] = str(job[k] or "").strip()
    return job


def _throttle(url: str) -> None:
    host = urlparse(url).netloc
    with _lock:
        wait = _last_request.get(host, 0.0) + config.HTTP_MIN_INTERVAL - time.monotonic()
        if wait > 0:
            time.sleep(wait)
        _last_request[host] = time.monotonic()


def http_get(url: str, **kw) -> requests.Response:
    kw.setdefault("timeout", config.HTTP_TIMEOUT)
    _throttle(url)
    return _session.get(url, **kw)


def http_post(url: str, **kw) -> requests.Response:
    kw.setdefault("timeout", config.HTTP_TIMEOUT)
    _throttle(url)
    return _session.post(url, **kw)


BOARD_COLUMNS = ["company", "ats", "slug_or_tenant", "site", "verified_date",
                 "source", "active", "fail_count"]


def load_boards(path: Path = config.ATS_BOARDS_FILE, ats: str | None = None) -> list[dict]:
    """Active rows of ats_boards.csv, optionally for one ATS."""
    with open(path, encoding="utf-8", newline="") as f:
        rows = list(csv.DictReader(f))
    out = []
    for r in rows:
        if (r.get("active") or "").strip().lower() not in ("1", "true", "yes"):
            continue
        if not (r.get("slug_or_tenant") or "").strip():
            continue
        if ats and (r.get("ats") or "").strip().lower() != ats.lower():
            continue
        out.append({k: (v or "").strip() for k, v in r.items()})
    return out
