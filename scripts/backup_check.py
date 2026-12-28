"""Check a restored copy of the database against the fingerprint taken at dump time (exact match).

    python -m scripts.backup_check --live-counts work/counts.json --restored-dsn-env RESTORE_CHECK_DSN [--dry-run]

`scripts.backup_dump` writes the fingerprint (row counts, row hashes of small tables, policy/function/migration counts)
from the same exported snapshot `pg_dump` reads, so there is no drift to tolerate: every table's count must equal the
restored count, every hashed table (under 500 rows) must have the same md5 of its rows (proves the data is readable,
not just present), and `schema_migrations`, `pg_policies` and `pg_proc` counts must match. Tables whose data is
deliberately not dumped (`public.pending_jobs`, `public.documents`) must exist in the restored copy but are not
compared. Any difference exits 1. Prints names and numbers only, never a DSN.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path

from scripts.backup_dump import HASH_MAX_ROWS, SKIP_DATA, fingerprint

DEFAULT_SKIP_DATA = SKIP_DATA


def restored_fingerprint(dsn: str, hash_max_rows: int = HASH_MAX_ROWS) -> dict:
    import psycopg

    with psycopg.connect(dsn, autocommit=True, connect_timeout=15) as conn:
        conn.execute("begin isolation level repeatable read, read only")
        try:
            return fingerprint(conn, hash_max_rows)
        finally:
            conn.execute("rollback")


def compare(live: dict, restored: dict, skip_data=DEFAULT_SKIP_DATA) -> list[str]:
    """Problems (empty list = the restore matches exactly)."""
    problems: list[str] = []
    rc, rh = restored.get("counts", {}), restored.get("hashes", {})
    for table, n in sorted(live.get("counts", {}).items()):
        if table not in rc:
            problems.append(f"{table}: missing from the restored copy")
        elif table not in skip_data and rc[table] != n:
            problems.append(f"{table}: dumped {n} rows, restored {rc[table]}")
    for table, h in sorted(live.get("hashes", {}).items()):
        if table in rc and table not in skip_data and rh.get(table) != h:
            problems.append(f"{table}: row checksum differs after restore")
    for key, n in sorted(live.get("meta", {}).items()):
        got = restored.get("meta", {}).get(key)
        if got != n:
            problems.append(f"{key}: dumped {n}, restored {got}")
    return problems


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="scripts.backup_check", description=__doc__.split("\n")[0])
    p.add_argument("--live-counts", type=Path, required=True, help="the JSON written by scripts.backup_dump")
    p.add_argument("--restored-dsn-env", default="RESTORE_CHECK_DSN")
    p.add_argument("--dry-run", action="store_true", help="say what would be compared; connect to nothing")
    args = p.parse_args(argv)
    restored_dsn = os.environ.get(args.restored_dsn_env, "")
    if args.dry_run:
        print(f"would compare {args.live_counts} with the tables of {args.restored_dsn_env} "
              f"({'set' if restored_dsn else 'not set'}) exactly: counts, row checksums, policies, functions, "
              f"migrations; data not compared: {', '.join(DEFAULT_SKIP_DATA)}")
        return 0
    if not restored_dsn:
        print(f"error: {args.restored_dsn_env} must be set", file=sys.stderr)
        return 1
    try:
        live = json.loads(args.live_counts.read_text(encoding="utf-8"))
        restored = restored_fingerprint(restored_dsn)
    except Exception as e:  # a driver message may carry the host; keep the first line, drop the DSN
        msg = f"{type(e).__name__}: {e}".splitlines()[0].replace(restored_dsn, "***")
        print(f"error: {msg}", file=sys.stderr)
        return 1
    skip = tuple(live.get("skip_data", DEFAULT_SKIP_DATA))
    for table in sorted(live["counts"]):
        mark = " (data not dumped)" if table in skip else ""
        print(f"{table}: dumped {live['counts'][table]}, restored {restored['counts'].get(table, 'MISSING')}{mark}")
    problems = compare(live, restored, skip)
    extra = sorted(set(restored["counts"]) - set(live["counts"]))
    if extra:
        print(f"note: tables only in the restored copy: {', '.join(extra)}")
    if problems:
        for line in problems:
            print(f"FAIL {line}", file=sys.stderr)
        return 1
    print(f"ok: {len(live['counts'])} tables, {len(live['hashes'])} checksums, {len(live['meta'])} catalog counts "
          "match exactly")
    return 0


if __name__ == "__main__":
    sys.exit(main())
