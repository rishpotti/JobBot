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
BOARD_CACHE_FILE = config.ROOT / "work" / "board_cache.json"   # company -> discovered board (and misses), 14-day TTL
BOARD_TTL_DAYS = 14
DEFAULT_MAX_PROBES = 40         # companies whose board is probed per --resolve-links run
SLUG_ATS = ("greenhouse", "lever", "ashby", "smartrecruiters", "workable")
ID_KINDS = ("workday", "greenhouse", "lever", "ashby")     # job_key prefixes that carry the ATS posting id
WORKDAY_HOSTS = ("wd1", "wd3", "wd5", "wd12", "wd103", "wd108")
SLUG_SUFFIXES = {"inc", "incorporated", "llc", "corp", "corporation", "co", "company", "ltd", "limited", "plc",
                 "technologies", "technology", "labs", "lab", "ai", "holdings", "group"}
TITLE_SIM = 0.85                # token-set similarity for matching an Indeed title to a board posting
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


def _mentions_company(job: dict, cand: dict, extra: str = "", strict: bool = False) -> bool:
    """A posting taken from a generic page or a followed-out link must name the row's company (in its text, URL or
    `extra`, e.g. the JSON-LD hiringOrganization), so a stray footer link or an aggregator's other listing never
    supplies the wrong description. Rows without a company name pass."""
    raw = re.findall(r"[a-z0-9]+", str(job.get("company", "")).lower())
    words = [w for w in raw if w not in _CO_STOP and len(w) > 1]
    if not words:
        return True
    hay = (str(cand.get("description", "")) + " " + str(cand.get("url", "")) + " " + extra).lower()
    hit = all if strict else any  # strict: every distinctive word (a board found by the first word alone)
    return hit(re.search(r"\b" + re.escape(w), hay) for w in words)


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


# ── company -> board discovery ───────────────────────────────────────────────

def _words(name: str) -> list[str]:
    return re.findall(r"[a-z0-9]+", str(name or "").lower().replace("&", " and ").replace("'", ""))


def _core_words(name: str) -> list[str]:
    words = _words(name)
    if len(words) > 1 and words[0] == "the":
        words = words[1:]
    while len(words) > 1 and words[-1] in SLUG_SUFFIXES:
        words.pop()
    return words


def ckey(name: str) -> str:
    """Cache / lookup key for a company: alphanumerics of the name without trailing legal/filler words."""
    return "".join(_core_words(name))


def slug_candidates(name: str, limit: int = 6) -> list[str]:
    """Board slugs to try for a company, strongest first: joined, hyphenated, the first word alone, then the same
    forms of the unstripped name and discover_ats's variants."""
    core, full = _core_words(name), _words(name)
    if not core:
        return []
    out: list[str] = []

    def add(s: str) -> None:
        if s and len(s) >= 2 and s not in out:
            out.append(s)

    add("".join(core))
    add("-".join(core))
    if len(core) > 1 and len(core[0]) >= 4:
        add(core[0])
    add("".join(full))
    add("-".join(full))
    try:
        from scripts import discover_ats
        for v in discover_ats.slug_variants(str(name)):
            add(v)
    except Exception:  # noqa: BLE001 - discover_ats is a bonus source of variants
        pass
    return out[:limit]


def is_weak_slug(name: str, slug: str) -> bool:
    """A first-word-only slug (e.g. `american` for American Express): matches must then name the whole company."""
    core = _core_words(name)
    return len(core) > 1 and slug == core[0] and slug not in ("".join(core), "-".join(core))


def _load_known() -> dict[str, list[dict]]:
    """ckey(company) -> boards from data/ats_boards.csv and data/discovery_cache.json (no network)."""
    out: dict[str, list[dict]] = {}

    def add(company: str, b: dict) -> None:
        k = ckey(company)
        if k and b not in out.setdefault(k, []):
            out[k].append(b)

    try:
        from jobbot import boards as _boards
        for r in _boards.load_all():
            if r.get("active", "1") in ("1", "true", "yes", "") and r.get("slug_or_tenant"):
                add(r["company"], {"ats": r["ats"].lower(), "slug": r["slug_or_tenant"], "site": r.get("site", "")})
    except Exception:  # noqa: BLE001
        pass
    try:
        disc = json.loads((config.DATA_DIR / "discovery_cache.json").read_text(encoding="utf-8"))
        for name, e in disc.items():
            bd = e.get("board") if isinstance(e, dict) else None
            if bd and bd.get("slug_or_tenant"):
                add(name, {"ats": str(bd.get("ats", "")).lower(), "slug": bd["slug_or_tenant"],
                           "site": bd.get("site", "")})
    except (OSError, ValueError, AttributeError):
        pass
    return out


