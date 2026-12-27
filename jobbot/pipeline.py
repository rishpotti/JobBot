"""One scraper run: scrape -> condense -> filter -> history -> enrich -> write -> email."""

from __future__ import annotations

import pickle
import random
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from pathlib import Path

from jobbot import config, dedup, details, filters, flags, salary
from jobbot.companies import get_matcher
from jobbot.runlog import RunLog
from jobbot.sinks import digest_email, sheet, supabase
from jobbot.sources import (
    ashby,
    greenhouse,
    hn,
    jobspy_src,
    landedjobs,
    lever,
    simplify,
    smartrecruiters,
    speedyapply,
    workable,
    workday,
    yc,
    zapply,
)
from jobbot.sources.common import RateLimited, fetch_boards, load_boards

ATS_MODULES = {"greenhouse": greenhouse, "lever": lever, "ashby": ashby, "workday": workday,
               "smartrecruiters": smartrecruiters, "workable": workable}
# Sources whose list endpoint lacks the description or pay; they expose fetch_detail(job) -> bool.
DETAIL_MODULES = {"greenhouse": greenhouse, "workday": workday,
                  "smartrecruiters": smartrecruiters, "workable": workable}
LIST_SOURCES = {"simplify": simplify, "speedyapply": speedyapply, "zapply": zapply,
                "hn": hn, "landedjobs": landedjobs}
VALID_MODES = ("ats", "boards", "lists", "all", "digest")
PREVIEW_ROWS = 15


def parse_modes(text: str) -> list[str]:
    modes = [m.strip().lower() for m in text.split(",") if m.strip()]
    bad = [m for m in modes if m not in VALID_MODES]
    if bad or not modes:
        raise ValueError(f"invalid --mode {text!r}; use a comma list of {', '.join(VALID_MODES)}")
    if "all" in modes:
        modes = ["ats", "boards", "lists"]
    return list(dict.fromkeys(modes))


def sheet_configured() -> bool:
    return bool(config.env("JOBS_SHEET_ID")) and bool(
        config.env("GOOGLE_SERVICE_ACCOUNT") or config.env("GOOGLE_SERVICE_ACCOUNT_FILE"))


def supabase_configured() -> bool:
    return bool(config.env("SUPABASE_URL")) and bool(config.env("SUPABASE_SERVICE_KEY"))


def _now_iso() -> str:
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


# ── scraping ─────────────────────────────────────────────────────────────────

def parse_ats_filter(text: str | None) -> set[str] | None:
    if not text:
        return None
    wanted = {a.strip().lower() for a in text.split(",") if a.strip()}
    bad = wanted - set(ATS_MODULES)
    if bad or not wanted:
        raise ValueError(f"invalid --ats {text!r}; use a comma list of {', '.join(ATS_MODULES)}")
    return wanted


def scrape_ats(log: RunLog, only: set[str] | None = None) -> list[dict]:
    boards = [b for b in load_boards() if not only or b["ats"].lower() in only]
    print(f"Polling {len(boards)} ATS boards...", flush=True)
    return fetch_boards(boards, ATS_MODULES, log)


def yc_slice(companies: list[dict], slot: str) -> list[dict]:
    """Deterministic third of the YC companies for boards slot 1-3 (all of them for any other slot)."""
    ordered = sorted(companies, key=lambda c: c["slug"])
    if slot in ("1", "2", "3"):
        return ordered[int(slot) - 1::3]
    return ordered


def scrape_lists(slot: str, log: RunLog) -> list[dict]:
    jobs: list[dict] = []
    for name, mod in LIST_SOURCES.items():
        try:
            jobs += mod.fetch(log)
        except Exception as e:  # noqa: BLE001 - one broken list must not stop the run
            log.error(f"{name}: {e}")
    try:
        from jobbot import boards
        todo = yc_slice(yc.companies_without_board(yc.load_companies(), boards.load_all()), slot)
        print(f"YC Work at a Startup: {len(todo)} companies (slot {slot}).", flush=True)
        jobs += yc.fetch_waas_jobs(log, companies=todo)
    except Exception as e:  # noqa: BLE001
        log.error(f"yc: {e}")
    return jobs


def scrape(modes: list[str], slot: str, log: RunLog, ats: set[str] | None = None) -> list[dict]:
    jobs: list[dict] = []
    if "ats" in modes:
        jobs += scrape_ats(log, ats)
    if "boards" in modes:
        jobs += jobspy_src.scrape(slot, log)
    if "lists" in modes:
        jobs += scrape_lists(slot, log)
    return jobs


