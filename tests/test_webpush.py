"""scripts/webpush.py and the notify.push() fan-out: offline (pywebpush, ntfy and Postgres are mocked)."""

from __future__ import annotations

import json
import sys
import types

import pytest

from scripts import notify, webpush

SUBS = [{"id": 1, "endpoint": "https://fcm.googleapis.com/send/1", "p256dh": "pk1", "auth": "a1", "failures": 0},
        {"id": 2, "endpoint": "https://fcm.googleapis.com/send/2", "p256dh": "pk2", "auth": "a2", "failures": 0},
        {"id": 3, "endpoint": "https://fcm.googleapis.com/send/3", "p256dh": "pk3", "auth": "a3", "failures": 9}]
SECRET = "SECRET-PRIVATE-KEY-VALUE"


class FakeExc(Exception):
    def __init__(self, code=None):
        super().__init__("boom")
        self.response = types.SimpleNamespace(status_code=code) if code else None


@pytest.fixture
def fake(monkeypatch):
    """A fake pywebpush module + a fake pg._run that records writes. Returns the call log."""
    log = {"sent": [], "sql": [], "outcome": {}}

    def fake_webpush(subscription_info, data, vapid_private_key, vapid_claims, ttl, headers, timeout):
        log["sent"].append({"endpoint": subscription_info["endpoint"], "data": json.loads(data), "ttl": ttl,
                            "headers": headers, "claims": dict(vapid_claims), "key": vapid_private_key})
        out = log["outcome"].get(subscription_info["endpoint"])
        if out == "gone404":
            raise FakeExc(404)
        if out == "gone410":
            raise FakeExc(410)
        if out == "server":
            raise FakeExc(503)
        if out == "crash":
            raise RuntimeError("secret detail")

    mod = types.ModuleType("pywebpush")
    mod.webpush = fake_webpush
    mod.WebPushException = FakeExc
    monkeypatch.setitem(sys.modules, "pywebpush", mod)
    from jobbot.store import pg

    monkeypatch.setattr(pg, "_run",
                        lambda sql, params=(), many=None, fetch=True: log["sql"].append((sql, params)) or [])
    monkeypatch.setattr(webpush, "_subscriptions", lambda: [dict(s) for s in SUBS])
    monkeypatch.setenv("VAPID_PRIVATE_KEY", SECRET)
    monkeypatch.setenv("JOBBOT_PG_DSN", "postgresql://x")
    monkeypatch.delenv("JOBBOT_APP_URL", raising=False)
    monkeypatch.setenv("VAPID_SUBJECT", "mailto:me@example.test")
    return log


def test_send_payload_and_bookkeeping(fake):
    fake["outcome"].update({"https://fcm.googleapis.com/send/2": "gone410",
        "https://fcm.googleapis.com/send/3": "server"})
    res = webpush.send("Hot job", "Acme \u2014 ML (fit 8)", "https://x.test/j")
    assert res == {"subscriptions": 3, "sent": 1, "gone": 1, "failed": 1}
    first = fake["sent"][0]
    assert first["data"] == {"title": "Hot job", "body": "Acme \u2014 ML (fit 8)", "url": "https://x.test/j"}
    assert first["ttl"] == 86400 and first["headers"] == {"Urgency": "normal"} and first["key"] == SECRET
    assert first["claims"]["sub"].startswith(("mailto:", "https://"))
    sql = [s for s, _ in fake["sql"]]
    assert any("last_ok_at = now()" in s for s in sql)  # sub 1 stamped
    assert any(s.startswith("delete") and p == (2,) for s, p in fake["sql"])  # 410 removed
    assert any(s.startswith("delete") and p == (3,) for s, p in fake["sql"])  # 9 failures + 1 = 10: removed


def test_404_removed_and_failure_counted(fake):
    fake["outcome"].update({"https://fcm.googleapis.com/send/1": "gone404",
        "https://fcm.googleapis.com/send/2": "crash"})
    res = webpush.send("t", "m")
    assert res["gone"] == 1 and res["failed"] == 1 and res["sent"] == 1
    assert any("failures = failures + 1" in s and p == (2,) for s, p in fake["sql"])
    assert "url" not in fake["sent"][0]["data"]


def test_dry_run_sends_nothing(fake, capsys):
    res = webpush.send("t", "m", "https://x", dry_run=True)
    assert res["sent"] == 3 and fake["sent"] == [] and fake["sql"] == []
    assert SECRET not in capsys.readouterr().out


def test_send_never_raises_and_never_logs_the_key(fake, monkeypatch, caplog):
    monkeypatch.setattr(webpush, "_subscriptions", lambda: (_ for _ in ()).throw(RuntimeError(SECRET)))
    assert webpush.send("t", "m")["sent"] == 0
    assert SECRET not in caplog.text
    monkeypatch.delenv("VAPID_PRIVATE_KEY")
    assert webpush.send("t", "m") == {"subscriptions": 0, "sent": 0, "gone": 0, "failed": 0}


