"""
SmartRecruiters public postings API.

ats_boards.csv row: `slug_or_tenant` is the company identifier from
`jobs.smartrecruiters.com/<company>/...` (case-sensitive, e.g. `WesternDigital`).
The list lacks the description; `fetch_detail` fills it (and pay, when the company
publishes it) for new rows only.
"""

from __future__ import annotations

from .. import dedup, salary
from ..countries import country_name
from ..text import html_to_text
from .common import RateLimited, http_get, make_job, to_local_date

API = "https://api.smartrecruiters.com/v1/companies"
PAGE = 100
MAX_PAGES = 10      # 1000 postings per company; bigger boards are truncated


def _location(loc: dict) -> str:
    loc = loc or {}
    parts = [loc.get("city"), loc.get("region"), country_name(loc.get("country") or "")]
    text = ", ".join(p for p in parts if p)
    if loc.get("remote"):
        text = f"Remote, {text}" if text else "Remote"
    return text


def _to_job(p: dict, board: dict) -> dict | None:
    pid = p.get("id")
    if not pid or not p.get("name"):
        return None
    company_id = board["slug_or_tenant"]
    url = f"https://jobs.smartrecruiters.com/{company_id}/{pid}"
    return make_job(
        source="smartrecruiters", ats="smartrecruiters", board=company_id,
        company=board.get("company") or (p.get("company") or {}).get("name") or company_id,
        title=p["name"], location=_location(p.get("location")),
        url=url, native_key=dedup.ats_key_from_url(url) or f"smartrecruiters:{pid}",
        posted_at=to_local_date(p.get("releasedDate")),
        job_type=((p.get("typeOfEmployment") or {}).get("label") or ""),
    )


def fetch(board: dict) -> list[dict]:
    company = board["slug_or_tenant"]
    jobs: list[dict] = []
    for page in range(MAX_PAGES):
        r = http_get(f"{API}/{company}/postings", params={"limit": PAGE, "offset": page * PAGE})
        if r.status_code == 429:
            raise RateLimited(f"smartrecruiters {company}")
        r.raise_for_status()
        data = r.json()
        content = data.get("content") or []
        for p in content:
            job = _to_job(p, board)
            if job:
                jobs.append(job)
        total = data.get("totalFound") or 0
        if not content or (page + 1) * PAGE >= total:
            break
    return jobs


def fetch_detail(job: dict) -> bool:
    """Fills description, pay (when published), job_type. True if the detail was read."""
    pid = str(job.get("native_key", "")).split(":", 1)[-1]
    company = job.get("board")
    if not company or not pid.isdigit():
        return False
    try:
        r = http_get(f"{API}/{company}/postings/{pid}")
        if r.status_code == 429:
            raise RateLimited(f"smartrecruiters {company}")
        if r.status_code != 200:
            return False
        d = r.json()
    except RateLimited:
        raise
    except Exception as e:  # noqa: BLE001 - detail problems must not stop the run
        print(f"   smartrecruiters detail {company}/{pid}: {e}", flush=True)
        return False
    sections = (d.get("jobAd") or {}).get("sections") or {}
    parts = []
    for sec in sections.values():
        if isinstance(sec, dict):
            if sec.get("title"):
                parts.append(str(sec["title"]).strip())
            parts.append(html_to_text(sec.get("text") or ""))
    desc = "\n".join(x for x in parts if x)
    if desc:
        job["description"] = desc
    label = (d.get("typeOfEmployment") or {}).get("label")
    if label:
        job["job_type"] = label
    comp = d.get("compensation") or {}
    if not salary.has_salary(job) and (comp.get("min") is not None or comp.get("max") is not None):
        job.update(salary.normalize(comp.get("min"), comp.get("max"), comp.get("period"),
                                    comp.get("currency"), "smartrecruiters"))
    if not job.get("posted_at") and d.get("releasedDate"):
        job["posted_at"] = to_local_date(d["releasedDate"])
    return True
