"""Stores for the records that move from the Sheet and local files to Postgres in phase 1.

`get_stores()` returns one store per entity (questions, runs, accounts, events) on the backend chosen by
`JOBBOT_STORE` (sheet | pg | memory; default sheet) and the per-entity overrides `JOBBOT_STORE_QUESTIONS` etc.
Importing this package never imports psycopg: only the pg backend does, on its first query.
"""

from __future__ import annotations

import os
from pathlib import Path

from jobbot.store.base import (
    BACKENDS,
    ENTITIES,
    MAX_ANSWER_CHARS,
    AccountStore,
    EventStore,
    Question,
    QuestionStore,
    Run,
    RunStore,
    Stores,
    norm_question,
)
from jobbot.store.memory import reset_memory

ROOT = Path(__file__).resolve().parent.parent.parent

__all__ = ["BACKENDS", "ENTITIES", "MAX_ANSWER_CHARS", "AccountStore", "EventStore", "Question", "QuestionStore",
           "Run", "RunStore", "Stores", "backend_for", "get_stores", "make_store", "norm_question", "reset_memory"]


def _clean(name: str) -> str:
    value = os.environ.get(name, "").strip().lower()
    if value and value not in BACKENDS:
        raise ValueError(f"{name}={value!r}: expected one of {', '.join(BACKENDS)}")
    return value


def backend_for(entity: str) -> str:
    """The backend name for one entity: its JOBBOT_STORE_<ENTITY>, else JOBBOT_STORE, else "sheet"."""
    if entity not in ENTITIES:
        raise ValueError(f"unknown entity {entity!r}: expected one of {', '.join(ENTITIES)}")
    specific = _clean(f"JOBBOT_STORE_{entity.upper()}")
    general = _clean("JOBBOT_STORE")
    return specific or general or "sheet"


def make_store(entity: str, backend: str | None = None, *, sh=None, work: Path | None = None,
               events_path: Path | None = None):
    """One store. `sh` (a Sheet, or a zero-argument callable that opens it, called on first use) is needed only by
    the sheet backend of questions and runs. `work` and `events_path` default to the repo's work/ and
    logs/dashboard_actions.jsonl."""
    if entity not in ENTITIES:
        raise ValueError(f"unknown entity {entity!r}: expected one of {', '.join(ENTITIES)}")
    backend = (backend or backend_for(entity)).strip().lower()
    if backend not in BACKENDS:
        raise ValueError(f"unknown backend {backend!r}: expected one of {', '.join(BACKENDS)}")
    if backend == "memory":
        from jobbot.store import memory as mod

        return {"questions": mod.MemoryQuestions, "runs": mod.MemoryRuns, "accounts": mod.MemoryAccounts,
                "events": mod.MemoryEvents}[entity]()
    if backend == "pg":
        from jobbot.store import pg as mod

        return {"questions": mod.PgQuestions, "runs": mod.PgRuns, "accounts": mod.PgAccounts,
                "events": mod.PgEvents}[entity]()
    from jobbot.store import sheet as mod

    if entity == "questions":
        return mod.SheetQuestions(sh)
    if entity == "runs":
        return mod.SheetRuns(sh)
    if entity == "accounts":
        return mod.SheetAccounts(Path(work) if work is not None else ROOT / "work")
    return mod.SheetEvents(Path(events_path) if events_path is not None else ROOT / "logs" / "dashboard_actions.jsonl")


def get_stores(sh=None, work: Path | None = None, events_path: Path | None = None) -> Stores:
    """All four stores on their configured backends."""
    kw = {"sh": sh, "work": work, "events_path": events_path}
    return Stores(**{e: make_store(e, **kw) for e in ENTITIES})
