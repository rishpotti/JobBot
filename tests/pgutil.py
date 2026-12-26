"""Postgres helpers and fixtures for the tests marked `pg` (registered in conftest.py).

Where the database comes from: JOBBOT_TEST_PG_DSN (CI: a postgres:16 service container), else a local pgserver
(pip install pgserver; started once per test session in a temp directory, ~15 s, deleted at exit). With neither,
pg tests are skipped.
Never a real Supabase project: the DSN must point at a throwaway server (the fixtures create and drop databases).

Each test gets a fresh database cloned from a session template that has supabase/tests/shim.sql (what Supabase
provides) and every supabase/migrations/*.sql applied, in file-name order.

    @pytest.mark.pg
    def test_x(pg_db):                      # pg_db: superuser DSN of a fresh database
        owner = add_auth_user(pg_db, "a@example.com")
        dsn = agent_dsn(pg_db, owner)       # log in as jobbot_agent, linked to `owner`
        with psycopg.connect(pg_db) as conn, as_user(conn, owner):   # RLS as a signed-in user (aal2 by default)
            ...
"""

from __future__ import annotations

import contextlib
import json
import os
import tempfile
import uuid
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
SHIM = ROOT / "supabase" / "tests" / "shim.sql"
MIGRATIONS = ROOT / "supabase" / "migrations"
AGENT_TEST_PASSWORD = "agent-test-password"

_server = None
_base: str | None = None


def base_dsn() -> str | None:
    """Superuser DSN of the throwaway server, or None when there is none."""
    global _server, _base
    if _base:
        return _base
    dsn = os.environ.get("JOBBOT_TEST_PG_DSN", "").strip()
    if not dsn:
        try:
            import pgserver
        except ImportError:
            return None
        # one data directory per test process (parallel runs must not share or stop each other's server)
        data = Path(tempfile.mkdtemp(prefix="jobbot_pgserver_"))
        _server = pgserver.get_server(data, cleanup_mode="delete")
        dsn = _server.get_uri()
    _base = dsn
    return dsn


def with_db(dsn: str, dbname: str, **kw) -> str:
    from psycopg.conninfo import make_conninfo

    return make_conninfo(dsn, dbname=dbname, **kw)


def migration_files() -> list[Path]:
    return sorted(MIGRATIONS.glob("*.sql"))


def _admin(dsn: str):
    import psycopg

    return psycopg.connect(dsn, autocommit=True)


@pytest.fixture(scope="session")
def pg_template():
    pytest.importorskip("psycopg")
    base = base_dsn()
    if not base:
        pytest.skip("no Postgres: set JOBBOT_TEST_PG_DSN or pip install pgserver")
    files = migration_files()
    if not files:
        pytest.skip("no supabase/migrations/*.sql yet")
    name = f"jobbot_tmpl_{os.getpid()}"
    with _admin(base) as conn:
        conn.execute(f'drop database if exists "{name}" with (force)')
        conn.execute(f'create database "{name}"')
    with _admin(with_db(base, name)) as conn:
        conn.execute(SHIM.read_text(encoding="utf-8"))
        for f in files:
            conn.execute(f.read_text(encoding="utf-8"))
    yield base, name
    with _admin(base) as conn:
        conn.execute(f'drop database if exists "{name}" with (force)')


@pytest.fixture
def pg_db(pg_template):
    base, tmpl = pg_template
    name = f"jobbot_t_{uuid.uuid4().hex[:12]}"
    with _admin(base) as conn:
        conn.execute(f'create database "{name}" template "{tmpl}"')
    yield with_db(base, name)
    with _admin(base) as conn:
        conn.execute(f'drop database if exists "{name}" with (force)')


def add_auth_user(dsn: str, email: str) -> str:
    """Inserts an auth.users row (what signing up does on Supabase); returns its id."""
    uid = str(uuid.uuid4())
    with _admin(dsn) as conn:
        conn.execute("insert into auth.users (id, email) values (%s, %s)", (uid, email))
    return uid


def agent_dsn(dsn: str, owner_id: str) -> str:
    """Lets jobbot_agent log in (test password) and links it to `owner_id`; returns its DSN for this database."""
    with _admin(dsn) as conn:
        conn.execute(f"alter role jobbot_agent with login password '{AGENT_TEST_PASSWORD}'")
        conn.execute("insert into jobbot_private.agent_owners (role_name, user_id) values ('jobbot_agent', %s) "
                     "on conflict (role_name) do update set user_id = excluded.user_id", (owner_id,))
    return with_db(dsn, _dbname(dsn), user="jobbot_agent", password=AGENT_TEST_PASSWORD)


def scraper_dsn(dsn: str, owner_id: str) -> str:
    """Same as agent_dsn for jobbot_scraper (phase 2: the scraper writes its owner's Jobs rows and runs)."""
    with _admin(dsn) as conn:
        conn.execute(f"alter role jobbot_scraper with login password '{AGENT_TEST_PASSWORD}'")
        conn.execute("insert into jobbot_private.agent_owners (role_name, user_id) values ('jobbot_scraper', %s) "
                     "on conflict (role_name) do update set user_id = excluded.user_id", (owner_id,))
    return with_db(dsn, _dbname(dsn), user="jobbot_scraper", password=AGENT_TEST_PASSWORD)


def _dbname(dsn: str) -> str:
    from psycopg.conninfo import conninfo_to_dict

    return str(conninfo_to_dict(dsn).get("dbname"))


@contextlib.contextmanager
def as_user(conn, user_id: str | None, aal: str = "aal2", role: str = "authenticated"):
    """Inside a transaction on `conn`: act as a Supabase API request by `user_id` (role authenticated with JWT claims;
    user_id None + role "anon" = a signed-out request). Rolled back at the end."""
    with conn.transaction(force_rollback=True):
        claims = {"role": role, "aal": aal}
        if user_id:
            claims["sub"] = user_id
        conn.execute("select set_config('request.jwt.claims', %s, true)", (json.dumps(claims),))
        conn.execute(f"set local role {role}")
        yield conn
