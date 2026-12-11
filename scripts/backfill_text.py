"""Backfills posting text for Sheet rows that are still `new` with an empty description.

    python -m scripts.backfill_text [--max N] [--max-minutes M] [--dry-run]

The scraper leaves descriptions empty after rate limits and for list sources; `export-new` defers such rows
for NO_TEXT_GRACE_DAYS and then skips them as "no posting text". This fetches the text from the public
posting pages (never logs in, never solves a captcha) and writes description, plus posted_at and pay only
where those cells are empty. It never changes `status`.

Routing by URL host: the ATS detail fetchers (workday, greenhouse, lever, ashby, smartrecruiters, workable via
`jobbot.details`), amazon.jobs (HTML), public LinkedIn job pages (`jobspy_src.fetch_linkedin_details`, capped and
paced by config like `pipeline.enrich_linkedin`), and any other page: JSON-LD JobPosting, else a link out to a known
ATS, else the page's readable main text when it is long enough to be a posting. indeed/google are left alone.

`--resolve-links` is a separate pass: rows (new/rated/ready) whose url is an aggregator listing (Indeed, ...) get the
company's own posting URL when the job_key carries an ATS id (workday:<tenant>:<REQ>, greenhouse:<id>, ashby:<uuid>,
lever:<uuid>) and the board/site is known from another row of the same tenant/company. The aggregator is never
fetched; the candidate URL is verified through the ATS API/page and must name the company. The old URL moves to
`source_url` (or `via:indeed` in apply_notes when the Sheet has no such column). Status is never touched.
A JSON-LD posting or a followed-out one must name the row's company (in its text, URL or hiringOrganization).

Progress is saved every FLUSH_EVERY attempted rows (Sheet cells and work/backfill_state.json), at the end, and on an
interrupt or crash; --max-minutes stops cleanly once the wall-clock budget is used up.
"""

from __future__ import annotations

import argparse
import json
import random
import re
import sys
import time
from collections import Counter
from datetime import timedelta
from pathlib import Path
from urllib.parse import urljoin, urlsplit

from bs4 import BeautifulSoup

from jobbot import config, details, salary
from jobbot import jobqueue as q
from jobbot.sources import workday
from jobbot.sources.common import RateLimited, http_get, http_post
from jobbot.text import html_to_text

DEFAULT_MAX = 150
DEFAULT_MAX_MINUTES = 20.0      # wall-clock budget per run; the rest waits for the next run
FLUSH_EVERY = 20                # attempted rows between Sheet flushes and state saves
MIN_TEXT_CHARS = 400            # readable-text fallback must reach this to count as a posting
HOST_FAIL_STOP = 5              # consecutive failures on one host stop it for the run
HOST_DELAY = 1.0                # floor on seconds between requests to one host (http_get also throttles)
GIVE_UP_AFTER = 3               # failed attempts per row before it is left alone
RETRY_AFTER_DAYS = 2            # days before a failed row is tried again
FOLLOW_LIMIT = 3                # link-out candidates tried per page
LEAVE_ALONE = ("indeed.", "google.com")
STATE_FILE = config.ROOT / "work" / "backfill_state.json"
LINK_STATE_FILE = config.ROOT / "work" / "link_resolve_state.json"
# job-listing aggregators: their URLs are not the company's own application link. Never fetched by --resolve-links.
AGGREGATORS = ("indeed.com", "simplify.jobs", "speedyapply.com", "zapply.jobs", "landed.jobs", "jobright.ai",
               "builtin.com")
LINK_STATUSES = ("", "new", "ready", "rated")

_POSTING_WORDS = re.compile(
    r"responsibilit|qualification|requirement|experience|you will|you.ll|we are looking|skills|"
    r"about the (?:role|job|team|position)|what you|who you are", re.I)
_CAPTCHA = re.compile(r"captcha|verify you.re human|are you a robot|unusual traffic|access denied", re.I)
_URL_IN_TEXT = re.compile(r"https?:(?:\\?/){2}[^\"'\s<>)\\]+(?:\\/[^\"'\s<>)\\]*)*")
_sleep = time.sleep


class HostBlocked(Exception):
    """403/401/429/captcha: stop using this host for the rest of the run, mark nothing."""


# ── page helpers ─────────────────────────────────────────────────────────────

def host_label(url: str) -> str:
    host = urlsplit(url).netloc.lower().split("@")[-1].split(":")[0]
    if host.endswith("myworkdayjobs.com"):
        return "myworkdayjobs.com"
    return host[4:] if host.startswith("www.") else host


