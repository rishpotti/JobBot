"""The phone-control queue as seen from the laptop agent (migration 20261228000200_agent.sql): commands, the agent's
heartbeat row, in-app approvals, and resume/cover-letter documents. Postgres only, as the `jobbot_agent` role through
`jobbot.store.pg` (JOBBOT_PG_DSN); the owner comes from the role's link, never from this code. Plain dicts out, all
times ISO-8601 UTC strings. The agent role cannot answer an approval: the only thing it can do with an answer is
consume a "go" the user gave in the web app (`consume_go`).
"""

from __future__ import annotations

import hashlib
from datetime import datetime
from pathlib import Path
from uuid import UUID

from psycopg.types.json import Jsonb

from jobbot.store import pg
from jobbot.store._common import iso

MAX_SCREENSHOT = 1_572_864
MAX_DOCUMENT = 2_097_152
DOC_KINDS = ("resume", "cover_letter")
FINISHED = ("done", "failed", "cancelled", "expired")
QUEUE_EXPIRY_HOURS = 24


def _run(sql: str, params=()) -> list[dict]:
    return pg._run(sql, params)  # noqa: SLF001 - the store's own connection helper (raises RuntimeError(NO_DSN))


def _clean(row: dict) -> dict:
    """datetime -> ISO UTC string, UUID -> str; everything else as it came."""
    return {k: (iso(v) if isinstance(v, datetime) else str(v) if isinstance(v, UUID) else v) for k, v in row.items()}


def heartbeat(agent_id: str, *, version: str, host: str, paused: bool, paused_until: str | None,
              running: list[dict], info: dict | None = None) -> None:
    _run("insert into public.agents (agent_id, version, host, paused, paused_until, running, info, last_seen_at) "
         "values (%s, %s, %s, %s, %s::timestamptz, %s, %s, now()) "
         "on conflict (user_id, agent_id) do update set version = excluded.version, host = excluded.host, "
         "paused = excluded.paused, paused_until = excluded.paused_until, running = excluded.running, "
         "info = excluded.info, last_seen_at = now()",
         (agent_id, version, host, paused, paused_until, Jsonb(running), Jsonb(info or {})))


def claim_next_command(agent_id: str) -> dict | None:
    """Expires queued commands older than 24 h, then moves the oldest queued one to running for this agent."""
    _run("update public.commands set status = 'expired', finished_at = now(), "
         "error = 'queued for more than 24 hours' "
         "where status = 'queued' and created_at < now() - make_interval(hours => %s)", (QUEUE_EXPIRY_HOURS,))
    rows = _run("with c as (select id from public.commands where status = 'queued' "
                "order by created_at, id for update skip locked limit 1) "
                "update public.commands m set status = 'running', picked_at = now(), agent_id = %s "
                "from c where m.id = c.id returning m.*", (agent_id,))
    return _clean(rows[0]) if rows else None


def finish_command(command_id: int, status: str, *, result: dict | None = None, error: str = "") -> None:
    if status not in FINISHED:
        raise ValueError(f"status must be one of {', '.join(FINISHED)}")
    _run("update public.commands set status = %s, finished_at = now(), result = %s, error = %s where id = %s",
         (status, None if result is None else Jsonb(result), error[:2000], command_id))


def command_state(command_id: int) -> dict:
    """{status, cancel_requested}; a command that does not exist (or is not the owner's) reads as status 'missing'."""
    rows = _run("select status, cancel_requested from public.commands where id = %s", (command_id,))
    return rows[0] if rows else {"status": "missing", "cancel_requested": False}


def fail_stale_running(agent_id: str, note: str) -> int:
    """This agent's `running` commands -> failed: the agent restarted, so nothing is running."""
    rows = _run("update public.commands set status = 'failed', finished_at = now(), error = %s "
                "where agent_id = %s and status = 'running' returning id", (note[:2000], agent_id))
    return len(rows)


def owned_job_keys(keys: list[str]) -> set[str]:
    if not keys:
        return set()
    rows = _run("select p.job_key from public.user_jobs u join public.postings p on p.id = u.posting_id "
                "where p.job_key = any(%s) and u.archived_at is null", (list(keys),))
    return {r["job_key"] for r in rows}


