"""Shared helpers for job sources: the job record, polite HTTP, board list."""

from __future__ import annotations

import csv
import re
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import UTC, date, datetime
from pathlib import Path
from urllib.parse import urlparse
from zoneinfo import ZoneInfo

import requests

from .. import config

_session = requests.Session()
_session.headers.update({"User-Agent": config.USER_AGENT})
_last_request: dict[str, float] = {}
_lock = threading.Lock()


def _tz() -> ZoneInfo:
    return ZoneInfo(config.LOCAL_TZ)


def local_today(now: datetime | None = None) -> date:
    """Today's date in config.LOCAL_TZ (`now` is for tests; naive means UTC)."""
    now = now or datetime.now(UTC)
    if now.tzinfo is None:
        now = now.replace(tzinfo=UTC)
    return now.astimezone(_tz()).date()


_PLAIN_DATE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


def to_local_date(value) -> str:
    """
    Epoch seconds/ms, aware ISO string or datetime -> YYYY-MM-DD in config.LOCAL_TZ.
    Plain dates, plain date strings and naive datetimes/strings keep their own date.
    Returns "" when unparseable or empty.
    """
    if value is None or value == "" or isinstance(value, bool):
        return ""
    try:
        if isinstance(value, datetime):
            dt = value
        elif isinstance(value, date):
            return value.isoformat()
        elif isinstance(value, (int, float)) or (isinstance(value, str) and value.strip().isdigit()):
            n = float(value)
            if n > 1e11:  # milliseconds
                n /= 1000
            dt = datetime.fromtimestamp(n, tz=UTC)
        else:
            s = str(value).strip()
            if _PLAIN_DATE.match(s):
                return s
            dt = datetime.fromisoformat(s.replace("Z", "+00:00").replace("z", "+00:00"))
    except (ValueError, OverflowError, OSError):
        s = str(value).strip()
        return s[:10] if _PLAIN_DATE.match(s[:10]) else ""
    if dt.tzinfo is None:
        return dt.strftime("%Y-%m-%d")
    return dt.astimezone(_tz()).strftime("%Y-%m-%d")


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


MAX_IN_FLIGHT_PER_HOST = 2
_next_slot: dict[str, float] = {}
_host_sems: dict[str, threading.BoundedSemaphore] = {}


class RateLimited(Exception):
    """A source asked us to back off (HTTP 429 or similar); the caller stops using it."""


def _host_sem(host: str) -> threading.BoundedSemaphore:
    with _lock:
        sem = _host_sems.get(host)
        if sem is None:
            sem = _host_sems[host] = threading.BoundedSemaphore(MAX_IN_FLIGHT_PER_HOST)
        return sem


def _throttle(url: str) -> None:
    """Reserves the next request slot for the host (thread-safe), then sleeps outside the lock."""
    host = urlparse(url).netloc
    with _lock:
        now = time.monotonic()
        slot = max(now, _next_slot.get(host, 0.0))
        _next_slot[host] = slot + config.HOST_MIN_INTERVAL.get(host, config.HTTP_MIN_INTERVAL)
    wait = slot - time.monotonic()
    if wait > 0:
        time.sleep(wait)


def _request(method: str, url: str, **kw) -> requests.Response:
    kw.setdefault("timeout", config.HTTP_TIMEOUT)
    with _host_sem(urlparse(url).netloc):
        _throttle(url)
        return _session.request(method, url, **kw)


def http_get(url: str, **kw) -> requests.Response:
    return _request("GET", url, **kw)


def http_post(url: str, **kw) -> requests.Response:
    return _request("POST", url, **kw)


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


def fetch_boards(boards: list[dict], modules: dict, log, max_workers: int = 8) -> list[dict]:
    """
    Polls every board with modules[board["ats"]].fetch(board) concurrently. Per-host
    politeness (min interval, max 2 in flight) is enforced inside http_get/http_post.
    A failing board is logged with log.error and skipped. Returns all rows.
    """
    runnable = [b for b in boards if str(b.get("ats", "")).lower() in modules]
    results: dict[int, list[dict]] = {}
    counts: dict[str, int] = {}

    def label(b: dict) -> str:
        return f"{b.get('ats')}/{b.get('slug_or_tenant')}"

    if runnable:
        with ThreadPoolExecutor(max_workers=max(1, max_workers)) as ex:
            futures = {ex.submit(modules[b["ats"].lower()].fetch, b): i for i, b in enumerate(runnable)}
            for fut in as_completed(futures):
                i = futures[fut]
                b = runnable[i]
                try:
                    rows = fut.result()
                except Exception as e:  # noqa: BLE001 - one bad board must not stop the rest
                    log.error(f"{label(b)}: {e}")
                    continue
                results[i] = rows
                key = b["ats"].lower()
                counts[key] = counts.get(key, 0) + len(rows)
    for ats in dict.fromkeys(b["ats"].lower() for b in runnable):
        log.source(ats, counts.get(ats, 0))
    return [row for i in sorted(results) for row in results[i]]
