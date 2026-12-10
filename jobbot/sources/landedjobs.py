"""landed.jobs new-grad-and-entry-level-tech-jobs: machine-readable jobs.json."""

from __future__ import annotations

import re

from .. import dedup
from . import common

URLS = tuple(
    f"https://raw.githubusercontent.com/landedjobs/new-grad-and-entry-level-tech-jobs/{b}/jobs.json"
    for b in ("main", "master")
)
KEEP_LEVELS = ("entry", "")


def _clean_location(text: str) -> str:
    return re.sub(r"^[^\w(]+", "", text or "").strip()


def parse(rows: list[dict]) -> list[dict]:
    jobs = []
    for r in rows:
        if str(r.get("level") or "").lower() not in KEEP_LEVELS:
            continue
        url = (r.get("applyUrl") or "").strip()
        title = (r.get("role") or "").strip()
        if not url or not title:
            continue
        uid = str(r.get("dedupeKey") or "").split(":", 1)[-1]
        jobs.append(common.make_job(
            source="landedjobs", company=r.get("company") or "", title=title,
            location=_clean_location(r.get("location") or ""),
            url=dedup.canonical_url(url), ats=dedup.detect_ats(url),
            native_key=dedup.ats_key_from_url(url) or (f"landed:{uid}" if uid else ""),
            posted_at=common.to_local_date(r.get("posted")),
        ))
    return jobs


def fetch(log) -> list[dict]:
    for url in URLS:
        r = common.http_get(url, timeout=60)
        if r.status_code == 200:
            jobs = parse(r.json())
            log.source("landedjobs", len(jobs))
            return jobs
    raise RuntimeError("landedjobs jobs.json unavailable")