class ProbeBudget(Exception):
    """The run's --max-probes is spent: this row waits for the next run (no retry state is touched)."""


class Resolver:
    """Per-run state for link resolution: Sheet-learned boards, the persisted board cache, per-host pacing and
    blocking, the probe budget, and in-run board listings."""

    def __init__(self, idx: dict, cache: dict | None = None, at=None, max_probes: int = DEFAULT_MAX_PROBES,
                 known: dict | None = None):
        self.idx, self.cache = idx, cache if cache is not None else {}
        self.at = at or q.now()
        self.max_probes, self.probes = max_probes, 0
        self._known = known
        self.blocked: dict[str, str] = {}
        self.last: dict[str, float] = {}
        self.listings: dict[tuple, list[dict] | None] = {}
        self.dirty = False

    # known boards (Sheet rows, ats_boards.csv, discovery cache)
    @property
    def known(self) -> dict[str, list[dict]]:
        if self._known is None:
            self._known = _load_known()
        return self._known

    def known_boards(self, row: dict) -> list[dict]:
        out: list[dict] = []
        for kind in ("greenhouse", "lever", "ashby"):
            slug = self.idx.get((kind, _co(row)))
            if slug:
                out.append({"ats": kind, "slug": slug, "site": ""})
        for b in self.known.get(ckey(row.get("company", "")), []):
            if b not in out:
                out.append(b)
        return out

    # cache with TTL
    def cache_get(self, key: str) -> list[dict] | None:
        e = self.cache.get(key)
        t = q.parse_ts(e.get("t")) if isinstance(e, dict) else None
        if t is None or self.at - t >= timedelta(days=BOARD_TTL_DAYS):
            return None
        return list(e.get("boards") or [])

    def cache_put(self, key: str, boards: list[dict]) -> None:
        self.cache[key] = {"t": q.iso(self.at), "boards": boards}
        self.dirty = True

    def spend_probe(self) -> None:
        if self.probes >= self.max_probes:
            raise ProbeBudget()
        self.probes += 1

    # polite requests
    def _pace(self, url: str) -> str:
        label = host_label(url)
        if label in self.blocked:
            raise HostBlocked(self.blocked[label])
        if label in self.last and (wait := HOST_DELAY - (time.monotonic() - self.last[label])) > 0:
            _sleep(wait)
        self.last[label] = time.monotonic()
        return label

    def _send(self, fn, url: str, **kw):
        label = self._pace(url)
        try:
            r = fn(url, **kw)
        except Exception:  # noqa: BLE001 - unreachable host / bad JSON: treated as "nothing there"
            return None
        if r.status_code in (401, 403, 429):
            self.blocked[label] = f"HTTP {r.status_code}"
            raise HostBlocked(f"{label} HTTP {r.status_code}")
        return r

    def get(self, url: str, **kw):
        return self._send(http_get, url, **kw)

    def post(self, url: str, **kw):
        return self._send(http_post, url, **kw)

    def get_json(self, url: str, **kw):
        r = self.get(url, **kw)
        if r is None or r.status_code != 200:
            return None
        try:
            return r.json()
        except ValueError:
            return None

    # postings of a board, normalised to {id, title, location, url, company}
    def postings(self, board: dict) -> list[dict] | None:
        key = (board["ats"], board["slug"], board.get("site", ""))
        if key not in self.listings:
            try:
                self.listings[key] = self._fetch_listing(board)
            except HostBlocked:
                raise
            except Exception:  # noqa: BLE001
                self.listings[key] = None
        return self.listings[key]

    def _fetch_listing(self, board: dict) -> list[dict] | None:
        ats, slug = board["ats"], board["slug"]
        if ats == "greenhouse":
            d = self.get_json(f"https://boards-api.greenhouse.io/v1/boards/{slug}/jobs")
            if d is None:
                return None
            return [{"id": str(p.get("id")), "title": p.get("title") or "",
                     "location": (p.get("location") or {}).get("name") or "", "url": p.get("absolute_url") or "",
                     "company": ""} for p in d.get("jobs") or []]
        if ats == "lever":
            d = self.get_json(f"https://api.lever.co/v0/postings/{slug}", params={"mode": "json"})
            if not isinstance(d, list):
                return None
            return [{"id": str(p.get("id", "")).lower(), "title": p.get("text") or "",
                     "location": " ".join([*((p.get("categories") or {}).get("allLocations") or []),
                                          (p.get("categories") or {}).get("location") or ""]),
                     "url": p.get("hostedUrl") or f"https://jobs.lever.co/{slug}/{p.get('id')}", "company": ""}
                    for p in d]
        if ats == "ashby":
            d = self.get_json(f"https://api.ashbyhq.com/posting-api/job-board/{slug}")
            if d is None:
                return None
            return [{"id": str(p.get("id", "")).lower(), "title": p.get("title") or "",
                     "location": " ".join([str(p.get("location") or ""),
                                           *[str(s.get("location") or "") for s in p.get("secondaryLocations") or []]]),
                     "url": p.get("jobUrl") or f"https://jobs.ashbyhq.com/{slug}/{p.get('id')}", "company": ""}
                    for p in d.get("jobs") or [] if p.get("isListed") is not False]
        if ats == "smartrecruiters":
            d = self.get_json(f"https://api.smartrecruiters.com/v1/companies/{slug}/postings", params={"limit": 100})
            if d is None:
                return None
            return [{"id": str(p.get("id", "")), "title": p.get("name") or "",
                     "location": (p.get("location") or {}).get("fullLocation") or "",
                     "url": f"https://jobs.smartrecruiters.com/{slug}/{p.get('id')}",
                     "company": (p.get("company") or {}).get("name") or ""} for p in d.get("content") or []]
        if ats == "workable":
            r = self.post(f"https://apply.workable.com/api/v3/accounts/{slug}/jobs",
                          json={"query": "", "location": [], "department": [], "worktype": [], "remote": []})
            if r is None or r.status_code != 200:
                return None
            return [{"id": str(p.get("shortcode", "")), "title": p.get("title") or "",
                     "location": " ".join(str(v) for v in (p.get("location") or {}).values()),
                     "url": f"https://apply.workable.com/{slug}/j/{p.get('shortcode')}/", "company": ""}
                    for p in r.json().get("results") or []]
        return None