def test_payload_is_truncated():
    d = json.loads(webpush.payload("T" * 500, "m" * 5000, None))
    assert len(d["title"]) == 100 and len(d["body"]) == 300 and "url" not in d


def test_subject_prefers_explicit_then_https_app_url_and_has_no_default(monkeypatch):
    monkeypatch.delenv("VAPID_SUBJECT", raising=False)
    monkeypatch.delenv("JOBBOT_APP_URL", raising=False)
    assert webpush._subject() == ""
    monkeypatch.setenv("JOBBOT_APP_URL", "http://insecure.test")
    assert webpush._subject() == ""
    monkeypatch.setenv("JOBBOT_APP_URL", "https://app.example.test")
    assert webpush._subject() == "https://app.example.test"
    monkeypatch.setenv("VAPID_SUBJECT", "mailto:me@example.test")
    assert webpush._subject() == "mailto:me@example.test"


@pytest.mark.parametrize("url,ok", [
    ("https://fcm.googleapis.com/fcm/send/abc", True),
    ("https://updates.push.services.mozilla.com/wpush/v2/x", True),
    ("https://web.push.apple.com/Q1", True),
    ("https://api.push.apple.com/3/device/x", True),
    ("https://par02p.notify.windows.com/w/?token=x", True),
    ("https://db5.wns.windows.com/x", True),
    ("https://fcm.googleapis.com:443/x", True),
    ("http://fcm.googleapis.com/x", False),
    ("https://fcm.googleapis.com:8443/x", False),
    ("https://user@fcm.googleapis.com/x", False),
    ("https://fcm.googleapis.com@evil.test/x", False),
    ("https://evil.test/fcm.googleapis.com", False),
    ("https://fcm.googleapis.com.evil.test/x", False),
    ("https://notify.windows.com/x", False),
    ("https://127.0.0.1/x", False),
    ("https://localhost/x", False),
    ("", False),
])
def test_allowed_endpoint(url, ok):
    assert webpush.allowed_endpoint(url) is ok


def test_send_drops_a_non_allowed_stored_endpoint(fake, monkeypatch):
    bad = {"id": 9, "endpoint": "https://169.254.169.254/x", "p256dh": "k", "auth": "a", "failures": 0}
    monkeypatch.setattr(webpush, "_subscriptions", lambda: [bad, dict(SUBS[0])])
    res = webpush.send("T", "M")
    assert [s["endpoint"] for s in fake["sent"]] == [SUBS[0]["endpoint"]]
    assert any("delete" in q and p == (9,) for q, p in fake["sql"])
    assert res["sent"] == 1


def test_send_skips_without_a_subject(fake, monkeypatch):
    monkeypatch.delenv("VAPID_SUBJECT", raising=False)
    res = webpush.send("T", "M")
    assert fake["sent"] == [] and res["sent"] == 0


def test_test_command_names_the_missing_subject(fake, monkeypatch, capsys):
    monkeypatch.delenv("VAPID_SUBJECT", raising=False)
    monkeypatch.setattr(webpush, "configured", lambda: True)
    from jobbot import config
    monkeypatch.setattr(config, "load_env", lambda *a, **k: None)
    assert webpush.main(["test"]) == 1
    assert "VAPID_SUBJECT" in capsys.readouterr().out

def test_keygen_writes_env_and_public_key_file_and_refuses_overwrite(tmp_path, capsys):
    env, key = tmp_path / ".env", tmp_path / "push-key.ts"
    env.write_text("OTHER=1\n", encoding="utf-8")
    assert webpush.keygen(env, key, dry_run=True) == 0 and not key.exists()
    assert webpush.keygen(env, key) == 0
    out = capsys.readouterr().out
    from scripts import db

    vals = db.read_env_file(env)
    priv, pub = vals["VAPID_PRIVATE_KEY"], vals["VAPID_PUBLIC_KEY"]
    assert vals["OTHER"] == "1" and priv not in out and len(pub) == 87
    assert webpush.current_public_key(key) == pub and "export const VAPID_PUBLIC_KEY" in key.read_text()
    assert priv not in key.read_text()
    assert webpush.keygen(env, key) == 1 and db.read_env_file(env)["VAPID_PRIVATE_KEY"] == priv  # refused
    assert webpush.keygen(env, key, rotate=True) == 0 and db.read_env_file(env)["VAPID_PRIVATE_KEY"] != priv


def test_generated_key_loads_back_in_py_vapid():
    from py_vapid import Vapid

    priv, pub = webpush.generate_keys()
    v = Vapid.from_string(priv)
    claims = v.sign({"sub": "mailto:a@example.test", "aud": "https://fcm.googleapis.com", "exp": 9999999999})
    assert "Authorization" in claims and pub


# ── notify.push: one channel per push ──────────────────────────────────────────────────────────────────────────────────────────