def extract_readable(page: str) -> str:
    """Main-content text of an HTML page ('' unless it is long enough and reads like a posting)."""
    soup = BeautifulSoup(page or "", "html.parser")
    for t in soup(["script", "style", "noscript", "svg", "nav", "header", "footer", "aside", "form", "iframe"]):
        t.decompose()
    node = soup.select_one("article") or soup.select_one("main") or soup.select_one("[role=main]") or soup.body
    if node is None:
        return ""
    lines = [re.sub(r"\s+", " ", ln).strip() for ln in node.get_text("\n").splitlines()]
    text = "\n".join(ln for ln in lines if ln)
    if len(text) < MIN_TEXT_CHARS or not _POSTING_WORDS.search(text):
        return ""
    return text


def _link_candidates(page: str, base: str) -> list[str]:
    seen: list[str] = []
    soup = BeautifulSoup(page or "", "html.parser")
    for a in soup.find_all("a", href=True):
        u = urljoin(base, a["href"])
        if u.startswith("http") and u not in seen:
            seen.append(u)
    for m in _URL_IN_TEXT.findall(page or ""):
        u = m.replace("\\/", "/")
        if u not in seen:
            seen.append(u)
    return seen


def follow_out(page: str, base: str, job: dict) -> list[tuple[str, dict]]:
    """(route, probe) for links on the page that point at a known ATS posting (jsonld/none excluded)."""
    out = []
    for u in [base, *_link_candidates(page, base)]:
        hit = details._classify(u, job, {}, None)
        if hit and hit[0] in details.FETCHERS:
            name, fields = hit
            out.append((name, {**job, **fields, "url": u}))
            if len(out) >= FOLLOW_LIMIT:
                break
    return out


def _get(url: str, label: str):
    r = http_get(url)
    if r.status_code in (401, 403, 429):
        raise HostBlocked(f"{label} HTTP {r.status_code}")
    if r.status_code != 200:
        return None
    if _CAPTCHA.search(r.text[:6000]) and len(r.text) < 20000:
        raise HostBlocked(f"{label} captcha/blocked page")
    return r


def fetch_amazon(job: dict, label: str) -> dict | None:
    r = _get(job["url"], label)
    if r is None:
        return None
    el = BeautifulSoup(r.text, "html.parser").select_one("#job-detail-body")
    text = html_to_text(el.decode_contents()) if el else ""
    if len(text) < MIN_TEXT_CHARS:
        return None
    return {**job, "description": text}


_CO_STOP = {"inc", "llc", "corp", "corporation", "co", "company", "ltd", "the", "group", "holdings", "technologies",
            "technology", "labs", "ai", "careers", "at", "and", "of"}


def _org_name(node) -> str:
    org = node.get("hiringOrganization") if isinstance(node, dict) else None
    if isinstance(org, dict):
        return str(org.get("name") or "")
    return str(org or "") if isinstance(org, str) else ""


def _mentions_company(job: dict, cand: dict, extra: str = "") -> bool:
    """A posting taken from a generic page or a followed-out link must name the row's company (in its text, URL or
    `extra`, e.g. the JSON-LD hiringOrganization), so a stray footer link or an aggregator's other listing never
    supplies the wrong description. Rows without a company name pass."""
    raw = re.findall(r"[a-z0-9]+", str(job.get("company", "")).lower())
    words = [w for w in raw if w not in _CO_STOP and len(w) > 1]
    if not words:
        return True
    hay = (str(cand.get("description", "")) + " " + str(cand.get("url", "")) + " " + extra).lower()
    return any(re.search(r"\b" + re.escape(w), hay) for w in words)


def fetch_generic(job: dict, label: str) -> dict | None:
    r = _get(job["url"], label)
    if r is None:
        return None
    probe = dict(job)
    node = details.extract_jobposting(r.text)
    if node and details.fill_from_jobposting(probe, node) \
            and _mentions_company(job, {**probe, "url": f"{job['url']} {r.url}"}, _org_name(node)):
        return probe
    for name, cand in follow_out(r.text, r.url, job):
        if details.fetch(name, cand) and cand.get("description") and _mentions_company(job, cand):
            return cand
    text = extract_readable(r.text)
    return {**job, "description": text} if text else None


