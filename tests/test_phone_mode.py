"""Phone mode (JOBBOT_APPROVAL_CHANNEL=app): apply_tools approve --approval, the packet line, the applier's one
screenshot at awaiting_go, and the submit gate's decisions with the database faked (the real-database forgery tests
are in test_submit_gate_pg.py)."""
import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from test_apply_tools import EXAMPLE, GH, claim_file, make_pdf
from test_submit_gate import KEY, click, setup_job

from scripts import applier_guard as g
from scripts import apply_tools as at
from scripts import guard_helpers as gh
from scripts import submit_gate as sg
from scripts.guard_helpers import SUBMIT_FILE, guard_dir, stamp_awaiting

CH = "mcp__claude-in-chrome__"


@pytest.fixture(autouse=True)
def _candidate(monkeypatch):
    monkeypatch.setenv("JOBBOT_CANDIDATE_DIR", str(EXAMPLE))


def good(**kw):
    now = datetime.now(UTC)
    return {"id": 9, "job_key": KEY, "kind": "submit", "status": "answered", "verdict": "go", "answered_by": "web",
            "consumed_at": None, "answered_at": (now - timedelta(minutes=2)).isoformat(), **kw}


def phone(monkeypatch):
    monkeypatch.setenv("JOBBOT_APPROVAL_CHANNEL", "app")


def armed_job(tmp_path, mode="live"):
    work = tmp_path / "work"
    d = setup_job(work, mode=mode)
    stamp_awaiting(work, d.name)
    return work, d


# ── apply_tools approve: the mode matrix ─────────────────────────────────────────────────────────────────────────
def test_phone_submit_requires_an_approval(tmp_path, monkeypatch):
    phone(monkeypatch)
    work, d = armed_job(tmp_path)
    with pytest.raises(at.ToolError, match="--approval"):
        at.cmd_arm_submit(work, KEY, False)
    assert not (guard_dir(work, d.name) / SUBMIT_FILE).exists()


def test_phone_submit_with_valid_approval_arms_with_approval_id(tmp_path, monkeypatch):
    phone(monkeypatch)
    work, d = armed_job(tmp_path)
    asked = []
    out = at.cmd_arm_submit(work, KEY, False, 9, fetch=lambda i: asked.append(i) or good())
    assert asked == [9] and out["input"]["action"] == "left_click"
    armed = json.loads((guard_dir(work, d.name) / SUBMIT_FILE).read_text(encoding="utf-8"))
    assert armed["approval_id"] == 9 and armed["job_key"] == KEY


@pytest.mark.parametrize("bad", [
    {"job_key": "other:job"}, {"status": "pending", "verdict": None}, {"verdict": "fix"}, {"verdict": "skip"},
    {"answered_by": ""}, {"answered_by": "agent"}, {"consumed_at": "2026-12-27T10:00:00Z"}, {"kind": "confirm"},
    {"answered_at": (datetime.now(UTC) - timedelta(minutes=31)).isoformat()}, {"answered_at": None},
    {"status": "expired"}])
def test_phone_submit_refuses_an_unusable_approval(tmp_path, monkeypatch, bad):
    phone(monkeypatch)
    work, d = armed_job(tmp_path)
    with pytest.raises(at.ToolError, match="not a usable go"):
        at.cmd_arm_submit(work, KEY, False, 9, fetch=lambda i: good(**bad))
    assert not (guard_dir(work, d.name) / SUBMIT_FILE).exists()
    assert not (guard_dir(work, d.name) / "go.ok").exists()  # nothing recorded either


def test_phone_submit_refuses_missing_approval_and_db_errors(tmp_path, monkeypatch):
    phone(monkeypatch)
    work, d = armed_job(tmp_path)

    def missing(i):
        raise LookupError("nope")

    def down(i):
        raise RuntimeError("connection refused")

    for fetch in (missing, down):
        with pytest.raises(at.ToolError):
            at.cmd_arm_submit(work, KEY, False, 9, fetch=fetch)
    assert not (guard_dir(work, d.name) / SUBMIT_FILE).exists()


def test_phone_probe_refused(tmp_path, monkeypatch):
    phone(monkeypatch)
    work, d = armed_job(tmp_path, mode="dry")
    with pytest.raises(at.ToolError, match="phone mode"):
        at.cmd_arm_submit(work, KEY, True)


def test_chat_mode_refuses_an_approval(tmp_path, monkeypatch):
    monkeypatch.delenv("JOBBOT_APPROVAL_CHANNEL", raising=False)
    work, d = armed_job(tmp_path)
    with pytest.raises(at.ToolError, match="--approval"):
        at.cmd_arm_submit(work, KEY, False, 9, fetch=lambda i: good())
    assert at.cmd_arm_submit(work, KEY, False)["input"]["action"] == "left_click"  # chat go unchanged
    armed = json.loads((guard_dir(work, d.name) / SUBMIT_FILE).read_text(encoding="utf-8"))
    assert "approval_id" not in armed


