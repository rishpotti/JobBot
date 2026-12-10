"""
Workday career sites (CXS JSON API).

ats_boards.csv row: `slug_or_tenant` is `<tenant>.wd<N>` (e.g. `capitalone.wd12`; the tenant is
the part before the first dot), `site` is the career-site name from the public URL
(e.g. `Capital_One`). Only `*.myworkdayjobs.com` hosts are polled (not `myworkdaysite.com`).

The list endpoint is a per-tenant search, so each term in config.WORKDAY_SEARCH_TERMS is paged
(at most config.WORKDAY_MAX_PAGES_PER_TERM pages of 20) and results are deduped by externalPath.
The list has no description or pay; `fetch_detail` reads the posting page for new rows only.
"""

from __future__ import annotations

import re
from datetime import date, timedelta

from .. import config, dedup, salary
from ..text import html_to_text
from .common import RateLimited, http_get, http_post, local_today, make_job, to_local_date

PAGE = 20
_URL_RE = re.compile(
    r"https://([a-z0-9]+\.wd\d+)\.myworkdayjobs\.com/(?:[a-zA-Z]{2}-[a-zA-Z]{2}/)?([^/]+)(/job/.+)$")


def _host(board: dict) -> tuple[str, str]:
    """(full host label like capitalone.wd12, tenant)."""
    host = board["slug_or_tenant"].strip().lower()
    return host, host.split(".")[0]


def _base(board: dict) -> str:
    host, tenant = _host(board)
    return f"https://{host}.myworkdayjobs.com/wday/cxs/{tenant}/{board['site']}"


def parse_posted(text: str, today: date | None = None) -> str:
    """'Posted Today' / 'Posted 3 Days Ago' / 'Posted 30+ Days Ago' -> YYYY-MM-DD ('' if unknown)."""
    today = today or local_today()
    t = (text or "").lower()
    if "today" in t:
        days = 0
    elif "yesterday" in t:
        days = 1
    else:
        m = re.search(r"(\d+)\+?\s*day", t)
        if not m:
            return ""
        days = int(m.group(1))
    return (today - timedelta(days=days)).isoformat()


def public_url(board: dict, external_path: str) -> str:
    host, _ = _host(board)
    return f"https://{host}.myworkdayjobs.com/en-US/{board['site']}{external_path}"


def _to_job(p: dict, board: dict) -> dict | None:
    path = p.get("externalPath") or ""
    if not path or not p.get("title"):
        return None
    url = public_url(board, path)
    return make_job(
        source="workday", ats="workday", board=board["slug_or_tenant"],
        company=board.get("company") or _host(board)[1],
        title=p["title"], location=(p.get("locationsText") or "").strip(),
        url=url, native_key=dedup.ats_key_from_url(url) or f"workday:{_host(board)[1]}:{path}",
        posted_at=parse_posted(p.get("postedOn") or ""),
    )


def fetch(board: dict) -> list[dict]:
    url = f"{_base(board)}/jobs"
    seen: set[str] = set()
    jobs: list[dict] = []
    for term in config.WORKDAY_SEARCH_TERMS:
        for page in range(config.WORKDAY_MAX_PAGES_PER_TERM):
            body = {"appliedFacets": {}, "limit": PAGE, "offset": page * PAGE, "searchText": term}
            r = http_post(url, json=body)
            if r.status_code == 429:
                raise RateLimited(f"workday {board['slug_or_tenant']}")
            r.raise_for_status()
            postings = r.json().get("jobPostings") or []
            for p in postings:
                if p.get("externalPath") in seen:
                    continue
                seen.add(p.get("externalPath"))
                job = _to_job(p, board)
                if job:
                    jobs.append(job)
            if len(postings) < PAGE:
                break
    return jobs


def fetch_detail(job: dict) -> bool:
    """Fills description, job_type, posted_at, salary, location from the posting. True if read."""
    url = job.get("url") or ""
    m = _URL_RE.match(url)
    if not m:
        return False
    host, site, path = m.groups()
    api = f"https://{host}.myworkdayjobs.com/wday/cxs/{host.split('.')[0]}/{site}{path}"
    try:
        r = http_get(api)
        if r.status_code == 429:
            raise RateLimited(f"workday {host}")
        if r.status_code != 200:
            return False
        info = r.json().get("jobPostingInfo") or {}
    except RateLimited:
        raise
    except Exception as e:  # noqa: BLE001 - detail problems must not stop the run
        print(f"   workday detail {job.get('native_key')}: {e}", flush=True)
        return False
    desc = html_to_text(info.get("jobDescription") or "")
    if desc:
        job["description"] = desc
    if info.get("timeType"):
        job["job_type"] = info["timeType"]
    if not job.get("posted_at") and info.get("startDate"):
        job["posted_at"] = to_local_date(info["startDate"])
    if info.get("location") and not job.get("location"):
        job["location"] = info["location"]
    if desc and not salary.has_salary(job):
        pay = salary.from_text(desc)
        if pay.get("salary_min") is not None:
            job.update(pay)
    return True