# ── workday ──────────────────────────────────────────────────────────────────

_WD_LOCALE = re.compile(r"^[a-zA-Z]{2}(?:-[a-zA-Z]{2})?$")
_WD_NOT_SITES = {"wday", "login", "community", "undefined", "job", "jobs"}
_WD_GUESSES = ("External", "Careers", "Jobs")


def _wd_site_from_url(url: str) -> str:
    for seg in urlsplit(str(url or "")).path.split("/"):
        if seg and not _WD_LOCALE.match(seg):
            return "" if seg.lower() in _WD_NOT_SITES else seg
    return ""


def _wd_cxs(host: str, site: str) -> str:
    return f"https://{host}.myworkdayjobs.com/wday/cxs/{host.split('.')[0]}/{site}"


def discover_workday(rs: Resolver, tenant: str) -> tuple[str, str] | None:
    """(host label like acme.wd5, site) for a Workday tenant, or None. The bare host of the right wdN redirects
    to the default career site; if it will not say, a few common site names are tried on hosts that answered."""
    alive: list[str] = []
    for wd in WORKDAY_HOSTS:
        host = f"{tenant}.{wd}"
        r = rs.get(f"https://{host}.myworkdayjobs.com/")
        if r is None or r.status_code in (404, 410):
            continue
        site = _wd_site_from_url(getattr(r, "url", ""))
        if site and r.status_code == 200:
            return host, site
        alive.append(host)
    for host in alive:
        for guess in dict.fromkeys((tenant, *_WD_GUESSES)):
            r = rs.post(f"{_wd_cxs(host, guess)}/jobs",
                        json={"appliedFacets": {}, "limit": 1, "offset": 0, "searchText": ""})
            if r is not None and r.status_code == 200:
                try:
                    if "jobPostings" in r.json():
                        return host, guess
                except ValueError:
                    pass
    return None


