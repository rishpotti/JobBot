"""
Y Combinator: the hiring-company list (yc-oss) and Work at a Startup job pages.

`refresh_companies()` rebuilds data/yc_companies.csv (weekly). `fetch_waas_jobs()` reads the public
`/companies/<slug>/jobs` pages (allowed by ycombinator.com/robots.txt: only `/companies?*`,
`/library?*` and `/verify/*` are disallowed) of YC companies that have no active ATS board.
The page embeds its data as JSON in a `data-page` attribute; no login is involved.
"""

from __future__ import annotations

import csv
import html
import json
import re
from datetime import date, timedelta
from pathlib import Path

from .. import config, salary
from .common import http_get, local_today, make_job

HIRING_URL = "https://yc-oss.github.io/api/companies/hiring.json"
SITE = "https://www.ycombinator.com"
YC_FILE = config.DATA_DIR / "yc_companies.csv"
YC_COLUMNS = ["name", "slug", "website", "batch", "team_size", "stage", "industry", "tags", "regions", "url"]

# Regions (yc-oss vocabulary) that make a company worth watching: US / North America / Europe.
TARGET_REGIONS = frozenset({
    "United States of America", "America / Canada", "Canada", "Europe", "United Kingdom", "France", "Germany",
    "Sweden", "Spain", "Norway", "Netherlands", "Ireland", "Switzerland", "Denmark", "Finland", "Italy",
    "Poland", "Portugal", "Belgium", "Austria", "Estonia", "Lithuania",
})
_REMOTE_REGIONS = frozenset({"Remote", "Partly Remote", "Fully Remote"})
_US_REGIONS = frozenset({"United States of America", "America / Canada"})


def region_ok(regions: list[str]) -> bool:
    """In a target region, or remote with no stated geography (so not India-only etc.)."""
    rs = set(regions or [])
    if rs & TARGET_REGIONS:
        return True
    return bool(rs & _REMOTE_REGIONS) and rs <= (_REMOTE_REGIONS | {"Unspecified"})


def is_us_region(regions: list[str]) -> bool:
    return bool(set(regions or []) & _US_REGIONS)


def parse_companies(data: list[dict]) -> list[dict]:
    rows = []
    for c in data:
        if (c.get("status") or "") != "Active" or not c.get("name") or not c.get("slug"):
            continue
        if not region_ok(c.get("regions") or []):
            continue
        rows.append({
            "name": c["name"].strip(), "slug": c["slug"], "website": (c.get("website") or "").strip(),
            "batch": c.get("batch") or "", "team_size": c.get("team_size") or "",
            "stage": c.get("stage") or "", "industry": c.get("industry") or "",
            "tags": ";".join(c.get("tags") or []), "regions": ";".join(c.get("regions") or []),
            "url": c.get("url") or f"{SITE}/companies/{c['slug']}",
        })
    return sorted(rows, key=lambda r: r["name"].lower())


def refresh_companies(path: Path = YC_FILE) -> dict:
    """Downloads the hiring list and rewrites yc_companies.csv. Returns counts."""
    r = http_get(HIRING_URL, timeout=120)
    r.raise_for_status()
    data = r.json()
    rows = parse_companies(data)
    with open(path, "w", encoding="utf-8", newline="") as f:
        w = csv.DictWriter(f, fieldnames=YC_COLUMNS, lineterminator="\n")
        w.writeheader()
        w.writerows(rows)
    us = sum(1 for x in rows if is_us_region(x["regions"].split(";")))
    counts = {"hiring_total": len(data), "kept": len(rows), "us_region": us}
    print(f"yc: {counts}", flush=True)
    return counts


def load_companies(path: Path = YC_FILE) -> list[dict]:
    from ..companies import load_yc_companies
    return load_yc_companies(path)


# ── Work at a Startup ────────────────────────────────────────────────────────

_DATA_PAGE = re.compile(r'data-page="([^"]+)"')
_CURRENCY = {"$": "USD", "£": "GBP", "€": "EUR"}
_AMOUNT = re.compile(r"([$£€])?\s*(\d[\d,]*(?:\.\d+)?)\s*([kK])?")
_AGE = re.compile(r"(\d+|an?|about)\s*(?:\s)(minute|hour|day|week|month|year)s?", re.IGNORECASE)
_AGE_DAYS = {"minute": 0, "hour": 0, "day": 1, "week": 7, "month": 30, "year": 365}


