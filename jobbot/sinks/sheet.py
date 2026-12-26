"""Google Sheet sink: the Jobs/Outreach/Questions/Runs/Archive tabs."""

from __future__ import annotations

import json
import math
from datetime import UTC, datetime

from jobbot import config

JOBS_COLUMNS = [
    "job_key", "scraped_at", "posted_at", "company", "title", "location", "region", "url", "ats",
    "source", "match_type", "is_priority", "yc_batch", "salary_min", "salary_max",
    "salary_currency", "salary_interval", "salary_source", "flags", "apply_channel",
    "description", "status", "fit_score", "pay_score", "priority", "fit_notes",
    "must_haves", "nice_to_haves", "missing_reqs", "tailor_decision", "coverage",
    "resume_file", "cover_letter_file", "guard", "contact_plan", "applied_at",
    "apply_notes", "needs_human_reason", "confirmation", "record_file", "outcome",
    "outcome_date", "my_notes", "rated_at", "hot", "hot_notified", "source_url",
]
SCRAPER_COLUMNS = JOBS_COLUMNS[: JOBS_COLUMNS.index("description") + 1]

OUTREACH_COLUMNS = [
    "job_key", "company", "name", "role", "profile_url", "tie", "channel", "email",
    "email_confidence", "email_source", "draft_note", "draft_followup", "status",
    "sent_on", "follow_up_on", "priority", "email_subject", "linkedin_message", "connection_note",
    "gmail_draft_id", "drafted_on", "followup_draft_id",
]
QUESTIONS_COLUMNS = [
    "asked_at", "job_key", "company", "question", "field_type", "options", "answer",
    "copied_to_bank",
]
RUNS_COLUMNS = [
    "run_at", "mode", "slot", "sources", "filters", "rows_written", "errors", "duration_s",
]

TABS: dict[str, list[str]] = {
    "Jobs": JOBS_COLUMNS,
    "Outreach": OUTREACH_COLUMNS,
    "Questions": QUESTIONS_COLUMNS,
    "Runs": RUNS_COLUMNS,
    "Archive": JOBS_COLUMNS,
}


def open_sheet():
    """The spreadsheet every script uses. With JOBBOT_STORE_JOBS=pg (phase 2) its Jobs and Archive tabs are served
    from Postgres (jobbot.store.jobs_pg.HybridSheet) and the other tabs from the Google Sheet; otherwise it is the
    Google Sheet itself."""
    from jobbot.store.jobs_schema import jobs_backend

    if jobs_backend() == "pg":
        from jobbot.store.jobs_pg import HybridSheet

        return HybridSheet(open_google_sheet)
    return open_google_sheet()


def open_google_sheet():
    """Opens the Google spreadsheet named by JOBS_SHEET_ID with the service account (always the real Sheet: the
    Jobs migration and the Sheet mirror use this directly)."""
    import gspread
    from gspread.http_client import BackOffHTTPClient

    sheet_id = config.env("JOBS_SHEET_ID")
    if not sheet_id:
        raise RuntimeError("JOBS_SHEET_ID is not set")
    # BackOffHTTPClient retries 429 (per-minute read/write quota) and 5xx with exponential backoff instead of failing
    raw = config.env("GOOGLE_SERVICE_ACCOUNT")
    if raw:
        gc = gspread.service_account_from_dict(json.loads(raw), http_client=BackOffHTTPClient)
    else:
        path = config.env("GOOGLE_SERVICE_ACCOUNT_FILE")
        if not path:
            raise RuntimeError("Set GOOGLE_SERVICE_ACCOUNT or GOOGLE_SERVICE_ACCOUNT_FILE")
        gc = gspread.service_account(filename=path, http_client=BackOffHTTPClient)
    return gc.open_by_key(sheet_id)


def _find(sh, title: str):
    for ws in sh.worksheets():
        if ws.title == title:
            return ws
    return None


def _is_empty(ws) -> bool:
    return not any(str(c).strip() for row in ws.get_all_values() for c in row)


