"""In-process backend (tests, `JOBBOT_STORE=memory`).

One shared set of records per process: every caller that asks for the memory backend sees the same data until
`reset_memory()` clears it.
"""

from __future__ import annotations

import copy
import threading
from dataclasses import replace

from jobbot.store._common import (
    ALREADY_ANSWERED,
    check_answer,
    check_site,
    event_key,
    event_time,
    find_question,
    iso_now,
    newest_runs,
    prepared_run,
    question_key,
    run_record,
)
from jobbot.store.base import Question, Run

# ── memory backend ───────────────────────────────────────────────────────────

_lock = threading.RLock()
_questions: list[Question] = []
_runs: list[Run] = []
_accounts: dict[str, str] = {}
_events: list[dict] = []


def reset_memory() -> None:
    with _lock:
        _questions.clear()
        _runs.clear()
        _accounts.clear()
        _events.clear()


class MemoryQuestions:
    def all(self) -> list[Question]:
        with _lock:
            return [replace(q) for q in sorted(_questions, key=lambda q: q.asked_at)]

    def _find(self, job_key: str, question: str) -> Question | None:
        key = question_key(job_key, question)
        return next((q for q in _questions if question_key(q.job_key, q.question) == key), None)

    def add(self, q: Question, dry_run: bool = False) -> bool:
        with _lock:
            if self._find(q.job_key, q.question):
                return False
            if not dry_run:
                _questions.append(replace(q, question=q.question.strip(), asked_at=q.asked_at or iso_now()))
            return True

    def answer(self, job_key: str, question: str, answer: str, dry_run: bool = False) -> Question:
        answer = check_answer(answer)
        with _lock:
            row = find_question(_questions, job_key, question)
            if row.answer.strip():
                raise ValueError(f"{ALREADY_ANSWERED} (change it in the Sheet)")
            out = replace(row, answer=answer, answered_at=iso_now())
            if not dry_run:
                row.answer, row.answered_at = out.answer, out.answered_at
            return out

    def mark_copied(self, items: list[Question], dry_run: bool = False) -> None:
        with _lock:
            for it in items:
                row = self._find(it.job_key, it.question)
                if row and not dry_run:
                    row.copied_to_bank = True

    def signature(self) -> str:
        with _lock:
            return f"{len(_questions)}:{sum(1 for q in _questions if q.answer.strip())}:" \
                   f"{sum(1 for q in _questions if q.copied_to_bank)}"

    def import_many(self, items: list[Question], dry_run: bool = False) -> int:
        n = 0
        with _lock:
            for it in items:
                row = self._find(it.job_key, it.question)
                if row is None:
                    n += 1
                    if not dry_run:
                        _questions.append(replace(it, question=it.question.strip()))
                elif not row.answer.strip() and it.answer.strip():
                    n += 1
                    if not dry_run:
                        row.answer, row.answered_at = it.answer, it.answered_at
        return n


class MemoryRuns:
    def append(self, run: Run, dry_run: bool = False) -> dict:
        run = prepared_run(run)
        if not dry_run:
            with _lock:
                _runs.append(run)
        return run_record(run)

    def recent(self, n: int = 20) -> list[Run]:
        with _lock:
            return newest_runs([replace(r) for r in _runs], n)

    def import_many(self, items: list[Run], dry_run: bool = False) -> int:
        count = 0
        with _lock:
            seen = {(r.run_at, r.mode, r.slot) for r in _runs}
            for it in items:
                key = (it.run_at, it.mode, it.slot)
                if key in seen:
                    continue
                seen.add(key)
                count += 1
                if not dry_run:
                    _runs.append(replace(it))
        return count


class MemoryAccounts:
    def sites(self) -> set[str]:
        with _lock:
            return set(_accounts)

    def add(self, site: str, dry_run: bool = False) -> bool:
        site = check_site(site)
        with _lock:
            if site in _accounts:
                return False
            if not dry_run:
                _accounts[site] = iso_now()
            return True

    def import_many(self, items: list[tuple[str, str]], dry_run: bool = False) -> int:
        n = 0
        with _lock:
            for site, created in items:
                site = check_site(site)
                if site in _accounts:
                    continue
                n += 1
                if not dry_run:
                    _accounts[site] = created or iso_now()
        return n


class MemoryEvents:
    def append(self, entry: dict) -> dict:
        if not entry.get("action"):
            raise ValueError("an event needs an action")
        stored = copy.deepcopy({"time": iso_now(), **entry})
        with _lock:
            _events.append(stored)
        return copy.deepcopy(stored)

    def last_for(self, job_key: str) -> dict | None:
        with _lock:
            return next((copy.deepcopy(e) for e in reversed(_events) if e.get("job_key") == job_key), None)

    def recent(self, n: int = 50) -> list[dict]:
        with _lock:
            return [copy.deepcopy(e) for e in reversed(_events[-n:])] if n > 0 else []

    def import_many(self, items: list[dict], dry_run: bool = False) -> int:
        n = 0
        with _lock:
            seen = {event_key(e) for e in _events}
            for it in items:
                t = event_time(it)
                if not t or not it.get("action"):
                    continue
                entry = {k: v for k, v in it.items() if k != "ts"}
                entry["time"] = t
                key = event_key(entry)
                if key in seen:
                    continue
                seen.add(key)
                n += 1
                if not dry_run:
                    _events.append(copy.deepcopy(entry))
        return n
