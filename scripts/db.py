"""Database administration: migrations, the agent/scraper logins, backend switches and status.

    python -m scripts.db migrate [--dsn-env JOBBOT_PG_ADMIN_DSN] [--env-file PATH] [--dry-run]
    python -m scripts.db setup [--owner-email EMAIL] [--env-file PATH] [--dry-run]
    python -m scripts.db setup-scraper [--owner-email EMAIL] [--env-file PATH] [--dry-run]
    python -m scripts.db setup-backup [--env-file PATH] [--dry-run]
    python -m scripts.db use {pg,sheet} [--entity questions|runs|accounts|events|jobs] [--env-file PATH] [--dry-run]
    python -m scripts.db status [--env-file PATH]

Never prints a password or connection string. The env file defaults to the repo's `.env`; values already in the
process environment win over the file (as with python-dotenv).
"""

from __future__ import annotations

import argparse
import hashlib
import os
import re
import secrets
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
MIGRATIONS_DIR = ROOT / "supabase" / "migrations"
DEFAULT_ENV = ROOT / ".env"
ADMIN_ENV = "JOBBOT_PG_ADMIN_DSN"
AGENT_ENV = "JOBBOT_PG_DSN"
SCRAPER_ENV = "JOBBOT_SCRAPER_PG_DSN"
BACKUP_ENV = "JOBBOT_BACKUP_PG_DSN"
SESSION_POOLER_PORT = 5432  # pg_dump needs a session connection, not the transaction pooler (6543)
ENTITIES = ("questions", "runs", "accounts", "events")  # same as jobbot.store.base.ENTITIES (tested)
LOCK_KEY = 726_001_001  # pg_advisory_lock key for migrate
COUNT_TABLES = ("questions", "runs", "ats_accounts", "job_events")
JOBS_ENTITY = "jobs"  # JOBBOT_STORE_JOBS: never set by a global `use`, ignores JOBBOT_STORE

_LINE = re.compile(r"^\s*(?:export\s+)?([A-Za-z_][A-Za-z0-9_]*)\s*=(.*)$")


class DbError(Exception):
    """A problem to report to the user (exit 1); the message never contains a secret."""


# ── env file ────────────────────────────────────────────────────────────────────────────────────────────────────

def _parse_value(raw: str) -> str:
    v = raw.strip()
    if len(v) >= 2 and v[0] == v[-1] == '"':
        return re.sub(r'\\(["\\])', r"\1", v[1:-1])
    if len(v) >= 2 and v[0] == v[-1] == "'":
        return v[1:-1]
    return re.split(r"\s+#", v, maxsplit=1)[0].strip()


def read_env_file(path: Path) -> dict[str, str]:
    """KEY=value pairs of an env file (last one wins). Missing file: empty."""
    out: dict[str, str] = {}
    if not path.is_file():
        return out
    for line in path.read_text(encoding="utf-8").splitlines():
        m = _LINE.match(line)
        if m and not line.lstrip().startswith("#"):
            out[m.group(1)] = _parse_value(m.group(2))
    return out


def env_value(name: str, env_file: Path) -> str:
    """Process environment first, then the env file; stripped; '' when unset."""
    return (os.environ.get(name) or read_env_file(env_file).get(name, "")).strip()


def _format_value(value: str) -> str:
    if re.search(r"[\s#'\"\\]", value):
        return '"' + value.replace("\\", "\\\\").replace('"', '\\"') + '"'
    return value


def set_env_var(path: Path, key: str, value: str) -> None:
    """Replaces (the last) `KEY=...` line or appends one; every other byte of the file is left alone."""
    data = path.read_bytes() if path.is_file() else b""
    text = data.decode("utf-8")
    new = f"{key}={_format_value(value)}"
    lines = text.splitlines(keepends=True)
    idx = [i for i, ln in enumerate(lines) if not ln.lstrip().startswith("#") and (m := _LINE.match(ln.rstrip("\r\n")))
           and m.group(1) == key]
    if idx:
        i = idx[-1]
        ending = lines[i][len(lines[i].rstrip("\r\n")):]
        lines[i] = new + ending
    else:
        nl = "\r\n" if "\r\n" in text else "\n"
        if lines and not lines[-1].endswith(("\n", "\r")):
            lines[-1] += nl
        lines.append(new + nl)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes("".join(lines).encode("utf-8"))