def parse_salary_range(text: str) -> dict:
    """'£80K - £150K GBP' / '$120K - $180K' -> salary dict (yearly), or empty."""
    text = text or ""
    nums = []
    symbol = ""
    for m in _AMOUNT.finditer(text):
        v = float(m.group(2).replace(",", ""))
        if m.group(3):
            v *= 1000
        if v >= 1000:
            nums.append(v)
            symbol = symbol or (m.group(1) or "")
    if not nums:
        return salary.empty()
    code = re.search(r"\b(USD|GBP|EUR|CAD|CHF|SEK|NOK|DKK)\b", text)
    currency = code.group(1) if code else _CURRENCY.get(symbol, "USD")
    return salary.normalize(min(nums), max(nums), "yearly", currency, "yc")


def parse_age(text: str, today: date | None = None) -> str:
    """'3 days', 'about 1 year', 'about 2 months' -> ISO date ('' when unknown)."""
    m = _AGE.search(text or "")
    if not m:
        return ""
    n = 1 if m.group(1).lower() in ("a", "an", "about") else int(m.group(1))
    if m.group(1).lower() == "about":
        m2 = re.search(r"about\s+(\d+)", text, re.IGNORECASE)
        n = int(m2.group(1)) if m2 else 1
    today = today or local_today()
    return (today - timedelta(days=n * _AGE_DAYS[m.group(2).lower()])).isoformat()


def _experience_text(min_exp: str) -> str:
    s = (min_exp or "").strip()
    if not s:
        return ""
    if s.lower().startswith("any"):
        return "New grads welcome."
    return f"Minimum experience: {s} of experience." if "year" not in s.lower() else f"Minimum experience: {s}."


def _sponsorship(visa: str) -> str:
    v = (visa or "").lower()
    if not v:
        return ""
    if "will sponsor" in v:
        return "sponsorship:yes"
    if "citizen" in v or "not sponsor" in v or "won't" in v:
        return "sponsorship:no"
    return ""


def parse_jobs_page(page_html: str, company: dict, today: date | None = None) -> list[dict]:
    """Job rows from a /companies/<slug>/jobs page; [] when the page has no embedded data."""
    m = _DATA_PAGE.search(page_html or "")
    if not m:
        return []
    try:
        props = json.loads(html.unescape(m.group(1)))["props"]
    except (ValueError, KeyError, TypeError):
        return []
    team = (props.get("company") or {}).get("team_size") or company.get("team_size")
    rows = []
    for p in props.get("jobPostings") or []:
        if not p.get("id") or not p.get("title") or p.get("isIncomplete"):
            continue
        url = SITE + p["url"] if str(p.get("url", "")).startswith("/") else (p.get("url") or "")
        flags = [f"yc_team:{team}"] if team else []
        spons = _sponsorship(p.get("visa") or "")
        if spons:
            flags.append(spons)
        desc = " ".join(x for x in (
            _experience_text(p.get("minExperience") or ""),
            f"Role: {p['prettyRole']}." if p.get("prettyRole") else "",
            ("Skills: " + ", ".join(p["skills"]) + ".") if p.get("skills") else "",
            f"Visa: {p['visa']}." if p.get("visa") else "",
            f"Equity: {p['equityRange']}." if p.get("equityRange") else "",
        ) if x)
        job = make_job(
            source="yc", company=p.get("companyName") or company["name"], title=p["title"],
            location=p.get("location") or "", url=url, ats="", native_key=f"yc:{p['id']}",
            posted_at=parse_age(p.get("createdAt") or "", today), description=desc,
            job_type=p.get("type") or "", flags=flags, apply_channel="waas", match_type="yc",
            yc_batch=company.get("batch") or "", board=company.get("slug") or "",
        )
        job.update(parse_salary_range(p.get("salaryRange") or ""))
        rows.append(job)
    return rows


def companies_without_board(companies: list[dict], boards_rows: list[dict]) -> list[dict]:
    """YC companies with no active ATS board (matched on normalized company name)."""
    from ..companies import normalize_company
    have = {normalize_company(b["company"]) for b in boards_rows if b.get("active") == "1"}
    return [c for c in companies if normalize_company(c["name"]) not in have]


def fetch_waas_jobs(log, companies: list[dict] | None = None, max_companies: int | None = None) -> list[dict]:
    """
    WaaS job rows for YC companies without an active ATS board (default: all in yc_companies.csv).
    One page per company, so a full pass costs about one second per company.
    """
    if companies is None:
        from .. import boards
        companies = companies_without_board(load_companies(), boards.load_all())
    if max_companies is not None:
        companies = companies[:max_companies]
    jobs: list[dict] = []
    for c in companies:
        try:
            r = http_get(f"{SITE}/companies/{c['slug']}/jobs")
            if r.status_code != 200:
                continue
            jobs.extend(parse_jobs_page(r.text, c))
        except Exception as e:  # noqa: BLE001 - one company page must not stop the pass
            log.error(f"yc {c.get('slug')}: {e}")
    log.source("yc", len(jobs))
    return jobs
