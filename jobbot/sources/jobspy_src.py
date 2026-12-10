"""LinkedIn / Indeed / Google via python-jobspy, plus LinkedIn detail pages."""

from __future__ import annotations

import math
import random
import re
import time
from datetime import date, datetime

from bs4 import BeautifulSoup

from .. import config, dedup, salary
from ..text import html_to_text
from .common import http_get, make_job, to_local_date

SITES = ["linkedin", "indeed", "google"]
_ID_PREFIX = {"li": "linkedin", "in": "indeed", "go": "google"}


class RateLimited(Exception):
    """LinkedIn answered 429; the caller should stop fetching details."""


def keywords_for_slot(slot: str) -> list[str]:
    """"all" → every keyword; "1"/"2"/"3" → every KEYWORD_SLOTS-th keyword from slot-1."""
    slot = str(slot).strip().lower()
    if slot == "all":
        return list(config.KEYWORDS)
    n = int(slot)
    if not 1 <= n <= config.KEYWORD_SLOTS:
        raise ValueError(f"slot must be 'all' or 1..{config.KEYWORD_SLOTS}, got {slot!r}")
    return config.KEYWORDS[n - 1::config.KEYWORD_SLOTS]


def _clean(v):
    """NaN / NaT / pandas NA → None."""
    if v is None:
        return None
    try:
        if v != v:  # noqa: PLR0124 - NaN / NaT are the only values unequal to themselves
            return None
    except (TypeError, ValueError):
        pass
    if isinstance(v, float) and math.isnan(v):
        return None
    return v


def _native_key(raw_id) -> str:
    raw = str(raw_id or "")
    prefix, _, rest = raw.partition("-")
    site = _ID_PREFIX.get(prefix)
    return f"{site}:{rest}" if site and rest else ""


def _posted(v) -> str:
    v = _clean(v)
    if isinstance(v, (date, datetime)):
        return to_local_date(v)
    return to_local_date(v) if v else ""


def row_to_job(row: dict) -> dict:
    """Maps one jobspy row (as a dict) to a job record."""
    r = {k: _clean(v) for k, v in row.items()}
    url_direct = r.get("job_url_direct") or ""
    job = make_job(
        source=r.get("site") or "",
        company=r.get("company") or "",
        title=r.get("title") or "",
        location=r.get("location") or "",
        url=r.get("job_url") or "",
        url_direct=url_direct,
        ats=dedup.detect_ats(url_direct),
        native_key=_native_key(r.get("id")),
        posted_at=_posted(r.get("date_posted")),
        description=r.get("description") or "",
        job_type=r.get("job_type") or "",
        company_num_employees=str(r.get("company_num_employees") or ""),
        company_revenue=str(r.get("company_revenue") or ""),
    )
    if r.get("min_amount") is not None or r.get("max_amount") is not None:
        src = "jd_text" if r.get("salary_source") == "description" else "jobspy"
        job.update(salary.normalize(r.get("min_amount"), r.get("max_amount"),
                                    r.get("interval"), r.get("currency"), src))
    return job


def df_to_jobs(df) -> list[dict]:
    return [row_to_job(rec) for rec in df.to_dict("records")]


def plan_queries(slot: str, today: date | None = None) -> list[dict]:
    """
    The jobspy calls for one boards run, one keyword per call:
      - Indeed (+ Google if JOBSPY_GOOGLE): every keyword in the slot, US.
      - LinkedIn: at most LINKEDIN_MAX_QUERIES, alternating US / Europe. The
        keyword order is rotated by day so every keyword gets both regions
        over a few days.
    """
    keywords = keywords_for_slot(slot)
    board_sites = ["indeed"] + (["google"] if config.JOBSPY_GOOGLE else [])
    plan = [{"kw": kw, "where": "United States", "sites": board_sites,
             "results": config.RESULTS_WANTED, "sleep": config.SLEEP_BETWEEN_QUERIES}
            for kw in keywords]

    if config.LINKEDIN_MAX_QUERIES > 0 and keywords:
        day = (today or date.today()).toordinal()
        shift = day % len(keywords)
        rotated = keywords[shift:] + keywords[:shift]
        regions = ["United States"] + ([config.JOBSPY_EUROPE_LOCATION]
                                       if config.JOBSPY_EUROPE_LOCATION and "europe" in config.TARGET_REGIONS else [])
        for i, kw in enumerate(rotated[:config.LINKEDIN_MAX_QUERIES]):
            plan.append({"kw": kw, "where": regions[(i + day) % len(regions)], "sites": ["linkedin"],
                         "results": config.LINKEDIN_RESULTS_WANTED,
                         "sleep": config.LINKEDIN_SLEEP_BETWEEN_QUERIES})
    return plan


