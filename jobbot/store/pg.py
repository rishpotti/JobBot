"""Postgres backend (Supabase): psycopg 3 as the `jobbot_agent` role, which RLS ties to one owner.

One lazily opened autocommit connection per process per DSN. `user_id` always comes from the column default
(`jobbot_private.current_user_id()`), never from this code. psycopg is imported on first connect, not at import.
"""

from __future__ import annotations

import os
import sys
import threading
import time
from datetime import UTC, datetime

from jobbot.store._common import (
    ALREADY_ANSWERED,
    check_answer,
    check_site,
    event_time,
    iso,
    iso_now,
    parse_iso,
    prepared_run,
    run_record,
)
from jobbot.store.base import Question, Run, norm_question

_conns: dict[str, object] = {}
_lock = threading.RLock()
NO_DSN = ("JOBBOT_PG_DSN is not set: run `python -m scripts.db setup` (it writes the agent connection string to "
          ".env), or use `python -m scripts.db use sheet`.")
_ANSWER_ERRORS = {"P0001", "P0002", "22023", "22000", "23514", "02000", "55000"}


def _dsn() -> str:
    dsn = os.environ.get("JOBBOT_PG_DSN", "").strip()
    if not dsn:
        raise RuntimeError(NO_DSN)
    return dsn


# Waits between connection attempts. Scheduled jobs ride out a short database blip (a restart, a pooler hiccup)
# instead of failing the run; the laptop agent sets () because it has its own backoff and must not block its tick.
CONNECT_WAITS: tuple[float, ...] = (10.0, 30.0)
_sleep = time.sleep


def connect_retrying(dsn: str, waits: tuple[float, ...] | None = None, **kwargs):
    """psycopg.connect, tried again after each of `waits` seconds (default CONNECT_WAITS) when the server cannot be
    reached. Only connection failures are retried; the last one is raised."""
    import psycopg

    waits = CONNECT_WAITS if waits is None else waits
    for attempt in range(len(waits) + 1):
        try:
            return psycopg.connect(dsn, **kwargs)
        except psycopg.OperationalError as e:
            if attempt == len(waits):
                raise
            first = (str(e).strip().splitlines() or [""])[0].replace(dsn, "***")[:160]
            print(f"database unreachable ({type(e).__name__}: {first}); retry in {waits[attempt]:.0f}s",
                  file=sys.stderr, flush=True)
            _sleep(waits[attempt])
    raise AssertionError("unreachable")


def _connect(dsn: str):
    conn = connect_retrying(dsn, autocommit=True, connect_timeout=10, application_name="jobbot",
                            prepare_threshold=None)
    _conns[dsn] = conn
    return conn


def _conn(dsn: str):
    conn = _conns.get(dsn)
    if conn is None or getattr(conn, "closed", False):
        conn = _connect(dsn)
    return conn


def _drop(dsn: str) -> None:
    conn = _conns.pop(dsn, None)
    try:
        if conn is not None:
            conn.close()
    except Exception:  # noqa: BLE001 - already broken
        pass


def close_all() -> None:
    """Closes every cached connection (tests; a process exiting needs nothing)."""
    with _lock:
        for dsn in list(_conns):
            _drop(dsn)


def _run(sql: str, params=(), many: list | None = None, fetch: bool = True) -> list[dict]:
    """Runs one statement (or the same statement for each tuple in `many`); returns the rows as dicts. Reconnects once
    when the connection was dropped."""
    import psycopg
    from psycopg.rows import dict_row

    dsn = _dsn()
    with _lock:
        for attempt in (0, 1):
            conn = None
            try:
                conn = _conn(dsn)
                with conn.cursor(row_factory=dict_row) as cur:
                    if many is not None:
                        cur.executemany(sql, many)
                        return []
                    cur.execute(sql, params)
                    return cur.fetchall() if fetch and cur.description else []
            except (psycopg.OperationalError, psycopg.InterfaceError):
                # retry only when the connection itself is gone, not on QueryCanceled / lock timeouts
                if conn is not None and not (conn.closed or conn.broken):
                    raise
                _drop(dsn)
                if attempt:
                    raise
    return []  # unreachable


BATCH = 300


def _multi(prefix: str, rows: list[tuple], suffix: str) -> list[dict]:
    """One multi-row `insert ... values (...), (...) <suffix>` per BATCH rows; the returned rows of all batches."""
    out: list[dict] = []
    for i in range(0, len(rows), BATCH):
        chunk = rows[i : i + BATCH]
        marks = ", ".join("(" + ", ".join(["%s"] * len(r)) + ")" for r in chunk)
        out += _run(f"{prefix} values {marks} {suffix}", tuple(v for r in chunk for v in r))
    return out