def _wd_search(rs: Resolver, host: str, site: str, text: str) -> list[dict]:
    r = rs.post(f"{_wd_cxs(host, site)}/jobs",
                json={"appliedFacets": {}, "limit": 20, "offset": 0, "searchText": text})
    if r is None or r.status_code != 200:
        return []
    return [{"id": str(p.get("externalPath", "")), "title": p.get("title") or "",
             "location": p.get("locationsText") or "", "url": "", "company": ""}
            for p in (r.json().get("jobPostings") or [])]


def _wd_verify(rs: Resolver, row: dict, host: str, site: str, path: str, strict: bool = False) -> str | None:
    info = ((rs.get_json(f"{_wd_cxs(host, site)}{path}") or {}).get("jobPostingInfo")) or {}
    if not info:
        return None
    url = str(info.get("externalUrl") or workday.public_url({"slug_or_tenant": host, "site": site}, path))
    cand = {"description": html_to_text(info.get("jobDescription") or ""), "url": url}
    if not _mentions_company(row, cand, str(info.get("title", "")), strict):
        return None
    # title from the posting, else from the URL slug (".../job/Atlanta/Senior-Software-Engineer_R030779")
    slug_title = path.rstrip("/").rsplit("/", 1)[-1].rsplit("_", 1)[0].replace("-", " ")
    _check_level(row, url, str(info.get("title") or slug_title))
    return url


# ── matching ─────────────────────────────────────────────────────────────────

_PAREN = re.compile(r"\([^)]*\)|\[[^\]]*\]")
_TITLE_STOP = {"and", "the", "of", "for", "a", "an", "to", "in", "at", "remote", "hybrid", "onsite"}
_LEVELS = {"senior": "senior", "sr": "senior", "junior": "junior", "jr": "junior", "staff": "staff",
           "principal": "principal", "lead": "lead", "intern": "intern", "internship": "intern",
           "associate": "associate", "director": "director", "head": "head", "vp": "vp", "chief": "chief",
           "entry": "entry", "graduate": "graduate", "grad": "graduate", "i": "1", "ii": "2", "iii": "3",
           "iv": "4", "v": "5", "1": "1", "2": "2", "3": "3", "4": "4", "5": "5"}
_LOC_STOP = {"us", "usa", "united", "states", "america", "remote", "hybrid", "the", "of", "area", "metropolitan",
             "greater", "and", "or", "in"}


def title_tokens(title: str) -> set[str]:
    t = _PAREN.sub(" ", str(title or "").lower().replace("&", " and "))
    return {_LEVELS.get(w, w) for w in re.findall(r"[a-z0-9]+", t) if w not in _TITLE_STOP}


def titles_match(a: str, b: str, threshold: float = TITLE_SIM) -> bool:
    """Token-set (Jaccard) similarity of two titles >= threshold, and the same seniority/level words on both sides
    ("Senior Engineer" != "Engineer", "Analyst II" != "Analyst")."""
    ta, tb = title_tokens(a), title_tokens(b)
    if not ta or not tb:
        return False
    if {_LEVELS[w] for w in ta if w in _LEVELS} != {_LEVELS[w] for w in tb if w in _LEVELS}:
        return False
    return len(ta & tb) / len(ta | tb) >= threshold


_RANK = {"intern": 0, "entry": 0, "graduate": 0, "junior": 0, "associate": 0, "1": 0, "2": 1, "3": 2,
         "senior": 2, "4": 3, "lead": 3, "staff": 3, "5": 4, "principal": 4, "director": 5, "head": 5, "vp": 6,
         "chief": 7}


def _rank(title: str) -> int:
    return max((_RANK[w] for w in title_tokens(title) if w in _RANK), default=0)


def more_senior(found: str, wanted: str) -> bool:
    """True when the found posting's title is a higher level than the rated row's ("Senior Software Engineer" for a
    "Software Engineer - New Grad" row). Only checked when the found title is known."""
    return bool(str(found or "").strip()) and _rank(found) > _rank(wanted)


