"""Rewrites the Google Sheet's Jobs and Archive tabs from Postgres: the read-only safety copy and the rollback export.

    python -m scripts.sheet_mirror [--tabs Jobs,Archive] [--dry-run] [--force]

Reads the Jobs view (user_jobs not archived, by seq) and the Archive view (archived, by archived_at then seq) of the
connected owner straight from Postgres, descriptions included for both, and writes header + rows to the Sheet tab of
the same name in chunks (<= 500 rows and <= 8 MB per request, RAW), then clears the rows below. The tab grows when
needed, never shrinks.

Refuses unless JOBBOT_STORE_JOBS=pg or --force: before the cutover the Sheet is the live store and must not be
overwritten. --dry-run prints the row counts and writes nothing.
"""

from __future__ import annotations

import argparse
import sys

CHUNK_ROWS = 500
CHUNK_BYTES = 8 * 1024 * 1024
TAB_SQL = {
    "Jobs": ("u.archived_at is null", "u.seq"),
    "Archive": ("u.archived_at is not null", "u.archived_at, u.seq"),
}


def col_letter(n: int) -> str:
    """1 -> A, 27 -> AA."""
    out = ""
    while n:
        n, r = divmod(n - 1, 26)
        out = chr(65 + r) + out
    return out


def tab_count(tab: str) -> int:
    from jobbot.store import pg

    where, _ = TAB_SQL[tab]
    return int(pg._run(f"select count(*) as n from public.user_jobs u where {where}")[0]["n"])


def tab_rows(tab: str) -> list[list[str]]:
    """The tab's rows from Postgres as lists of str in JOBS_COLUMNS order (Archive descriptions included)."""
    from jobbot.sinks.sheet import JOBS_COLUMNS
    from jobbot.store import pg
    from jobbot.store.jobs_schema import POSTING_COLUMNS

    where, order = TAB_SQL[tab]
    cols = ", ".join(f'{"p" if c in POSTING_COLUMNS else "u"}."{c}"' for c in JOBS_COLUMNS)
    rows = pg._run(f"select {cols} from public.user_jobs u join public.postings p on p.id = u.posting_id "
                   f"where {where} order by {order}")
    return [[str(r[c]) for c in JOBS_COLUMNS] for r in rows]


def chunks(rows: list[list[str]], max_rows: int = CHUNK_ROWS, max_bytes: int = CHUNK_BYTES):
    """Splits rows into runs of at most max_rows rows and about max_bytes of cell text (a row is never split)."""
    cur: list[list[str]] = []
    size = 0
    for row in rows:
        n = sum(len(c.encode("utf-8")) + 4 for c in row)
        if cur and (len(cur) >= max_rows or size + n > max_bytes):
            yield cur
            cur, size = [], 0
        cur.append(row)
        size += n
    if cur:
        yield cur


def write_tab(ws, header: list[str], rows: list[list[str]], max_rows: int = CHUNK_ROWS,
              max_bytes: int = CHUNK_BYTES) -> None:
    ncols = len(header)
    last = col_letter(ncols)
    total = len(rows) + 1
    old_rows = ws.row_count
    if old_rows < total or ws.col_count < ncols:
        ws.resize(rows=max(old_rows, total), cols=max(ws.col_count, ncols))
    start = 1
    for chunk in chunks([header, *rows], max_rows, max_bytes):
        end = start + len(chunk) - 1
        ws.update(values=chunk, range_name=f"A{start}:{last}{end}", value_input_option="RAW")
        start = end + 1
    if old_rows >= start:  # leftover rows below the data
        ws.batch_clear([f"A{start}:{col_letter(max(ws.col_count, ncols))}{old_rows}"])


def mirror(sh, tabs: list[str], max_rows: int = CHUNK_ROWS, max_bytes: int = CHUNK_BYTES, force: bool = False,
           errors: list[str] | None = None) -> dict[str, tuple[int, int]]:
    """Writes each tab; returns {tab: (new rows, the Sheet's previous data rows)}. A tab that is missing, or that
    would be emptied or shrink by more than 20% (unless force), is skipped and described in errors."""
    from jobbot.sinks.sheet import JOBS_COLUMNS

    errors = errors if errors is not None else []
    done = {}
    for tab in tabs:
        try:
            ws = sh.worksheet(tab)
        except Exception:  # gspread WorksheetNotFound or any lookup failure
            errors.append(f"no tab named {tab!r} in the Sheet")
            continue
        rows = tab_rows(tab)
        current = max(len(ws.col_values(1)) - 1, 0)
        if not force and (current > 0 or rows) and (not rows or len(rows) < 0.8 * current):
            errors.append(f"refusing to overwrite tab {tab!r}: Postgres has {len(rows)} rows but the Sheet has "
                          f"{current} (use --force)")
            continue
        write_tab(ws, list(JOBS_COLUMNS), rows, max_rows, max_bytes)
        done[tab] = (len(rows), current)
    return done


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="sheet_mirror", description=__doc__,
                                formatter_class=argparse.RawTextHelpFormatter)
    p.add_argument("--tabs", default="Jobs,Archive", help="comma separated; default Jobs,Archive")
    p.add_argument("--dry-run", action="store_true", help="print the row counts; write nothing")
    p.add_argument("--force", action="store_true", help="mirror even if not pg, or if a tab would empty or shrink >20%")
    return p


def main(argv: list[str] | None = None, sh=None) -> int:
    from jobbot import config
    from jobbot.store.jobs_schema import jobs_backend

    config.utf8_stdio()
    args = build_parser().parse_args(argv)
    tabs = [t.strip() for t in args.tabs.split(",") if t.strip()]
    bad = [t for t in tabs if t not in TAB_SQL]
    if bad or not tabs:
        print(f"ERROR: --tabs takes Jobs and/or Archive, got {args.tabs!r}", file=sys.stderr)
        return 2
    config.load_env()
    try:
        if jobs_backend() != "pg" and not args.force:
            print("ERROR: refusing: JOBBOT_STORE_JOBS is not pg, so the Sheet is the live store and must not be "
                  "overwritten (use --force to mirror anyway)", file=sys.stderr)
            return 2
        if args.dry_run:
            counts = ", ".join(f"{t}: {tab_count(t)} rows" for t in tabs)
            print(f"would mirror {counts} (dry run, nothing written)")
            return 0
        if sh is None:
            from jobbot.sinks.sheet import open_google_sheet

            sh = open_google_sheet()
        errors: list[str] = []
        done = mirror(sh, tabs, force=args.force, errors=errors)
    except (ValueError, RuntimeError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 2
    if done:
        print("mirrored " + ", ".join(f"{t}: {n} rows (Sheet had {old})" for t, (n, old) in done.items()))
    for e in errors:
        print(f"ERROR: {e}", file=sys.stderr)
    return 2 if errors else 0


if __name__ == "__main__":
    sys.exit(main())
