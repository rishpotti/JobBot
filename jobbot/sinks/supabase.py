"""Supabase history: what has already been scraped (dedup across runs)."""

from __future__ import annotations

import time
from dataclasses import dataclass, field
from datetime import date

from jobbot import config, dedup

TABLE = "pending_jobs"
PAGE = 1000
WRITE_CHUNK = 500
# Waits before re-reading a history page after a timeout or a 5xx (a short database blip behind the REST API).
READ_WAITS: tuple[float, ...] = (10.0, 30.0)
_sleep = time.sleep


def _transient(e: Exception) -> bool:
    """A timeout, a dropped connection or a 5xx from the gateway: worth another try. Anything else is not."""
    import httpx

    if isinstance(e, httpx.TransportError):  # ReadTimeout, ConnectError, RemoteProtocolError, ...
        return True
    code = str(getattr(e, "code", "") or "")
    return code.startswith("5") or "522" in str(e) or "503" in str(e)


def _execute_retrying(query):
    for attempt in range(len(READ_WAITS) + 1):
        try:
            return query.execute()
        except Exception as e:
            if attempt == len(READ_WAITS) or not _transient(e):
                raise
            print(f"history read failed ({type(e).__name__}); retry in {READ_WAITS[attempt]:.0f}s", flush=True)
            _sleep(READ_WAITS[attempt])
    raise AssertionError("unreachable")


def get_client():
    """Returns a Supabase client, or None (with the reason printed)."""
    url = config.env("SUPABASE_URL")
    key = config.env("SUPABASE_SERVICE_KEY")
    if not url or not key:
        print("SUPABASE_URL / SUPABASE_SERVICE_KEY not set; history disabled.", flush=True)
        return None
    try:
        from supabase import create_client

        return create_client(url, key)
    except Exception as e:  # noqa: BLE001
        print(f"Supabase client init failed: {e}", flush=True)
        return None


def _to_date(value) -> date | None:
    if isinstance(value, date):
        return value
    try:
        return date.fromisoformat(str(value)[:10])
    except ValueError:
        return None


@dataclass
class History:
    keys: set[str] = field(default_factory=set)
    urls: set[str] = field(default_factory=set)
    merge_seen: dict[tuple, date] = field(default_factory=dict)
    # merge_key -> ATS families (greenhouse, lever, ...) of the native ids seen under it; "" = no native id
    merge_ats: dict[tuple, set[str]] = field(default_factory=dict)

    def add_row(self, row: dict, matcher) -> None:
        if row.get("job_key"):
            self.keys.add(row["job_key"])
        if row.get("job_url"):
            self.urls.add(dedup.canonical_url(row["job_url"]))
        seen = _to_date(row.get("scraped_date"))
        if seen and row.get("title"):
            mk = dedup.merge_key(
                {"company": row.get("company") or "", "title": row.get("title") or "",
                 "location": row.get("location") or ""}, matcher)
            if seen > self.merge_seen.get(mk, date.min):
                self.merge_seen[mk] = seen
            self.merge_ats.setdefault(mk, set()).add(dedup.native_ats(row.get("job_key") or ""))

    def is_seen(self, job: dict, matcher, today: date | None = None) -> bool:
        today = today or date.today()
        if job.get("job_key") and job["job_key"] in self.keys:
            return True
        for field_name in ("url", "url_direct"):
            if job.get(field_name) and dedup.canonical_url(job[field_name]) in self.urls:
                return True
        mk = dedup.merge_key(job, matcher)
        seen = self.merge_seen.get(mk)
        if not (seen and (today - seen).days <= config.MERGE_WINDOW_DAYS):
            return False
        # same company/title/city is only "the same job" when an ATS-native id can't tell them apart: a new
        # native id from an ATS already seen under this key is a different requisition (its key isn't in
        # `keys`, or we'd have returned above).
        fam = dedup.native_ats(job.get("job_key") or "")
        fams = self.merge_ats.get(mk, {""})
        return not (fam and fam in fams)


def load_history(client, matcher) -> History:
    """Reads all of pending_jobs (paginated). Raises on failure; caller decides."""
    hist = History()
    start = 0
    while True:
        res = _execute_retrying(
            client.table(TABLE)
            .select("job_key, company, title, location, job_url, scraped_date")
            .order("job_key")
            .range(start, start + PAGE - 1)
        )
        rows = res.data or []
        for row in rows:
            hist.add_row(row, matcher)
        if len(rows) < PAGE:
            break
        start += PAGE
    print(f"History: {len(hist.keys)} keys, {len(hist.urls)} urls.", flush=True)
    return hist


def drop_seen(jobs: list[dict], history: History, matcher, log) -> list[dict]:
    today = date.today()
    kept = [j for j in jobs if not history.is_seen(j, matcher, today)]
    log.stage("after_history", len(kept))
    return kept


def write_history(client, jobs: list[dict]) -> None:
    """Inserts new jobs; existing job_keys are left untouched. Raises on failure."""
    today = date.today().isoformat()
    records = [
        {
            "job_key": j["job_key"],
            "scraped_date": today,
            "title": j.get("title", ""),
            "company": j.get("company", ""),
            "location": j.get("location", ""),
            "site": j.get("source", ""),
            "job_url": j.get("url", ""),
            "description": (j.get("description") or "")[: config.DESCRIPTION_MAX_CHARS],
            "is_priority": bool(j.get("is_priority")),
            "source": "scraper",
            "status": "pending",
        }
        for j in jobs
        if j.get("job_key")
    ]
    for i in range(0, len(records), WRITE_CHUNK):
        client.table(TABLE).upsert(
            records[i : i + WRITE_CHUNK], on_conflict="job_key", ignore_duplicates=True
        ).execute()
    print(f"History: wrote {len(records)} rows.", flush=True)