# ── connections ─────────────────────────────────────────────────────────────────────────────────────────────────

def scrub(text: str, *secrets_: str) -> str:
    for s in secrets_:
        if s:
            text = text.replace(s, "***")
    return text


def connect(dsn: str, autocommit: bool = True):
    import psycopg

    return psycopg.connect(dsn, autocommit=autocommit, connect_timeout=10, application_name="jobbot-db",
                           prepare_threshold=None)


def role_dsn(admin_dsn: str, role: str, password: str) -> str:
    """The admin DSN with the user swapped for `role` (`postgres.<ref>` → `<role>.<ref>`) and a new password."""
    from psycopg.conninfo import conninfo_to_dict, make_conninfo

    user = str(conninfo_to_dict(admin_dsn).get("user") or "")
    if user == "postgres":
        new_user = role
    elif user.startswith("postgres."):
        new_user = f"{role}.{user.split('.', 1)[1]}"
    else:
        raise DbError("the admin DSN's user must be `postgres` or `postgres.<project ref>`")
    return make_conninfo(admin_dsn, user=new_user, password=password)


_GENERATED: list[str] = []


def _known_secrets(env_file: Path) -> tuple[str, ...]:
    """Every DSN (environment and env file) with its password, plus passwords generated in this run."""
    from psycopg.conninfo import conninfo_to_dict

    found = list(_GENERATED)
    file_vars = read_env_file(env_file)
    for name in (ADMIN_ENV, AGENT_ENV, SCRAPER_ENV, BACKUP_ENV):
        for dsn in (os.environ.get(name), file_vars.get(name)):
            if dsn:
                found.append(dsn)
                try:
                    found.append(str(conninfo_to_dict(dsn).get("password") or ""))
                except Exception:
                    pass
    return tuple(s for s in found if s)


def _admin_dsn(args) -> str:
    name = getattr(args, "dsn_env", None) or ADMIN_ENV
    dsn = env_value(name, args.env_file)
    if not dsn:
        raise DbError(f"{name} is not set (environment or {args.env_file.name}): "
                      "the `postgres` role's connection string")
    return dsn


# ── migrate ─────────────────────────────────────────────────────────────────────────────────────────────────────

BOOTSTRAP = """
create schema if not exists jobbot_private;
create table if not exists jobbot_private.schema_migrations (
  version text primary key, applied_at timestamptz not null default now(), checksum text);
alter table jobbot_private.schema_migrations add column if not exists checksum text;
"""


def migration_files(directory: Path = MIGRATIONS_DIR) -> list[Path]:
    return sorted(directory.glob("*.sql"))


def file_checksum(path: Path) -> str:
    data = path.read_bytes().replace(b"\r\n", b"\n").replace(b"\r", b"\n")  # CRLF and LF checkouts agree
    return hashlib.sha256(data).hexdigest()


def _has_checksum(conn) -> bool:
    return conn.execute("select count(*) from information_schema.columns where table_schema = 'jobbot_private' "
                        "and table_name = 'schema_migrations' and column_name = 'checksum'").fetchone()[0] > 0


