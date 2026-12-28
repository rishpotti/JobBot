"""Phase 3c M: the `jobs-writer` lease (migration 20261229000300_leases.sql) and its use by the maintenance script
against a real Postgres (the scraper role, as GitHub Actions runs it)."""

from __future__ import annotations

import psycopg
import pytest
from pgutil import add_auth_user, agent_dsn, scraper_dsn

pytestmark = pytest.mark.pg

DENIED = psycopg.errors.InsufficientPrivilege


def take(conn, name="jobs-writer", holder="a", minutes=5) -> bool:
    return conn.execute("select jobbot_private.take_lease(%s, %s, %s)", (name, holder, minutes)).fetchone()[0]


def release(conn, name="jobs-writer", holder="a") -> None:
    conn.execute("select jobbot_private.release_lease(%s, %s)", (name, holder))


@pytest.fixture
def conns(pg_db):
    owner = add_auth_user(pg_db, "o@example.com")
    with psycopg.connect(agent_dsn(pg_db, owner), autocommit=True) as agent, \
            psycopg.connect(scraper_dsn(pg_db, owner), autocommit=True) as scraper:
        yield pg_db, agent, scraper


def test_take_busy_extend_release(conns):
    _, agent, scraper = conns
    assert take(scraper, holder="actions:1")
    assert not take(agent, holder="laptop:h:2")            # live lease of someone else
    assert take(scraper, holder="actions:1", minutes=10)   # the holder extends its own
    release(agent, holder="laptop:h:2")                    # not the holder: nothing happens
    assert not take(agent, holder="laptop:h:2")
    release(scraper, holder="actions:1")
    assert take(agent, holder="laptop:h:2")                # free again
    assert not take(scraper, holder="actions:1")


def test_expired_lease_is_stolen(conns):
    dsn, agent, scraper = conns
    assert take(scraper, holder="actions:1")
    with psycopg.connect(dsn, autocommit=True) as admin:
        admin.execute("update jobbot_private.leases set expires_at = now() - interval '1 minute'")
    assert take(agent, holder="laptop:h:2")
    row = agent.execute("select 1").fetchone()
    assert row == (1,)
    with psycopg.connect(dsn, autocommit=True) as admin:
        assert admin.execute("select holder from jobbot_private.leases").fetchone() == ("laptop:h:2",)


def test_names_are_independent_and_inputs_validated(conns):
    _, agent, _ = conns
    assert take(agent, name="x", holder="a")
    assert take(agent, name="y", holder="b")
    for args in (("", "a", 5), ("x", "", 5), ("x", "a", 0), ("x", "a", 2000)):
        with pytest.raises(psycopg.errors.InvalidParameterValue):
            agent.execute("select jobbot_private.take_lease(%s, %s, %s)", args)


def test_table_is_unreachable_and_functions_are_role_limited(conns):
    dsn, agent, scraper = conns
    for conn in (agent, scraper):
        with pytest.raises(DENIED):
            conn.execute("select * from jobbot_private.leases")
        with pytest.raises(DENIED):
            conn.execute("insert into jobbot_private.leases values ('x', 'y', now())")
        with pytest.raises(DENIED):
            conn.execute("delete from jobbot_private.leases")
    with psycopg.connect(dsn, autocommit=True) as admin:
        for role in ("anon", "authenticated", "service_role"):
            for fn in ("take_lease(text, text, int)", "release_lease(text, text)"):
                ok = admin.execute("select has_function_privilege(%s, %s, 'execute')",
                                   (role, f"jobbot_private.{fn}")).fetchone()[0]
                assert not ok, (role, fn)
        for role in ("jobbot_agent", "jobbot_scraper"):
            assert admin.execute("select has_function_privilege(%s, 'jobbot_private.take_lease(text, text, int)', "
                                 "'execute')", (role,)).fetchone()[0]


def test_scraper_has_every_grant_maintenance_needs(conns):
    dsn, _, _ = conns
    with psycopg.connect(dsn, autocommit=True) as admin:
        def can(priv, table):
            return admin.execute("select has_table_privilege('jobbot_scraper', %s, %s)", (table, priv)).fetchone()[0]
        for table in ("public.postings", "public.user_jobs"):
            assert can("select", table) and can("update", table)
        assert can("select", "public.runs") and can("insert", "public.runs")
        assert admin.execute("select has_sequence_privilege('jobbot_scraper', 'public.runs_id_seq', 'usage')"
                             ).fetchone()[0]
