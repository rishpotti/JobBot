"""Compare per-table row counts of the live database and a restored copy of its backup.

    python -m scripts.backup_check --live-dsn-env JOBBOT_BACKUP_PG_DSN --restored-dsn-env RESTORE_CHECK_DSN [--dry-run]

Counts every table in `public` and `jobbot_private`. The live database keeps changing while the dump runs, so a
difference up to `--tolerance-rows` (default 25) or `--tolerance-pct` (default 5) of the live count is accepted in
either direction; anything bigger, a table missing from the restored copy, or any table of the live database that
has rows while the restored copy has none, fails (exit 1). Tables whose data is deliberately not dumped
(`--skip-data public.pending_jobs`) must exist in the restored copy but their counts are not compared. Prints names
and numbers only, never a DSN.
"""

from __future__ import annotations

import argparse
import os
import sys

SCHEMAS = ("public", "jobbot_private")
DEFAULT_SKIP_DATA = ("public.pending_jobs",)


def count_tables(dsn: str) -> dict[str, int]:
    """{'schema.table': row count} for every table of both schemas."""
    import psycopg
    from psycopg import sql

    out: dict[str, int] = {}
    with psycopg.connect(dsn, autocommit=True, connect_timeout=15) as conn:
        rows = conn.execute("select schemaname, tablename from pg_catalog.pg_tables where schemaname = any(%s) "
                            "order by 1, 2", (list(SCHEMAS),)).fetchall()
        for schema, table in rows:
            q = sql.SQL("select count(*) from {}.{}").format(sql.Identifier(schema), sql.Identifier(table))
            out[f"{schema}.{table}"] = int(conn.execute(q).fetchone()[0])
    return out


def compare(live: dict[str, int], restored: dict[str, int], skip_data=DEFAULT_SKIP_DATA, tolerance_rows: int = 25,
            tolerance_pct: float = 5.0) -> list[str]:
    """Problems (empty list = the restore matches)."""
    problems: list[str] = []
    for table, n in sorted(live.items()):
        if table not in restored:
            problems.append(f"{table}: missing from the restored copy")
            continue
        if table in skip_data:
            continue
        r = restored[table]
        if n > 0 and r == 0:
            problems.append(f"{table}: live has {n} rows, restored has none")
        elif abs(n - r) > max(tolerance_rows, n * tolerance_pct / 100.0):
            problems.append(f"{table}: live {n} vs restored {r}")
    return problems


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="scripts.backup_check", description=__doc__.split("\n")[0])
    p.add_argument("--live-dsn-env", default="JOBBOT_BACKUP_PG_DSN")
    p.add_argument("--restored-dsn-env", default="RESTORE_CHECK_DSN")
    p.add_argument("--skip-data", action="append", default=list(DEFAULT_SKIP_DATA), metavar="SCHEMA.TABLE")
    p.add_argument("--tolerance-rows", type=int, default=25)
    p.add_argument("--tolerance-pct", type=float, default=5.0)
    p.add_argument("--dry-run", action="store_true", help="say what would be compared; connect to nothing")
    args = p.parse_args(argv)
    live_dsn = os.environ.get(args.live_dsn_env, "")
    restored_dsn = os.environ.get(args.restored_dsn_env, "")
    if args.dry_run:
        print(f"would count the rows of every table in {', '.join(SCHEMAS)} on {args.live_dsn_env} "
              f"({'set' if live_dsn else 'not set'}) and {args.restored_dsn_env} "
              f"({'set' if restored_dsn else 'not set'}) and compare them; data not compared: "
              f"{', '.join(args.skip_data)}")
        return 0
    if not live_dsn or not restored_dsn:
        print(f"error: {args.live_dsn_env} and {args.restored_dsn_env} must both be set", file=sys.stderr)
        return 1
    try:
        live = count_tables(live_dsn)
        restored = count_tables(restored_dsn)
    except Exception as e:  # a driver message may carry the host; keep the first line, drop DSNs
        msg = f"{type(e).__name__}: {e}".splitlines()[0]
        for s in (live_dsn, restored_dsn):
            msg = msg.replace(s, "***")
        print(f"error: {msg}", file=sys.stderr)
        return 1
    for table in sorted(live):
        mark = " (data not dumped)" if table in args.skip_data else ""
        print(f"{table}: live {live[table]}, restored {restored.get(table, 'MISSING')}{mark}")
    problems = compare(live, restored, tuple(args.skip_data), args.tolerance_rows, args.tolerance_pct)
    extra = sorted(set(restored) - set(live))
    if extra:
        print(f"note: tables only in the restored copy: {', '.join(extra)}")
    if problems:
        for line in problems:
            print(f"FAIL {line}", file=sys.stderr)
        return 1
    print(f"ok: {len(live)} tables match")
    return 0


if __name__ == "__main__":
    sys.exit(main())
