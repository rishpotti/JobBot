"""Helpers every store backend shares (timestamps, validation, record keys)."""

from __future__ import annotations

import re
from dataclasses import replace
from datetime import UTC, datetime

from jobbot.store.base import MAX_ANSWER_CHARS, Run, norm_question

SITE_RE = re.compile(r"[a-z0-9][a-z0-9_.:-]{0,79}")  # same as scripts.apply_tools.SITE_RE


def iso(dt: datetime) -> str:
    """Same format as jobbot.jobqueue.iso()."""
    return dt.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def iso_now() -> str:
    return iso(datetime.now(UTC))


def parse_iso(value) -> datetime | None:
    """Aware datetime from an ISO string (naive and date-only values count as UTC); None when empty or unreadable."""
    s = str(value or "").strip()
    if not s:
        return None
    try:
        dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
    except ValueError:
        try:
            dt = datetime.fromisoformat(s[:10])
        except ValueError:
            return None
    return dt if dt.tzinfo else dt.replace(tzinfo=UTC)


def check_site(site: str) -> str:
    """Lowercased, stripped site id; ValueError when it is not a plain id (an email or password never is)."""
    s = str(site or "").strip().lower()
    if not SITE_RE.fullmatch(s):
        raise ValueError(f"bad account site {s[:40]!r}")
    return s


def check_answer(answer: str) -> str:
    a = str(answer or "").strip()
    if not a:
        raise ValueError("the answer is empty")
    if len(a) > MAX_ANSWER_CHARS:
        raise ValueError(f"the answer is longer than {MAX_ANSWER_CHARS} characters")
    return a


ALREADY_ANSWERED = "this question already has an answer"


def run_record(run: Run) -> dict:
    """The dict `RunStore.append` returns: the Runs tab's columns plus status and note."""
    return {"run_at": run.run_at, "mode": run.mode, "slot": run.slot, "sources": run.sources,
            "filters": run.filters, "rows_written": int(run.rows_written or 0), "errors": run.errors,
            "duration_s": int(run.duration_s or 0), "status": run.status, "note": run.note}


def prepared_run(run: Run) -> Run:
    """A copy of `run` with run_at set (now when empty) and sources/filters/errors filled the way
    `jobqueue.log_run` builds a Runs row (sources `status=<status>`; the note in filters when ok, in errors when
    error)."""
    if run.status not in ("ok", "error"):
        raise ValueError("status must be ok or error")
    sources = run.sources or f"status={run.status}"
    if run.status == "error" and "status=error" not in sources:
        sources = f"{sources}; status=error"
    return replace(run, run_at=run.run_at or iso_now(), sources=sources,
                   filters=run.filters or (run.note if run.status == "ok" else ""),
                   errors=run.errors or (run.note if run.status == "error" else ""))


def run_from_row(row: dict) -> Run:
    """A Run from a Runs-tab row (status error when errors is non-empty or sources says status=error)."""
    errors = str(row.get("errors", "") or "").strip()
    sources = str(row.get("sources", "") or "")
    status = "error" if errors or "status=error" in sources else "ok"
    try:
        rows = int(float(str(row.get("rows_written", "") or 0)))
    except ValueError:
        rows = 0
    try:
        dur = int(float(str(row.get("duration_s", "") or 0)))
    except ValueError:
        dur = 0
    filters = str(row.get("filters", "") or "")
    return Run(mode=str(row.get("mode", "")), status=status, note=errors if status == "error" else filters,
               run_at=str(row.get("run_at", "")), slot=str(row.get("slot", "")), sources=sources, filters=filters,
               rows_written=rows, errors=errors, duration_s=dur)


def newest_runs(runs: list[Run], n: int) -> list[Run]:
    """The last n runs, newest run_at first (ties: the one recorded later first), like the pg backend's order."""
    return sorted(reversed(runs), key=lambda r: r.run_at, reverse=True)[:n] if n > 0 else []


def event_time(entry: dict) -> str:
    return str(entry.get("time") or entry.get("ts") or "").strip()


def event_key(entry: dict) -> tuple:
    return (event_time(entry), entry.get("action"), entry.get("job_key"))


def question_key(job_key: str, question: str) -> tuple[str, str]:
    return (str(job_key), str(question).strip())


def find_question(items, job_key: str, question: str):
    """The item whose job_key matches and whose norm_question() equals norm_question(question), else LookupError."""
    want = norm_question(question)
    for it in items:
        if str(it.job_key).strip() == job_key and norm_question(it.question) == want:
            return it
    raise LookupError(f"no question {want[:60]!r} for {job_key}")
