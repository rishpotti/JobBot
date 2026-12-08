"""
Description enrichment for list rows: URL -> detail route.

`route(job)` is pure: it classifies the posting URL (url_direct first, then url) and returns
(name, probe) where probe is a shallow copy of the job prepared for that route's fetch_detail
(board / native_key set), or None when there is nothing to fetch. `fetch(name, probe)` runs it.
`merge(job, probe)` copies what the fetch filled back onto the real row, leaving ids untouched.
"""

from __future__ import annotations

import json
import re
import threading
from functools import lru_cache
from urllib.parse import parse_qsl, urlsplit

from . import salary
from .sources import ashby, greenhouse, lever, smartrecruiters, workable, workday
from .sources.common import http_get, load_boards
from .text import html_to_text

_UUID = r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}"
SKIP_HOSTS = ("linkedin.com", "indeed.", "zapply.jobs", "google.com")
# Routes whose API also returns pay, so rows that already have a description are still fetched.
PAY_ROUTES = {"greenhouse", "lever", "ashby", "smartrecruiters", "workable"}
FETCHERS = {"greenhouse": greenhouse, "lever": lever, "ashby": ashby, "workday": workday,
            "smartrecruiters": smartrecruiters, "workable": workable}
MERGE_FIELDS = ("description", "job_type", "posted_at", "location", "salary_min", "salary_max",
                "salary_currency", "salary_interval", "salary_source")

_blocked: set[str] = set()
_blocked_lock = threading.Lock()


def reset() -> None:
    """Forget blocked hosts and cached boards (called at the start of each run)."""
    with _blocked_lock:
        _blocked.clear()
    ashby.clear_cache()


def is_blocked(host: str) -> bool:
    with _blocked_lock:
        return host in _blocked


@lru_cache(maxsize=1)
def _default_greenhouse_boards() -> dict[str, str]:
    from .companies import get_matcher
    m = get_matcher()
    out: dict[str, str] = {}
    for b in load_boards(ats="greenhouse"):
        out.setdefault(m.canonical(b["company"]), b["slug_or_tenant"])
    return out


def _urls(job: dict) -> list[str]:
    out = []
    for u in (job.get("url_direct"), job.get("url")):
        u = (u or "").strip()
        if u.lower().startswith(("http://", "https://")) and u not in out:
            out.append(u)
    return out


def _classify(url: str, job: dict, gh_boards, matcher) -> tuple[str, dict] | None:
    """(route, fields to set on the probe) for one URL, or None if it is not a known ATS."""
    p = urlsplit(url)
    host = p.netloc.lower().split("@")[-1].split(":")[0]
    path = p.path
    q = {k.lower(): v for k, v in parse_qsl(p.query)}
    if host.endswith("greenhouse.io"):
        m = re.match(r"/([^/]+)/jobs/(\d+)", path)
        if m:
            return "greenhouse", {"board": m.group(1), "native_key": f"greenhouse:{m.group(2)}"}
        if path.startswith("/embed/job_app") and q.get("for") and q.get("token", "").isdigit():
            return "greenhouse", {"board": q["for"], "native_key": f"greenhouse:{q['token']}"}
    if q.get("gh_jid", "").isdigit():
        if gh_boards is None:
            gh_boards = _default_greenhouse_boards()
        if matcher is None:
            from .companies import get_matcher
            matcher = get_matcher()
        board = gh_boards.get(matcher.canonical(job.get("company") or ""))
        if board:
            return "greenhouse", {"board": board, "native_key": f"greenhouse:{q['gh_jid']}"}
    m = re.match(rf"/([^/]+)/({_UUID})(?:/|$)", path)
    if m and host.endswith("lever.co"):
        return "lever", {"board": m.group(1), "native_key": f"lever:{m.group(2).lower()}"}
    if m and host.endswith("ashbyhq.com"):
        return "ashby", {"board": m.group(1), "native_key": f"ashby:{m.group(2).lower()}"}
    if host.endswith("myworkdayjobs.com") and workday._URL_RE.match(url):
        return "workday", {}
    if host.endswith("smartrecruiters.com"):
        m = re.match(r"/([^/]+)/(\d+)(?:-|/|$)", path)
        if m:
            return "smartrecruiters", {"board": m.group(1), "native_key": f"smartrecruiters:{m.group(2)}"}
    if host == "apply.workable.com":
        m = re.match(r"/([^/]+)/j/([0-9A-Za-z]+)(?:/|$)", path)
        if m:
            key = f"workable:{m.group(1).lower()}:{m.group(2).upper()}"
            return "workable", {"board": m.group(1), "native_key": key}
    return None