@pytest.fixture
def channels(monkeypatch):
    """ntfy and web push both recorded; neither configured until a test sets it."""
    calls = {"ntfy": [], "web": []}
    monkeypatch.delenv("NTFY_TOPIC", raising=False)
    monkeypatch.setattr(notify, "_ntfy_push", lambda topic, t, m, u, d: calls["ntfy"].append((t, m, u, d)) or True)
    monkeypatch.setattr(notify.webpush, "configured", lambda: calls.get("web_on", False))
    monkeypatch.setattr(
        notify.webpush, "send",
        lambda t, m, u=None, d=False: calls["web"].append((t, m, u, d)) or {"sent": calls.get("sent", 1)})
    return calls


def test_push_prefers_web_push_and_skips_ntfy(channels, monkeypatch):
    # the phone must not get the same alert twice
    monkeypatch.setenv("NTFY_TOPIC", "tp")
    channels["web_on"] = True
    assert notify.push("T", "M", "https://job", web_url="https://app/jobs?job=k") is True
    assert channels["web"] == [("T", "M", "https://app/jobs?job=k", False)]
    assert channels["ntfy"] == []


def test_push_falls_back_to_ntfy_when_no_device_gets_it(channels, monkeypatch):
    monkeypatch.setenv("NTFY_TOPIC", "tp")
    channels["web_on"] = True
    channels["sent"] = 0  # no subscription, or every web push failed
    assert notify.push("T", "M", "https://job", web_url="https://app/jobs?job=k") is True
    assert channels["ntfy"] == [("T", "M", "https://job", False)]


def test_push_uses_ntfy_when_web_push_is_not_set_up(channels, monkeypatch):
    monkeypatch.setenv("NTFY_TOPIC", "tp")
    assert notify.push("T", "M", "https://job") is True
    assert channels["web"] == [] and channels["ntfy"] == [("T", "M", "https://job", False)]


def test_push_true_if_either_sent(channels, monkeypatch):
    channels["web_on"] = True
    assert notify.push("T", "M", "https://job") is True and channels["web"][0][2] == "https://job"  # web only
    channels["sent"] = 0
    assert notify.push("T", "M") is False  # web only, nothing delivered
    monkeypatch.setenv("NTFY_TOPIC", "tp")
    assert notify.push("T", "M") is True  # ntfy delivered even though web did not


def test_push_never_raises_when_web_crashes(channels, monkeypatch):
    monkeypatch.setenv("NTFY_TOPIC", "tp")
    channels["web_on"] = True
    monkeypatch.setattr(notify.webpush, "send", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("x")))
    assert notify.push("T", "M") is True


def test_push_with_no_channel_warns(channels, caplog):
    assert notify.push("T", "M") is False and "NTFY_TOPIC" in caplog.text and channels["web"] == []


def test_app_link_and_notify_hot_uses_it(monkeypatch):
    monkeypatch.delenv("JOBBOT_APP_URL", raising=False)
    assert notify.app_link("k") is None
    monkeypatch.setenv("JOBBOT_APP_URL", "javascript:alert(1)")
    assert notify.app_link("k") is None
    monkeypatch.setenv("JOBBOT_APP_URL", "https://app.example.test/")
    assert notify.app_link("a b/c") == "https://app.example.test/jobs?job=a%20b%2Fc"


def test_notify_hot_passes_the_drawer_link_to_web_push_only(channels, monkeypatch):
    from test_hot_fresh import FakeSheet, ago, job

    monkeypatch.setenv("NTFY_TOPIC", "tp")
    monkeypatch.setenv("JOBBOT_APP_URL", "https://app.example.test")
    channels["web_on"] = True
    sh = FakeSheet()
    sh.add("Jobs", **job("a", company="Acme", title="ML", status="ready", hot=ago(1), fit_score="8",
                         url="https://x.test/j"))
    notify.notify_hot(sh)
    assert channels["web"][0][2].startswith("https://app.example.test/jobs?job=")
    assert channels["ntfy"] == []
    channels["sent"] = 0  # the ntfy fallback keeps the posting link
    sh.add("Jobs", **job("b", company="Beta", title="ML", status="ready", hot=ago(1), fit_score="8",
                         url="https://x.test/b"))
    notify.notify_hot(sh)
    assert channels["ntfy"][0][2] == "https://x.test/b"


def test_missing_pywebpush_says_how_to_install(monkeypatch, caplog):
    """P3C-R2-08: a laptop venv built from requirements.txt only logs the install hint."""
    import builtins
    import logging

    from scripts import webpush

    real_import = builtins.__import__

    def fake_import(name, *a, **k):
        if name == "pywebpush":
            raise ModuleNotFoundError("No module named 'pywebpush'")
        return real_import(name, *a, **k)

    monkeypatch.setenv(webpush.PRIVATE_ENV, "fake-private-key")
    monkeypatch.setattr(webpush, "_subscriptions", lambda: [{"id": 1, "endpoint": "https://fcm.googleapis.com/x",
                                                            "p256dh": "k", "auth": "a"}])
    monkeypatch.setattr(builtins, "__import__", fake_import)
    caplog.set_level(logging.WARNING)
    res = webpush.send("t", "m", None)
    assert res["sent"] == 0
    assert "requirements-laptop.txt" in caplog.text
