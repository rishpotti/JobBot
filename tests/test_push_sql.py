"""Migration 20261229000400_push.sql: owner isolation, aal2, the agent role's limits, the two RPCs, backup coverage."""

from __future__ import annotations

import psycopg
import pytest
from pgutil import _admin, add_auth_user, agent_dsn, as_user

pytestmark = pytest.mark.pg

DENIED = psycopg.errors.InsufficientPrivilege
EP = "https://fcm.googleapis.com/fcm/send/abc"


def save(conn, endpoint=EP, p256dh="pk", auth="au", ua="UA"):
    conn.execute("select public.save_push_subscription(%s, %s, %s, %s)", (endpoint, p256dh, auth, ua))


def count(conn) -> int:
    return conn.execute("select count(*) from public.push_subscriptions").fetchone()[0]


@pytest.fixture
def env(pg_db):
    return pg_db, add_auth_user(pg_db, "a@example.com"), add_auth_user(pg_db, "b@example.com")


def seed(dsn: str, owner: str, endpoint: str = EP) -> None:
    with _admin(dsn) as admin:
        admin.execute("insert into public.push_subscriptions (user_id, endpoint, p256dh, auth) "
                      "values (%s, %s, 'k', 'a')", (owner, endpoint))


def test_save_upserts_for_the_caller(env):
    dsn, a, _ = env
    with psycopg.connect(dsn) as conn, as_user(conn, a):
        save(conn)
        save(conn, p256dh="pk2")  # same endpoint: refreshed, not duplicated
        assert conn.execute("select count(*), max(p256dh), max(user_agent), max(user_id::text) "
                            "from public.push_subscriptions").fetchone() == (1, "pk2", "UA", a)
        conn.execute("select public.delete_push_subscription(%s)", (EP,))
        assert count(conn) == 0


def test_owners_are_isolated(env):
    dsn, a, b = env
    seed(dsn, a)
    with psycopg.connect(dsn) as conn, as_user(conn, b):
        assert count(conn) == 0
        conn.execute("select public.delete_push_subscription(%s)", (EP,))  # not theirs: deletes nothing
        conn.execute("delete from public.push_subscriptions")
        with pytest.raises(psycopg.Error), conn.transaction():  # cannot take over a's endpoint through the upsert
            save(conn, p256dh="evil")
        with pytest.raises(psycopg.Error), conn.transaction():  # nor insert a row for a
            conn.execute("insert into public.push_subscriptions (user_id, endpoint, p256dh, auth) "
                         "values (%s, 'https://z.test/', 'k', 'a')", (a,))
    with _admin(dsn) as admin:
        assert admin.execute("select p256dh from public.push_subscriptions").fetchall() == [("k",)]


def test_validation(env):
    dsn, a, _ = env
    with psycopg.connect(dsn) as conn, as_user(conn, a):
        for args in (("", "p", "a", ""), ("http://x.test/", "p", "a", ""), (EP, "", "a", ""), (EP, "p", "", "")):
            with pytest.raises(psycopg.errors.InvalidParameterValue), conn.transaction():
                conn.execute("select public.save_push_subscription(%s, %s, %s, %s)", args)


def test_endpoint_allow_list(env):
    dsn, a, _ = env
    good = ("https://fcm.googleapis.com/x", "https://updates.push.services.mozilla.com/wpush/v2/x",
            "https://web.push.apple.com/x", "https://api.push.apple.com/x", "https://par02p.notify.windows.com/w/x",
            "https://db5.wns.windows.com/x", "https://FCM.googleapis.com:443/x")
    bad = ("https://evil.test/x", "http://fcm.googleapis.com/x", "https://fcm.googleapis.com:8443/x",
           "https://u@fcm.googleapis.com/x", "https://fcm.googleapis.com@evil.test/x",
           "https://fcm.googleapis.com.evil.test/x", "https://127.0.0.1/x", "https://notify.windows.com/x",
           "https://evil.test/fcm.googleapis.com")
    with psycopg.connect(dsn) as conn, as_user(conn, a):
        for ep in good:
            save(conn, endpoint=ep)
        for ep in bad:
            with pytest.raises(psycopg.errors.InvalidParameterValue), conn.transaction():
                save(conn, endpoint=ep)


def test_aal1_and_anon_see_and_write_nothing(env):
    dsn, a, _ = env
    seed(dsn, a)
    with psycopg.connect(dsn) as conn:
        with as_user(conn, a, aal="aal1"):
            assert count(conn) == 0
            with pytest.raises(psycopg.errors.InsufficientPrivilege), conn.transaction():
                save(conn, endpoint="https://fcm.googleapis.com/fcm/send/other")
        with as_user(conn, None, role="anon"):
            for sql in ("select count(*) from public.push_subscriptions",
                        "select public.save_push_subscription('https://x.test/', 'p', 'a', '')",
                        "select public.delete_push_subscription('x')"):
                with pytest.raises(DENIED), conn.transaction():
                    conn.execute(sql)


def test_agent_role_selects_updates_deletes_but_never_inserts(env):
    dsn, a, b = env
    with _admin(dsn) as admin:
        admin.execute("insert into public.push_subscriptions (user_id, endpoint, p256dh, auth) values "
                      "(%s, %s, 'k', 'a'), (%s, %s, 'k', 'a')", (a, EP, b, "https://fcm.googleapis.com/fcm/send/b"))
    with psycopg.connect(agent_dsn(dsn, a), autocommit=True) as ag:
        assert ag.execute("select endpoint from public.push_subscriptions").fetchall() == [(EP,)]  # a's only
        ag.execute("update public.push_subscriptions set last_ok_at = now(), failures = 3")
        assert ag.execute("select failures, last_ok_at is not null from public.push_subscriptions").fetchone() \
            == (3, True)
        for sql, params in (
                ("update public.push_subscriptions set endpoint = 'https://evil.test/'", ()),
                ("update public.push_subscriptions set p256dh = 'x'", ()),
                ("insert into public.push_subscriptions (user_id, endpoint, p256dh, auth) "
                 "values (%s, 'https://z/', 'k', 'a')", (b,)),
                ("insert into public.push_subscriptions (endpoint, p256dh, auth) values ('https://z/', 'k', 'a')",
                 ()),
                ("select public.save_push_subscription('https://z/', 'p', 'a', '')", ())):
            with pytest.raises(DENIED):
                ag.execute(sql, params)
        assert ag.execute("delete from public.push_subscriptions returning endpoint").fetchall() == [(EP,)]
    with _admin(dsn) as admin:  # b's row untouched
        assert admin.execute("select count(*) from public.push_subscriptions").fetchone()[0] == 1


def test_backup_role_can_read_the_table(env):
    dsn, a, _ = env
    seed(dsn, a)
    with _admin(dsn) as admin:
        assert admin.execute("select count(*) from pg_policies where tablename = 'push_subscriptions' "
                             "and policyname = 'backup_select'").fetchone()[0] == 1
        assert admin.execute("select count(*) from jobbot_private.schema_migrations "
                             "where version = '20261229000400_push'").fetchone()[0] == 1