def fetch_one(job: dict, label: str) -> dict | None:
    """Fetches one row's text. None = nothing found; HostBlocked = stop this host; RateLimited maps to it."""
    url = job["url"]
    try:
        if "linkedin.com" in label:
            from jobbot.sources import jobspy_src
            probe = dict(job)
            return probe if jobspy_src.fetch_linkedin_details(probe) else None
        if label.endswith("amazon.jobs"):
            return fetch_amazon(job, label)
        name, probe = details.route(job, gh_boards={})
        if name in details.FETCHERS and probe is not None:
            return probe if details.fetch(name, probe) and probe.get("description") else None
        if any(s in label for s in LEAVE_ALONE):
            return None
        return fetch_generic({**job, "url": url}, label)
    except RateLimited as e:
        raise HostBlocked(f"{label} rate limited ({e})") from e


# ── state, selection ─────────────────────────────────────────────────────────

def load_state(path: Path) -> dict:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def save_state(path: Path, state: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(state, indent=0), encoding="utf-8")


def _job_url(row: dict) -> str:
    for k in ("url_direct", "url"):
        u = str(row.get(k) or "").strip()
        if u.lower().startswith(("http://", "https://")):
            return u
    return ""


def select_rows(rows: list[dict], targets: dict, state: dict, at) -> list[dict]:
    """Rows worth a fetch, best first: inside the no-text grace window by company tier, then older rows oldest first."""
    cands = []
    for r in rows:
        if str(r.get("status", "")).strip().lower() not in ("", "new") or str(r.get("description", "")).strip():
            continue
        if not _job_url(r) or q.skip_reason(r, targets, at):
            continue  # nothing to fetch, or export would skip it for another reason anyway
        st = state.get(r.get("job_key"), {})
        tried = q.parse_ts(st.get("t"))
        if st.get("n", 0) >= GIVE_UP_AFTER or (tried and at - tried < timedelta(days=RETRY_AFTER_DAYS)):
            continue
        scraped = q.parse_ts(r.get("scraped_at")) or q.parse_ts(r.get("posted_at"))
        in_grace = scraped is not None and (at - scraped).total_seconds() / 86400 <= q.NO_TEXT_GRACE_DAYS
        cands.append((0 if in_grace else 1, -q.tier_score(r, targets) if in_grace else 0.0,
                      scraped or at, r))
    cands.sort(key=lambda c: c[:3])
    return [c[3] for c in cands]


def _job_dict(row: dict) -> dict:
    job = dict(row)
    job["url"] = _job_url(row)
    for k in ("salary_min", "salary_max"):
        job[k] = q.num(row.get(k))
    return job


def apply_fetched(tab, row: dict, got: dict) -> list[str]:
    """Sets description (if still empty) and posted_at / pay (only if empty) on the row; returns the columns set."""
    desc = str(got.get("description") or "").strip()[:config.DESCRIPTION_MAX_CHARS]
    if not desc or str(row.get("description", "")).strip():
        return []
    cols = ["description"]
    tab.set(row, "description", desc)
    if got.get("posted_at") and not str(row.get("posted_at", "")).strip() and "posted_at" in tab.index:
        tab.set(row, "posted_at", str(got["posted_at"])[:10])
        cols.append("posted_at")
    pay = {k: got.get(k) for k in ("salary_min", "salary_max", "salary_currency", "salary_interval", "salary_source")}
    if pay["salary_min"] is None and pay["salary_max"] is None:
        pay = salary.from_text(desc) or {}
    if (pay.get("salary_min") is not None or pay.get("salary_max") is not None) \
            and q.num(row.get("salary_min")) is None and q.num(row.get("salary_max")) is None:
        for k in ("salary_min", "salary_max", "salary_currency", "salary_interval", "salary_source"):
            if pay.get(k) not in (None, "") and k in tab.index and not str(row.get(k, "")).strip():
                tab.set(row, k, pay[k])
                cols.append(k)
    return cols


# ── run ──────────────────────────────────────────────────────────────────────