def route(job: dict, matcher=None, gh_boards: dict[str, str] | None = None) -> tuple[str, dict | None]:
    """
    -> (route name, probe job or None). Names: greenhouse, lever, ashby, workday,
    smartrecruiters, workable, jsonld (generic page), none. `gh_boards` maps canonical company
    name -> Greenhouse board slug (defaults to data/ats_boards.csv).
    """
    have_desc = bool(job.get("description"))
    generic = None
    for url in _urls(job):
        host = urlsplit(url).netloc.lower()
        if any(s in host for s in SKIP_HOSTS):
            continue
        hit = _classify(url, job, gh_boards, matcher)
        if hit:
            name, fields = hit
            if have_desc and name not in PAY_ROUTES:
                return "none", None
            return name, {**job, **fields, "url": url}
        generic = generic or url
    if generic and not have_desc:
        return "jsonld", {**job, "url": generic}
    return "none", None


# ── generic JSON-LD ──────────────────────────────────────────────────────────

_LD_RE = re.compile(r"<script[^>]+type=[\"']application/ld\+json[\"'][^>]*>(.*?)</script>",
                    re.IGNORECASE | re.DOTALL)


def _nodes(data):
    if isinstance(data, list):
        for x in data:
            yield from _nodes(x)
    elif isinstance(data, dict):
        yield data
        if "@graph" in data:
            yield from _nodes(data["@graph"])


def _is_posting(node: dict) -> bool:
    t = node.get("@type")
    return "JobPosting" in (t if isinstance(t, list) else [t])


def extract_jobposting(page: str) -> dict | None:
    """The first schema.org JobPosting in the page's JSON-LD blocks, else None."""
    for block in _LD_RE.findall(page or ""):
        try:
            data = json.loads(block.strip(), strict=False)
        except ValueError:
            continue
        for node in _nodes(data):
            if _is_posting(node):
                return node
    return None


def _ld_salary(base) -> dict:
    if not isinstance(base, dict):
        return {}
    val = base.get("value")
    if not isinstance(val, dict):
        val = {"value": val}
    lo = val.get("minValue", val.get("value"))
    hi = val.get("maxValue", val.get("value"))
    try:
        return salary.normalize(lo, hi, val.get("unitText"), base.get("currency"), "jsonld")
    except (TypeError, ValueError):
        return {}


def fill_from_jobposting(job: dict, node: dict) -> bool:
    desc = html_to_text(str(node.get("description") or ""))
    if desc:
        job["description"] = desc
    if node.get("datePosted") and not job.get("posted_at"):
        job["posted_at"] = str(node["datePosted"])[:10]
    et = node.get("employmentType")
    if et and not job.get("job_type"):
        job["job_type"] = " ".join(et) if isinstance(et, list) else str(et)
    pay = _ld_salary(node.get("baseSalary"))
    if pay.get("salary_min") is not None and not salary.has_salary(job):
        job.update(pay)
    return bool(desc)


def fetch_jsonld(job: dict) -> bool:
    """GETs the posting page and reads its JobPosting JSON-LD. Hosts that answer 403/429 are
    skipped for the rest of the run. Pages without JSON-LD leave the row as is."""
    url = job["url"]
    host = urlsplit(url).netloc.lower()
    if is_blocked(host):
        return False
    r = http_get(url)
    if r.status_code in (403, 429):
        with _blocked_lock:
            _blocked.add(host)
        return False
    if r.status_code != 200:
        return False
    node = extract_jobposting(r.text)
    return bool(node) and fill_from_jobposting(job, node)


def fetch(name: str, probe: dict) -> bool:
    """Runs the route's fetch on the probe. RateLimited propagates to the caller."""
    if name == "jsonld":
        return fetch_jsonld(probe)
    return FETCHERS[name].fetch_detail(probe)


def merge(job: dict, probe: dict) -> None:
    """Copies fetched fields from the probe onto the real row (never ids or URLs)."""
    for k in MERGE_FIELDS:
        if probe.get(k) != job.get(k) and probe.get(k) not in (None, ""):
            job[k] = probe[k]
