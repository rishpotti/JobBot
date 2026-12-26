"""Sheet / file backend: today's behaviour behind the store protocols, with the Sheet layout unchanged.

Questions and runs live in the Sheet's Questions and Runs tabs, accounts in work/apply/accounts.jsonl (plus the legacy
workday_accounts.jsonl), events in logs/dashboard_actions.jsonl. `jobbot.jobqueue` is imported inside the functions:
it is about to import this package.
"""

from __future__ import annotations

import json
import threading
from dataclasses import replace
from pathlib import Path

from jobbot.store._common import (
    ALREADY_ANSWERED,
    check_answer,
    check_site,
    event_key,
    event_time,
    iso_now,
    newest_runs,
    prepared_run,
    question_key,
    run_from_row,
    run_record,
)
from jobbot.store.base import Question, Run, norm_question

ACCOUNTS_LEDGER = "accounts.jsonl"
LEGACY_LEDGER = "workday_accounts.jsonl"


class _SheetHandle:
    """A Sheet or a zero-argument callable that opens it (called once, on first use)."""

    def __init__(self, sh):
        self._sh = sh
        self._lock = threading.Lock()

    def get(self):
        with self._lock:
            if self._sh is None:
                raise RuntimeError("the Sheet backend for questions/runs needs a Sheet (pass sh=...)")
            if callable(self._sh) and not hasattr(self._sh, "worksheets"):
                self._sh = self._sh()
            return self._sh


def _truthy(value) -> bool:
    return str(value).strip().lower() in ("true", "1", "yes")


def _question(row: dict) -> Question:
    return Question(job_key=str(row.get("job_key", "")), question=str(row.get("question", "")),
                    company=str(row.get("company", "")), field_type=str(row.get("field_type", "")),
                    options=str(row.get("options", "")), answer=str(row.get("answer", "")),
                    asked_at=str(row.get("asked_at", "")), answered_at="",
                    copied_to_bank=_truthy(row.get("copied_to_bank")))


def _question_record(q: Question) -> dict:
    return {"asked_at": q.asked_at or iso_now(), "job_key": q.job_key, "company": q.company,
            "question": q.question.strip(), "field_type": q.field_type, "options": q.options, "answer": q.answer,
            "copied_to_bank": "TRUE" if q.copied_to_bank else "FALSE"}


class SheetQuestions:
    def __init__(self, sh):
        self._h = sh if isinstance(sh, _SheetHandle) else _SheetHandle(sh)

    def _tab(self):
        from jobbot import jobqueue

        return jobqueue.need_tab(self._h.get(), "Questions")

    def _rows(self) -> list[Question]:
        return [_question(r) for r in self._tab().rows]

    def all(self) -> list[Question]:
        return sorted(self._rows(), key=lambda q: q.asked_at)

    def _append(self, items: list[Question], dry_run: bool) -> None:
        from jobbot import jobqueue
        from jobbot.sinks import sheet as sink

        jobqueue.append_rows(self._h.get(), "Questions", [_question_record(q) for q in items],
                             sink.QUESTIONS_COLUMNS, dry_run)

    def add(self, q: Question, dry_run: bool = False) -> bool:
        key = question_key(q.job_key, q.question)
        if any(question_key(r.job_key, r.question) == key for r in self._rows()):
            return False
        self._append([q], dry_run)
        return True

    def answer(self, job_key: str, question: str, answer: str, dry_run: bool = False) -> Question:
        answer = check_answer(answer)
        tab = self._tab()
        want = norm_question(question)
        row = next((r for r in tab.rows if str(r.get("job_key", "")).strip() == job_key
                    and norm_question(r.get("question", "")) == want), None)
        if row is None:
            raise LookupError(f"no question {want[:60]!r} for {job_key}")
        if str(row.get("answer", "")).strip():
            raise ValueError(f"{ALREADY_ANSWERED} (change it in the Sheet)")
        tab.set(row, "answer", answer)
        tab.flush(dry_run)
        return replace(_question(row), answer=answer)

    def mark_copied(self, items: list[Question], dry_run: bool = False) -> None:
        tab = self._tab()
        wanted = {question_key(i.job_key, i.question) for i in items}
        for r in tab.rows:
            if (question_key(r.get("job_key", ""), r.get("question", "")) in wanted
                    and not _truthy(r.get("copied_to_bank"))):
                tab.set(r, "copied_to_bank", "TRUE")
        tab.flush(dry_run)

    def signature(self) -> str:
        qs = self._rows()
        return f"{len(qs)}:{sum(1 for q in qs if q.answer.strip())}:{sum(1 for q in qs if q.copied_to_bank)}"

    def import_many(self, items: list[Question], dry_run: bool = False) -> int:
        tab = self._tab()
        existing = {question_key(r.get("job_key", ""), r.get("question", "")): r for r in tab.rows}
        new: list[Question] = []
        filled = 0
        for it in items:
            key = question_key(it.job_key, it.question)
            row = existing.get(key)
            if row is None:
                new.append(it)
                existing[key] = {"answer": it.answer}  # a repeat inside `items` is not inserted twice
            elif not str(row.get("answer", "")).strip() and it.answer.strip():
                if "_row" in row:
                    tab.set(row, "answer", it.answer)
                filled += 1
        tab.flush(dry_run)
        if new:
            self._append(new, dry_run)
        return len(new) + filled


