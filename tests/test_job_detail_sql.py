"""Phase 3c F: public.job_detail / public.job_details (migration 20261229000500_job_detail.sql): the drawer's row,
document list and description in one call, as the signed-in caller (RLS + aal2 as for jobs_board)."""

from __future__ import annotations

import psycopg
import pytest
from pgutil import add_auth_user, as_user

pytestmark = pytest.mark.pg

DENIED = psycopg.errors.InsufficientPrivilege


def posting(conn, key: str, description: str = "") -> int:
    return conn.execute("insert into public.postings (job_key, company, title, description) "
                        "values (%s, 'Acme', 'Role', %s) returning id", (key, description)).fetchone()[0]


@pytest.fixture
def env(pg_db):
    a = add_auth_user(pg_db, "a@example.com")
    b = add_auth_user(pg_db, "b@example.com")
    with psycopg.connect(pg_db, autocommit=True) as conn:
        for key, owner, archived, desc in (("k1", a, False, "About the job."), ("k2", a, False, ""),
                                           ("arch", a, True, "old"), ("bk1", b, False, "secret")):
            pid = posting(conn, key, desc)
            conn.execute("insert into public.user_jobs (user_id, posting_id, archived_at, fit_notes) "
                         "values (%s, %s, case when %s then now() end, 'notes ' || %s)", (owner, pid, archived, key))
        for owner, key, kind in ((a, "k1", "resume"), (a, "k1", "cover_letter"), (b, "bk1", "resume")):
            conn.execute("insert into public.documents (user_id, job_key, kind, file_name, sha256, size, content) "
                         "values (%s, %s, %s, %s, 'x', 3, 'abc')", (owner, key, kind, f"{kind}.pdf"))
    return pg_db, a, b


def detail(dsn, user, key, **kw):
    with psycopg.connect(dsn) as conn, as_user(conn, user, **kw):
        return conn.execute("select public.job_detail(%s)", (key,)).fetchone()[0]


def test_shape_matches_the_drawer_row(env):
    dsn, a, _ = env
    d = detail(dsn, a, "k1")
    assert set(d) == {"row", "documents", "description"}
    assert d["description"] == "About the job."
    with psycopg.connect(dsn) as conn, as_user(conn, a):
        board = conn.execute("select to_jsonb(b) from public.jobs_board b where job_key = 'k1'").fetchone()[0]
    assert d["row"] == board
    assert d["row"]["fit_notes"] == "notes k1" and d["row"]["job_key"] == "k1"
    assert [x["kind"] for x in d["documents"]] == ["cover_letter", "resume"]
    assert set(d["documents"][0]) == {"id", "job_key", "kind", "file_name", "size", "updated_at"}  # no bytes, no hash


def test_no_documents_or_description(env):
    d = detail(env[0], env[1], "k2")
    assert d["documents"] == [] and d["description"] == ""


def test_other_users_job_missing_aal1_and_anon(env):
    dsn, a, b = env
    assert detail(dsn, a, "bk1") is None
    assert detail(dsn, b, "k1") is None
    assert detail(dsn, a, "nope") is None
    assert detail(dsn, a, "k1", aal="aal1") is None
    with psycopg.connect(dsn) as conn, as_user(conn, None, role="anon"), pytest.raises(DENIED):
        conn.execute("select public.job_detail('k1')")
    with psycopg.connect(dsn) as conn, as_user(conn, None, role="anon"), pytest.raises(DENIED):
        conn.execute("select public.job_details(array['k1'])")


def test_archived_row_is_found_when_it_is_the_only_one(env):
    d = detail(env[0], env[1], "arch")
    assert d["row"]["archived"] is True and d["description"] == "old"


def test_job_details_batch(env):
    dsn, a, _ = env
    with psycopg.connect(dsn) as conn, as_user(conn, a):
        got = conn.execute("select public.job_details(array['k1','k2','bk1','missing'])").fetchone()[0]
        assert conn.execute("select public.job_details(array[]::text[])").fetchone()[0] == []
        many = conn.execute("select jsonb_array_length(public.job_details("
                            "(select array_agg('k' || g) from generate_series(1, 60) g)))").fetchone()[0]
    assert [x["row"]["job_key"] for x in got] == ["k1", "k2"]  # another user's and unknown keys are left out
    assert all(set(x) == {"row", "documents"} for x in got)  # lean: no description
    assert len(got[0]["documents"]) == 2 and got[1]["documents"] == []
    assert many <= 25
    assert detail(dsn, a, "k1")["row"] == got[0]["row"]


def test_grants_authenticated_only(env):
    dsn, _, _ = env
    with psycopg.connect(dsn) as conn:
        for fn in ("public.job_detail(text)", "public.job_details(text[])"):
            who = {r for r in ("authenticated", "anon", "jobbot_agent", "jobbot_scraper", "service_role")
                   if conn.execute("select has_function_privilege(%s, %s, 'execute')", (r, fn)).fetchone()[0]}
            assert who == {"authenticated"}, (fn, who)
        assert conn.execute("select 1 from jobbot_private.schema_migrations "
                            "where version = '20261229000500_job_detail'").fetchone()