def run_migrate(admin_dsn: str, dry_run: bool, directory: Path = MIGRATIONS_DIR) -> list[str]:
    """Applies pending migrations in name order, one transaction each; returns the versions (to be) applied."""
    files = migration_files(directory)
    with connect(admin_dsn) as conn:
        if not dry_run:
            conn.execute("select pg_advisory_lock(%s)", (LOCK_KEY,))  # one migrate at a time; freed on disconnect
        have_table = conn.execute("select to_regclass('jobbot_private.schema_migrations')").fetchone()[0] is not None
        if not dry_run:
            conn.execute(BOOTSTRAP)
            have_table = True
        applied = dict(conn.execute("select version, checksum from jobbot_private.schema_migrations").fetchall()) \
            if have_table and not (dry_run and not _has_checksum(conn)) else {}
        by_stem = {f.stem: f for f in files}
        for version, checksum in applied.items():
            if checksum and version in by_stem and file_checksum(by_stem[version]) != checksum:
                raise DbError(f"migration {version} was changed after it was applied; add a new migration instead")
        pending = [f for f in files if f.stem not in applied]
        if not dry_run:
            for version, checksum in applied.items():  # adopt migrations recorded without a checksum
                if not checksum and version in by_stem:
                    conn.execute("update jobbot_private.schema_migrations set checksum = %s where version = %s",
                                 (file_checksum(by_stem[version]), version))
            for f in pending:
                with conn.transaction():
                    conn.execute(f.read_text(encoding="utf-8"))
                    conn.execute("insert into jobbot_private.schema_migrations (version, checksum) values (%s, %s) "
                                 "on conflict (version) do update set checksum = excluded.checksum",
                                 (f.stem, file_checksum(f)))
    return [f.stem for f in pending]


def cmd_migrate(args) -> int:
    pending = run_migrate(_admin_dsn(args), args.dry_run)
    if args.dry_run:
        print(f"would apply {len(pending)} migration(s)" + "".join(f"\n  {v}" for v in pending))
    elif pending:
        print(f"applied {len(pending)} migration(s)" + "".join(f"\n  {v}" for v in pending))
    else:
        print("database is up to date (0 migrations pending)")
    return 0


# ── setup / setup-scraper ───────────────────────────────────────────────────────────────────────────────────────

def find_owner(conn, email: str | None) -> tuple[str, str]:
    """(id, email) of the auth user to link the agent to."""
    if email:
        rows = conn.execute("select id::text, coalesce(email, '') from auth.users where lower(email) = lower(%s)",
                            (email,)).fetchall()
        if not rows:
            raise DbError(f"no auth user with email {email}: create it in the Supabase dashboard first")
    else:
        rows = conn.execute("select id::text, coalesce(email, '') from auth.users limit 2").fetchall()
        if not rows:
            raise DbError("there is no auth user yet: create one in the Supabase dashboard, then run setup again")
        if len(rows) > 1:
            raise DbError("more than one auth user exists: pass --owner-email EMAIL")
    return rows[0]


def _set_login(conn, role: str, password: str) -> None:
    from psycopg import sql

    conn.execute(sql.SQL("alter role {} with login password {}").format(sql.Identifier(role), sql.Literal(password)))


def _check_login(dsn: str, query: str, password: str) -> object:
    """Runs `query` as the new login (retrying briefly: a pooler may lag after a password change)."""
    last = ""
    for attempt in range(4):
        try:
            with connect(dsn) as conn:
                return conn.execute(query).fetchone()[0]
        except Exception as e:  # psycopg.OperationalError and friends
            last = scrub(f"{type(e).__name__}: {e}".splitlines()[0], password, dsn)
            if attempt < 3:
                time.sleep(2)
    raise DbError(f"could not connect with the new login ({last})")


def cmd_setup(args) -> int:
    admin = _admin_dsn(args)
    pending = run_migrate(admin, args.dry_run)
    with connect(admin) as conn:
        owner_id, owner_email = find_owner(conn, args.owner_email)
        if args.dry_run:
            print(f"would apply {len(pending)} migration(s), link jobbot_agent to {owner_email or owner_id}, set a "
                  f"new password, write {AGENT_ENV} to {args.env_file.name}")
            return 0
        password = secrets.token_urlsafe(32)
        _GENERATED.append(password)
        _set_login(conn, "jobbot_agent", password)
        conn.execute("insert into jobbot_private.agent_owners (role_name, user_id) values ('jobbot_agent', %s) "
                     "on conflict (role_name) do update set user_id = excluded.user_id", (owner_id,))
    dsn = role_dsn(admin, "jobbot_agent", password)
    set_env_var(args.env_file, AGENT_ENV, dsn)
    print(f"applied {len(pending)} migration(s); jobbot_agent linked to {owner_email or owner_id}")
    print(f"wrote {AGENT_ENV} to {args.env_file.name}")
    seen = _check_login(dsn, "select jobbot_private.current_user_id()::text", password)
    if seen != owner_id:
        raise DbError("the agent login does not resolve to its owner; check jobbot_private.agent_owners")
    print("checked: the agent login connects and sees its owner")
    return 0


