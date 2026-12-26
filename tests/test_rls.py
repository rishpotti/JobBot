"""Row Level Security on the real migration: owner, MFA level, signed-out, second user and the agent role."""

from __future__ import annotations

import psycopg
import pytest
from pgutil import add_auth_user, agent_dsn, as_user, scraper_dsn

pytestmark = pytest.mark.pg

POSTING = "(select id from public.postings where job_key = 'k1')"
SEED = {  # one row per user in every user-owned table
    "user_jobs": f"insert into public.user_jobs (user_id, posting_id) values (%(u)s, {POSTING})",
    "job_events": "insert into public.job_events (user_id, job_key, action) values (%(u)s, 'k1', 'x')",
    "questions": "insert into public.questions (user_id, job_key, question) values (%(u)s, 'k1', 'q?')",
    "answer_bank": "insert into public.answer_bank (user_id, question_norm, question) values (%(u)s, 'q', 'q?')",
    "outreach": "insert into public.outreach (user_id, name) values (%(u)s, 'n')",
    "runs": "insert into public.runs (user_id, mode, status) values (%(u)s, 'm', 'ok')",
    "ats_accounts": "insert into public.ats_accounts (user_id, site) values (%(u)s, 'acme')",
    "commands": "insert into public.commands (user_id, kind) values (%(u)s, 'apply')",
    "agents": "insert into public.agents (user_id, agent_id) values (%(u)s, 'laptop')",
    "user_settings": "insert into public.user_settings (user_id) values (%(u)s)",
}
TABLES = [*SEED, "postings"]
DENIED = (psycopg.errors.InsufficientPrivilege,)


@pytest.fixture
def world(pg_db):
    a, b = add_auth_user(pg_db, "a@example.com"), add_auth_user(pg_db, "b@example.com")
    with psycopg.connect(pg_db, autocommit=True) as conn:
        conn.execute("insert into public.postings (job_key) values ('k1')")
        for sql in SEED.values():
            for u in (a, b):
                conn.execute(sql, {"u": u})
    return pg_db, a, b


def count(conn, table: str) -> int:
    return conn.execute(f"select count(*) from public.{table}").fetchone()[0]


def owners(conn, table: str) -> set:
    return {str(r[0]) for r in conn.execute(f"select user_id from public.{table}")}


def test_owner_sees_only_own_rows(world):
    dsn, a, _b = world
    with psycopg.connect(dsn, autocommit=True) as conn:
        for t in SEED:
            with as_user(conn, a):
                assert (count(conn, t), owners(conn, t)) == (1, {a}), t
        with as_user(conn, a):
            assert count(conn, "postings") == 1


def test_password_only_session_sees_and_writes_nothing(world):
    dsn, a, _b = world
    with psycopg.connect(dsn, autocommit=True) as conn:
        for t in TABLES:
            with as_user(conn, a, aal="aal1"):
                assert count(conn, t) == 0, t
        with as_user(conn, a, aal="aal1"), pytest.raises(DENIED):
            conn.execute("insert into public.ats_accounts (site) values ('x')")


def test_signed_out_request_is_denied(world):
    dsn, *_ = world
    with psycopg.connect(dsn, autocommit=True) as conn:
        for t in TABLES:
            with as_user(conn, None, role="anon"):
                try:
                    assert count(conn, t) == 0
                except DENIED:
                    pass


def test_owner_cannot_write_as_another_user_or_touch_events(world):
    dsn, a, b = world
    with psycopg.connect(dsn, autocommit=True) as conn:
        with as_user(conn, a), pytest.raises(DENIED):
            conn.execute("insert into public.ats_accounts (user_id, site) values (%s, 'x')", (b,))
        for sql in ("update public.job_events set action = 'y'", "delete from public.job_events"):
            with as_user(conn, a), pytest.raises(DENIED):
                conn.execute(sql)
        with as_user(conn, a), pytest.raises(DENIED):
            conn.execute("update public.postings set title = 't'")


def test_agent_role_is_scoped_to_its_owner(world):
    dsn, a, b = world
    with psycopg.connect(agent_dsn(dsn, a), autocommit=True) as conn:
        assert conn.execute("select jobbot_private.current_user_id()::text").fetchone()[0] == a
        for t in SEED:
            assert (count(conn, t), owners(conn, t)) == (1, {a}), t
        assert count(conn, "postings") == 1
        conn.execute("insert into public.ats_accounts (site) values ('new')")  # user_id from the default
        assert owners(conn, "ats_accounts") == {a}
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            conn.execute("insert into public.ats_accounts (user_id, site) values (%s, 'x')", (b,))
        for sql in ("update public.job_events set action = 'y'", "delete from public.job_events",
                    "select * from jobbot_private.agent_owners"):
            with pytest.raises(DENIED):
                conn.execute(sql)
        conn.execute("update public.postings set title = 't'")  # phase 2: the agent may update shared postings


def sqlstate(conn, qid, answer) -> str | None:
    try:
        conn.execute("select * from public.answer_question(%s, %s)", (qid, answer))
    except psycopg.Error as e:
        return e.sqlstate
    return None