def create_approval(job_key: str, kind: str, title: str, body: str = "", *, options: list[str] | None = None,
                    command_id: int | None = None, screenshot: bytes | None = None, mime: str = "image/png",
                    expires_minutes: int = 120) -> int:
    if screenshot is not None and len(screenshot) > MAX_SCREENSHOT:
        raise ValueError(f"screenshot is larger than {MAX_SCREENSHOT} bytes")
    # housekeeping: a pending approval past its time can never be answered, so close it (the web function cannot)
    _run("update public.approvals set status = 'expired' where status = 'pending' and expires_at <= now()")
    sql = ("insert into public.approvals (command_id, job_key, kind, title, body, options, has_screenshot, "
           "expires_at) values (%s, %s, %s, %s, %s, %s, %s, now() + make_interval(mins => %s))")
    params = (command_id, job_key, kind, title[:300], body[:20000], Jsonb(list(options or [])),
              screenshot is not None, expires_minutes)
    if screenshot is None:
        return _run(sql + " returning id", params)[0]["id"]
    rows = _run("with a as (" + sql + " returning id), m as (insert into public.approval_media "
                "(approval_id, screenshot, mime) select id, %s, %s from a) select id from a",
                (*params, screenshot, mime))
    return rows[0]["id"]


def get_approval(approval_id: int) -> dict:
    rows = _run("select * from public.approvals where id = %s", (approval_id,))
    if not rows:
        raise LookupError(f"approval {approval_id} not found")
    return _clean(rows[0])


def approval_status(approval_id: int) -> dict:
    """The lean row `approvals wait` polls (no body): status, verdict, answer, answered_by, consumed_at, expires_at,
    job_key, kind."""
    rows = _run("select status, verdict, answer, answered_by, consumed_at, expires_at, job_key, kind "
                "from public.approvals where id = %s", (approval_id,))
    if not rows:
        raise LookupError(f"approval {approval_id} not found")
    return _clean(rows[0])


def consume_go(approval_id: int, job_key: str, max_age_s: int = 900) -> bool:
    """True exactly once per submit go the user gave in the web app for this job within max_age_s (15 min), unless
    the session voided it (close_approvals)."""
    rows = _run("update public.approvals set consumed_at = now() where id = %s and job_key = %s and kind = 'submit' "
                "and status = 'answered' and verdict = 'go' and answered_by = 'web' and consumed_at is null "
                "and voided_at is null "
                "and answered_at >= now() - make_interval(secs => %s) returning id",
                (approval_id, job_key, max_age_s))
    return bool(rows)


def close_approvals(command_id: int, status: str = "cancelled") -> int:
    if status not in ("cancelled", "expired"):
        raise ValueError("status must be cancelled or expired")
    # Session end: pending approvals -> cancelled/expired, and answered-but-unconsumed ones are voided so a go that
    # was never used cannot be used by a later session. Returns the number of pending approvals closed.
    rows = _run("update public.approvals set status = %s where command_id = %s and status = 'pending' returning id",
                (status, command_id))
    _run("update public.approvals set voided_at = now() where command_id = %s and status = 'answered' "
         "and consumed_at is null and voided_at is null", (command_id,))
    return len(rows)


def upsert_document(job_key: str, kind: str, path: Path) -> bool:
    """Stores the file as the job's resume/cover letter; False (nothing written) when the stored sha256 matches."""
    if kind not in DOC_KINDS:
        raise ValueError(f"kind must be one of {', '.join(DOC_KINDS)}")
    data = Path(path).read_bytes()
    if len(data) > MAX_DOCUMENT:
        raise ValueError(f"{Path(path).name} is larger than {MAX_DOCUMENT} bytes")
    sha = hashlib.sha256(data).hexdigest()
    have = _run("select sha256 from public.documents where job_key = %s and kind = %s", (job_key, kind))
    if have and have[0]["sha256"] == sha:
        return False
    _run("insert into public.documents (job_key, kind, file_name, sha256, size, content) "
         "values (%s, %s, %s, %s, %s, %s) on conflict (user_id, job_key, kind) do update set "
         "file_name = excluded.file_name, sha256 = excluded.sha256, size = excluded.size, "
         "content = excluded.content, updated_at = now()", (job_key, kind, Path(path).name, sha, len(data), data))
    return True


def delete_documents(job_key: str) -> int:
    return len(_run("delete from public.documents where job_key = %s returning id", (job_key,)))
