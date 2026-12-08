"""Lever public postings API."""

from __future__ import annotations

from datetime import UTC, datetime

from .. import salary
from ..text import html_to_text
from .common import RateLimited, http_get, make_job

API = "https://api.lever.co/v0/postings"


def _description(p: dict) -> str:
    parts = [p.get("descriptionPlain") or html_to_text(p.get("description") or "")]
    for item in p.get("lists") or []:
        parts.append(item.get("text") or "")
        parts.append(html_to_text(item.get("content") or ""))
    parts.append(p.get("additionalPlain") or html_to_text(p.get("additional") or ""))
    return "\n".join(x.strip() for x in parts if x and x.strip())


def _posted(ms) -> str:
    try:
        return datetime.fromtimestamp(int(ms) / 1000, tz=UTC).strftime("%Y-%m-%d")
    except (TypeError, ValueError, OverflowError, OSError):
        return ""


def _to_job(p: dict, board: dict) -> dict | None:
    cats = p.get("categories") or {}
    pid = p.get("id")
    if not pid or not p.get("text"):
        return None
    locs = [x for x in (cats.get("allLocations") or []) if x]
    job = make_job(
        source="lever", ats="lever", board=board["slug_or_tenant"],
        company=board.get("company") or board["slug_or_tenant"],
        title=p["text"],
        location=" | ".join(locs) or cats.get("location") or "",
        url=p.get("hostedUrl") or f"https://jobs.lever.co/{board['slug_or_tenant']}/{pid}",
        native_key=f"lever:{pid}",
        posted_at=_posted(p.get("createdAt")),
        description=_description(p),
        job_type=cats.get("commitment") or "",
    )
    sr = p.get("salaryRange")
    if sr and (sr.get("min") is not None or sr.get("max") is not None):
        job.update(salary.normalize(sr.get("min"), sr.get("max"), sr.get("interval"),
                                    sr.get("currency"), "lever"))
    return job


def fetch(board: dict) -> list[dict]:
    r = http_get(f"{API}/{board['slug_or_tenant']}", params={"mode": "json"})
    r.raise_for_status()
    data = r.json()
    if not isinstance(data, list):
        return []
    return [j for j in (_to_job(p, board) for p in data) if j]


def fetch_detail(job: dict) -> bool:
    """Fills description and pay from /postings/<company>/<uuid>. True if the detail was read."""
    pid = str(job.get("native_key", "")).split(":", 1)[-1]
    company = job.get("board")
    if not company or not pid:
        return False
    host = "api.eu.lever.co" if "eu.lever.co" in (job.get("url") or "") else "api.lever.co"
    try:
        r = http_get(f"https://{host}/v0/postings/{company}/{pid}")
        if r.status_code == 429:
            raise RateLimited(f"lever {company}")
        if r.status_code != 200:
            return False
        p = r.json()
    except RateLimited:
        raise
    except Exception as e:  # noqa: BLE001 - detail problems must not stop the run
        print(f"   lever detail {company}/{pid}: {e}", flush=True)
        return False
    if not isinstance(p, dict):
        return False
    desc = _description(p)
    if desc:
        job["description"] = desc
    if not job.get("posted_at"):
        job["posted_at"] = _posted(p.get("createdAt"))
    commitment = (p.get("categories") or {}).get("commitment")
    if commitment and not job.get("job_type"):
        job["job_type"] = commitment
    sr = p.get("salaryRange")
    if sr and (sr.get("min") is not None or sr.get("max") is not None):
        job.update(salary.normalize(sr.get("min"), sr.get("max"), sr.get("interval"),
                                    sr.get("currency"), "lever"))
    return True
