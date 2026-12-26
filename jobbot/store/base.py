"""The storage contract for the records that move to Postgres in phase 1 (docs/phases/phase1.md).

Entities: questions (the Questions tab), runs (the Runs tab), accounts (the login-site ledger,
work/apply/accounts.jsonl) and events (the dashboard action log, logs/dashboard_actions.jsonl).

Backends (jobbot.store.make_store / get_stores pick one per entity from the environment):
  sheet   today's storage: the Google Sheet for questions/runs, the local files for accounts/events
  pg      Supabase Postgres through the jobbot_agent role (JOBBOT_PG_DSN)
  memory  in-process, for tests (shared per process; jobbot.store.reset_memory() clears it)

Timestamps are ISO 8601 UTC strings in jobqueue.iso() format ("2026-12-26T10:00:00Z"); "" means unknown/now.
Every method that writes takes dry_run and then changes nothing. This file is the interface: change it only together
with every backend and the contract tests (tests/test_store_contract.py).
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Protocol, runtime_checkable

ENTITIES = ("questions", "runs", "accounts", "events")
BACKENDS = ("sheet", "pg", "memory")
MAX_ANSWER_CHARS = 2000


def norm_question(text: str) -> str:
    """Whitespace-normalized question text: the key `answer` looks questions up by."""
    return " ".join(str(text or "").split())


@dataclass
class Question:
    job_key: str
    question: str
    company: str = ""
    field_type: str = ""
    options: str = ""
    answer: str = ""
    asked_at: str = ""
    answered_at: str = ""
    copied_to_bank: bool = False


@dataclass
class Run:
    mode: str
    status: str  # "ok" | "error"
    note: str = ""
    run_at: str = ""  # "" = now
    slot: str = ""
    sources: str = ""
    filters: str = ""
    rows_written: int = 0
    errors: str = ""
    duration_s: int = 0


@runtime_checkable
class QuestionStore(Protocol):
    def all(self) -> list[Question]:
        """Every question, oldest first (asked_at, then insertion order)."""

    def add(self, q: Question, dry_run: bool = False) -> bool:
        """Adds one question; asked_at "" = now. False (nothing written) when a question with the same job_key and the
        same text (compared after .strip()) already exists."""

    def answer(self, job_key: str, question: str, answer: str, dry_run: bool = False) -> Question:
        """Writes the answer to the question whose job_key matches and whose norm_question() equals
        norm_question(question); sets answered_at. Answer is stripped. LookupError: no such question. ValueError:
        the answer is empty, longer than MAX_ANSWER_CHARS, or the question already has an answer. Returns the
        updated question."""

    def mark_copied(self, items: list[Question], dry_run: bool = False) -> None:
        """Sets copied_to_bank on these questions (matched by job_key + stripped question text)."""

    def signature(self) -> str:
        """A cheap string that changes whenever a question is added, answered or marked copied (the dashboard polls
        it to know when to redraw)."""

    def import_many(self, items: list[Question], dry_run: bool = False) -> int:
        """Migration: inserts these questions with every field kept (timestamps, answer, copied flag). Idempotent:
        an existing (job_key, stripped question) is left alone, except that an empty answer there is filled from the
        item. Returns how many rows were inserted or filled."""


@runtime_checkable
class RunStore(Protocol):
    def append(self, run: Run, dry_run: bool = False) -> dict:
        """Records one run (run_at "" = now). Returns the record as a dict with the Runs tab's column names
        (run_at, mode, slot, sources, filters, rows_written, errors, duration_s) plus status and note."""

    def recent(self, n: int = 20) -> list[Run]:
        """The last n runs, newest first."""

    def import_many(self, items: list[Run], dry_run: bool = False) -> int:
        """Migration: idempotent on (run_at, mode, slot). Returns how many were inserted."""


@runtime_checkable
class AccountStore(Protocol):
    def sites(self) -> set[str]:
        """Login-site ids with a recorded account, lowercase."""

    def add(self, site: str, dry_run: bool = False) -> bool:
        """Records a site id (lowercased; never an email or password). False when it is already recorded."""

    def import_many(self, items: list[tuple[str, str]], dry_run: bool = False) -> int:
        """Migration: (site, created_at) pairs, idempotent on site. Returns how many were inserted."""


@runtime_checkable
class EventStore(Protocol):
    def append(self, entry: dict) -> dict:
        """Appends one dashboard action (append-only). `entry` has "action" and usually "job_key" (None for actions
        on no job), plus any JSON-serializable detail ("prior", "after_status", ...). Adds "time" (iso now) when
        missing. Returns the entry as stored."""

    def last_for(self, job_key: str) -> dict | None:
        """The most recent entry for this job_key, exactly as append() returned it, or None."""

    def recent(self, n: int = 50) -> list[dict]:
        """The last n entries, newest first."""

    def import_many(self, items: list[dict], dry_run: bool = False) -> int:
        """Migration: entries from logs/dashboard_actions.jsonl ("time", or "ts" in lines written by the PowerShell
        launchers). Idempotent on (time, action, job_key). Returns how many were inserted."""


@dataclass
class Stores:
    questions: QuestionStore
    runs: RunStore
    accounts: AccountStore
    events: EventStore
