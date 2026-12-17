"""Workday account pushes from the phone: notify accounts / ack-poll (offline, urllib mocked)."""

from __future__ import annotations

import json
import urllib.error
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from scripts import apply_tools as at
from scripts import notify

ROOT = Path(__file__).resolve().parent.parent
TOPIC = "secret-topic-xyz"
URL = "https://acme.wd5.myworkdayjobs.com/en-US/Careers/job/NYC/Engineer_R1"
NOW = datetime(2026, 12, 11, 12, 0, tzinfo=UTC)


class Resp:
    def __init__(self, body: bytes = b"", status: int = 200):
        self.body, self.status = body, status

    def read(self):
        return self.body

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


@pytest.fixture
def env(tmp_path, monkeypatch):
    monkeypatch.setattr(notify, "WORK", tmp_path)
    monkeypatch.setenv("NTFY_TOPIC", TOPIC)
    monkeypatch.setattr(notify, "workday_job_live", lambda url: True)  # no network
    monkeypatch.setattr(notify, "RETRY_DELAY", 0)
    sent: list = []

    def fake_urlopen(req, timeout=0):
        sent.append(req)
        return Resp()

    monkeypatch.setattr(notify.urllib.request, "urlopen", fake_urlopen)
    return sent


def need(tenant="acme", company="Acme Café Inc", url=URL, jobs=2):
    return {"tenant": tenant, "company": company, "jobs": jobs, "best_priority": 5, "example_url": url}


def test_push_payload(env, capsys):
    res = notify.notify_accounts([need()], TOPIC, 5, now=NOW)
    assert res["pushed"] == 1
    req = env[0]
    assert req.full_url == "https://ntfy.sh/"
    body = json.loads(req.data)
    assert body["topic"] == TOPIC
    assert body["title"] == "Acme Caf Inc needs a Workday account"
    assert body["message"].startswith("2 job(s) waiting. Tap to open")
    assert body["click"] == URL  # the stored posting URL, no /apply
    act = body["actions"][0]
    assert act["action"] == "http" and act["method"] == "POST" and act["clear"] is True
    assert act["url"] == f"https://ntfy.sh/{TOPIC}-ack" and act["body"] == "created:acme"
    assert body["tags"] == ["key"]
    assert TOPIC not in capsys.readouterr().out


def test_click_target_is_the_stored_url():
    assert notify.click_target(URL) == URL
    assert notify.click_target("javascript:alert(1)") is None
    assert notify.click_target("") is None


def test_non_http_skipped(env):
    res = notify.notify_accounts([need(url="ftp://x.test/1")], TOPIC, 5, now=NOW)
    assert res["pushed"] == 0 and res["skipped"] == 1 and not env


def test_state_and_repush_after_3_days(env):
    notify.notify_accounts([need()], TOPIC, 5, now=NOW)
    assert "acme" in json.loads(notify._state_path().read_text())["tenants"]
    notify.notify_accounts([need()], TOPIC, 5, now=NOW + timedelta(days=2))
    assert len(env) == 1
    notify.notify_accounts([need()], TOPIC, 5, now=NOW + timedelta(days=3, minutes=1))
    assert len(env) == 2


def test_cap_and_summary(env):
    needed = [need(tenant=f"t{i}", company=f"C{i}") for i in range(4)]
    res = notify.notify_accounts(needed, TOPIC, 2, now=NOW)
    assert res["pushed"] == 2 and res["summary_push"] is True
    assert len(env) == 3
    assert json.loads(env[2].data)["message"] == "2 more companies need an account"
    assert set(notify.load_account_state()["tenants"]) == {"t0", "t1"}


def test_dry_run_sends_nothing(env, capsys):
    notify.notify_accounts([need()], TOPIC, 5, dry_run=True, now=NOW)
    assert not env and not notify._state_path().exists()
    assert TOPIC not in capsys.readouterr().out


def _lines(*msgs):
    return "\n".join(json.dumps(m) for m in msgs).encode()