# ── enrichment ───────────────────────────────────────────────────────────────

def enrich_linkedin(jobs: list[dict], log: RunLog) -> list[dict]:
    """Fetches LinkedIn descriptions for new rows; drops rows the detail page rules out."""
    todo = [j for j in jobs if j["source"] == "linkedin" and not j.get("description")]
    if len(todo) > config.LINKEDIN_DETAIL_MAX:
        print(f"Capping LinkedIn description fetches at {config.LINKEDIN_DETAIL_MAX} of {len(todo)}.", flush=True)
        todo = todo[:config.LINKEDIN_DETAIL_MAX]
    print(f"Fetching {len(todo)} LinkedIn descriptions...", flush=True)
    fetched: set[int] = set()
    for i, job in enumerate(todo):
        if i:
            time.sleep(random.uniform(*config.LINKEDIN_DETAIL_SLEEP))
        try:
            if jobspy_src.fetch_linkedin_details(job):
                fetched.add(id(job))
        except jobspy_src.RateLimited:
            log.error(f"linkedin detail fetch rate limited after {i} of {len(todo)}; "
                      "remaining rows keep empty descriptions")
            break
    return _recheck(jobs, fetched, log, "detail")


def _plan_details(jobs: list[dict]) -> list[tuple[dict, str, dict]]:
    """(job, route name, probe) for new rows worth a detail fetch; ATS pollers use their own module."""
    plan = []
    for j in jobs:
        if j["source"] in DETAIL_MODULES:
            if not j.get("description") or not salary.has_salary(j):
                plan.append((j, j["source"], j))
        elif j["source"] != "linkedin" and (not j.get("description") or not salary.has_salary(j)):
            name, probe = details.route(j)
            if probe is not None:
                plan.append((j, name, probe))
    return plan


def enrich_details(jobs: list[dict], log: RunLog) -> list[dict]:
    """
    Fetches descriptions and pay for new rows, concurrently (per-host throttling lives in
    common.http_*), up to DETAIL_FETCH_MAX per run. ATS poller rows use their module; list rows
    are routed by URL (details.route) to the posting's own ATS or its JSON-LD. A RateLimited
    stops further calls on that route. Rows the detail page rules out are dropped.
    """
    details.reset()
    plan = _plan_details(jobs)
    if len(plan) > config.DETAIL_FETCH_MAX:
        print(f"Capping detail fetches at {config.DETAIL_FETCH_MAX} of {len(plan)}; "
              "the rest keep what the list gave them.", flush=True)
        plan = plan[:config.DETAIL_FETCH_MAX]
    stopped: set[str] = set()
    fetched: set[int] = set()
    counts: dict[str, int] = {}
    lock = threading.Lock()

    def work(item: tuple[dict, str, dict]) -> None:
        job, name, probe = item
        if name in stopped:
            return
        try:
            ok = details.fetch(name, probe)
        except RateLimited:
            with lock:
                if name not in stopped:
                    stopped.add(name)
                    log.error(f"{name} detail fetch rate limited; remaining rows keep what they have")
            return
        except Exception as e:  # noqa: BLE001
            print(f"   {name} detail {job.get('native_key')}: {e}", flush=True)
            return
        if ok:
            if probe is not job:
                details.merge(job, probe)
            with lock:
                fetched.add(id(job))
                counts[name] = counts.get(name, 0) + 1

    print(f"Fetching {len(plan)} detail pages...", flush=True)
    if plan:
        with ThreadPoolExecutor(max_workers=8) as ex:
            list(ex.map(work, plan))
    none = sum(1 for j in jobs if j["source"] != "linkedin" and not j.get("description")
               and id(j) not in fetched)
    routes = " ".join(f"{k}={v}" for k, v in sorted(counts.items()))
    n = len(jobs) or 1
    with_desc = sum(1 for j in jobs if j.get("description"))
    print(f"detail {routes or 'nothing fetched'} none={none}; "
          f"description {with_desc}/{len(jobs)} ({100 * with_desc // n}%)", flush=True)
    return _recheck(jobs, fetched, log, "ats_detail")


def _recheck(jobs: list[dict], fetched: set[int], log: RunLog, suffix: str) -> list[dict]:
    """Drops fetched rows whose detail shows they are not full time or need too much experience."""
    kept, not_ft, exp = [], 0, 0
    for job in jobs:
        if id(job) in fetched:
            if not filters._is_full_time(job.get("job_type")):
                not_ft += 1
                continue
            if not filters.passes_experience(job):
                exp += 1
                continue
        kept.append(job)
    log.drop(f"not_full_time_{suffix}", not_ft)
    log.drop(f"experience_{suffix}", exp)
    return kept