def cmd_setup_scraper(args) -> int:
    admin = _admin_dsn(args)
    pending = run_migrate(admin, args.dry_run)
    with connect(admin) as conn:
        owner_id, owner_email = find_owner(conn, args.owner_email)
        if args.dry_run:
            print(f"would apply {len(pending)} migration(s), link jobbot_scraper to {owner_email or owner_id}, set a "
                  f"new password, write {SCRAPER_ENV} to {args.env_file.name}")
            return 0
        password = secrets.token_urlsafe(32)
        _GENERATED.append(password)
        _set_login(conn, "jobbot_scraper", password)
        conn.execute("insert into jobbot_private.agent_owners (role_name, user_id) values ('jobbot_scraper', %s) "
                     "on conflict (role_name) do update set user_id = excluded.user_id", (owner_id,))
    dsn = role_dsn(admin, "jobbot_scraper", password)
    set_env_var(args.env_file, SCRAPER_ENV, dsn)
    print(f"applied {len(pending)} migration(s); jobbot_scraper linked to {owner_email or owner_id}")
    print(f"wrote {SCRAPER_ENV} to {args.env_file.name}")
    seen = _check_login(dsn, "select jobbot_private.current_user_id()::text", password)
    if seen != owner_id:
        raise DbError("the scraper login does not resolve to its owner; check jobbot_private.agent_owners")
    _check_login(dsn, "select count(*) from public.postings", password)
    print("checked: the scraper login connects, sees its owner and can read postings")
    return 0


def cmd_setup_backup(args) -> int:
    """The read-only backup login (`jobbot_backup`, created by the backup migration) on the session pooler."""
    from psycopg.conninfo import make_conninfo

    admin = _admin_dsn(args)
    pending = run_migrate(admin, args.dry_run)
    if args.dry_run:
        print(f"would apply {len(pending)} migration(s), set a new password for jobbot_backup, write {BACKUP_ENV} "
              f"(port {SESSION_POOLER_PORT}) to {args.env_file.name}")
        return 0
    password = secrets.token_urlsafe(32)
    _GENERATED.append(password)
    with connect(admin) as conn:
        _set_login(conn, "jobbot_backup", password)
    dsn = make_conninfo(role_dsn(admin, "jobbot_backup", password), port=SESSION_POOLER_PORT)
    set_env_var(args.env_file, BACKUP_ENV, dsn)
    print(f"applied {len(pending)} migration(s); jobbot_backup has a new login")
    print(f"wrote {BACKUP_ENV} to {args.env_file.name} (session pooler, port {SESSION_POOLER_PORT})")
    _check_login(dsn, "select count(*) from public.postings", password)
    writable = _check_login(dsn, "select has_table_privilege(current_user, 'public.postings', 'insert,update,delete,"
                                 "truncate')", password)
    if writable:
        raise DbError("the backup login can write to public.postings; it must be read-only")
    print("checked: the backup login connects, reads the tables and cannot write")
    print(f"next: add {BACKUP_ENV} (from {args.env_file.name}) and BACKUP_AGE_RECIPIENT as GitHub Actions secrets")
    return 0


# ── use / status ────────────────────────────────────────────────────────────────────────────────────────────────

def store_key(entity: str | None) -> str:
    return "JOBBOT_STORE" if not entity else f"JOBBOT_STORE_{entity.upper()}"


def cmd_use(args) -> int:
    key = store_key(args.entity)
    if args.backend == "pg" and not env_value(AGENT_ENV, args.env_file):
        raise DbError(f"{AGENT_ENV} is not set (environment or {args.env_file.name}); "
                      "run `python -m scripts.db setup` first")
    if args.dry_run:
        print(f"would set {key}={args.backend} in {args.env_file.name}")
        return 0
    set_env_var(args.env_file, key, args.backend)
    print(f"set {key}={args.backend} in {args.env_file.name}")
    if not args.entity:
        overrides = {e: v for e in ENTITIES if (v := env_value(store_key(e), args.env_file)) and v != args.backend}
        for e, v in overrides.items():
            print(f"note: {store_key(e)}={v} still overrides {e}")
    return 0


