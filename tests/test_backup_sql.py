"""Migration 20261229000200_backup.sql on Postgres: jobbot_backup is read-only and sees every RLS table;
grant_backup_policies() covers new tables; the restore stub is enough for the migrations; setup-backup."""

from __future__ import annotations

import psycopg
import pytest
from pgutil import _admin, add_auth_user, with_db

from scripts import db, restore_backup

pytestmark = pytest.mark.pg

DENIED = psycopg.errors.InsufficientPrivilege
PW = "backup-test-password"


def backup_conn(dsn: str):
    with _admin(dsn) as conn:
        conn.execute(f"alter role jobbot_backup with login password '{PW}'")
    from psycopg.conninfo import conninfo_to_dict

    return psycopg.connect(with_db(dsn, str(conninfo_to_dict(dsn)["dbname"]), user="jobbot_backup", password=PW),
                           autocommit=True)


def rls_tables(dsn: str) -> list[tuple[str, str]]:
    with _admin(dsn) as conn:
        return conn.execute("select schemaname, tablename from pg_tables where rowsecurity "
                            "and schemaname in ('public', 'jobbot_private') order by 1, 2").fetchall()


def test_backup_role_selects_every_rls_table_with_rows(pg_db):
    owner = add_auth_user(pg_db, "me@example.com")
    with _admin(pg_db) as conn:
        pid = conn.execute("insert into public.postings (job_key, company, title) values ('k', 'Acme', 'R') "
                           "returning id").fetchone()[0]
        conn.execute("insert into public.user_jobs (user_id, posting_id) values (%s, %s)", (owner, pid))
        conn.execute("insert into jobbot_private.agent_owners (role_name, user_id) values ('jobbot_agent', %s)",
                     (owner,))
    tables = rls_tables(pg_db)
    assert ("public", "user_jobs") in tables and ("jobbot_private", "agent_owners") in tables
    with backup_conn(pg_db) as conn:
        assert conn.execute("select current_user, current_setting('statement_timeout')").fetchone() == \
            ("jobbot_backup", "0")
        for schema, table in tables:
            conn.execute(f'select count(*) from "{schema}"."{table}"')  # no permission error
        assert conn.execute("select count(*) from public.user_jobs").fetchone()[0] == 1
        assert conn.execute("select count(*) from jobbot_private.agent_owners").fetchone()[0] == 1
        assert conn.execute("select count(*) from jobbot_private.schema_migrations").fetchone()[0] >= 1
        conn.execute("select last_value from public.postings_id_seq")  # pg_dump reads sequences


def test_backup_role_cannot_write_anything(pg_db):
    owner = add_auth_user(pg_db, "me@example.com")
    with _admin(pg_db) as conn:
        conn.execute("insert into public.postings (job_key) values ('k')")
    with backup_conn(pg_db) as conn:
        for stmt in ("insert into public.postings (job_key) values ('x')",
                     "update public.postings set title = 'x'",
                     "delete from public.postings",
                     "truncate public.postings",
                     "insert into jobbot_private.agent_owners (role_name, user_id) values ('r', '" + owner + "')",
                     "update jobbot_private.schema_migrations set version = version",
                     "select nextval('public.postings_id_seq')",
                     "create table public.nope (a int)",
                     "alter table public.postings add column z int"):
            with pytest.raises(psycopg.errors.Error) as e:
                conn.execute(stmt)
            assert isinstance(e.value, (DENIED, psycopg.errors.InsufficientPrivilege)), stmt
        # no table of either schema grants the role anything but select
        bad = conn.execute("""select table_schema || '.' || table_name || ':' || privilege_type
                              from information_schema.role_table_grants
                              where grantee = 'jobbot_backup' and privilege_type <> 'SELECT'""").fetchall()
        assert bad == []
        assert conn.execute("select count(*) from public.postings").fetchone()[0] == 1


def test_grant_backup_policies_covers_new_rls_tables_and_is_idempotent(pg_db):
    with _admin(pg_db) as conn:
        conn.execute("create table public.later_t (id int primary key, v text)")
        conn.execute("alter table public.later_t enable row level security")
        conn.execute("create table jobbot_private.later_p (id int)")
        conn.execute("alter table jobbot_private.later_p enable row level security")
        conn.execute("insert into public.later_t values (1, 'a')")
        conn.execute("insert into jobbot_private.later_p values (1)")
    with backup_conn(pg_db) as conn:  # select granted by default privileges, but RLS hides every row: no policy yet
        assert conn.execute("select count(*) from public.later_t").fetchone()[0] == 0
    with _admin(pg_db) as conn:
        conn.execute("select jobbot_private.grant_backup_policies()")
        conn.execute("select jobbot_private.grant_backup_policies()")
        assert conn.execute("select count(*) from pg_policies where policyname = 'backup_select'").fetchone()[0] == \
            len(rls_tables(pg_db))
    with backup_conn(pg_db) as conn:
        assert conn.execute("select count(*) from public.later_t").fetchone()[0] == 1
        assert conn.execute("select count(*) from jobbot_private.later_p").fetchone()[0] == 1
        with pytest.raises(DENIED):
            conn.execute("insert into public.later_t values (2, 'b')")


