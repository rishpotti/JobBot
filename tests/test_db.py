"""scripts.db: env-file editing, DSN rewriting, `use` rules, dry runs (offline) and migrate/setup on Postgres."""

from __future__ import annotations

import pytest
from pgutil import SHIM, add_auth_user, with_db

from scripts import db

N_MIGRATIONS = len(db.migration_files())


def run(*argv: str) -> int:
    return db.main(list(argv))


@pytest.fixture
def envf(tmp_path, monkeypatch):
    for k in ("JOBBOT_STORE", "JOBBOT_PG_DSN", "JOBBOT_PG_ADMIN_DSN", "JOBBOT_SCRAPER_PG_DSN",
              *(db.store_key(e) for e in db.ENTITIES)):
        monkeypatch.delenv(k, raising=False)
    return tmp_path / ".env"


# ── offline ─────────────────────────────────────────────────────────────────────────────────────────────────────

def test_entities_match_the_store_contract():
    from jobbot.store.base import ENTITIES

    assert tuple(ENTITIES) == db.ENTITIES


@pytest.mark.parametrize("before, after", [
    (b"", b"K=v\n"),
    (b"A=1\nK=old\r\nB=2", b"A=1\nK=v\r\nB=2"),                      # replaced in place, line ending kept
    (b"A=1\r\nB=2", b"A=1\r\nB=2\r\nK=v\r\n"),                       # appended with the file's own ending
    (b"# K=no\nexport K=a\nK=b\n  # x\n", b"# K=no\nexport K=a\nK=v\n  # x\n"),  # comments untouched, last one wins
    (b"A='x y'  # c\n\n\nZ=\xc3\xa9\n", b"A='x y'  # c\n\n\nZ=\xc3\xa9\nK=v\n"),
])
def test_set_env_var_touches_one_line(tmp_path, before, after):
    p = tmp_path / ".env"
    p.write_bytes(before)
    db.set_env_var(p, "K", "v")
    assert p.read_bytes() == after


def test_env_values_round_trip(tmp_path):
    p = tmp_path / ".env"
    for v in ("postgresql://u:p@h:5432/d?x=1", "host=h user=u password='a b' dbname=d", 'q"uo\\te # c'):
        db.set_env_var(p, "K", v)
        assert db.read_env_file(p)["K"] == v


@pytest.mark.parametrize("admin, role, user", [
    ("postgresql://postgres:old@db.example.com:5432/postgres", "jobbot_agent", "jobbot_agent"),
    ("postgresql://postgres.abcd:old@pool.example.com:5432/postgres?sslmode=require", "jobbot_scraper",
     "jobbot_scraper.abcd"),
])
def test_role_dsn_swaps_user_and_password_only(admin, role, user):
    from psycopg.conninfo import conninfo_to_dict

    new, old = conninfo_to_dict(db.role_dsn(admin, role, "NEWPW")), conninfo_to_dict(admin)
    assert new["user"] == user and new["password"] == "NEWPW"
    assert {k: v for k, v in new.items() if k not in ("user", "password")} == \
        {k: v for k, v in old.items() if k not in ("user", "password")}


def test_role_dsn_rejects_other_users():
    with pytest.raises(db.DbError):
        db.role_dsn("postgresql://someone:x@h/db", "jobbot_agent", "pw")


def test_use_rules(envf, capsys):
    assert run("use", "pg", "--env-file", str(envf)) == 1                       # no JOBBOT_PG_DSN anywhere
    assert not envf.exists()
    envf.write_text("JOBBOT_PG_DSN=postgresql://x\nJOBBOT_STORE_RUNS=sheet\n")
    assert run("use", "pg", "--dry-run", "--env-file", str(envf)) == 0
    assert "JOBBOT_STORE" not in db.read_env_file(envf)                         # dry run changed nothing
    assert run("use", "pg", "--env-file", str(envf)) == 0
    assert "JOBBOT_STORE_RUNS=sheet still overrides runs" in capsys.readouterr().out
    assert run("use", "sheet", "--entity", "events", "--env-file", str(envf)) == 0
    assert db.effective_backends(envf) == {"questions": "pg", "runs": "sheet", "accounts": "pg", "events": "sheet"}