def effective_backends(env_file: Path) -> dict[str, str]:
    default = env_value("JOBBOT_STORE", env_file) or "sheet"
    return {e: env_value(store_key(e), env_file) or default for e in ENTITIES}


def jobs_backend(env_file: Path) -> str:
    """The Jobs/Archive backend: JOBBOT_STORE_JOBS only (the global switch does not apply)."""
    return env_value(store_key(JOBS_ENTITY), env_file) or "sheet"


def cmd_status(args) -> int:
    for entity, backend in effective_backends(args.env_file).items():
        print(f"{entity}: {backend}")
    print(f"jobs: {jobs_backend(args.env_file)}")
    for name in (AGENT_ENV, ADMIN_ENV, SCRAPER_ENV):
        print(f"{name}: {'set' if env_value(name, args.env_file) else 'not set'}")
    dsn = env_value(AGENT_ENV, args.env_file)
    if not dsn:
        return 0
    try:
        with connect(dsn) as conn:
            versions = [r[0] for r in conn.execute("select version from jobbot_private.schema_migrations order by 1")]
            print(f"migrations applied: {len(versions)}" + (f" (latest {versions[-1]})" if versions else ""))
            for table in COUNT_TABLES:
                print(f"{table}: {conn.execute(f'select count(*) from public.{table}').fetchone()[0]} rows")
            postings = conn.execute("select count(*) from public.postings").fetchone()[0]
            active, archived = conn.execute("select count(*) filter (where archived_at is null), "
                                            "count(*) filter (where archived_at is not null) "
                                            "from public.user_jobs").fetchone()
            print(f"postings: {postings} rows")
            print(f"user_jobs: {active} active, {archived} archived")
    except Exception as e:
        print(f"cannot read the database as jobbot_agent: {scrub(f'{type(e).__name__}: {e}'.splitlines()[0], dsn)}")
        return 1
    return 0


# ── cli ─────────────────────────────────────────────────────────────────────────────────────────────────────────

def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="scripts.db", description=__doc__.split("\n")[0])
    sub = p.add_subparsers(dest="cmd", required=True)

    def add(name: str, fn, help_: str):
        sp = sub.add_parser(name, help=help_)
        sp.add_argument("--env-file", type=Path, default=DEFAULT_ENV, help="env file to read and edit (default .env)")
        sp.add_argument("--dry-run", action="store_true", help="show what would happen; change nothing")
        sp.set_defaults(fn=fn)
        return sp

    sp = add("migrate", cmd_migrate, "apply pending supabase/migrations/*.sql")
    sp.add_argument("--dsn-env", default=ADMIN_ENV, help="name of the variable holding the admin DSN")
    sp = add("setup", cmd_setup, "migrate, then create the jobbot_agent login and write JOBBOT_PG_DSN")
    sp.add_argument("--owner-email", help="auth user the agent works for (default: the only user)")
    sp = add("setup-scraper", cmd_setup_scraper,
             "link jobbot_scraper to the owner, create its login and write JOBBOT_SCRAPER_PG_DSN")
    sp.add_argument("--owner-email", help="auth user the scraper works for (default: the only user)")
    add("setup-backup", cmd_setup_backup, "create the read-only jobbot_backup login and write JOBBOT_BACKUP_PG_DSN")
    sp = add("use", cmd_use, "choose the backend (globally or per entity)")
    sp.add_argument("backend", choices=("pg", "sheet"))
    sp.add_argument("--entity", choices=(*ENTITIES, JOBS_ENTITY))
    add("status", cmd_status, "backends, which DSNs are set, migrations and row counts")
    return p


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        return args.fn(args)
    except DbError as e:
        print(f"error: {e}", file=sys.stderr)
        return 1
    except Exception as e:  # never let a driver message carry a connection string out
        secrets_ = _known_secrets(getattr(args, "env_file", DEFAULT_ENV))
        print(f"error: {scrub(f'{type(e).__name__}: {e}'.splitlines()[0], *secrets_)}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