def test_grant_function_is_not_callable_by_other_logins(pg_db):
    owner = add_auth_user(pg_db, "me@example.com")
    from pgutil import agent_dsn

    with psycopg.connect(agent_dsn(pg_db, owner), autocommit=True) as conn:
        with pytest.raises(DENIED):
            conn.execute("select jobbot_private.grant_backup_policies()")
    with backup_conn(pg_db) as conn:
        with pytest.raises(DENIED):
            conn.execute("select jobbot_private.grant_backup_policies()")


def test_restore_stub_is_enough_for_the_migrations_and_seed_creates_users(pg_template):
    """On a bare database (no Supabase shim): the stub alone lets every migration apply, and the seed fills auth.users
    from user_id columns so foreign keys to auth.users can be created."""
    base, _ = pg_template
    name = "jobbot_stubcheck_db"
    with _admin(base) as conn:
        conn.execute(f'drop database if exists "{name}" with (force)')
        conn.execute(f'create database "{name}"')
    dsn = with_db(base, name)
    try:
        restore_backup.run_sql(dsn, restore_backup.STUB_SQL)
        restore_backup.run_sql(dsn, restore_backup.STUB_SQL)  # idempotent
        with _admin(dsn) as conn:
            for f in db.migration_files():
                conn.execute(f.read_text(encoding="utf-8"))
            uid = "11111111-1111-1111-1111-111111111111"
            conn.execute("alter table public.user_settings drop constraint user_settings_user_id_fkey")
            conn.execute("insert into public.user_settings (user_id) values (%s)", (uid,))
            assert restore_backup.target_table_count(dsn) > 5
        restore_backup.run_sql(dsn, restore_backup.SEED_AUTH_SQL)
        restore_backup.run_sql(dsn, restore_backup.SEED_AUTH_SQL)
        with _admin(dsn) as conn:
            assert [str(r[0]) for r in conn.execute("select id from auth.users")] == [uid]
            conn.execute("alter table public.user_settings add foreign key (user_id) references auth.users (id)")
    finally:
        with _admin(base) as conn:
            conn.execute(f'drop database if exists "{name}" with (force)')


def test_setup_backup(pg_db, tmp_path, monkeypatch, capsys):
    from psycopg.conninfo import conninfo_to_dict

    env = tmp_path / ".env"
    monkeypatch.setenv("JOBBOT_PG_ADMIN_DSN", pg_db)
    monkeypatch.setattr(db, "SESSION_POOLER_PORT", int(conninfo_to_dict(pg_db)["port"]))  # the test server's port
    assert db.main(["setup-backup", "--dry-run", "--env-file", str(env)]) == 0
    assert not env.exists()
    capsys.readouterr()
    assert db.main(["setup-backup", "--env-file", str(env)]) == 0
    out = capsys.readouterr().out
    dsn = db.read_env_file(env)["JOBBOT_BACKUP_PG_DSN"]
    assert conninfo_to_dict(dsn)["password"] not in out and "wrote JOBBOT_BACKUP_PG_DSN" in out
    assert "cannot write" in out
    with psycopg.connect(dsn) as conn:
        assert conn.execute("select current_user").fetchone()[0] == "jobbot_backup"


def test_fingerprint_is_stable_and_restore_comparison_matches(pg_db):
    from scripts import backup_check, backup_dump

    owner = add_auth_user(pg_db, "me@example.com")
    with _admin(pg_db) as conn:
        conn.execute("insert into jobbot_private.agent_owners (role_name, user_id) values ('jobbot_agent', %s)",
                     (owner,))
    a, b = (backup_check.restored_fingerprint(pg_db) for _ in range(2))
    assert a == b and a["counts"]["jobbot_private.agent_owners"] == 1
    assert "jobbot_private.agent_owners" in a["hashes"] and "public.documents" not in a["hashes"]
    assert a["meta"]["migrations"] > 0 and a["meta"]["policies"] > 0
    assert backup_check.compare(a, b) == []
    with _admin(pg_db) as conn:
        conn.execute("delete from jobbot_private.agent_owners")
    c = backup_check.restored_fingerprint(pg_db)
    assert backup_check.compare(a, c)
    assert backup_dump.SKIP_DATA == backup_check.DEFAULT_SKIP_DATA
