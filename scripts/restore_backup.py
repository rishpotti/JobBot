"""Restore a JobBot database backup (the nightly `jobbot-backup-<date>` artifact) into a scratch Postgres.

    python -m scripts.restore_backup --file jobbot-2026-12-29.dump.age --key age-key.txt --target-dsn-env RESTORE_DSN
    python -m scripts.restore_backup --file jobbot.dump --target-dsn-env RESTORE_DSN --stub-auth      (plain dump, CI)
    add --dry-run to print the plan without touching anything

The target must be empty (no tables in `public` / `jobbot_private`). On a plain Postgres pass --stub-auth: it creates
what Supabase provides and the dump references (the roles anon/authenticated/service_role/jobbot_*, schema `auth` with
`auth.users`, `auth.uid()`, `auth.jwt()`, `auth.role()`) and, between the data and the constraints, one `auth.users`
row per distinct `user_id` found in the restored tables, so the foreign keys to `auth.users` can be created. The dump
holds no `auth` data and no passwords. The restore runs `pg_restore --no-owner` in three sections; privileges (GRANTs,
default privileges) and row level security policies are IN the dump, so the roles must exist first (the stub creates
them; Supabase has them). `--into-migrated` is the other route, for a NEW Supabase project: run `scripts.db migrate`
there, create the owner with the old UUID, then restore only the data section into the migrated schema.
Procedure: OPERATOR.md, section "Backups and restore".
Refuses a target that looks like production (same host as a configured JOBBOT_*PG_DSN, or a Supabase host)
unless --force-production. Never prints a DSN or a key.
"""

from __future__ import annotations

import argparse
import os
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DEFAULT_ENV = ROOT / ".env"
PROD_DSN_ENVS = ("JOBBOT_PG_DSN", "JOBBOT_PG_ADMIN_DSN", "JOBBOT_SCRAPER_PG_DSN", "JOBBOT_BACKUP_PG_DSN")
SCHEMAS = ("public", "jobbot_private")

STUB_SQL = """
do $$
declare r text;
begin
  foreach r in array array['anon', 'authenticated', 'service_role', 'jobbot_agent', 'jobbot_scraper',
                           'jobbot_backup', 'postgres', 'supabase_admin'] loop
    if not exists (select from pg_roles where rolname = r) then
      execute format('create role %I nologin', r);
    end if;
  end loop;
end $$;
create schema if not exists auth;
create table if not exists auth.users (id uuid primary key, email text);
create or replace function auth.uid() returns uuid language sql stable as $$
  select nullif(current_setting('request.jwt.claim.sub', true), '')::uuid $$;
create or replace function auth.jwt() returns jsonb language sql stable as $$
  select nullif(current_setting('request.jwt.claims', true), '')::jsonb $$;
create or replace function auth.role() returns text language sql stable as $$
  select nullif(current_setting('request.jwt.claim.role', true), '') $$;
"""

SEED_AUTH_SQL = """
do $$
declare t record;
begin
  for t in select c.table_schema, c.table_name from information_schema.columns c
           join information_schema.tables x on x.table_schema = c.table_schema and x.table_name = c.table_name
           where c.table_schema in ('public', 'jobbot_private') and c.column_name = 'user_id'
             and c.data_type = 'uuid' and x.table_type = 'BASE TABLE' loop
    execute format('insert into auth.users (id) select distinct user_id from %I.%I where user_id is not null '
                   'on conflict do nothing', t.table_schema, t.table_name);
  end loop;
end $$;
"""


class RestoreError(Exception):
    """A problem to report to the user (exit 1); the message never contains a secret or a DSN."""


def _scrub(text: str, *secrets_: str) -> str:
    for s in secrets_:
        if s:
            text = text.replace(s, "***")
    return text


def _env_value(name: str, env_file: Path) -> str:
    from scripts.db import env_value

    return env_value(name, env_file)


def _host_db(dsn: str) -> tuple[str, str]:
    from psycopg.conninfo import conninfo_to_dict

    d = conninfo_to_dict(dsn)
    return str(d.get("host") or d.get("hostaddr") or "").lower(), str(d.get("dbname") or "")


def looks_like_production(target_dsn: str, env_file: Path = DEFAULT_ENV) -> str | None:
    """Why `target_dsn` is considered production (a short reason), or None."""
    host, _ = _host_db(target_dsn)
    if "supabase" in host:
        return "the target host is a Supabase host"
    for name in PROD_DSN_ENVS:
        other = _env_value(name, env_file)
        if other and _host_db(other)[0] == host and host:
            return f"the target host equals the host of {name}"
    return None


def target_table_count(dsn: str) -> int:
    import psycopg

    with psycopg.connect(dsn, autocommit=True, connect_timeout=10) as conn:
        return int(conn.execute("select count(*) from pg_catalog.pg_tables where schemaname = any(%s)",
                                (list(SCHEMAS),)).fetchone()[0])


def run_sql(dsn: str, sql: str) -> None:
    import psycopg

    with psycopg.connect(dsn, autocommit=True, connect_timeout=10) as conn:
        conn.execute(sql)


def _run(argv: list[str], *secrets_: str) -> None:
    """Runs a tool; on failure raises with its (scrubbed) last stderr lines."""
    try:
        p = subprocess.run(argv, capture_output=True, text=True, check=False)
    except FileNotFoundError as e:
        raise RestoreError(f"{argv[0]} is not installed or not on PATH") from e
    if p.returncode != 0:
        tail = " | ".join((p.stderr or "").strip().splitlines()[-5:])
        raise RestoreError(f"{Path(argv[0]).name} failed (exit {p.returncode}): {_scrub(tail, *secrets_)}")