def test_phone_plain_go_is_refused_but_fix_is_not(tmp_path, monkeypatch):
    phone(monkeypatch)
    work, d = armed_job(tmp_path)
    with pytest.raises(at.ToolError, match="phone mode"):
        at.cmd_approve(work, KEY, "go")
    assert gh.waiting_for_go(guard_dir(work, d.name))
    assert "fix recorded" in at.cmd_approve(work, KEY, "fix")


def test_cli_approval_flag_needs_submit(tmp_path, monkeypatch, capsys):
    monkeypatch.delenv("JOBBOT_APPROVAL_CHANNEL", raising=False)
    work, d = armed_job(tmp_path)
    ns = at.build_parser().parse_args(["--work-dir", str(work), "approve", KEY, "--fix", "--approval", "3"])
    assert ns.approval == 3
    assert at.main(["--work-dir", str(work), "approve", KEY, "--approval", "3"]) != 0
    assert gh.waiting_for_go(guard_dir(work, d.name))


# ── packet + session-start ───────────────────────────────────────────────────────────────────────────────────────
def prepare_text(tmp_path):
    tmp_path.mkdir(parents=True, exist_ok=True)
    make_pdf(tmp_path / "resumes" / "a.pdf")
    at.cmd_prepare(claim_file(tmp_path), tmp_path / "work", tmp_path, True, True)
    work = tmp_path / "work" / "apply"
    return (work / GH / "packet.md").read_text(encoding="utf-8"), json.loads(
        (work / "current.json").read_text(encoding="utf-8"))


def test_prepare_writes_the_channel_only_in_phone_mode(tmp_path, monkeypatch):
    monkeypatch.delenv("JOBBOT_APPROVAL_CHANNEL", raising=False)
    text, cur = prepare_text(tmp_path / "a")
    assert "Approval channel" not in text and cur["approval_channel"] == "chat"
    phone(monkeypatch)
    text, cur = prepare_text(tmp_path / "b")
    assert "- Approval channel: app" in text and cur["approval_channel"] == "app"


def test_phone_mode_never_auto_submits(tmp_path, monkeypatch):
    phone(monkeypatch)
    from jobbot import candidate

    make_pdf(tmp_path / "resumes" / "a.pdf")
    profile = candidate.load_profile()
    profile["name"] = "Jo Real"
    log = tmp_path / "work" / "apply" / "reviews.jsonl"
    log.parent.mkdir(parents=True)
    log.write_text("".join(json.dumps({"job_key": f"g{i}", "ats": "greenhouse", "mode": "live", "fields_total": 5,
                                       "fields_fixed": [], "critical_errors": [], "checks_pass": True}) + "\n"
                           for i in range(10)), encoding="utf-8")
    loaders = (lambda: profile, lambda: "## Q\nA", lambda: {"auto_submit_ats": ["greenhouse"]})
    assert at.cmd_prepare(claim_file(tmp_path), tmp_path / "work", tmp_path, False, False,
                          loaders=loaders)["auto_submit"] is False


def test_approval_channel_helper(monkeypatch):
    monkeypatch.delenv("JOBBOT_APPROVAL_CHANNEL", raising=False)
    assert gh.approval_channel() == "chat"
    for v, want in (("app", "app"), (" APP ", "app"), ("chat", "chat"), ("1", "chat"), ("", "chat")):
        monkeypatch.setenv("JOBBOT_APPROVAL_CHANNEL", v)
        assert gh.approval_channel() == want


# ── applier_guard: the one screenshot at awaiting_go ────────────────────────────────────────────────────────────
@pytest.fixture
def awork(tmp_path):
    w = tmp_path / "work"
    (w / "apply" / "acme_1").mkdir(parents=True)
    cur = {"job_key": "acme_1", "dir": "work/apply/acme_1", "resume": str(tmp_path / "r.pdf"), "cover": "",
           "job_url": "https://boards.greenhouse.io/acme/jobs/1", "ats": "greenhouse", "action_cap": 5,
           "screenshot_budget": 1, "mode": "live"}
    (w / "apply" / "current.json").write_text(json.dumps(cur), encoding="utf-8")
    return w


def shot(work, **kw):
    return g.decide({"tool_name": CH + "computer", "tool_input": {"action": "screenshot", "tabId": 1, **kw}}, work)[0]


def set_channel(work, ch):
    f = work / "apply" / "current.json"
    f.write_text(json.dumps({**json.loads(f.read_text(encoding="utf-8")), "approval_channel": ch}), encoding="utf-8")


def test_go_screenshot_allowed_once_beyond_the_budget_in_phone_mode(awork):
    set_channel(awork, "app")
    assert shot(awork)  # the one budgeted screenshot is used up
    assert not shot(awork)
    assert not shot(awork, save_to_disk=True)  # not at awaiting_go yet: only the budget rules
    stamp_awaiting(awork, "acme_1")
    assert shot(awork, save_to_disk=True)
    assert not shot(awork, save_to_disk=True)  # only one per stamp
    assert not shot(awork)  # a plain screenshot still has no budget
    stamp_awaiting(awork, "acme_1")  # after a fix, a new awaiting_go
    assert shot(awork, save_to_disk=True)