def test_ack_poll_accepts_pushed_only(env, monkeypatch, capsys):
    notify.save_account_state({"tenants": {"acme": NOW.isoformat()}, "last_id": ""})
    body = _lines(
        {"id": "a1", "event": "open"},
        {"id": "a2", "event": "message", "message": "created:acme"},
        {"id": "a3", "event": "message", "message": "created:evil"},
        {"id": "a4", "event": "message", "message": "created:Bad Tenant!"},
        {"id": "a5", "event": "message", "message": "hello"},
    )
    seen = []

    def fake(req, timeout=0):
        seen.append(req.full_url)
        return Resp(body)

    monkeypatch.setattr(notify.urllib.request, "urlopen", fake)
    res = notify.ack_poll(TOPIC)
    assert res["recorded"] == ["acme"] and res["ignored"] == 3
    assert seen[0] == f"https://ntfy.sh/{TOPIC}-ack/json?poll=1&since=168h"
    assert at.workday_accounts(notify.WORK) == {"acme"}
    out = capsys.readouterr().out
    assert "account recorded: acme" in out and TOPIC not in out
    assert notify.load_account_state()["last_id"] == "a5"
    # next poll resumes after the last id
    notify.ack_poll(TOPIC)
    assert seen[1].endswith("since=a5")


def test_ack_poll_dry_run_records_nothing(env, monkeypatch):
    notify.save_account_state({"tenants": {"acme": NOW.isoformat()}, "last_id": ""})
    monkeypatch.setattr(notify.urllib.request, "urlopen",
                        lambda req, timeout=0: Resp(_lines({"id": "z", "event": "message", "message": "created:acme"})))
    notify.ack_poll(TOPIC, dry_run=True)
    assert at.workday_accounts(notify.WORK) == set()
    assert notify.load_account_state()["last_id"] == ""


def test_ack_poll_network_error(env, monkeypatch, capsys, caplog):
    def boom(req, timeout=0):
        raise urllib.error.URLError("down " + TOPIC)

    monkeypatch.setattr(notify.urllib.request, "urlopen", boom)
    assert notify.main(["ack-poll"]) == 0
    assert TOPIC not in capsys.readouterr().out + caplog.text
    assert "ack poll failed" in caplog.text


def test_no_topic_noop(monkeypatch, capsys):
    monkeypatch.delenv("NTFY_TOPIC", raising=False)
    monkeypatch.setattr(notify.config, "load_env", lambda: None)
    for cmd in ("accounts", "ack-poll"):
        assert notify.main([cmd]) == 0
    assert capsys.readouterr().out.count("NTFY_TOPIC not set") == 2


def test_accounts_main_uses_needed(env, monkeypatch, capsys):
    monkeypatch.setattr(notify.config, "load_env", lambda: None)
    monkeypatch.setattr(notify.q, "need_tab", lambda sh, name: type("T", (), {"rows": []})())
    monkeypatch.setattr(at, "accounts_needed", lambda rows, work: [need()])
    assert notify.main(["accounts", "--max", "1"], sh=object()) == 0
    assert "pushed 1" in capsys.readouterr().out


def test_wiring_static_text():
    ps1 = (ROOT / "scripts" / "run_rating.ps1").read_text(encoding="utf-8")
    assert "scripts.notify ack-poll" in ps1 and "scripts.notify accounts" in ps1
    assert ps1.index("scripts.notify ack-poll") < ps1.index("for ($chunk") < ps1.index("scripts.notify accounts")
    assert '"accounts: $_"' in ps1
    skill = (ROOT / ".claude" / "skills" / "apply-batch" / "SKILL.md").read_text(encoding="utf-8")
    assert "session-start" in skill and "ack-poll" in skill  # the wrapper runs ack-poll before the first claim
    start = (ROOT / "scripts" / "apply_start.py").read_text(encoding="utf-8")
    assert start.index("def housekeeping") < start.index("q.claim(") and "notify.ack_poll" in start
    head = skill.split("---")[1]
    assert "Bash(python -m scripts.notify ack-poll*)" in head
    assert "PowerShell(python -m scripts.notify ack-poll*)" in head
    assert "Pushes go to your phone after each rating run." in (ROOT / "scripts" / "dashboard.py").read_text("utf-8")
