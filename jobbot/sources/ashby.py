"""Ashby public job-board API."""

from __future__ import annotations

from .. import salary
from .common import http_get, make_job

API = "https://api.ashbyhq.com/posting-api/job-board"


def _loc(name: str, address: dict | None) -> str:
    """"City, Region, Country" from a postalAddress when present, else the plain name."""
    pa = ((address or {}).get("postalAddress")) or {}
    parts = [pa.get("addressLocality"), pa.get("addressRegion"), pa.get("addressCountry")]
    parts = [p for p in parts if p]
    return ", ".join(parts) if parts else (name or "")


def _location(p: dict) -> str:
    segs = [_loc(p.get("location") or "", p.get("address"))]
    segs += [_loc(s.get("location") or "", s.get("address"))
             for s in p.get("secondaryLocations") or []]
    seen, out = set(), []
    for s in segs:
        if s and s not in seen:
            seen.add(s)
            out.append(s)
    return " | ".join(out)


def parse_comp(comp: dict | None) -> dict:
    """Salary dict (see salary.normalize) from Ashby compensation, or {}."""
    if not comp:
        return {}
    found = []
    for tier in comp.get("compensationTiers") or []:
        found += [c for c in tier.get("components") or []]
    found = [c for c in found if c.get("compensationType") == "Salary"
             and (c.get("minValue") is not None or c.get("maxValue") is not None)]
    if not found:
        found = [c for c in comp.get("summaryComponents") or []
                 if c.get("compensationType") == "Salary"
                 and (c.get("minValue") is not None or c.get("maxValue") is not None)]
    if not found:
        return {}
    usd = [c for c in found if (c.get("currencyCode") or "USD").upper() == "USD"]
    group = usd or [c for c in found if c.get("currencyCode") == found[0].get("currencyCode")]
    mins = [c["minValue"] for c in group if c.get("minValue") is not None]
    maxs = [c["maxValue"] for c in group if c.get("maxValue") is not None]
    return salary.normalize(min(mins) if mins else None, max(maxs) if maxs else None,
                            group[0].get("interval"), group[0].get("currencyCode"), "ashby")


def _to_job(p: dict, board: dict) -> dict | None:
    if p.get("isListed") is False or not p.get("id") or not p.get("title"):
        return None
    slug = board["slug_or_tenant"]
    job = make_job(
        source="ashby", ats="ashby", board=slug,
        company=board.get("company") or slug,
        title=p["title"],
        location=_location(p),
        url=p.get("jobUrl") or f"https://jobs.ashbyhq.com/{slug}/{p['id']}",
        native_key=f"ashby:{p['id']}",
        posted_at=str(p.get("publishedAt") or "")[:10],
        description=p.get("descriptionPlain") or "",
        job_type=p.get("employmentType") or "",
    )
    pay = parse_comp(p.get("compensation"))
    if pay and pay.get("salary_min") is not None:
        job.update(pay)
    return job


def fetch(board: dict) -> list[dict]:
    r = http_get(f"{API}/{board['slug_or_tenant']}", params={"includeCompensation": "true"})
    r.raise_for_status()
    return [j for j in (_to_job(p, board) for p in r.json().get("jobs", [])) if j]