def ensure_tabs(sh) -> None:
    """Creates missing tabs (header + frozen row); appends missing header columns."""
    if _find(sh, "Jobs") is None:
        sheet1 = _find(sh, "Sheet1")
        if sheet1 is not None and _is_empty(sheet1):
            sheet1.update_title("Jobs")
            print("Renamed empty Sheet1 to Jobs.", flush=True)

    for title, columns in TABS.items():
        ws = _find(sh, title)
        if ws is None:
            ws = sh.add_worksheet(title=title, rows=1000, cols=max(len(columns), 26))
            ws.update(values=[columns], range_name="A1")
            ws.freeze(rows=1)
            print(f"Created tab {title}.", flush=True)
            continue
        existing = [str(h).strip() for h in ws.row_values(1)]
        while existing and not existing[-1]:
            existing.pop()
        if not existing:
            ws.update(values=[columns], range_name="A1")
            ws.freeze(rows=1)
            continue
        missing = [c for c in columns if c not in existing]
        if missing:
            needed = len(existing) + len(missing)
            if getattr(ws, "col_count", needed) < needed:
                ws.add_cols(needed - ws.col_count)
            ws.update(values=[missing], range_name=_cell(1, len(existing) + 1))
            print(f"Tab {title}: added columns {', '.join(missing)}.", flush=True)


def _cell(row: int, col: int) -> str:
    letters = ""
    while col:
        col, rem = divmod(col - 1, 26)
        letters = chr(65 + rem) + letters
    return f"{letters}{row}"


def existing_keys(sh) -> set[str]:
    """job_key column of Jobs and Archive (header skipped)."""
    keys: set[str] = set()
    for title in ("Jobs", "Archive"):
        ws = _find(sh, title)
        if ws is None:
            continue
        keys.update(v for v in ws.col_values(1)[1:] if v)
    return keys


TITLE_KEY_COLUMNS = ("job_key", "company", "title", "status")


def existing_title_keys(sh, matcher) -> dict[tuple, tuple[str, int, str, str]]:
    """(canonical company, normalized title) -> (tab, row number, job_key, status) over Jobs and Archive.
    Jobs rows win over Archive rows; within a tab the first row wins."""
    from jobbot import dedup

    found: dict[tuple, tuple[str, int, str, str]] = {}
    for title in ("Jobs", "Archive"):
        ws = _find(sh, title)
        if ws is None:
            continue
        columns = getattr(ws, "columns", None)  # Postgres-backed tabs: just these columns, not the whole tab
        if callable(columns):
            values = [list(TITLE_KEY_COLUMNS), *columns(list(TITLE_KEY_COLUMNS))]
        else:
            values = ws.get_all_values()
        if not values:
            continue
        head = [str(h).strip() for h in values[0]]
        if "company" not in head or "title" not in head:
            continue
        ci, ti = head.index("company"), head.index("title")
        ki = head.index("job_key") if "job_key" in head else 0
        si = head.index("status") if "status" in head else -1

        def cell(raw, i):
            return str(raw[i]) if 0 <= i < len(raw) else ""

        for n, raw in enumerate(values[1:], start=2):
            key = dedup.title_key({"company": cell(raw, ci), "title": cell(raw, ti)}, matcher)
            if key[0] and key[1]:
                found.setdefault(key, (title, n, cell(raw, ki), cell(raw, si)))
    return found


def drop_known_roles(sh, jobs: list[dict], matcher, dry_run: bool = False) -> tuple[list[dict], int]:
    """Drops jobs whose company + normalized title already has a row in Jobs or Archive (any location), and appends
    the new location to the matching Jobs row (never an applied/applying one, never an Archive row).
    Returns (remaining jobs, number dropped)."""
    from jobbot import dedup

    known = existing_title_keys(sh, matcher)
    if not known or not jobs:
        return jobs, 0
    ws = _find(sh, "Jobs")
    head = [str(h).strip() for h in ws.row_values(1)] if ws is not None else []
    loc_col = head.index("location") + 1 if "location" in head else 0
    pending: dict[int, tuple[str, list[str]]] = {}
    kept, dropped = [], 0
    for job in jobs:
        hit = known.get(dedup.title_key(job, matcher))
        if hit is None:
            kept.append(job)
            continue
        dropped += 1
        tab, row, key, status = hit
        if tab == "Jobs" and loc_col and status.strip().lower() not in ("applied", "applying") and job.get("location"):
            pending.setdefault(row, (key, []))[1].append(str(job["location"]))
    if pending and not dry_run:
        columns = getattr(ws, "columns", None)
        if callable(columns):  # Postgres-backed tab: re-read only job_key + location (same row numbers as a full read)
            values = [["job_key", "location"], *columns(["job_key", "location"])]
            loc_at = 1
        else:
            values = ws.get_all_values()
            loc_at = loc_col - 1
        keys = [str(r[0]) if r else "" for r in values]
        updates = []
        for row, (key, extra) in pending.items():
            if row - 1 >= len(values) or keys[row - 1] != key:
                continue  # the row moved since it was read: leave it alone
            raw = values[row - 1]
            old = str(raw[loc_at]) if loc_at < len(raw) else ""
            new = dedup.merge_locations(old, *extra)
            if new != old:
                updates.append({"range": _cell(row, loc_col), "values": [[new]]})
        if updates:
            ws.batch_update(updates, value_input_option="RAW")
    return kept, dropped