def enrich(jobs: list[dict], log: RunLog, matcher) -> list[dict]:
    jobs = enrich_linkedin(jobs, log)
    jobs = enrich_details(jobs, log)
    now = _now_iso()
    for job in jobs:
        desc = job.get("description") or ""
        if not salary.has_salary(job) and desc:
            pay = salary.from_text(desc)
            if pay and pay.get("salary_min") is not None:
                job.update(pay)
        job["flags"] = list(dict.fromkeys([*(job.get("flags") or []), *flags.tag(desc)]))
        job["is_priority"] = matcher.is_priority(job["company"])
        job["yc_batch"] = job.get("yc_batch") or matcher.yc_batch(job["company"])
        job["scraped_at"] = now
        job["status"] = "new"
    return jobs


def coverage(jobs: list[dict]) -> str:
    n = len(jobs) or 1
    with_salary = sum(1 for j in jobs if salary.has_salary(j))
    with_desc = sum(1 for j in jobs if j.get("description"))
    return (f"salary {with_salary}/{len(jobs)} ({100 * with_salary // n}%), "
            f"description {with_desc}/{len(jobs)} ({100 * with_desc // n}%)")


def _salary_str(job: dict) -> str:
    if job.get("salary_min") is None:
        return "-"
    return f"{job['salary_min']:.0f}-{job['salary_max']:.0f} {job.get('salary_currency', '')}"


def print_preview(jobs: list[dict]) -> None:
    print(f"First {min(PREVIEW_ROWS, len(jobs))} of {len(jobs)} new rows:", flush=True)
    for j in jobs[:PREVIEW_ROWS]:
        print("  " + " :: ".join([
            j["company"], j["title"], j["location"], j["match_type"], _salary_str(j),
            ",".join(j["flags"]) or "-", j["job_key"]]), flush=True)


# ── digest mode ──────────────────────────────────────────────────────────────

def is_fresh(job: dict, today=None) -> bool:
    """False only when posted_at is a valid date older than MAX_POSTING_AGE_DAYS."""
    try:
        posted = datetime.strptime(str(job.get("posted_at") or "")[:10], "%Y-%m-%d").date()
    except ValueError:
        return True
    today = today or datetime.now(UTC).date()
    return (today - posted).days <= config.MAX_POSTING_AGE_DAYS


def run_digest(dry_run: bool) -> int:
    if not sheet_configured():
        print("Sheet not configured; cannot build the digest.", flush=True)
        return 1
    since = (datetime.now(UTC) - timedelta(hours=24)).strftime("%Y-%m-%dT%H:%M:%SZ")
    rows = sheet.read_jobs_since(sheet.open_sheet(), since)
    if not rows:
        print("Digest: no rows from the last 24 hours; nothing to send.", flush=True)
        return 0
    if dry_run:
        print(f"Digest (dry run): would email {len(rows)} rows.", flush=True)
        return 0
    return 0 if digest_email.send_digest(rows) else 1


def record_run(sh, row: dict) -> None:
    """Records one scraper run (a Runs-tab row from RunLog.runs_row) where Runs live: the Sheet's Runs tab, written
    exactly as before, unless JOBBOT_STORE_RUNS (or JOBBOT_STORE) names another backend, which gets it through the
    run store's import path, the same one `scripts.migrate runs` uses, so its rows match the migrated ones."""
    from jobbot.store import Run, backend_for, make_store

    backend = backend_for("runs")
    if backend == "sheet":
        sheet.append_run(sh, row)
        return
    errors, sources = str(row.get("errors") or ""), str(row.get("sources") or "")
    run = Run(mode=str(row.get("mode") or ""), status="error" if errors or "status=error" in sources else "ok",
              run_at=str(row.get("run_at") or ""), slot=str(row.get("slot") or ""), sources=sources,
              filters=str(row.get("filters") or ""), rows_written=int(row.get("rows_written") or 0), errors=errors,
              duration_s=int(row.get("duration_s") or 0))
    make_store("runs", backend, sh=sh).import_many([run])


# ── main run ─────────────────────────────────────────────────────────────────