class SheetRuns:
    def __init__(self, sh):
        self._h = sh if isinstance(sh, _SheetHandle) else _SheetHandle(sh)

    def append(self, run: Run, dry_run: bool = False) -> dict:
        from jobbot.sinks import sheet as sink

        run = prepared_run(run)
        rec = run_record(run)
        if not dry_run:
            sink.append_run(self._h.get(), {k: rec[k] for k in sink.RUNS_COLUMNS})
        return rec

    def _tab_rows(self) -> list[dict]:
        from jobbot import jobqueue

        tab = jobqueue.open_tab(self._h.get(), "Runs")
        return tab.rows if tab else []

    def recent(self, n: int = 20) -> list[Run]:
        rows = [r for r in self._tab_rows() if str(r.get("run_at", "")).strip() or str(r.get("mode", "")).strip()]
        return newest_runs([run_from_row(r) for r in rows], n)

    def import_many(self, items: list[Run], dry_run: bool = False) -> int:
        from jobbot import jobqueue
        from jobbot.sinks import sheet as sink

        seen = {(str(r.get("run_at", "")), str(r.get("mode", "")), str(r.get("slot", ""))) for r in self._tab_rows()}
        new = []
        for it in items:
            key = (it.run_at, it.mode, it.slot)
            if key in seen:
                continue
            seen.add(key)
            new.append(run_record(replace(it, filters=it.filters or (it.note if it.status == "ok" else ""),
                                          errors=it.errors or (it.note if it.status == "error" else ""))))
        if new:
            jobqueue.append_rows(self._h.get(), "Runs", new, sink.RUNS_COLUMNS, dry_run)
        return len(new)


def _read_ids(path: Path, key: str) -> dict[str, str]:
    """site -> created_at from a JSONL ledger (like scripts.apply_tools._read_ids; unreadable lines skipped)."""
    out: dict[str, str] = {}
    if not path.is_file():
        return out
    for ln in path.read_text(encoding="utf-8").splitlines():
        try:
            rec = json.loads(ln)
        except json.JSONDecodeError:
            continue
        val = (rec.get(key) or rec.get("tenant")) if isinstance(rec, dict) else None
        if str(val or "").strip():
            out.setdefault(str(val).strip().lower(), str(rec.get("created_at", "") or ""))
    return out


class SheetAccounts:
    def __init__(self, work: Path):
        self.dir = Path(work) / "apply"

    def _all(self) -> dict[str, str]:
        return {**_read_ids(self.dir / LEGACY_LEDGER, "tenant"), **_read_ids(self.dir / ACCOUNTS_LEDGER, "site")}

    def sites(self) -> set[str]:
        return set(self._all())

    def _write(self, pairs: list[tuple[str, str]]) -> None:
        self.dir.mkdir(parents=True, exist_ok=True)
        with (self.dir / ACCOUNTS_LEDGER).open("a", encoding="utf-8") as fh:
            for site, created in pairs:
                fh.write(json.dumps({"site": site, "created_at": created}) + "\n")

    def add(self, site: str, dry_run: bool = False) -> bool:
        site = check_site(site)
        if site in self._all():
            return False
        if not dry_run:
            self._write([(site, iso_now())])
        return True

    def import_many(self, items: list[tuple[str, str]], dry_run: bool = False) -> int:
        have = self._all()
        new: list[tuple[str, str]] = []
        for site, created in items:
            site = check_site(site)
            if site in have:
                continue
            have[site] = created
            new.append((site, created or iso_now()))
        if new and not dry_run:
            self._write(new)
        return len(new)


class SheetEvents:
    def __init__(self, path: Path):
        self.path = Path(path)

    def _read(self) -> list[dict]:
        if not self.path.is_file():
            return []
        out = []
        for line in self.path.read_text(encoding="utf-8").splitlines():
            try:
                e = json.loads(line)
            except ValueError:
                continue
            if isinstance(e, dict):
                out.append(e)
        return out

    def _write(self, entries: list[dict]) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self.path.open("a", encoding="utf-8") as f:
            for e in entries:
                f.write(json.dumps(e, ensure_ascii=False) + "\n")

    def append(self, entry: dict) -> dict:
        if not entry.get("action"):
            raise ValueError("an event needs an action")
        stored = {"time": iso_now(), **entry}
        self._write([stored])
        return stored

    def last_for(self, job_key: str) -> dict | None:
        return next((e for e in reversed(self._read()) if e.get("job_key") == job_key), None)

    def recent(self, n: int = 50) -> list[dict]:
        return list(reversed(self._read()[-n:])) if n > 0 else []

    def import_many(self, items: list[dict], dry_run: bool = False) -> int:
        seen = {event_key(e) for e in self._read()}
        new = []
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
            new.append(entry)
        if new and not dry_run:
            self._write(new)
        return len(new)