def run(sh, max_n: int = DEFAULT_MAX, dry_run: bool = False, targets: dict | None = None,
        state_path: Path | None = None, max_minutes: float | None = DEFAULT_MAX_MINUTES,
        clock=time.monotonic) -> dict:
    targets = targets or q.get_targets()
    state_path = state_path or STATE_FILE
    at = q.now()
    tab = q.need_tab(sh, "Jobs")
    state = load_state(state_path)
    todo = select_rows(tab.rows, targets, state, at)[:max(0, max_n)]
    filled, failed, blocked = Counter(), Counter(), {}
    consec: Counter = Counter()
    last: dict[str, float] = {}
    li_done = 0
    attempted = 0
    writes = 0
    out_of_time = False
    deadline = clock() + max_minutes * 60 if max_minutes else None

    def checkpoint() -> None:
        nonlocal writes
        writes += tab.flush(dry_run)
        if not dry_run:
            save_state(state_path, state)

    try:
        for row in todo:
            if deadline is not None and clock() >= deadline:
                out_of_time = True
                print(f"   time budget of {max_minutes:g} min used up; stopping cleanly", flush=True)
                break
            job = _job_dict(row)
            label = host_label(job["url"])
            if label in blocked:
                continue
            if "linkedin.com" in label:
                if li_done >= config.LINKEDIN_DETAIL_MAX:
                    continue
                if li_done:
                    _sleep(random.uniform(*config.LINKEDIN_DETAIL_SLEEP))
                li_done += 1
            elif label in last and (wait := HOST_DELAY - (time.monotonic() - last[label])) > 0:
                _sleep(wait)
            last[label] = time.monotonic()
            attempted += 1
            try:
                got = fetch_one(job, label)
            except HostBlocked as e:
                blocked[label] = str(e)
                print(f"   {label}: stopped ({e})", flush=True)
                continue
            except Exception as e:  # noqa: BLE001 - one bad page must not stop the run
                print(f"   {label}: {row['job_key']}: {e}", flush=True)
                got = None
            cols = apply_fetched(tab, row, got) if got else []
            if cols:
                filled[label] += 1
                consec[label] = 0
                state.pop(row["job_key"], None)
            else:
                failed[label] += 1
                consec[label] += 1
                st = state.setdefault(row["job_key"], {"n": 0})
                st["n"] += 1
                st["t"] = q.iso(at)
                if consec[label] >= HOST_FAIL_STOP:
                    blocked[label] = f"{HOST_FAIL_STOP} failures in a row"
                    print(f"   {label}: stopped ({blocked[label]})", flush=True)
            if attempted % FLUSH_EVERY == 0:
                checkpoint()
    finally:  # an interrupt or crash still keeps everything fetched so far
        checkpoint()
    return {"candidates": len(todo), "attempted": attempted, "filled": dict(filled), "failed": dict(failed),
            "blocked": blocked, "cell_writes": writes, "dry_run": dry_run, "out_of_time": out_of_time}


# ── resolve aggregator links to the company's own posting ────────────────────

def is_aggregator(url: str) -> bool:
    host = urlsplit(str(url or "").strip()).netloc.lower().split("@")[-1].split(":")[0]
    return any(host == d or host.endswith("." + d) for d in AGGREGATORS)


def select_link_rows(rows: list[dict], state: dict, at) -> list[dict]:
    out = []
    for r in rows:
        if str(r.get("status", "")).strip().lower() not in LINK_STATUSES or not is_aggregator(r.get("url", "")):
            continue
        st = state.get(r.get("job_key"), {})
        tried = q.parse_ts(st.get("t"))
        if st.get("n", 0) >= GIVE_UP_AFTER or (tried and at - tried < timedelta(days=RETRY_AFTER_DAYS)):
            continue
        out.append(r)
    return out


def _co(row: dict) -> str:
    return re.sub(r"[^a-z0-9]+", "", str(row.get("company", "")).lower())


def board_index(rows: list[dict]) -> dict:
    """Boards learned from the Sheet's other rows: workday tenant -> (host label, site); (ats, company) -> board."""
    idx: dict = {}
    for r in rows:
        url = str(r.get("url", "")).strip()
        if not url or is_aggregator(url):
            continue
        m = workday._URL_RE.match(url)
        if m:
            host, site, _ = m.groups()
            idx.setdefault(("workday", host.split(".")[0]), (host, site))
            continue
        hit = details._classify(url, r, {}, None)
        if hit and hit[0] in ("greenhouse", "lever", "ashby") and hit[1].get("board"):
            idx.setdefault((hit[0], _co(r)), hit[1]["board"])
    return idx


def _json_get(url: str, label: str):
    r = http_get(url)
    if r.status_code in (401, 403, 429):
        raise HostBlocked(f"{label} HTTP {r.status_code}")
    return r.json() if r.status_code == 200 else None