def _cell_value(value, keep_float: bool = False):
    """Scalar for a Sheet cell. Floats are rounded to whole numbers (salaries) unless `keep_float`."""
    if value is None:
        return ""
    if isinstance(value, bool):
        return "TRUE" if value else "FALSE"
    if isinstance(value, float):
        if math.isnan(value):
            return ""
        return value if keep_float else round(value)
    if isinstance(value, (list, tuple, set)):
        return ", ".join(str(v) for v in value)
    if isinstance(value, (int, str)):
        return value
    return str(value)


def job_to_row(job: dict, header: list[str]) -> list:
    """Maps a job dict onto the sheet header by column name."""
    values = dict(job)
    values.setdefault("status", "new")
    values["status"] = values["status"] or "new"
    row = []
    for col in header:
        if col == "is_priority":
            val = "TRUE" if values.get("is_priority") in (True, "TRUE", "true", 1) else "FALSE"
        else:
            val = _cell_value(values.get(col))
        if col == "description" and isinstance(val, str):
            val = val[: config.DESCRIPTION_MAX_CHARS]
        row.append(val)
    return row


def _row_bytes(row: list) -> int:
    return sum(len(str(v).encode("utf-8")) + 1 for v in row)


def _chunks(rows: list[list]):
    chunk: list[list] = []
    size = 0
    for row in rows:
        b = _row_bytes(row)
        if chunk and (len(chunk) >= config.SHEET_CHUNK_ROWS or size + b > config.SHEET_CHUNK_BYTES):
            yield chunk
            chunk, size = [], 0
        chunk.append(row)
        size += b
    if chunk:
        yield chunk


def append_jobs(sh, jobs: list[dict]) -> int:
    """Appends jobs whose job_key is not already in Jobs/Archive; returns rows written."""
    ws = _find(sh, "Jobs")
    if ws is None:
        raise RuntimeError("Jobs tab missing; run ensure_tabs first")
    header = [str(h) for h in ws.row_values(1)]
    seen = existing_keys(sh)
    now = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    rows = []
    for job in jobs:
        key = job.get("job_key")
        if not key or key in seen:
            continue
        seen.add(key)
        job = {**job, "scraped_at": job.get("scraped_at") or now}
        rows.append(job_to_row(job, header))
    written = 0
    for chunk in _chunks(rows):
        ws.append_rows(chunk, value_input_option="RAW", table_range="A1")
        written += len(chunk)
    return written


def append_run(sh, row: dict) -> None:
    ws = _find(sh, "Runs")
    if ws is None:
        raise RuntimeError("Runs tab missing; run ensure_tabs first")
    header = [str(h) for h in ws.row_values(1)] or RUNS_COLUMNS
    ws.append_row([_cell_value(row.get(c)) for c in header], value_input_option="RAW",
                  table_range="A1")


def read_jobs_since(sh, since_iso: str) -> list[dict]:
    """Jobs rows with scraped_at >= since_iso (ISO strings compare lexically)."""
    ws = _find(sh, "Jobs")
    if ws is None:
        return []
    since = getattr(ws, "records_since", None)
    if callable(since):  # Postgres-backed tab: a filtered query, not the whole tab
        return [r for r in since(since_iso) if r.get("job_key")]
    records = ws.get_all_records(numericise_ignore=["all"])
    return [r for r in records if str(r.get("scraped_at", "")) >= since_iso and r.get("job_key")]
