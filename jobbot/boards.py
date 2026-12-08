"""data/ats_boards.csv helpers: load/save, upsert, health bookkeeping, and cheap board checks."""

from __future__ import annotations

import csv
import re
from datetime import date
from pathlib import Path
from urllib.parse import urlsplit

from . import config
from .sources.common import BOARD_COLUMNS, http_get, http_post

FAIL_LIMIT = 3          # consecutive failed weekly checks before a board is deactivated

# Board URL shapes → (ats, slug). Workday is handled separately (host + site).
_SLUG_PATTERNS = (
    ("greenhouse", re.compile(r"^(?:boards|job-boards)(?:\.eu)?\.greenhouse\.io$"), 1),
    ("lever", re.compile(r"^jobs(?:\.eu)?\.lever\.co$"), 1),
    ("ashby", re.compile(r"^jobs\.ashbyhq\.com$"), 1),
    ("smartrecruiters", re.compile(r"^(?:jobs|careers)\.smartrecruiters\.com$"), 1),
    ("workable", re.compile(r"^apply\.workable\.com$"), 1),
)
_WORKDAY_HOST = re.compile(r"^([a-z0-9-]+\.wd\d+)\.myworkdayjobs\.com$", re.IGNORECASE)
_LOCALE = re.compile(r"^[a-zA-Z]{2}(?:-[a-zA-Z]{2})?$")
_NOT_SLUGS = {"embed", "v1", "api", "jobs", "j", "o", "apply", "careers", "search", "job", "static"}


def key(row: dict) -> tuple[str, str, str]:
    return (str(row.get("ats", "")).lower(), str(row.get("slug_or_tenant", "")).lower(),
            str(row.get("site", "")))


def board_from_url(url: str) -> dict | None:
    """{"ats", "slug_or_tenant", "site"} for a posting/board URL of a supported ATS, else None."""
    p = urlsplit((url or "").strip())
    host = p.netloc.lower().split("@")[-1].split(":")[0]
    segs = [s for s in p.path.split("/") if s]
    if not host:
        return None
    m = _WORKDAY_HOST.match(host)
    if m:
        if segs and _LOCALE.match(segs[0]):
            segs = segs[1:]
        if not segs or segs[0] == "job":
            return None
        return {"ats": "workday", "slug_or_tenant": m.group(1), "site": segs[0]}
    for ats, host_re, _ in _SLUG_PATTERNS:
        if host_re.match(host):
            if not segs or segs[0].lower() in _NOT_SLUGS:
                return None
            return {"ats": ats, "slug_or_tenant": segs[0], "site": ""}
    return None


def load_all(path: Path = config.ATS_BOARDS_FILE) -> list[dict]:
    """Every row (active or not) with typed-as-string columns."""
    if not Path(path).exists():
        return []
    with open(path, encoding="utf-8", newline="") as f:
        return [{c: (r.get(c) or "").strip() for c in BOARD_COLUMNS} for r in csv.DictReader(f)
                if (r.get("slug_or_tenant") or "").strip()]


def save_all(rows: list[dict], path: Path = config.ATS_BOARDS_FILE) -> None:
    """Stable order (ats, company, slug) so weekly diffs stay small."""
    rows = sorted(rows, key=lambda r: (r["ats"].lower(), r["company"].lower(), r["slug_or_tenant"].lower(), r["site"]))
    with open(path, "w", encoding="utf-8", newline="") as f:
        w = csv.DictWriter(f, fieldnames=BOARD_COLUMNS, extrasaction="ignore", lineterminator="\n")
        w.writeheader()
        w.writerows(rows)


def new_row(company: str, ats: str, slug: str, site: str = "", source: str = "") -> dict:
    return {"company": company, "ats": ats.lower(), "slug_or_tenant": slug, "site": site,
            "verified_date": "", "source": source, "active": "0", "fail_count": "0"}


