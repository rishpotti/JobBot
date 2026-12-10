"""Greenhouse public job-board API."""

from __future__ import annotations

import re

from .. import salary
from ..text import html_to_text
from .common import RateLimited, http_get, make_job, to_local_date

API = "https://boards-api.greenhouse.io/v1/boards"


def _date(*values) -> str:
    for v in values:
        if v:
            return to_local_date(v)
    return ""


def fetch(board: dict) -> list[dict]:
    slug = board["slug_or_tenant"]
    # Light list (no content): descriptions and pay come from fetch_detail for new rows only.
    r = http_get(f"{API}/{slug}/jobs")
    if r.status_code == 429:
        raise RateLimited(f"greenhouse {slug}")
    r.raise_for_status()
    jobs = []
    for p in r.json().get("jobs", []):
        jid = p.get("id")
        if jid is None or not p.get("title"):
            continue
        jobs.append(make_job(
            source="greenhouse", ats="greenhouse", board=slug,
            company=board.get("company") or p.get("company_name") or slug,
            title=p["title"],
            location=((p.get("location") or {}).get("name") or "").strip(),
            url=p.get("absolute_url") or f"https://boards.greenhouse.io/{slug}/jobs/{jid}",
            native_key=f"greenhouse:{jid}",
            posted_at=_date(p.get("first_published"), p.get("updated_at")),
        ))
    return jobs


def parse_pay(detail: dict) -> dict:
    """Salary dict (see salary.normalize) from a job detail's pay_input_ranges, or {}."""
    ranges = [r for r in detail.get("pay_input_ranges") or []
              if r.get("min_cents") is not None or r.get("max_cents") is not None]
    if not ranges:
        return {}
    usd = [r for r in ranges if (r.get("currency_type") or "USD").upper() == "USD"]
    group = usd or [r for r in ranges
                    if r.get("currency_type") == ranges[0].get("currency_type")]
    currency = (group[0].get("currency_type") or "USD").upper()
    mins = [r["min_cents"] / 100 for r in group if r.get("min_cents") is not None]
    maxs = [r["max_cents"] / 100 for r in group if r.get("max_cents") is not None]
    title = " ".join(str(r.get("title") or "") for r in group)
    interval = "hourly" if re.search(r"hour", title, re.IGNORECASE) else "yearly"
    return salary.normalize(min(mins) if mins else None, max(maxs) if maxs else None,
                            interval, currency, "greenhouse")


def fetch_detail(job: dict) -> bool:
    """
    Fills description and salary_* from /jobs/<id>?pay_transparency=true (content and pay in
    one call). Returns True if the detail was read. Never raises except RateLimited.
    """
    jid = str(job.get("native_key", "")).split(":", 1)[-1]
    if not job.get("board") or not jid.isdigit():
        return False
    try:
        r = http_get(f"{API}/{job['board']}/jobs/{jid}", params={"pay_transparency": "true"})
        if r.status_code == 429:
            raise RateLimited(f"greenhouse {job['board']}")
        if r.status_code != 200:
            return False
        d = r.json()
        pay = parse_pay(d)
    except RateLimited:
        raise
    except Exception as e:  # noqa: BLE001 - network/JSON problems must not stop the run
        print(f"   greenhouse detail {job.get('board')}/{jid}: {e}", flush=True)
        return False
    desc = html_to_text(d.get("content") or "")
    if desc:
        job["description"] = desc
    if not job.get("posted_at"):
        job["posted_at"] = _date(d.get("first_published"), d.get("updated_at"))
    if pay and pay.get("salary_min") is not None:
        job.update(pay)
    return True


def enrich_pay(job: dict) -> None:
    """Deprecated alias kept until the pipeline switches to fetch_detail."""
    fetch_detail(job)