def scrape(slot: str, log, today: date | None = None) -> list[dict]:
    """Runs plan_queries(). Per-query errors are logged and skipped; LinkedIn
    stops after LINKEDIN_STOP_AFTER_ERRORS consecutive failed queries."""
    from jobspy import scrape_jobs  # heavy import; keep out of module load

    plan = plan_queries(slot, today)
    counts = {s: 0 for s in SITES}
    jobs: list[dict] = []
    linkedin_fail_streak = 0
    for i, q in enumerate(plan):
        is_linkedin = q["sites"] == ["linkedin"]
        if is_linkedin and linkedin_fail_streak >= config.LINKEDIN_STOP_AFTER_ERRORS:
            log.error(f"linkedin: skipped '{q['kw']}' ({q['where']}) after "
                      f"{linkedin_fail_streak} consecutive failed queries")
            continue
        if i:
            time.sleep(random.uniform(*q["sleep"]))
        failed = False
        try:
            df = scrape_jobs(
                site_name=q["sites"],
                search_term=q["kw"],
                location=q["where"],
                results_wanted=q["results"],
                hours_old=config.HOURS_OLD,
                job_type="fulltime",
                fetch_description=False,
            )
        except Exception as e:  # noqa: BLE001 - one bad query must not stop the run
            log.error(f"jobspy '{q['kw']}' ({q['where']}): {e}")
            df, failed = None, True
        if df is not None:
            errors = (getattr(df, "attrs", {}).get("errors") or {})
            for site, err in errors.items():
                log.error(f"jobspy {site} '{q['kw']}' ({q['where']}): {err}")
            failed = "linkedin" in errors
            got = df_to_jobs(df)
            for j in got:
                if j["source"] in counts:
                    counts[j["source"]] += 1
            jobs.extend(got)
            print(f"   [{i + 1}/{len(plan)}] {'/'.join(q['sites'])} {q['kw']} ({q['where']}): "
                  f"{len(got)} rows", flush=True)
        if is_linkedin:
            linkedin_fail_streak = linkedin_fail_streak + 1 if failed else 0
    for site, n in counts.items():
        log.source(site, n)
    return jobs


# ── LinkedIn detail pages ────────────────────────────────────────────────────

def _linkedin_id(job: dict) -> str:
    for key in (job.get("job_key"), job.get("native_key")):
        m = re.match(r"linkedin:(\d+)$", str(key or ""))
        if m:
            return m.group(1)
    m = re.search(r"linkedin\.com/jobs/view/(?:[^/?#]*-)?(\d+)", job.get("url") or "")
    return m.group(1) if m else ""


def parse_linkedin_detail(html: str) -> dict:
    """{"description", "job_type", "salary_text"} found on a job-view page ("" if absent)."""
    soup = BeautifulSoup(html, "html.parser")
    out = {"description": "", "job_type": "", "salary_text": ""}
    desc = soup.select_one("div.show-more-less-html__markup")
    if desc:
        out["description"] = html_to_text(desc.decode_contents())
    for h3 in soup.select("h3.description__job-criteria-subheader"):
        if h3.get_text(strip=True).lower() == "employment type":
            span = h3.find_next("span", class_="description__job-criteria-text")
            if span:
                out["job_type"] = span.get_text(strip=True)
            break
    sal = soup.select_one("div.compensation__salary")
    if sal:
        out["salary_text"] = sal.get_text(" ", strip=True)
    return out


def _parse_linkedin_salary(text: str) -> dict:
    """"$120,000.00/yr - $150,000.00/yr" or "$45.00/hr - $60.00/hr" → salary dict or {}."""
    nums = [float(x.replace(",", "")) for x in re.findall(r"\$\s*([\d,]+(?:\.\d+)?)", text)]
    if not nums:
        return {}
    interval = "hourly" if re.search(r"/\s*h|hour", text, re.IGNORECASE) else (
        "monthly" if re.search(r"/\s*mo|month", text, re.IGNORECASE) else "yearly")
    return salary.normalize(min(nums), max(nums), interval, "USD", "jobspy")


def fetch_linkedin_details(job: dict) -> bool:
    """
    Fills description / job_type / salary from the public job page. False on
    redirect, missing page or error; raises RateLimited on HTTP 429.
    """
    jid = _linkedin_id(job)
    if not jid:
        return False
    try:
        r = http_get(f"https://www.linkedin.com/jobs/view/{jid}", allow_redirects=False)
    except Exception as e:  # noqa: BLE001
        print(f"   ⚠️ linkedin detail {jid}: {e}", flush=True)
        return False
    if r.status_code == 429:
        raise RateLimited(jid)
    if r.status_code != 200:
        return False
    d = parse_linkedin_detail(r.text)
    if not d["description"]:
        return False
    job["description"] = d["description"]
    if d["job_type"]:
        job["job_type"] = d["job_type"]
    if d["salary_text"] and job.get("salary_min") is None:
        pay = _parse_linkedin_salary(d["salary_text"])
        if pay:
            job.update(pay)
    return True