def test_use_jobs_is_its_own_switch(envf, capsys):
    envf.write_text("JOBBOT_PG_DSN=postgresql://x\n")
    assert run("use", "pg", "--env-file", str(envf)) == 0                       # global: never touches jobs
    assert "JOBBOT_STORE_JOBS" not in db.read_env_file(envf) and db.jobs_backend(envf) == "sheet"
    assert run("use", "pg", "--entity", "jobs", "--env-file", str(envf)) == 0
    assert db.read_env_file(envf)["JOBBOT_STORE_JOBS"] == "pg" and db.jobs_backend(envf) == "pg"
    assert run("use", "sheet", "--env-file", str(envf)) == 0
    assert db.jobs_backend(envf) == "pg"                                        # a global `use` leaves it alone
    assert run("status", "--env-file", str(envf)) == 1                          # unreachable DSN: reports, exit 1
    assert "jobs: pg" in capsys.readouterr().out


def test_status_without_dsn_prints_no_values(envf, capsys):
    envf.write_text("JOBBOT_PG_ADMIN_DSN=postgresql://postgres:SECRET@h/db\n")
    assert run("status", "--env-file", str(envf)) == 0
    out = capsys.readouterr().out
    assert "SECRET" not in out and "JOBBOT_PG_ADMIN_DSN: set" in out and "JOBBOT_PG_DSN: not set" in out
    assert "questions: sheet" in out and "jobs: sheet" in out


def test_missing_admin_dsn_is_an_error(envf, capsys):
    for cmd in ("migrate", "setup", "setup-scraper"):
        assert run(cmd, "--dry-run", "--env-file", str(envf)) == 1
    assert "JOBBOT_PG_ADMIN_DSN is not set" in capsys.readouterr().err


# ── Postgres ────────────────────────────────────────────────────────────────────────────────────────────────────

@pytest.mark.pg
def test_migrate_fresh_database_then_noop(pg_template, envf, monkeypatch, capsys):
    import psycopg

    base, _ = pg_template
    with psycopg.connect(base, autocommit=True) as conn:
        conn.execute("drop database if exists jobbot_fresh with (force)")
        conn.execute("create database jobbot_fresh")
    try:
        dsn = with_db(base, "jobbot_fresh")
        with psycopg.connect(dsn, autocommit=True) as conn:
            conn.execute(SHIM.read_text(encoding="utf-8"))
        monkeypatch.setenv("JOBBOT_PG_ADMIN_DSN", dsn)
        assert run("migrate", "--dry-run", "--env-file", str(envf)) == 0
        assert f"would apply {N_MIGRATIONS} migration(s)" in capsys.readouterr().out
        with psycopg.connect(dsn) as conn:  # dry run changed nothing
            assert conn.execute("select to_regclass('public.questions')").fetchone()[0] is None
        assert run("migrate", "--env-file", str(envf)) == 0
        assert run("migrate", "--env-file", str(envf)) == 0
        out = capsys.readouterr().out
        assert f"applied {N_MIGRATIONS} migration(s)" in out and "0 migrations pending" in out
        with psycopg.connect(dsn) as conn:
            assert [r[0] for r in conn.execute("select version from jobbot_private.schema_migrations")] == \
                [f.stem for f in db.migration_files()]
    finally:
        with psycopg.connect(base, autocommit=True) as conn:
            conn.execute("drop database if exists jobbot_fresh with (force)")