def _ts(value) -> str:
    return iso(value) if isinstance(value, datetime) else ""


def _question(r: dict) -> Question:
    return Question(job_key=r["job_key"], question=r["question"], company=r["company"], field_type=r["field_type"],
                    options=r["options"], answer=r["answer"], asked_at=_ts(r["asked_at"]),
                    answered_at=_ts(r["answered_at"]), copied_to_bank=bool(r["copied_to_bank"]))


_QCOLS = "job_key, company, question, field_type, options, answer, asked_at, answered_at, copied_to_bank"


def _qparams(q: Question) -> tuple:
    return (q.job_key, q.company, q.question.strip(), q.field_type, q.options, q.answer,
            parse_iso(q.asked_at) or datetime.now(UTC), parse_iso(q.answered_at), bool(q.copied_to_bank))


class PgQuestions:
    def all(self) -> list[Question]:
        return [_question(r) for r in _run(f"select {_QCOLS} from public.questions order by asked_at, id")]

    def add(self, q: Question, dry_run: bool = False) -> bool:
        key = (q.job_key, q.question.strip())
        if dry_run:
            return not _run("select 1 from public.questions where job_key = %s and question = %s", key)
        rows = _run("insert into public.questions (job_key, company, question, field_type, options, asked_at) "
                    "values (%s, %s, %s, %s, %s, coalesce(%s, now())) on conflict do nothing returning id",
                    (q.job_key, q.company, q.question.strip(), q.field_type, q.options, parse_iso(q.asked_at)))
        return bool(rows)

    def answer(self, job_key: str, question: str, answer: str, dry_run: bool = False) -> Question:
        import psycopg

        answer = check_answer(answer)
        want = norm_question(question)
        rows = _run(f"select id, {_QCOLS} from public.questions where job_key = %s", (job_key,))
        row = next((r for r in rows if norm_question(r["question"]) == want), None)
        if row is None:
            raise LookupError(f"no question {want[:60]!r} for {job_key}")
        if row["answer"].strip():
            raise ValueError(ALREADY_ANSWERED)
        if dry_run:
            return Question(**{**_question(row).__dict__, "answer": answer, "answered_at": iso_now()})
        try:
            _run("select public.answer_question(%s, %s)", (row["id"], answer))
        except psycopg.errors.DatabaseError as e:
            if getattr(e, "sqlstate", None) in _ANSWER_ERRORS:
                msg = str(e).strip().splitlines()[0] if str(e).strip() else "answer rejected"
                low = msg.lower()
                raise (LookupError if ("unknown" in low or "not found" in low or "no such" in low)
                       else ValueError)(msg) from e
            raise
        updated = _run(f"select {_QCOLS} from public.questions where id = %s", (row["id"],))
        return _question(updated[0])

    def mark_copied(self, items: list[Question], dry_run: bool = False) -> None:
        if dry_run or not items:
            return
        _run("update public.questions set copied_to_bank = true where job_key = %s and question = %s",
             many=[(i.job_key, i.question.strip()) for i in items])

    def signature(self) -> str:
        r = _run("select count(*) as n, count(*) filter (where answer <> '') as a, "
                 "count(*) filter (where copied_to_bank) as c, max(asked_at) as ma, max(answered_at) as mn "
                 "from public.questions")[0]
        return f"{r['n']}:{r['a']}:{r['c']}:{_ts(r['ma'])}:{_ts(r['mn'])}"

    def import_many(self, items: list[Question], dry_run: bool = False) -> int:
        first: dict[tuple, Question] = {}
        for it in items:
            first.setdefault((it.job_key, it.question.strip()), it)
        if dry_run:
            n = 0
            for key, it in first.items():
                have = _run("select answer from public.questions where job_key = %s and question = %s", key)
                n += 1 if not have or (not have[0]["answer"].strip() and it.answer.strip()) else 0
            return n
        return len(_multi(
            "insert into public.questions (job_key, company, question, field_type, options, answer, asked_at, "
            "answered_at, copied_to_bank)", [_qparams(it) for it in first.values()],
            "on conflict (user_id, job_key, question) do update set answer = excluded.answer, "
            "answered_at = excluded.answered_at where public.questions.answer = '' and excluded.answer <> '' "
            "returning id"))


def _run_params(r: Run) -> tuple:
    return (parse_iso(r.run_at), r.mode, r.slot, r.status, r.note, r.sources, r.filters, int(r.rows_written or 0),
            r.errors, int(r.duration_s or 0))


_RUN_INSERT = ("insert into public.runs (run_at, mode, slot, status, note, sources, filters, rows_written, errors, "
               "duration_s)")