def decrypt(src: Path, key: Path, out: Path) -> None:
    _run(["age", "--decrypt", "-i", str(key), "-o", str(out), str(src)])


PUBLIC_SCHEMA_ENTRY = re.compile(r"^\d+; \d+ \d+ SCHEMA - public(\s|$)")


def toc_without_public_schema(dump: Path, out: Path) -> Path:
    """The dump's table of contents minus its `CREATE SCHEMA public` (pg_dump -n public includes it, and every
    database already has that schema, so pg_restore --exit-on-error would stop there). Its comment and grants stay."""
    try:
        p = subprocess.run(["pg_restore", "--list", str(dump)], capture_output=True, text=True, check=False)
    except FileNotFoundError as e:
        raise RestoreError("pg_restore is not installed or not on PATH") from e
    if p.returncode != 0:
        tail = " | ".join((p.stderr or "").strip().splitlines()[-5:])
        raise RestoreError(f"pg_restore --list failed (exit {p.returncode}): {tail}")
    lines = [ln for ln in (p.stdout or "").splitlines() if not PUBLIC_SCHEMA_ENTRY.match(ln)]
    out.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return out


def restore_dump(dump: Path, dsn: str, stub_auth: bool, into_migrated: bool = False) -> None:
    """pre-data → data → (seed auth.users) → post-data, into an empty target; or only the data section."""
    if stub_auth:
        run_sql(dsn, STUB_SQL)
    # privileges stay in the dump (grants + default privileges); policies are post-data
    common = ["pg_restore", "--no-owner", "--exit-on-error", f"--dbname={dsn}"]
    if into_migrated:
        _run([*common, "--data-only", str(dump)], dsn)
        return
    with tempfile.TemporaryDirectory(prefix="jobbot-toc-") as tmp:
        toc = toc_without_public_schema(dump, Path(tmp) / "toc.list")
        _run([*common, "--section=pre-data", f"--use-list={toc}", str(dump)], dsn)
    _run([*common, "--section=data", str(dump)], dsn)
    if stub_auth:
        run_sql(dsn, SEED_AUTH_SQL)
    _run([*common, "--section=post-data", str(dump)], dsn)


def plan(args, encrypted: bool) -> list[str]:
    steps = []
    if encrypted:
        steps.append("decrypt the file with age into a private temp directory")
    if args.stub_auth:
        steps.append("create the roles and the stub auth schema on the target")
    if args.into_migrated:
        steps.append("pg_restore --data-only into the already migrated schema (the owner must exist in auth.users)")
    else:
        steps.append("pg_restore pre-data, data" + (", seed auth.users from user_id columns" if args.stub_auth else "")
                     + ", post-data (--no-owner; privileges and policies come from the dump)")
    steps.append("delete the temp directory")
    return steps


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="scripts.restore_backup", description="Restore a JobBot backup dump.")
    p.add_argument("--file", type=Path, required=True, help="X.dump.age (encrypted) or X.dump (plain)")
    p.add_argument("--key", type=Path, help="age identity (private key) file; needed for .age files")
    g = p.add_mutually_exclusive_group(required=True)
    g.add_argument("--target-dsn", help="connection string of the EMPTY target database")
    g.add_argument("--target-dsn-env", help="name of the variable holding the target DSN")
    p.add_argument("--stub-auth", action="store_true", help="create roles + stub auth schema (plain Postgres)")
    p.add_argument("--into-migrated", action="store_true",
                   help="target already has the schema (scripts.db migrate): restore the data section only")
    p.add_argument("--force-production", action="store_true", help="allow a target that looks like production")
    p.add_argument("--env-file", type=Path, default=DEFAULT_ENV)
    p.add_argument("--dry-run", action="store_true", help="print the plan; change nothing")
    args = p.parse_args(argv)
    dsn = args.target_dsn or os.environ.get(args.target_dsn_env, "")
    try:
        if not dsn:
            raise RestoreError(f"{args.target_dsn_env} is not set")
        if not args.file.is_file():
            raise RestoreError(f"{args.file} does not exist")
        encrypted = args.file.suffix == ".age"
        if encrypted and not (args.key and args.key.is_file()):
            raise RestoreError("an encrypted backup needs --key PATH (the age private key file)")
        why = looks_like_production(dsn, args.env_file)
        if why and not args.force_production:
            raise RestoreError(f"refusing to restore: {why} (use --force-production only if you mean it)")
        if args.dry_run:
            print("dry run; would:")
            for s in plan(args, encrypted):
                print(f"  - {s}")
            return 0
        n = 0 if args.into_migrated else target_table_count(dsn)
        if n:
            raise RestoreError(f"the target already has {n} table(s) in public/jobbot_private; restore needs an empty "
                               "database")
        tmp = Path(tempfile.mkdtemp(prefix="jobbot_restore_"))
        try:
            os.chmod(tmp, 0o700)
            dump = args.file
            if encrypted:
                dump = tmp / "restore.dump"
                decrypt(args.file, args.key, dump)
            restore_dump(dump, dsn, args.stub_auth, args.into_migrated)
        finally:
            shutil.rmtree(tmp, ignore_errors=True)
        print("restored; verify with `python -m scripts.backup_check --live-counts counts.json` when you have the "
              "fingerprint, else inspect the tables")
        return 0
    except RestoreError as e:
        print(f"error: {_scrub(str(e), dsn)}", file=sys.stderr)
        return 1
    except Exception as e:
        print(f"error: {_scrub(f'{type(e).__name__}: {e}'.splitlines()[0], dsn)}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
