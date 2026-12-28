"""Jobs maintenance in GitHub Actions: posting-text backfill, link resolving, reprioritize and archive.

    python -m scripts.maintenance [--dry-run] [--only backfill,links,reprioritize,archive] [--max-minutes N]
    python -m scripts.maintenance recent [--hours 6]      # exit 0 when a maintenance run succeeded within N hours

Runs only with JOBBOT_STORE_JOBS=pg (otherwise it skips with exit 0). Takes the database lease `jobs-writer`
(holder `actions:<run id>`) so the laptop's rating runs and this never write Jobs together; a busy lease skips the run
(exit 0). Every step is guarded: a failing step logs a warning and the rest continue; the exit code is non-zero when
any step failed. A live run records one `runs` row: mode `maintenance` when backfill and links both ran without
failing (status ok/error), else `maintenance-partial`. run_rating.ps1 reads `recent` (mode `maintenance`, ok) to
skip its own backfill/links.

Egress: the steps work on a lean view of the Jobs tab (every column except the description, which is replaced by a
"has text" flag), read once for backfill+links and once for archive, and Archive is never downloaded (its rows are
only appended to). That is roughly 0.5-1 KB per active Jobs row per read, no SyncCache snapshot (which would pull
every description) and no Google Sheet access, so the workflow needs no Google secrets.

`reprioritize` needs the user's targets.yaml (pay floors, company tiers, weights), which lives in the git-ignored
candidate/ folder and is therefore absent in Actions. Without it the step is skipped with a notice (the laptop's
rating run keeps doing it); with JOBBOT_CANDIDATE_DIR pointing at one it runs on full rows.
`backfill`/`links` select rows by the same targets: without targets.yaml they use the defaults (a few rows the
laptop would skip may be fetched; harmless). The pause switch (work/PAUSE) is local to the laptop and not visible
here: maintenance ignores it (it never applies anywhere, it only fills text, fixes links and tidies rows).
"""

from __future__ import annotations

import argparse
import os
import sys
import time
from datetime import timedelta

STEPS = ("backfill", "links", "reprioritize", "archive")
LEASE_MINUTES = 30           # the workflow's timeout-minutes (25) + 5
BACKFILL_MAX, BACKFILL_MINUTES = 150, 12
LINKS_MAX, LINKS_MINUTES = 100, 10
MODE = "maintenance"          # a run that did backfill AND links, both without failing: the laptop may skip its own
PARTIAL_MODE = "maintenance-partial"   # any other run (e.g. --only archive)
DEFAULT_RECENT_HOURS = 6.0


# ── a Jobs/Archive view that never downloads descriptions ───────────────────────────────────────────────────────────

def _lean_worksheets(lean: bool):
    from jobbot.store import pg
    from jobbot.store.jobs_pg import _FROM, HEADER, PgWorksheet, _select_expr, _tab_clause

    class LeanWorksheet(PgWorksheet):
        """Reads straight from Postgres (no SyncCache). Jobs: every column, with `description` replaced by "1"/"".
        Archive: no rows at all (the steps only append to it). Writes are the inherited ones."""

        def _grid(self) -> list[list[str]]:
            if self.title == "Archive" and lean:
                self._set_map([])
                return []
            cols = []
            for c in HEADER:
                if c == "description" and lean:
                    expr = "case when coalesce(p.description, '') = '' then '' else '1' end"
                else:
                    expr = _select_expr(c, self.title)
                cols.append(f"coalesce(({expr})::text, '')")
            rows = pg._run(f"select p.id as pid, array[{', '.join(cols)}]::text[] as v {_FROM} "
                           f"where {_tab_clause(self.title)}")
            self._set_map([r["pid"] for r in rows])
            return [list(r["v"]) for r in rows]

    return LeanWorksheet


class PgOnlySheet:
    """The spreadsheet as the maintenance steps see it: Jobs and Archive from Postgres, nothing else (no Google)."""

    def __init__(self, lean: bool = True):
        cls = _lean_worksheets(lean)
        self._ws = {t: cls(t) for t in ("Jobs", "Archive")}

    def worksheets(self) -> list:
        return list(self._ws.values())


# ── steps ───────────────────────────────────────────────────────────────────────────────────────────────────────────

def _has_targets() -> bool:
    from jobbot import candidate

    return (candidate.candidate_dir() / "targets.yaml").is_file()


def step_backfill(sh, dry_run: bool, minutes: float) -> str:
    from scripts import backfill_text

    res = backfill_text.run(sh, BACKFILL_MAX, dry_run, max_minutes=min(minutes, BACKFILL_MINUTES))
    return backfill_text.summary(res)


def step_links(sh, dry_run: bool, minutes: float) -> str:
    from scripts import backfill_text

    return backfill_text.links_summary(
        backfill_text.run_links(sh, LINKS_MAX, dry_run, max_minutes=min(minutes, LINKS_MINUTES)))


def step_reprioritize(sh, dry_run: bool, minutes: float) -> str:
    from jobbot import jobqueue as q

    if not _has_targets():
        return "reprioritize skipped: no targets.yaml here (candidate/ is not in Actions); the laptop run does it"
    res = q.reprioritize(PgOnlySheet(lean=False), dry_run)
    return f"reprioritized {res['changed']} of {res['checked']} rated rows"