def run(modes: list[str], slot: str = "all", dry_run: bool = False, email: bool = False,
        save_raw: str | None = None, load_raw: str | None = None,
        ats: set[str] | None = None) -> int:
    """Returns the process exit code (0 ok, 1 fatal error)."""
    if modes == ["digest"]:
        return run_digest(dry_run)
    modes = [m for m in modes if m != "digest"]

    log = RunLog(",".join(modes), slot)
    matcher = get_matcher()
    fatal = False

    # 1. scrape (or load)
    if load_raw:
        with open(load_raw, "rb") as f:
            jobs = pickle.load(f)
        print(f"Loaded {len(jobs)} raw rows from {load_raw}.", flush=True)
        for src in sorted({j["source"] for j in jobs}):
            log.source(src, sum(1 for j in jobs if j["source"] == src))
    else:
        jobs = scrape(modes, slot, log, ats) if ats else scrape(modes, slot, log)
    if save_raw:
        Path(save_raw).parent.mkdir(parents=True, exist_ok=True)
        with open(save_raw, "wb") as f:
            pickle.dump(jobs, f)
        print(f"Saved {len(jobs)} raw rows to {save_raw}.", flush=True)
    log.stage("raw", len(jobs))

    # 2. condense
    jobs = dedup.condense(jobs, matcher)
    log.stage("after_dedup", len(jobs))

    # 3. location
    in_region = [j for j in jobs if filters._is_target_location(j["location"])]
    log.drop("location", len(jobs) - len(in_region))
    jobs = in_region
    for j in jobs:
        j["region"] = filters.location_region(j["location"])

    # 3b. freshness: drop postings with a known date older than MAX_POSTING_AGE_DAYS
    fresh = [j for j in jobs if is_fresh(j)]
    log.drop("stale_posting", len(jobs) - len(fresh))
    jobs = fresh

    # 4. filters
    jobs = filters.filter_jobs(jobs, log, matcher)

    # 5. history
    sb_client = None
    if supabase_configured():
        sb_client = supabase.get_client()
        if sb_client is None:
            log.error("Supabase is configured but the client could not be created; aborting without writing")
            print(log.summary(), flush=True)
            return 1
        try:
            history = supabase.load_history(sb_client, matcher)
        except Exception as e:  # noqa: BLE001
            log.error(f"history unavailable ({e}); aborting without writing")
            print(log.summary(), flush=True)
            return 1
        jobs = supabase.drop_seen(jobs, history, matcher, log)
    else:
        print("WARNING: Supabase not configured; no history dedup.", flush=True)
    sh = None
    if sheet_configured():
        try:
            sh = sheet.open_sheet()
            seen = sheet.existing_keys(sh)
        except Exception as e:  # noqa: BLE001
            log.error(f"sheet unavailable ({e}); aborting without writing")
            print(log.summary(), flush=True)
            return 1
        before = len(jobs)
        jobs = [j for j in jobs if j["job_key"] not in seen]
        print(f"Sheet already holds {before - len(jobs)} of these rows.", flush=True)
        try:
            jobs, same_role = sheet.drop_known_roles(sh, jobs, matcher, dry_run=dry_run)
        except Exception as e:  # noqa: BLE001
            log.error(f"sheet role check failed ({e}); aborting without writing")
            print(log.summary(), flush=True)
            return 1
        print(f"Sheet already holds the same company + title (other location) for {same_role} more.", flush=True)
    else:
        print("WARNING: Sheet not configured.", flush=True)
    log.stage("after_sheet_keys", len(jobs))

    # 6. enrich new rows only
    jobs = enrich(jobs, log, matcher)
    print(f"New rows: {len(jobs)}; {coverage(jobs)}", flush=True)

    # 7. write
    written = 0
    if dry_run:
        print("DRY RUN: nothing written, no email.", flush=True)
        print_preview(jobs)
    else:
        if sh is None and not (email and sb_client is not None):
            log.error("Sheet not configured and no email fallback; refusing to write history "
                      "(jobs would be marked seen without being delivered)")
            fatal = True
        elif jobs or sh is not None:
            try:
                if sh is not None:
                    sheet.ensure_tabs(sh)
                    written = sheet.append_jobs(sh, jobs)
                    print(f"Sheet: appended {written} rows.", flush=True)
                if sb_client is not None and jobs:
                    supabase.write_history(sb_client, jobs)
                if sh is not None:
                    record_run(sh, log.runs_row(written))
            except Exception as e:  # noqa: BLE001
                log.error(f"write failed: {e}")
                fatal = True
        # 8. email
        if email and jobs and not fatal:
            digest_email.send_digest(jobs)

    # 9. summary
    print(log.summary(), flush=True)
    return 1 if fatal else 0