def test_answer_question(world):
    dsn, a, b = world
    with psycopg.connect(dsn, autocommit=True) as conn:
        qa = conn.execute("select id from public.questions where user_id = %s", (a,)).fetchone()[0]
        qb = conn.execute("select id from public.questions where user_id = %s", (b,)).fetchone()[0]
        with as_user(conn, a):
            assert sqlstate(conn, qb, "x") == "P0002"  # another user's question: not found
        for bad in ("   ", "x" * 2001):
            with as_user(conn, a):
                assert sqlstate(conn, qa, bad) == "22023"
        with as_user(conn, a):
            row = conn.execute("select answer, answered_at is not null from public.answer_question(%s, %s)",
                               (qa, "  yes  ")).fetchone()
            assert row == ("yes", True)
            ev = conn.execute("select actor, detail->>'question_id' from public.job_events where action = 'answer'"
                              ).fetchone()
            assert ev == ("web", str(qa))
            assert sqlstate(conn, qa, "again") == "55000"  # second answer
        with as_user(conn, a, aal="aal1"):
            assert sqlstate(conn, qa, "x") == "P0002"
    with psycopg.connect(agent_dsn(dsn, b), autocommit=True) as conn:
        assert sqlstate(conn, qa, "x") == "P0002"
        assert sqlstate(conn, qb, "ok") is None
        assert conn.execute("select actor from public.job_events where action = 'answer'").fetchone()[0] == "agent"


@pytest.mark.parametrize("claim", ["select set_config('request.jwt.claim.sub', %(b)s, false)",
                                   "select set_config('request.jwt.claims', json_build_object('sub', %(b)s::text, "
                                   "'role', 'authenticated', 'aal', 'aal2')::text, false)"])
def test_agent_cannot_impersonate_another_user(world, claim):
    dsn, a, b = world
    with psycopg.connect(agent_dsn(dsn, a), autocommit=True) as conn:
        conn.execute(claim, {"b": b})
        assert conn.execute("select jobbot_private.current_user_id()::text").fetchone()[0] == a
        assert owners(conn, "questions") == {a}
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            conn.execute("insert into public.ats_accounts (user_id, site) values (%s, 'x')", (b,))
        for role in ("authenticated", "anon", "service_role"):
            with pytest.raises(psycopg.Error):
                conn.execute(f"set role {role}")


# ── phase 2: postings / user_jobs / scraper ─────────────────────────────────────────────────────────────────────

NO_ACCESS = ("job_events", "questions", "ats_accounts")


def test_scraper_role_writes_its_owners_jobs_and_runs(world):
    dsn, a, b = world
    with psycopg.connect(scraper_dsn(dsn, a), autocommit=True) as conn:
        assert conn.execute("select jobbot_private.current_user_id()::text").fetchone()[0] == a
        assert (count(conn, "postings"), count(conn, "user_jobs"), owners(conn, "user_jobs")) == (1, 1, {a})
        assert owners(conn, "runs") == {a}                                       # not b's run
        conn.execute("insert into public.postings (job_key, title) values ('k2', 't')")
        conn.execute("update public.postings set title = 'u' where job_key = 'k2'")
        conn.execute("insert into public.user_jobs (posting_id) select id from public.postings where job_key = 'k2'")
        conn.execute("update public.user_jobs set status = 'ready'")
        conn.execute("insert into public.runs (mode, status) values ('boards', 'ok')")
        assert owners(conn, "user_jobs") == {a} and owners(conn, "runs") == {a}
        for sql in (f"insert into public.user_jobs (user_id, posting_id) values ('{b}', "
                    "(select id from public.postings where job_key = 'k2'))",
                    f"insert into public.runs (user_id, mode, status) values ('{b}', 'm', 'ok')",
                    "update public.runs set status = 'x'", "delete from public.runs",
                    *(f"select * from public.{t}" for t in NO_ACCESS)):
            with pytest.raises(DENIED):
                conn.execute(sql)
    with psycopg.connect(dsn, autocommit=True) as conn:  # b's rows are untouched
        assert conn.execute("select count(*) from public.user_jobs where user_id = %s and status = ''", (b,)
                            ).fetchone()[0] == 1


@pytest.mark.parametrize("who", ["owner", "agent", "scraper"])
@pytest.mark.parametrize("table", ["user_jobs", "postings"])
def test_nobody_deletes_jobs(world, who, table):
    dsn, a, _b = world
    if who == "owner":
        with psycopg.connect(dsn, autocommit=True) as conn, as_user(conn, a), pytest.raises(DENIED):
            conn.execute(f"delete from public.{table}")
        return
    login = agent_dsn(dsn, a) if who == "agent" else scraper_dsn(dsn, a)
    with psycopg.connect(login, autocommit=True) as conn, pytest.raises(DENIED):
        conn.execute(f"delete from public.{table}")


def test_owner_edits_own_user_jobs_but_not_postings_or_without_mfa(world):
    dsn, a, b = world
    with psycopg.connect(dsn, autocommit=True) as conn:
        with as_user(conn, a):
            conn.execute("update public.user_jobs set status = 'ready'")
            assert conn.execute("select count(*) from public.user_jobs where status = 'ready'").fetchone()[0] == 1
        with as_user(conn, b):  # b sees and changes only b's row
            assert conn.execute("update public.user_jobs set my_notes = 'n'").rowcount == 1
            assert owners(conn, "user_jobs") == {b}
        pid = conn.execute("select id from public.postings").fetchone()[0]
        for sql, kw in (("insert into public.postings (job_key) values ('zz')", {}),
                        ("update public.postings set title = 't'", {}),
                        (f"insert into public.user_jobs (user_id, posting_id) values ('{b}', {pid})", {}),
                        (f"update public.user_jobs set status = 'x' where posting_id = {pid}", {"aal": "aal1"})):
            with as_user(conn, a, **kw):
                try:
                    n = conn.execute(sql).rowcount
                except DENIED:
                    continue
                assert n == 0, sql  # RLS hides the rows instead of raising on an update