def test_go_screenshot_not_special_in_chat_mode(awork):
    set_channel(awork, "chat")
    assert shot(awork)
    stamp_awaiting(awork, "acme_1")
    assert not shot(awork, save_to_disk=True)


def test_go_screenshot_loosens_nothing_else(awork):
    set_channel(awork, "app")
    assert shot(awork)  # budget (1) used up
    stamp_awaiting(awork, "acme_1")
    assert shot(awork, save_to_disk=True)
    for action in ("left_click", "type", "key", "left_click_drag"):
        assert not g.decide({"tool_name": CH + "computer", "tool_input": {"action": action, "tabId": 1,
                                                                          "save_to_disk": True}}, awork)[0]
    assert not shot(awork, save_to_disk="yes")  # only a real true counts


def test_result_schema_accepts_screenshot_path():
    data = {"job_key": "k", "status": "awaiting_go", "screenshot_path": "C:/tmp/x.png"}
    assert at.validate_result(data)["job_key"] == "k"


# ── submit gate with the database faked ────────────────────────────────────────────────────────────────────────────
def fake_consume(monkeypatch, result=True, calls=None):
    def consume(aid, key):
        if calls is not None:
            calls.append((aid, key))
        if isinstance(result, Exception):
            raise result
        return result

    monkeypatch.setattr(sg, "_consume_go", consume)


def arm_phone(tmp_path, monkeypatch, **armed_over):
    phone(monkeypatch)
    work, d = armed_job(tmp_path)
    at.cmd_arm_submit(work, KEY, False, 9, fetch=lambda i: good())
    f = guard_dir(work, d.name) / SUBMIT_FILE
    if armed_over:
        a = json.loads(f.read_text(encoding="utf-8"))
        a.update(armed_over)
        f.write_text(json.dumps({k: v for k, v in a.items() if v is not None}), encoding="utf-8")
    return work


def test_gate_allows_only_when_the_go_is_consumed(tmp_path, monkeypatch):
    calls = []
    fake_consume(monkeypatch, True, calls)
    work = arm_phone(tmp_path, monkeypatch)
    assert click(work) == "allow"
    assert calls == [(9, KEY)]
    assert click(work) == "deny"  # the armed click is used once


def test_gate_denies_when_the_database_says_no(tmp_path, monkeypatch):
    fake_consume(monkeypatch, False)
    assert click(arm_phone(tmp_path, monkeypatch)) == "deny"


@pytest.mark.parametrize("err", [RuntimeError("no dsn"), OSError("down"), ValueError("x"), LookupError("y")])
def test_gate_denies_on_any_error(tmp_path, monkeypatch, err):
    fake_consume(monkeypatch, err)
    assert click(arm_phone(tmp_path, monkeypatch)) == "deny"


def test_gate_denies_phone_click_without_approval_id(tmp_path, monkeypatch):
    calls = []
    fake_consume(monkeypatch, True, calls)
    work = arm_phone(tmp_path, monkeypatch, approval_id=None)
    assert click(work) == "deny" and calls == []


@pytest.mark.parametrize("aid", [True, "9", 0, -1, 1.5])
def test_gate_denies_a_malformed_approval_id(tmp_path, monkeypatch, aid):
    calls = []
    fake_consume(monkeypatch, True, calls)
    assert click(arm_phone(tmp_path, monkeypatch, approval_id=aid)) == "deny" and calls == []


def test_gate_denies_a_probe_in_phone_mode(tmp_path, monkeypatch):
    calls = []
    fake_consume(monkeypatch, True, calls)
    work = arm_phone(tmp_path, monkeypatch, probe=True, action="hover")
    ev = {"tool_name": CH + "computer", "tool_input": {"action": "hover", "tabId": 77, "ref": "ref_12"}}
    assert sg.decide(ev, work)[0] == "deny" and calls == []


def test_chat_mode_still_asks_even_with_an_approval_id(tmp_path, monkeypatch):
    monkeypatch.delenv("JOBBOT_APPROVAL_CHANNEL", raising=False)
    calls = []
    fake_consume(monkeypatch, True, calls)
    work, d = armed_job(tmp_path)
    at.cmd_arm_submit(work, KEY, False)
    f = guard_dir(work, d.name) / SUBMIT_FILE
    f.write_text(json.dumps({**json.loads(f.read_text(encoding="utf-8")), "approval_id": 9}), encoding="utf-8")
    assert click(work) == "ask" and calls == []  # the database is never consulted; the user is prompted


def test_gate_stays_standard_library_on_the_chat_path():
    import subprocess
    import sys

    code = ("import sys; import scripts.submit_gate; "
            "bad = [m for m in ('psycopg', 'jobbot.store.remote') if m in sys.modules]; "
            "sys.exit(1 if bad else 0)")
    r = subprocess.run([sys.executable, "-c", code], cwd=str(Path(g.__file__).parent.parent),
                       capture_output=True, text=True)
    assert r.returncode == 0, r.stderr