def _resolve_workday(row: dict, tenant: str, req: str, idx: dict) -> str | None:
    known = idx.get(("workday", tenant.lower()))
    if not known or not req:
        return None
    host, site = known
    base = f"https://{host}.myworkdayjobs.com/wday/cxs/{tenant.lower()}/{site}"
    label = "myworkdayjobs.com"
    r = http_post(f"{base}/jobs", json={"appliedFacets": {}, "limit": 20, "offset": 0, "searchText": req})
    if r.status_code in (401, 403, 429):
        raise HostBlocked(f"{label} HTTP {r.status_code}")
    if r.status_code != 200:
        return None
    path = next((p.get("externalPath") for p in (r.json().get("jobPostings") or [])
                 if req.lower() in str(p.get("externalPath", "")).lower()), "")
    if not path:
        return None
    info = (_json_get(f"{base}{path}", label) or {}).get("jobPostingInfo") or {}
    url = str(info.get("externalUrl") or workday.public_url({"slug_or_tenant": host, "site": site}, path))
    cand = {"description": html_to_text(info.get("jobDescription") or ""), "url": url}
    return url if info and _mentions_company(row, cand, str(info.get("title", ""))) else None


def _resolve_greenhouse(row: dict, jid: str, idx: dict) -> str | None:
    board = idx.get(("greenhouse", _co(row)))
    if not board:
        try:
            from jobbot.companies import get_matcher
            board = details._default_greenhouse_boards().get(get_matcher().canonical(row.get("company") or ""))
        except Exception:  # noqa: BLE001 - no board knowledge: leave the row
            board = None
    if not board:
        return None
    data = _json_get(f"https://boards-api.greenhouse.io/v1/boards/{board}/jobs/{jid}", "boards-api.greenhouse.io")
    if not data or not data.get("absolute_url"):
        return None
    cand = {"description": html_to_text(data.get("content") or ""), "url": f"{data['absolute_url']} {board}"}
    return str(data["absolute_url"]) if _mentions_company(row, cand, str(data.get("title", ""))) else None


def _resolve_page(row: dict, kind: str, uuid: str, idx: dict) -> str | None:
    board = idx.get((kind, _co(row)))
    if not board:
        return None
    host = "jobs.lever.co" if kind == "lever" else "jobs.ashbyhq.com"
    url = f"https://{host}/{board}/{uuid}"
    r = http_get(url)
    if r.status_code in (401, 403, 429):
        raise HostBlocked(f"{host} HTTP {r.status_code}")
    if r.status_code != 200:
        return None
    return url if _mentions_company(row, {"description": extract_readable(r.text), "url": url}) else None


def resolve_link(row: dict, idx: dict) -> str | None:
    """The company's own posting URL for an aggregator row, verified, or None. Never fetches the aggregator."""
    kind, _, rest = str(row.get("job_key", "")).partition(":")
    kind = kind.lower()
    if kind == "workday":
        tenant, _, req = rest.partition(":")
        return _resolve_workday(row, tenant, req, idx)
    if kind == "greenhouse" and rest.isdigit():
        return _resolve_greenhouse(row, rest, idx)
    if kind in ("lever", "ashby") and rest:
        return _resolve_page(row, kind, rest.lower(), idx)
    return None


def apply_link(tab, row: dict, new_url: str) -> None:
    old = str(row.get("url", ""))
    tab.set(row, "url", new_url)
    if "source_url" in tab.index:
        if not str(row.get("source_url", "")).strip():
            tab.set(row, "source_url", old)
    elif "apply_notes" in tab.index:
        host = "indeed" if "indeed." in old else host_label(old)
        tab.set(row, "apply_notes", q._join(*q._segments(row.get("apply_notes")), f"via:{host}"))