class PgRuns:
    def append(self, run: Run, dry_run: bool = False) -> dict:
        run = prepared_run(run)
        if not dry_run:
            _multi(_RUN_INSERT, [_run_params(run)], "on conflict do nothing returning id")
        return run_record(run)

    def recent(self, n: int = 20) -> list[Run]:
        rows = _run("select run_at, mode, slot, status, note, sources, filters, rows_written, errors, duration_s "
                    "from public.runs order by run_at desc, id desc limit %s", (max(int(n), 0),))
        return [Run(mode=r["mode"], status=r["status"], note=r["note"], run_at=_ts(r["run_at"]), slot=r["slot"],
                    sources=r["sources"], filters=r["filters"], rows_written=r["rows_written"], errors=r["errors"],
                    duration_s=r["duration_s"]) for r in rows]

    def import_many(self, items: list[Run], dry_run: bool = False) -> int:
        first: dict[tuple, Run] = {}
        for it in items:
            first.setdefault((it.run_at, it.mode, it.slot), it)
        if dry_run:
            return sum(0 if _run("select 1 from public.runs where run_at = %s and mode = %s and slot = %s",
                                 (parse_iso(it.run_at), it.mode, it.slot)) else 1 for it in first.values())
        return len(_multi(_RUN_INSERT, [_run_params(it) for it in first.values()],
                          "on conflict do nothing returning id"))


class PgAccounts:
    def sites(self) -> set[str]:
        return {r["site"] for r in _run("select site from public.ats_accounts")}

    def add(self, site: str, dry_run: bool = False) -> bool:
        site = check_site(site)
        if dry_run:
            return not _run("select 1 from public.ats_accounts where site = %s", (site,))
        return bool(_run("insert into public.ats_accounts (site) values (%s) on conflict do nothing returning site",
                         (site,)))

    def import_many(self, items: list[tuple[str, str]], dry_run: bool = False) -> int:
        have = self.sites()
        new: dict[str, datetime] = {}
        for site, created in items:
            site = check_site(site)
            if site not in have and site not in new:
                new[site] = parse_iso(created) or datetime.now(UTC)
        if dry_run:
            return len(new)
        return len(_multi("insert into public.ats_accounts (site, created_at)", list(new.items()),
                          "on conflict do nothing returning site"))


def _jsonb(value):
    from psycopg.types.json import Jsonb

    return Jsonb(value)


def _entry(row: dict) -> dict:
    """The stored entry; rows written by the database itself (answer_question) have no "time" in detail."""
    detail = dict(row["detail"])
    detail.setdefault("time", _ts(row["at"]))
    return detail


class PgEvents:
    @staticmethod
    def _row(entry: dict, when: datetime | None) -> tuple:
        return (entry.get("job_key"), str(entry["action"]), str(entry.get("actor") or "dashboard"),
                _jsonb(entry), when)

    def append(self, entry: dict) -> dict:
        if not entry.get("action"):
            raise ValueError("an event needs an action")
        stored = {"time": iso_now(), **entry}
        if parse_iso(stored["time"]) is None:
            raise ValueError(f"bad event time {stored['time']!r}")
        # `at` is the server's clock with microseconds (the unique import key must not reject two identical actions
        # in one second); detail.time keeps the second-precision string
        _run("insert into public.job_events (job_key, action, actor, detail, at) values (%s, %s, %s, %s, "
             "clock_timestamp())", self._row(stored, None)[:4], fetch=False)
        return stored

    def last_for(self, job_key: str) -> dict | None:
        rows = _run("select detail, at from public.job_events where job_key = %s order by at desc, id desc limit 1",
                    (job_key,))
        return _entry(rows[0]) if rows else None

    def recent(self, n: int = 50) -> list[dict]:
        return [_entry(r) for r in _run("select detail, at from public.job_events order by at desc, id desc limit %s",
                                        (max(int(n), 0),))]

    def import_many(self, items: list[dict], dry_run: bool = False) -> int:
        have = {(r["at"], r["action"], r["job_key"]) for r in _run(
            "select date_trunc('second', at) as at, action, job_key from public.job_events")}
        new: dict[tuple, tuple] = {}
        for it in items:
            t = event_time(it)
            when = parse_iso(t)
            if when is None or not it.get("action"):
                continue
            entry = {k: v for k, v in it.items() if k != "ts"}
            entry["time"] = t
            key = (when, str(entry["action"]), entry.get("job_key"))
            if key not in have and key not in new:
                new[key] = self._row(entry, when)
        if dry_run:
            return len(new)
        return len(_multi("insert into public.job_events (job_key, action, actor, detail, at)", list(new.values()),
                          "on conflict do nothing returning id"))