class LevelMismatch(Exception):
    """An id match whose live title is more senior than the rated row: flagged, never written."""

    def __init__(self, url: str, title: str):
        super().__init__(f"id match is more senior: {title!r} at {url}")
        self.url, self.title = url, title


def _check_level(row: dict, url: str, found_title: str) -> None:
    if more_senior(found_title, row.get("title", "")):
        raise LevelMismatch(url, found_title)


def _loc_tokens(loc: str) -> set[str]:
    return {w for w in re.findall(r"[a-z0-9]+", str(loc or "").lower()) if w not in _LOC_STOP}


def match_posting(row: dict, posts: list[dict]) -> dict | None:
    """The single posting whose title matches the row's. With several equal-title postings, location overlap picks
    one; anything still ambiguous (or no match) is None."""
    hits = [p for p in posts if titles_match(row.get("title", ""), p.get("title", ""))]
    if len(hits) > 1:
        want = _loc_tokens(row.get("location", ""))
        hits = [p for p in hits if want & _loc_tokens(p.get("location", ""))]
    return hits[0] if len(hits) == 1 else None


# ── per-ATS verification ─────────────────────────────────────────────────────

def _page_text(rs: Resolver, url: str) -> str | None:
    r = rs.get(url)
    if r is None or r.status_code != 200:
        return None
    return extract_readable(r.text)


def _verify_post(rs: Resolver, row: dict, board: dict, post: dict) -> str | None:
    """Live check of a matched posting plus the company-name check; returns the URL to write, or None."""
    ats, slug, strict = board["ats"], board["slug"], bool(board.get("weak"))
    url = post.get("url") or ""
    if ats == "greenhouse":
        data = rs.get_json(f"https://boards-api.greenhouse.io/v1/boards/{slug}/jobs/{post['id']}")
        if not data or not data.get("absolute_url"):
            return None
        cand = {"description": html_to_text(data.get("content") or ""), "url": f"{data['absolute_url']} {slug}"}
        if not _mentions_company(row, cand, str(data.get("title", "")), strict):
            return None
        _check_level(row, str(data["absolute_url"]), str(data.get("title", "")))
        return str(data["absolute_url"])
    if not url:
        return None
    text = _page_text(rs, url)
    if text is None:
        return None
    return url if _mentions_company(row, {"description": text, "url": url}, post.get("company", ""), strict) \
        else None


# ── resolution paths ─────────────────────────────────────────────────────────

def _try_id(rs: Resolver, row: dict, kind: str, slug: str, jid: str, strict: bool) -> str | None:
    """A posting with a known ATS id on a candidate board, fetched directly (no listing needed)."""
    if kind == "greenhouse":
        post = {"id": jid, "url": ""}
    else:
        host = "jobs.lever.co" if kind == "lever" else "jobs.ashbyhq.com"
        post = {"id": jid, "url": f"https://{host}/{slug}/{jid}"}
    return _verify_post(rs, row, {"ats": kind, "slug": slug, "weak": strict}, post)


def _resolve_by_id(rs: Resolver, row: dict, kind: str, jid: str) -> str | None:
    co = ckey(row.get("company", ""))
    tried: set[str] = set()
    known = [b["slug"] for b in rs.known_boards(row) if b["ats"] == kind]
    cached = rs.cache_get(f"{kind}:{co}") if co else None
    for slug in [*known, *[b["slug"] for b in cached or []]]:
        if slug not in tried:
            tried.add(slug)
            if url := _try_id(rs, row, kind, slug, jid, False):
                return url
    if tried or cached is not None or not co:
        return None  # board known (posting gone) or a fresh miss: no probing
    rs.spend_probe()
    for slug in slug_candidates(row.get("company", "")):
        weak = is_weak_slug(row.get("company", ""), slug)
        if url := _try_id(rs, row, kind, slug, jid, weak):
            rs.cache_put(f"{kind}:{co}", [{"ats": kind, "slug": slug, "site": ""}])
            return url
    rs.cache_put(f"{kind}:{co}", [])
    return None


