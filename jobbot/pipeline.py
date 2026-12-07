"""One scraper run: scrape -> condense -> filter -> history -> enrich -> write -> email."""

from __future__ import annotations

import pickle
import random
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path

from jobbot import config, dedup, filters, flags, salary
from jobbot.companies import get_matcher
from jobbot.runlog import RunLog
from jobbot.sinks import digest_email, sheet, supabase
from jobbot.sources import ashby, greenhouse, jobspy_src, lever
from jobbot.sources.common import load_boards

ATS_MODULES = {"greenhouse": greenhouse, "lever": lever, "ashby": ashby}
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

def scrape_ats(log: RunLog) -> list[dict]:
    jobs: list[dict] = []
    counts: dict[str, int] = {}
    for board in load_boards():
        mod = ATS_MODULES.get(board["ats"].lower())
        if mod is None:
            print(f"   skipping {board['company']}: no fetcher for ats '{board['ats']}' yet", flush=True)
            continue
        try:
            got = mod.fetch(board)
        except Exception as e:  # noqa: BLE001 - one broken board must not stop the run
            log.error(f"{board['ats']} {board['company']} ({board['slug_or_tenant']}): {e}")
            continue
        counts[board["ats"]] = counts.get(board["ats"], 0) + len(got)
        jobs.extend(got)
    for name, n in counts.items():
        log.source(name, n)
    return jobs


def scrape(modes: list[str], slot: str, log: RunLog) -> list[dict]:
    jobs: list[dict] = []
    if "ats" in modes:
        jobs += scrape_ats(log)
    if "boards" in modes:
        jobs += jobspy_src.scrape(slot, log)
    if "lists" in modes:
        print("lists sources arrive in M2; skipping.", flush=True)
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
    log.drop("not_full_time_detail", not_ft)
    log.drop("experience_detail", exp)
    return kept


def enrich(jobs: list[dict], log: RunLog, matcher) -> list[dict]:
    jobs = enrich_linkedin(jobs, log)
    for job in jobs:
        if job["source"] == "greenhouse" and not salary.has_salary(job):
            try:
                greenhouse.enrich_pay(job)
            except Exception as e:  # noqa: BLE001
                print(f"   greenhouse pay {job.get('native_key')}: {e}", flush=True)
    now = _now_iso()
    for job in jobs:
        desc = job.get("description") or ""
        if not salary.has_salary(job) and desc:
            pay = salary.from_text(desc)
            if pay and pay.get("salary_min") is not None:
                job.update(pay)
        job["flags"] = list(dict.fromkeys([*(job.get("flags") or []), *flags.tag(desc)]))
        job["is_priority"] = matcher.is_priority(job["company"])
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


# ── main run ─────────────────────────────────────────────────────────────────

def run(modes: list[str], slot: str = "all", dry_run: bool = False, email: bool = False,
        save_raw: str | None = None, load_raw: str | None = None) -> int:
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
        jobs = scrape(modes, slot, log)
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
    else:
        print("WARNING: Sheet not configured.", flush=True)
    log.stage("after_history", len(jobs))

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
                    sheet.append_run(sh, log.runs_row(written))
            except Exception as e:  # noqa: BLE001
                log.error(f"write failed: {e}")
                fatal = True
        # 8. email
        if email and jobs and not fatal:
            digest_email.send_digest(jobs)

    # 9. summary
    print(log.summary(), flush=True)
    return 1 if fatal else 0
