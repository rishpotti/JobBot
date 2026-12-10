"""
Workable public job-board API (apply.workable.com).

ats_boards.csv row: `slug_or_tenant` is the account slug from `apply.workable.com/<slug>/`.
The list (v3, paged by `token`) lacks descriptions; `fetch_detail` reads the v2 job record
(description, requirements, benefits, and pay when the company publishes it) for new rows only.
"""

from __future__ import annotations

import time

from .. import dedup, salary
from ..text import html_to_text
from .common import RateLimited, http_get, http_post, make_job

LIST_API = "https://apply.workable.com/api/v3/accounts/{slug}/jobs"
DETAIL_API = "https://apply.workable.com/api/v2/accounts/{slug}/jobs/{code}"
MAX_PAGES = 20
_TYPES = {"full": "Full-time", "part": "Part-time", "contract": "Contract", "temporary": "Temporary",
          "internship": "Internship", "other": "Other"}
_BODY = {"query": "", "location": [], "department": [], "worktype": [], "remote": []}


def _location(p: dict) -> str:
    loc = p.get("location") or {}
    text = ", ".join(x for x in (loc.get("city"), loc.get("region"), loc.get("country")) if x)
    if p.get("remote") or p.get("workplace") == "remote":
        text = f"Remote, {text}" if text else "Remote"
    return text


def _to_job(p: dict, board: dict) -> dict | None:
    code, title = p.get("shortcode"), p.get("title")
    if not code or not title:
        return None
    slug = board["slug_or_tenant"]
    url = f"https://apply.workable.com/{slug}/j/{code}/"
    return make_job(
        source="workable", ats="workable", board=slug,
        company=board.get("company") or slug, title=title, location=_location(p),
        url=url, native_key=dedup.ats_key_from_url(url) or f"workable:{slug.lower()}:{code}",
        posted_at=str(p.get("published") or "")[:10],  # midnight-Z date, not an instant
        job_type=_TYPES.get(str(p.get("type") or "").lower(), ""),
    )


_blocked_until = 0.0
BLOCK_COOLOFF_S = 600       # after a 429 Workable blocks the IP for a while; stop hammering it


def fetch(board: dict) -> list[dict]:
    global _blocked_until
    slug = board["slug_or_tenant"]
    if time.monotonic() < _blocked_until:
        raise RateLimited(f"workable {slug} (cooling off after a 429)")
    jobs: list[dict] = []
    token = None
    for _ in range(MAX_PAGES):
        body = dict(_BODY, token=token) if token else dict(_BODY)
        r = http_post(LIST_API.format(slug=slug), json=body)
        if r.status_code == 429:
            _blocked_until = time.monotonic() + BLOCK_COOLOFF_S
            raise RateLimited(f"workable {slug}")
        r.raise_for_status()
        data = r.json()
        for p in data.get("results") or []:
            job = _to_job(p, board)
            if job:
                jobs.append(job)
        token = data.get("nextPage")
        if not token or not data.get("results"):
            break
    return jobs


def fetch_detail(job: dict) -> bool:
    """Fills description, pay (when published) and posted_at. True if the detail was read."""
    code = str(job.get("native_key", "")).rsplit(":", 1)[-1]
    slug = job.get("board")
    if not slug or not code:
        return False
    try:
        r = http_get(DETAIL_API.format(slug=slug, code=code))
        if r.status_code == 429:
            raise RateLimited(f"workable {slug}")
        if r.status_code != 200:
            return False
        d = r.json()
    except RateLimited:
        raise
    except Exception as e:  # noqa: BLE001 - detail problems must not stop the run
        print(f"   workable detail {slug}/{code}: {e}", flush=True)
        return False
    parts = [html_to_text(d.get(k) or "") for k in ("description", "requirements", "benefits")]
    desc = "\n".join(x for x in parts if x)
    if desc:
        job["description"] = desc
    if not job.get("posted_at"):
        job["posted_at"] = str(d.get("published") or "")[:10]
    if not salary.has_salary(job) and (d.get("salary_from") or d.get("salary_to")):
        freq = {"year": "yearly", "month": "monthly", "hour": "hourly"}.get(
            str(d.get("salary_frequency") or "").lower(), d.get("salary_frequency"))
        job.update(salary.normalize(d.get("salary_from"), d.get("salary_to"), freq,
                                    d.get("salary_currency_iso_code"), "workable"))
    return True