def run_links(sh, max_n: int = DEFAULT_MAX, dry_run: bool = False, state_path: Path | None = None,
              max_minutes: float | None = DEFAULT_MAX_MINUTES, clock=time.monotonic) -> dict:
    state_path = state_path or LINK_STATE_FILE
    at = q.now()
    tab = q.need_tab(sh, "Jobs")
    state = load_state(state_path)
    idx = board_index(tab.rows)
    todo = select_link_rows(tab.rows, state, at)[:max(0, max_n)]
    resolved, failed, blocked = 0, 0, {}
    last: dict[str, float] = {}
    attempted = 0
    out_of_time = False
    writes = 0
    deadline = clock() + max_minutes * 60 if max_minutes else None
    try:
        for row in todo:
            if deadline is not None and clock() >= deadline:
                out_of_time = True
                break
            kind = str(row.get("job_key", "")).partition(":")[0].lower()
            label = {"workday": "myworkdayjobs.com", "greenhouse": "boards-api.greenhouse.io",
                     "lever": "jobs.lever.co", "ashby": "jobs.ashbyhq.com"}.get(kind, "")
            if label in blocked:
                continue
            if label in last and (wait := HOST_DELAY - (time.monotonic() - last[label])) > 0:
                _sleep(wait)
            last[label] = time.monotonic()
            attempted += 1
            try:
                new_url = resolve_link(row, idx)
            except HostBlocked as e:
                blocked[label] = str(e)
                print(f"   {label}: stopped ({e})", flush=True)
                continue
            except Exception as e:  # noqa: BLE001 - one bad lookup must not stop the run
                print(f"   {label}: {row['job_key']}: {e}", flush=True)
                new_url = None
            if new_url and not is_aggregator(new_url):
                apply_link(tab, row, new_url)
                resolved += 1
                state.pop(row["job_key"], None)
            else:
                failed += 1
                st = state.setdefault(row["job_key"], {"n": 0})
                st["n"] += 1
                st["t"] = q.iso(at)
            if attempted % FLUSH_EVERY == 0:
                writes += tab.flush(dry_run)
                if not dry_run:
                    save_state(state_path, state)
    finally:
        writes += tab.flush(dry_run)
        if not dry_run:
            save_state(state_path, state)
    return {"candidates": len(todo), "attempted": attempted, "resolved": resolved, "failed": failed,
            "blocked": blocked, "cell_writes": writes, "dry_run": dry_run, "out_of_time": out_of_time}


def links_summary(res: dict) -> str:
    tag = " (dry run: nothing written)" if res["dry_run"] else ""
    tag += " (time budget used up)" if res.get("out_of_time") else ""
    lines = [f"resolve_links: attempted {res['attempted']} of {res['candidates']} aggregator rows; "
             f"resolved {res['resolved']}, unresolved {res['failed']}{tag}"]
    if res["blocked"]:
        lines.append("  stopped hosts: " + "; ".join(f"{h} ({why})" for h, why in sorted(res["blocked"].items())))
    return "\n".join(lines)


def summary(res: dict) -> str:
    def per(d: dict) -> str:
        return ", ".join(f"{h}={n}" for h, n in sorted(d.items())) or "none"
    tag = " (dry run: nothing written)" if res["dry_run"] else ""
    tag += " (time budget used up)" if res.get("out_of_time") else ""
    lines = [f"backfill_text: attempted {res['attempted']} of {res['candidates']} candidates; "
             f"filled {sum(res['filled'].values())}{tag}",
             f"  filled per host: {per(res['filled'])}",
             f"  failed per host: {per(res['failed'])}"]
    if res["blocked"]:
        lines.append("  stopped hosts: " + "; ".join(f"{h} ({why})" for h, why in sorted(res["blocked"].items())))
    return "\n".join(lines)


def main(argv: list[str] | None = None, sh=None) -> int:
    for s in (sys.stdout, sys.stderr):
        if hasattr(s, "reconfigure"):
            s.reconfigure(encoding="utf-8", errors="replace")
    ap = argparse.ArgumentParser(description="Backfill posting text for new Sheet rows with an empty description.")
    ap.add_argument("--max", type=int, default=DEFAULT_MAX, help=f"rows to attempt this run (default {DEFAULT_MAX})")
    ap.add_argument("--max-minutes", type=float, default=DEFAULT_MAX_MINUTES,
                    help=f"wall-clock budget; stops cleanly after it (default {DEFAULT_MAX_MINUTES:g}, 0 = none)")
    ap.add_argument("--dry-run", action="store_true", help="fetch and report, but write nothing")
    ap.add_argument("--resolve-links", action="store_true",
                    help="instead of text: swap Indeed/aggregator urls for the company's own posting link")
    args = ap.parse_args(argv)
    if sh is None:
        from jobbot.sinks.sheet import ensure_tabs, open_sheet
        config.load_env()
        sh = open_sheet()
        if args.resolve_links and not args.dry_run:
            ensure_tabs(sh)  # adds the source_url column if the Sheet predates it
    if args.resolve_links:
        print(links_summary(run_links(sh, args.max, args.dry_run, max_minutes=args.max_minutes)), flush=True)
        return 0
    print(summary(run(sh, args.max, args.dry_run, max_minutes=args.max_minutes)), flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