@pytest.mark.pg
def test_setup_writes_a_working_agent_dsn(pg_db, envf, monkeypatch, capsys):
    import psycopg

    monkeypatch.setenv("JOBBOT_PG_ADMIN_DSN", pg_db)
    assert run("migrate", "--env-file", str(envf)) == 0                         # raw-applied template: a no-op
    assert "0 migrations pending" in capsys.readouterr().out
    assert run("setup", "--env-file", str(envf)) == 1                           # no auth user yet
    owner = add_auth_user(pg_db, "me@example.com")
    add_auth_user(pg_db, "other@example.com")
    assert run("setup", "--env-file", str(envf)) == 1                           # two users: must say which
    assert run("setup", "--owner-email", "ME@example.com", "--dry-run", "--env-file", str(envf)) == 0
    assert not envf.exists()
    capsys.readouterr()
    assert run("setup", "--owner-email", "ME@example.com", "--env-file", str(envf)) == 0
    out = capsys.readouterr().out
    agent = db.read_env_file(envf)["JOBBOT_PG_DSN"]
    from psycopg.conninfo import conninfo_to_dict

    assert "wrote JOBBOT_PG_DSN to .env" in out and conninfo_to_dict(agent)["password"] not in out
    with psycopg.connect(agent) as conn:
        assert conn.execute("select current_user, jobbot_private.current_user_id()::text").fetchone() == \
            ("jobbot_agent", owner)
    assert run("use", "pg", "--env-file", str(envf)) == 0
    assert run("status", "--env-file", str(envf)) == 0
    out = capsys.readouterr().out
    assert "questions: pg" in out and f"migrations applied: {N_MIGRATIONS}" in out and "job_events: 0 rows" in out
    assert "jobs: sheet" in out and "postings: 0 rows" in out and "user_jobs: 0 active, 0 archived" in out
    assert run("setup-scraper", "--env-file", str(envf)) == 1                   # two users: must say which
    assert run("setup-scraper", "--owner-email", "me@example.com", "--dry-run", "--env-file", str(envf)) == 0
    assert "JOBBOT_SCRAPER_PG_DSN" not in db.read_env_file(envf)
    assert run("setup-scraper", "--owner-email", "me@example.com", "--env-file", str(envf)) == 0
    assert "jobbot_scraper linked to me@example.com" in capsys.readouterr().out
    with psycopg.connect(db.read_env_file(envf)["JOBBOT_SCRAPER_PG_DSN"]) as conn:
        assert conn.execute("select current_user, jobbot_private.current_user_id()::text").fetchone() == \
            ("jobbot_scraper", owner)
    with psycopg.connect(pg_db, autocommit=True) as conn:  # counts follow the rows (active vs archived)
        conn.execute("insert into public.postings (job_key) values ('a'), ('b')")
        conn.execute("insert into public.user_jobs (user_id, posting_id, archived_at) select %s, id, "
                     "case job_key when 'b' then now() end from public.postings", (owner,))
    assert run("status", "--env-file", str(envf)) == 0
    out = capsys.readouterr().out
    assert "postings: 2 rows" in out and "user_jobs: 1 active, 1 archived" in out



@pytest.mark.pg
def test_migrate_refuses_a_changed_applied_file(pg_db, envf, monkeypatch, capsys):
    import psycopg

    monkeypatch.setenv("JOBBOT_PG_ADMIN_DSN", pg_db)
    assert run("migrate", "--env-file", str(envf)) == 0  # adopts the raw-applied migration with its checksum
    with psycopg.connect(pg_db, autocommit=True) as conn:
        assert conn.execute("select count(*) from jobbot_private.schema_migrations where checksum is null"
                            ).fetchone()[0] == 0
        conn.execute("update jobbot_private.schema_migrations set checksum = 'stale'")
    assert run("migrate", "--env-file", str(envf)) == 1
    assert "was changed after it was applied" in capsys.readouterr().err


def test_file_checksum_ignores_line_endings(tmp_path):
    a, b = tmp_path / "a.sql", tmp_path / "b.sql"
    a.write_bytes(b"select 1;\r\nselect 2;\r\n")
    b.write_bytes(b"select 1;\nselect 2;\n")
    assert db.file_checksum(a) == db.file_checksum(b)
