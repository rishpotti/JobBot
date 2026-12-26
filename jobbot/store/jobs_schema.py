"""Phase 2 contract: how the Sheet's Jobs and Archive tabs map onto Postgres (docs/phases/phase2.md).

The Jobs and Archive tabs keep their exact layout (sinks.sheet.JOBS_COLUMNS) and every cell keeps its exact string:
Postgres stores each Sheet column as a `text` column with the same name, split between the shared posting
(`public.postings`) and the user's relationship to it (`public.user_jobs`). A row is in the Archive tab when
`user_jobs.archived_at` is set; rows are never deleted. Row order within a tab: Jobs by `user_jobs.seq`, Archive by
(`archived_at`, `seq`).

Backend choice: `JOBBOT_STORE_JOBS` = sheet (default) | pg. Unlike the phase-1 entities it ignores `JOBBOT_STORE`,
so the Jobs cutover is always an explicit, separate switch.
"""

from __future__ import annotations

import os

from jobbot.sinks.sheet import JOBS_COLUMNS, SCRAPER_COLUMNS

JOBS_TABS = ("Jobs", "Archive")
POSTING_COLUMNS: tuple[str, ...] = (*SCRAPER_COLUMNS, "source_url")  # job_key .. description, source_url
USER_COLUMNS: tuple[str, ...] = tuple(c for c in JOBS_COLUMNS if c not in POSTING_COLUMNS)  # status .. hot_notified
JOBS_BACKENDS = ("sheet", "pg")
JOBS_ENV = "JOBBOT_STORE_JOBS"

assert set(POSTING_COLUMNS) | set(USER_COLUMNS) == set(JOBS_COLUMNS)  # every Sheet column has exactly one home


def jobs_backend() -> str:
    """`sheet` or `pg` from JOBBOT_STORE_JOBS (empty = sheet). Anything else: ValueError."""
    value = os.environ.get(JOBS_ENV, "").strip().lower() or "sheet"
    if value not in JOBS_BACKENDS:
        raise ValueError(f"{JOBS_ENV}={value!r}: expected one of {', '.join(JOBS_BACKENDS)}")
    return value
