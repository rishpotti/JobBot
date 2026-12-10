"""speedyapply 2027-SWE-College-Jobs: new-grad tables (USA and international)."""

from __future__ import annotations

import re
from datetime import date, timedelta

from .. import config, dedup, salary
from . import common

BASE = "https://raw.githubusercontent.com/speedyapply/2027-SWE-College-Jobs/{branch}/{name}"
BRANCHES = ("main", "master")
FILES = ("NEW_GRAD_USA.md", "NEW_GRAD_INTL.md")  # the INTL list is skipped unless "europe" is in config.TARGET_REGIONS

_AGE_RE = re.compile(r"^\s*(\d+)\s*(mo|m|h|d|w|y)\b", re.IGNORECASE)
_AGE_DAYS = {"m": 0, "h": 0, "d": 1, "w": 7, "mo": 30, "y": 365}
_SALARY_RE = re.compile(r"\$\s*([\d,.]+)\s*(k)?\s*/\s*(yr|year|hr|hour|mo|month)", re.IGNORECASE)
_HREF_RE = re.compile(r'href="([^"]+)"')


def parse_age(text: str, today: date | None = None) -> str:
    """"2d" / "3w" / "1mo" / "5h" -> ISO date, or "" if unparseable."""
    m = _AGE_RE.match(text or "")
    if not m:
        return ""
    today = today or common.local_today()
    n, unit = int(m.group(1)), m.group(2).lower()
    return (today - timedelta(days=n * _AGE_DAYS[unit])).isoformat()


def parse_salary(text: str) -> dict:
    m = _SALARY_RE.search(text or "")
    if not m:
        return salary.empty()
    amount = float(m.group(1).replace(",", "")) * (1000 if m.group(2) else 1)
    interval = {"yr": "yearly", "hr": "hourly", "mo": "monthly"}.get(m.group(3).lower(), m.group(3))
    return salary.normalize(amount, amount, interval, "USD", "speedyapply")


def _strip_tags(s: str) -> str:
    return re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", s)).strip()


def parse(markdown: str, today: date | None = None) -> list[dict]:
    """Parses every table of a speedyapply README (header names decide the columns)."""
    jobs, cols = [], None
    for line in markdown.splitlines():
        if not line.startswith("|"):
            cols = None
            continue
        cells = [c.strip() for c in line.strip().strip("|").split(" | ")]
        if cells and cells[0].lower() == "company":
            cols = [c.lower() for c in cells]
            continue
        if cols is None or set(line) <= set("|- "):
            continue
        row = dict(zip(cols, cells, strict=False))
        link = _HREF_RE.search(row.get("posting", ""))
        title, company = _strip_tags(row.get("position", "")), _strip_tags(row.get("company", ""))
        if not (link and title and company):
            continue
        url = link.group(1)
        jobs.append(common.make_job(
            source="speedyapply", company=company, title=title,
            location=_strip_tags(row.get("location", "")), url=url,
            ats=dedup.detect_ats(url), native_key=dedup.ats_key_from_url(url),
            posted_at=parse_age(_strip_tags(row.get("age", "")), today),
            **parse_salary(row.get("salary", "")),
        ))
    return jobs


def _get(name: str) -> str | None:
    for branch in BRANCHES:
        r = common.http_get(BASE.format(branch=branch, name=name), timeout=60)
        if r.status_code == 200:
            return r.text
    return None


def fetch(log) -> list[dict]:
    jobs, seen = [], set()
    for name in FILES:
        if name == "NEW_GRAD_INTL.md" and "europe" not in config.TARGET_REGIONS:
            continue
        try:
            text = _get(name)
        except Exception as e:  # noqa: BLE001
            print(f"   ⚠️ speedyapply {name}: {e}", flush=True)
            continue
        if text is None:
            print(f"   ⚠️ speedyapply {name}: not found", flush=True)
            continue
        for j in parse(text):
            if j["url"] not in seen:
                seen.add(j["url"])
                jobs.append(j)
    log.source("speedyapply", len(jobs))
    return jobs