def _workday_board(rs: Resolver, row: dict, tenant: str) -> tuple[str, str] | None:
    tenant = tenant.lower()
    known = rs.idx.get(("workday", tenant))
    if known:
        return known
    for b in rs.known.get(ckey(row.get("company", "")), []):
        if b["ats"] == "workday" and b["slug"].lower().split(".")[0] == tenant and b.get("site"):
            return b["slug"].lower(), b["site"]
    cached = rs.cache_get(f"wd:{tenant}")
    if cached is not None:
        return (cached[0]["slug"], cached[0]["site"]) if cached else None
    rs.spend_probe()
    found = discover_workday(rs, tenant)
    rs.cache_put(f"wd:{tenant}", [{"ats": "workday", "slug": found[0], "site": found[1]}] if found else [])
    return found


def _resolve_workday(rs: Resolver, row: dict, tenant: str, req: str) -> str | None:
    if not req or not tenant:
        return None
    board = _workday_board(rs, row, tenant)
    if not board:
        return None
    host, site = board
    path = next((p["id"] for p in _wd_search(rs, host, site, req) if req.lower() in p["id"].lower()), "")
    return _wd_verify(rs, row, host, site, path) if path else None


def _discover_any(rs: Resolver, row: dict, hint: str) -> list[dict]:
    """Boards that exist for the company, found by probing slug candidates (the hinted ATS first, or Workday
    tenants when the row says workday). Boards with no postings do not count."""
    name = row.get("company", "")
    cands = slug_candidates(name)
    found: list[dict] = []
    if hint == "workday":
        for tenant in dict.fromkeys(c.replace("-", "") for c in cands[:3]):
            wd = discover_workday(rs, tenant)
            if wd:
                found.append({"ats": "workday", "slug": wd[0], "site": wd[1], "weak": is_weak_slug(name, tenant)})
                break
        return found
    order = list(dict.fromkeys([hint, *SLUG_ATS])) if hint in SLUG_ATS else list(SLUG_ATS)
    for slug in cands:
        weak = is_weak_slug(name, slug)
        for ats in order:
            if rs.postings({"ats": ats, "slug": slug, "site": ""}):
                found.append({"ats": ats, "slug": slug, "site": "", "weak": weak})
        if found:
            break
    return found


def _resolve_by_title(rs: Resolver, row: dict, hint: str) -> str | None:
    """Rows without an ATS id (Indeed `indeed:<hex>` keys): find the company's board, then one unambiguous
    posting with the same title."""
    co = ckey(row.get("company", ""))
    if not co or not str(row.get("title", "")).strip():
        return None
    boards = rs.known_boards(row)
    if not boards:
        cached = rs.cache_get(f"any:{co}")
        if cached is None:
            rs.spend_probe()
            cached = _discover_any(rs, row, hint)
            rs.cache_put(f"any:{co}", cached)
        boards = cached
    boards = sorted(boards, key=lambda b: b["ats"] != hint)
    matches: list[tuple[dict, dict]] = []
    for b in boards:
        if b["ats"] == "workday":
            host, site = b["slug"], b.get("site", "")
            posts = _wd_search(rs, host, site, str(row.get("title", ""))) if site else []
        else:
            posts = rs.postings(b) or []
        m = match_posting(row, posts)
        if m:
            matches.append((b, m))
    if len(matches) != 1:
        return None  # nothing, or the same title on several boards: not unambiguous
    b, m = matches[0]
    if b["ats"] == "workday":
        return _wd_verify(rs, row, b["slug"], b["site"], m["id"], bool(b.get("weak")))
    return _verify_post(rs, row, b, m)


def resolve_link(row: dict, idx: dict, rs: Resolver | None = None) -> str | None:
    """The company's own posting URL for an aggregator row, verified, or None. Never fetches the aggregator."""
    rs = rs or Resolver(idx, max_probes=0, known={})
    kind, _, rest = str(row.get("job_key", "")).partition(":")
    kind = kind.lower()
    if kind == "workday":
        tenant, _, req = rest.partition(":")
        return _resolve_workday(rs, row, tenant, req)
    if kind == "greenhouse" and rest.isdigit():
        return _resolve_by_id(rs, row, kind, rest)
    if kind in ("lever", "ashby") and rest:
        return _resolve_by_id(rs, row, kind, rest.lower())
    hint = kind if kind in ("smartrecruiters", "workable") else str(row.get("ats", "")).strip().lower()
    return _resolve_by_title(rs, row, hint if hint in (*SLUG_ATS, "workday") else "")


