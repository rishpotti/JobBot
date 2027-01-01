"""Dump the live database and record what the dump must contain, from ONE snapshot.

    python -m scripts.backup_dump --dsn-env JOBBOT_BACKUP_PG_DSN --out work/jobbot.dump \
        --counts work/counts.json [--dry-run]

Why: a restore check that counts the live database afterwards has to tolerate rows written in between, which hides
real losses in small tables. Here a `repeatable read` transaction exports a snapshot (`pg_export_snapshot()`), the
fingerprint (row count of every table, policy/function/migration counts, an md5 of the rows of every table under
`--hash-max-rows` rows) is computed inside that transaction, and `pg_dump --snapshot=<id>` dumps the very same
snapshot while the transaction stays open. `scripts.backup_check --live-counts FILE` then requires the restored copy to
match EXACTLY. Privileges are kept in the dump (restored by `scripts.restore_backup`); `public.pending_jobs` and
`public.documents` keep their schema but no data (the PDFs are rebuilt by `scripts.docs_sync` from the laptop's files;
pending_jobs is a transient queue). Prints names and sizes only, never a DSN.
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
from pathlib import Path

SCHEMAS = ("public", "jobbot_private")
SKIP_DATA = ("public.pending_jobs", "public.documents")
HASH_MAX_ROWS = 500


def fingerprint(conn, hash_max_rows: int = HASH_MAX_ROWS) -> dict:
    """{'counts': {table: n}, 'hashes': {table: md5}, 'meta': {...}} read through `conn` (one open transaction)."""
    from psycopg import sql

    conn.execute("set local timezone = 'UTC0'")
    tables = conn.execute("select schemaname, tablename from pg_catalog.pg_tables where schemaname = any(%s) "
                          "order by 1, 2", (list(SCHEMAS),)).fetchall()
    counts: dict[str, int] = {}
    hashes: dict[str, str] = {}
    for schema, table in tables:
        ident = sql.Identifier(schema, table)
        name = f"{schema}.{table}"
        counts[name] = int(conn.execute(sql.SQL("select count(*) from {}").format(ident)).fetchone()[0])
        if name not in SKIP_DATA and counts[name] <= hash_max_rows:
            q = sql.SQL("select md5(coalesce(string_agg(x.t, E'\\n' order by x.t collate \"C\"), '')) "
                        "from (select t::text as t from {} t) x").format(ident)
            hashes[name] = conn.execute(q).fetchone()[0]
    meta = {
        "policies": int(conn.execute("select count(*) from pg_catalog.pg_policies where schemaname = any(%s)",
                                     (list(SCHEMAS),)).fetchone()[0]),
        "functions": int(conn.execute("select count(*) from pg_catalog.pg_proc p join pg_catalog.pg_namespace n "
                                      "on n.oid = p.pronamespace where n.nspname = any(%s)",
                                      (list(SCHEMAS),)).fetchone()[0]),
        "migrations": int(conn.execute("select count(*) from jobbot_private.schema_migrations").fetchone()[0]),
    }
    return {"counts": counts, "hashes": hashes, "meta": meta}


def pg_dump_argv(dsn: str, snapshot: str, out: Path) -> list[str]:
    argv = ["pg_dump", f"--dbname={dsn}", "--format=custom", "--no-owner", "--no-publications",
            "--enable-row-security", f"--snapshot={snapshot}"]
    for s in SCHEMAS:
        argv += ["-n", s]
    argv += [f"--exclude-table-data={t}" for t in SKIP_DATA]
    return [*argv, "--file", str(out)]


def run(dsn: str, out: Path, counts_file: Path, hash_max_rows: int = HASH_MAX_ROWS) -> int:
    from jobbot.store.pg import connect_retrying

    with connect_retrying(dsn, autocommit=True, connect_timeout=15) as conn:
        conn.execute("begin isolation level repeatable read, read only")
        snap = conn.execute("select pg_export_snapshot()").fetchone()[0]
        data = fingerprint(conn, hash_max_rows)
        try:
            p = subprocess.run(pg_dump_argv(dsn, snap, out), capture_output=True, text=True, check=False)
        except FileNotFoundError:
            print("error: pg_dump is not installed or not on PATH", file=sys.stderr)
            return 1
        conn.execute("rollback")
    if p.returncode != 0:
        tail = " | ".join((p.stderr or "").strip().splitlines()[-5:]).replace(dsn, "***")
        print(f"error: pg_dump failed (exit {p.returncode}): {tail}", file=sys.stderr)
        return 1
    data["skip_data"] = list(SKIP_DATA)
    counts_file.write_text(json.dumps(data, indent=1, sort_keys=True), encoding="utf-8")
    print(f"dump bytes: {out.stat().st_size}; {len(data['counts'])} tables fingerprinted")
    return 0


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="scripts.backup_dump", description=__doc__.split("\n")[0])
    p.add_argument("--dsn-env", default="JOBBOT_BACKUP_PG_DSN")
    p.add_argument("--out", type=Path, required=True)
    p.add_argument("--counts", type=Path, required=True)
    p.add_argument("--hash-max-rows", type=int, default=HASH_MAX_ROWS)
    p.add_argument("--dry-run", action="store_true")
    args = p.parse_args(argv)
    dsn = os.environ.get(args.dsn_env, "")
    if args.dry_run:
        print(f"would dump {args.dsn_env} ({'set' if dsn else 'not set'}) to {args.out} from one exported snapshot, "
              f"no data for {', '.join(SKIP_DATA)}, and write the fingerprint to {args.counts}")
        return 0
    if not dsn:
        print(f"error: {args.dsn_env} is not set", file=sys.stderr)
        return 1
    try:
        return run(dsn, args.out, args.counts, args.hash_max_rows)
    except Exception as e:
        print(f"error: {f'{type(e).__name__}: {e}'.splitlines()[0].replace(dsn, '***')}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