def step_archive(sh, dry_run: bool, minutes: float) -> str:
    from jobbot import jobqueue as q

    n = q.archive(sh, dry_run)
    return f"{'would archive' if dry_run else 'archived'} {n} rows"


RUNNERS = {"backfill": step_backfill, "links": step_links, "reprioritize": step_reprioritize, "archive": step_archive}


def run_steps(only: list[str], dry_run: bool, make_sheet=PgOnlySheet, runners: dict | None = None,
              log=print) -> tuple[list[str], list[str]]:
    """(notes, failed step names). Each step gets a fresh lean sheet: archive must never act on rows read before
    backfill/links wrote (its own read is one more small query)."""
    runners = runners or RUNNERS
    notes: list[str] = []
    failed: list[str] = []
    for name in only:
        started = time.monotonic()
        try:
            out = runners[name](make_sheet(), dry_run, 1e9)
            log(f"[{name}] {out}")
            notes.append(f"{name}: " + out.splitlines()[0])
        except Exception as exc:  # noqa: BLE001 - a failing step must not stop the others
            log(f"WARNING: step {name} failed: {type(exc).__name__}: {exc}")
            failed.append(name)
            notes.append(f"{name}: FAILED {type(exc).__name__}")
        log(f"[{name}] {time.monotonic() - started:.0f}s")
    return notes, failed


# ── run record, lease ───────────────────────────────────────────────────────────────────────────────────────────────

def record_mode(only: list[str], failed: list[str]) -> str:
    """`maintenance` only when backfill and links both ran and neither failed; `recent_ok` reads that mode."""
    full = "backfill" in only and "links" in only and not ({"backfill", "links"} & set(failed))
    return MODE if full else PARTIAL_MODE


def record(status: str, note: str, duration_s: int, append=None, mode: str = MODE) -> None:
    from jobbot.store import Run, make_store

    run = Run(mode=mode, status=status, note=note[:900], duration_s=int(duration_s))
    (append or make_store("runs", "pg").append)(run)


def recent_ok(hours: float = DEFAULT_RECENT_HOURS, run=None) -> bool:
    """True when a `maintenance` run with status ok started within `hours`. One tiny query."""
    if run is None:
        from jobbot.store import pg

        run = pg._run
    rows = run("select 1 as ok from public.runs where mode = %s and status = 'ok' and run_at > now() - %s limit 1",
               (MODE, timedelta(hours=hours)))
    return bool(rows)


def holder_id() -> str:
    return f"actions:{os.environ.get('GITHUB_RUN_ID', '').strip() or 'local'}"


def main(argv: list[str] | None = None, sheet_factory=PgOnlySheet, runners: dict | None = None) -> int:
    from jobbot import config
    from jobbot.config import utf8_stdio
    from jobbot.store.jobs_schema import jobs_backend

    utf8_stdio()
    argv = list(argv if argv is not None else sys.argv[1:])
    config.load_env()
    if argv[:1] == ["recent"]:
        ap = argparse.ArgumentParser(prog="maintenance recent")
        ap.add_argument("--hours", type=float, default=DEFAULT_RECENT_HOURS)
        args = ap.parse_args(argv[1:])
        try:
            ok = jobs_backend() == "pg" and recent_ok(args.hours)
        except Exception as exc:  # noqa: BLE001 - unknown: the laptop then does its own steps
            print(f"unknown ({type(exc).__name__})")
            return 1
        print("recent" if ok else "none")
        return 0 if ok else 1

    ap = argparse.ArgumentParser(description="Jobs maintenance (backfill, links, reprioritize, archive) in Actions.")
    ap.add_argument("--dry-run", action="store_true", help="no lease, no writes, no run record")
    ap.add_argument("--only", default=",".join(STEPS), help="comma-separated subset of: " + ", ".join(STEPS))
    args = ap.parse_args(argv)
    only = [s.strip() for s in args.only.split(",") if s.strip()]
    bad = [s for s in only if s not in STEPS]
    if bad or not only:
        print(f"ERROR: --only takes {', '.join(STEPS)}; got {args.only!r}", file=sys.stderr)
        return 2
    only = [s for s in STEPS if s in only]  # always in the fixed order

    if jobs_backend() != "pg":
        print("maintenance skipped: JOBBOT_STORE_JOBS is not pg")
        return 0
    from scripts import runlock

    holder = holder_id()
    if not args.dry_run:
        if not runlock.take_lease(holder, LEASE_MINUTES):
            print(f"maintenance skipped: the {runlock.LEASE_NAME} lease is busy (the laptop is writing Jobs)")
            return 0
    started = time.monotonic()
    try:
        notes, failed = run_steps(only, args.dry_run, sheet_factory, runners)
        status = "error" if failed else "ok"
        if not args.dry_run:
            try:
                record(status, "; ".join(notes), int(time.monotonic() - started),
                       mode=record_mode(only, failed))
            except Exception as exc:  # noqa: BLE001
                print(f"WARNING: could not record the run: {type(exc).__name__}")
    finally:
        if not args.dry_run:
            runlock.release_lease(holder)
    print(f"maintenance {status}: " + "; ".join(notes))
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
