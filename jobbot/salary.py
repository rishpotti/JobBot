"""Salary normalization to annual amounts, and extraction from job-description text."""

from __future__ import annotations

import math
import re

_EMPTY = {
    "salary_min": None, "salary_max": None, "salary_currency": "",
    "salary_interval": "", "salary_source": "",
}

HOURS_PER_YEAR = 2080
ANNUAL_MIN, ANNUAL_MAX = 30_000, 1_500_000
HOURLY_MIN, HOURLY_MAX = 10, 600


def empty() -> dict:
    return dict(_EMPTY)


def _multiplier(interval) -> int | None:
    s = str(interval or "").strip().lower()
    if not s:
        return None
    if "year" in s or "annual" in s:
        return 1
    if "month" in s:
        return 12
    if "week" in s:
        return 52
    if "day" in s or "daily" in s:
        return 260
    if "hour" in s or s in ("hr", "hourly"):
        return HOURS_PER_YEAR
    return None


def _num(x) -> float | None:
    try:
        v = float(x)
    except (TypeError, ValueError):
        return None
    return None if math.isnan(v) or v <= 0 else v


def normalize(min_amt, max_amt, interval, currency, source) -> dict:
    lo, hi = _num(min_amt), _num(max_amt)
    if lo is None and hi is None:
        return empty()
    lo = lo if lo is not None else hi
    hi = hi if hi is not None else lo
    if lo > hi:
        lo, hi = hi, lo
    mult = _multiplier(interval)
    if mult is None:
        out_interval = str(interval or "").strip()
        mult = 1
    else:
        out_interval = "yearly"
    return {
        "salary_min": round(lo * mult),
        "salary_max": round(hi * mult),
        "salary_currency": str(currency or "").strip().upper() or "USD",
        "salary_interval": out_interval,
        "salary_source": source or "",
    }


_NUM = r"(\d{1,3}(?:,\d{3})+|\d+(?:\.\d+)?)"
_RANGE_RE = re.compile(
    rf"\$\s?{_NUM}(?:([kK])\b)?\s*(?:[-–—―]|\s+to\s+)\s*\$?\s?{_NUM}(?:([kK])\b)?"
    r"(\s*(?:/|per\s+|an\s+|a\s+)\s*(?:hour|hr)\b|\s*hourly\b)?",
    re.IGNORECASE,
)


def from_text(text: str) -> dict:
    mins, maxs = [], []
    for m in _RANGE_RE.finditer(text or ""):
        a, k1, b, k2, hourly = m.groups()
        lo, hi = float(a.replace(",", "")), float(b.replace(",", ""))
        if k1:
            lo *= 1000
        if k2:
            hi *= 1000
        if k2 and not k1 and lo < 1000:
            lo *= 1000
        if k1 and not k2 and hi < 1000:
            hi *= 1000
        if hourly:
            if not (HOURLY_MIN <= lo <= hi <= HOURLY_MAX):
                continue
            lo, hi = lo * HOURS_PER_YEAR, hi * HOURS_PER_YEAR
        elif not (ANNUAL_MIN <= lo <= hi <= ANNUAL_MAX):
            continue
        mins.append(lo)
        maxs.append(hi)
    if not mins:
        return empty()
    return normalize(min(mins), max(maxs), "yearly", "USD", "jd_text")


def has_salary(job: dict) -> bool:
    return any(_num(job.get(k)) is not None for k in ("salary_min", "salary_max"))