def upsert(rows: list[dict], new: dict) -> bool:
    """Adds `new` unless its key exists (then fills a blank company). True if added."""
    k = key(new)
    for r in rows:
        if key(r) == k:
            if not r.get("company") and new.get("company"):
                r["company"] = new["company"]
            return False
    rows.append({c: str(new.get(c, "") or "") for c in BOARD_COLUMNS})
    return True


def record_check(row: dict, ok: bool, today: date | str | None = None) -> None:
    """ok: verified today, healthy. Fail: fail_count + 1, inactive from FAIL_LIMIT failures."""
    today = str(today or date.today())
    if ok:
        row.update(verified_date=today, fail_count="0", active="1")
        return
    fails = int(row.get("fail_count") or 0) + 1
    row["fail_count"] = str(fails)
    if fails >= FAIL_LIMIT:
        row["active"] = "0"


# ── cheap checks ─────────────────────────────────────────────────────────────

def probe(board: dict, want_name: bool = False) -> tuple[int, str]:
    """
    (posting count seen on the first page, company name or ""). Count 0 or an HTTP error
    means no usable board; raises only on network/JSON errors (callers treat that as failure).
    The name is returned only where the API exposes it cheaply.
    """
    ats, slug, site = board["ats"].lower(), board["slug_or_tenant"], board.get("site", "")
    if ats == "greenhouse":
        r = http_get(f"https://boards-api.greenhouse.io/v1/boards/{slug}/jobs")
        if r.status_code != 200:
            return 0, ""
        d = r.json()
        jobs = d.get("jobs") or []
        name = ""
        if want_name and jobs:
            r2 = http_get(f"https://boards-api.greenhouse.io/v1/boards/{slug}")
            name = (r2.json().get("name") or "") if r2.status_code == 200 else ""
        return len(jobs), name
    if ats == "lever":
        r = http_get(f"https://api.lever.co/v0/postings/{slug}", params={"mode": "json", "limit": 1})
        return (len(r.json()), "") if r.status_code == 200 and isinstance(r.json(), list) else (0, "")
    if ats == "ashby":
        r = http_get(f"https://api.ashbyhq.com/posting-api/job-board/{slug}")
        return (len(r.json().get("jobs") or []), "") if r.status_code == 200 else (0, "")
    if ats == "smartrecruiters":
        r = http_get(f"https://api.smartrecruiters.com/v1/companies/{slug}/postings", params={"limit": 1})
        if r.status_code != 200:
            return 0, ""
        d = r.json()
        content = d.get("content") or []
        name = ((content[0].get("company") or {}).get("name") or "") if content else ""
        return int(d.get("totalFound") or len(content)), name
    if ats == "workable":
        r = http_post(f"https://apply.workable.com/api/v3/accounts/{slug}/jobs",
                      json={"query": "", "location": [], "department": [], "worktype": [], "remote": []})
        if r.status_code != 200:
            return 0, ""
        n = len(r.json().get("results") or [])
        name = ""
        if want_name and n:
            r2 = http_get(f"https://apply.workable.com/api/v1/accounts/{slug}")
            name = (r2.json().get("name") or "") if r2.status_code == 200 else ""
        return n, name
    if ats == "workday":
        host = slug.lower()
        tenant = host.split(".")[0]
        r = http_post(f"https://{host}.myworkdayjobs.com/wday/cxs/{tenant}/{site}/jobs",
                      json={"appliedFacets": {}, "limit": 1, "offset": 0, "searchText": ""})
        if r.status_code != 200:
            return 0, ""
        d = r.json()
        return int(d.get("total") or len(d.get("jobPostings") or [])), ""
    raise ValueError(f"no verifier for ats {ats!r}")


def verify(board: dict) -> bool:
    """True if the board answers HTTP 200 with at least one posting."""
    try:
        return probe(board)[0] > 0
    except ValueError:
        raise
    except Exception:  # noqa: BLE001 - any network/JSON failure = unverified
        return False
