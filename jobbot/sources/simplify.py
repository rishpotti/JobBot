"""SimplifyJobs New-Grad-Positions: curated new-grad listings from listings.json."""

from __future__ import annotations

import re
from datetime import UTC, datetime

from .. import dedup
from . import common

BRANCHES = ("dev", "main")
URL = "https://raw.githubusercontent.com/SimplifyJobs/New-Grad-Positions/{branch}/.github/scripts/listings.json"
CATEGORIES = frozenset({
    "software", "ai/ml/data", "quant", "software engineering",
    "data science, ai & machine learning",
})
_SPONSORSHIP = {
    "offers sponsorship": "yes",
    "does not offer sponsorship": "no",
    "u.s. citizenship is required": "citizenship_required",
}


def _iso(ts) -> str:
    try:
        return datetime.fromtimestamp(int(ts), tz=UTC).strftime("%Y-%m-%d")
    except (TypeError, ValueError, OverflowError, OSError):
        return ""


def _flags(row: dict) -> list[str]:
    flags = []
    spons = _SPONSORSHIP.get(str(row.get("sponsorship") or "").strip().lower())
    if spons:
        flags.append(f"sponsorship:{spons}")
    for d in row.get("degrees") or []:
        flags.append("degree:" + re.sub(r"[^a-z]", "", str(d).lower()))
    return flags


def parse(rows: list[dict]) -> list[dict]:
    jobs = []
    for r in rows:
        if not (r.get("active") and r.get("is_visible")):
            continue
        if str(r.get("category") or "").strip().lower() not in CATEGORIES:
            continue
        url = (r.get("url") or "").strip()
        title = (r.get("title") or "").strip()
        if not url or not title:
            continue
        key = dedup.ats_key_from_url(url) or f"simplify:{r.get('id')}"
        jobs.append(common.make_job(
            source="simplify", company=r.get("company_name") or "", title=title,
            location=" | ".join(str(x) for x in r.get("locations") or []),
            url=url, ats=dedup.detect_ats(url), native_key=key,
            posted_at=_iso(r.get("date_posted")), flags=_flags(r),
        ))
    return jobs


def fetch(log) -> list[dict]:
    last = None
    for branch in BRANCHES:
        try:
            r = common.http_get(URL.format(branch=branch), timeout=120)
            if r.status_code == 200:
                jobs = parse(r.json())
                log.source("simplify", len(jobs))
                return jobs
            last = f"HTTP {r.status_code}"
        except Exception as e:  # noqa: BLE001
            last = str(e)
    raise RuntimeError(f"simplify listings.json unavailable: {last}")