def order_link_rows(rows: list[dict], rs: Resolver) -> list[dict]:
    """Rows likely to resolve first: ATS-keyed, then rows whose company's board is already known or cached, then
    unknown companies (these cost a probe), then companies cached as having no board."""
    def rank(r: dict) -> int:
        if str(r.get("job_key", "")).partition(":")[0].lower() in ID_KINDS:
            return 0
        cached = rs.cache_get(f"any:{ckey(r.get('company', ''))}")
        if rs.known_boards(r) or cached:
            return 1
        return 3 if cached is not None else 2
    return sorted(rows, key=rank)  # stable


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
              max_minutes: float | None = DEFAULT_MAX_MINUTES, clock=time.monotonic,
              max_probes: int = DEFAULT_MAX_PROBES, cache_path: Path | None = None) -> dict:
    state_path = state_path or LINK_STATE_FILE
    cache_path = cache_path or BOARD_CACHE_FILE
    at = q.now()
    tab = q.need_tab(sh, "Jobs")
    state = load_state(state_path)
    rs = Resolver(board_index(tab.rows), load_state(cache_path), at, max_probes)
    todo = order_link_rows(select_link_rows(tab.rows, state, at), rs)[:max(0, max_n)]
    resolved, failed, deferred = 0, 0, 0
    attempted = 0
    flagged: list[dict] = []
    out_of_time = False
    writes = 0
    deadline = clock() + max_minutes * 60 if max_minutes else None

    def save() -> None:
        if rs.dirty:
            save_state(cache_path, rs.cache)  # the board cache is fine to fill even on a dry run
            rs.dirty = False
        if not dry_run:
            save_state(state_path, state)

    try:
        for row in todo:
            if deadline is not None and clock() >= deadline:
                out_of_time = True
                break
            attempted += 1
            try:
                new_url = resolve_link(row, rs.idx, rs)
            except ProbeBudget:
                attempted -= 1
                deferred += 1
                continue  # waits for the next run; retry state untouched
            except HostBlocked as e:
                print(f"   {e}: stopped", flush=True)
                continue
            except LevelMismatch as e:
                flagged.append({"job_key": row["job_key"], "url": e.url, "title": e.title})
                print(f"   {row['job_key']}: link not swapped, {e}", flush=True)
                state[row["job_key"]] = {"n": GIVE_UP_AFTER, "t": q.iso(at), "flag": e.url, "flag_title": e.title}
                continue
            except Exception as e:  # noqa: BLE001 - one bad lookup must not stop the run
                print(f"   {row['job_key']}: {e}", flush=True)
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
                save()
    finally:
        writes += tab.flush(dry_run)
        save()
    return {"candidates": len(todo), "attempted": attempted, "resolved": resolved, "failed": failed,
            "blocked": dict(rs.blocked), "cell_writes": writes, "dry_run": dry_run, "out_of_time": out_of_time,
            "probes": rs.probes, "deferred": deferred, "flagged": flagged}


def links_summary(res: dict) -> str:
    tag = " (dry run: nothing written)" if res["dry_run"] else ""
    tag += " (time budget used up)" if res.get("out_of_time") else ""
    lines = [f"resolve_links: attempted {res['attempted']} of {res['candidates']} aggregator rows; "
             f"resolved {res['resolved']}, unresolved {res['failed']}{tag}",
             f"  board probes {res.get('probes', 0)}; deferred for the probe cap {res.get('deferred', 0)}"]
    if res["blocked"]:
        lines.append("  stopped hosts: " + "; ".join(f"{h} ({why})" for h, why in sorted(res["blocked"].items())))
    for f in res.get("flagged") or []:
        lines.append(f"  flagged, not swapped (match is more senior): {f['job_key']} -> {f['title']} {f['url']}")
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
    ap.add_argument("--max-probes", type=int, default=DEFAULT_MAX_PROBES,
                    help=f"--resolve-links: companies to probe for a board per run (default {DEFAULT_MAX_PROBES})")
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
        print(links_summary(run_links(sh, args.max, args.dry_run, max_minutes=args.max_minutes,
                                  max_probes=args.max_probes)), flush=True)
        return 0
    print(summary(run(sh, args.max, args.dry_run, max_minutes=args.max_minutes)), flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
