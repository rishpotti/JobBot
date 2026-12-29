"""Guard log enrichment, apply_tools efficiency, audit_tools ratings-sample, notify audit, workday accounts needed."""

from __future__ import annotations

import json
import re
from datetime import UTC, datetime
from pathlib import Path

import pytest
import yaml

from jobbot import jobqueue as q
from scripts import applier_guard as g
from scripts import apply_tools as at
from scripts import audit_tools as au
from scripts import notify
from scripts import rating_tools as rt

ROOT = Path(__file__).resolve().parent.parent
CH = "mcp__claude-in-chrome__"


def skill_path(name: str) -> Path:
    return ROOT / ".claude" / "skills" / name / "SKILL.md"


def frontmatter(path: Path) -> dict:
    m = re.match(r"---\r?\n(.*?)\r?\n---\r?\n", path.read_text(encoding="utf-8"), re.S)
    assert m
    return yaml.safe_load(m.group(1))


# ── guard.log fields ─────────────────────────────────────────────────────────

def test_describe_call_kinds_and_host_only():
    d = g.describe_call(CH + "navigate", {"url": "https://Boards.Greenhouse.io/acme/jobs/1?token=SECRET#x"})
    assert d == {"action": "navigate", "host": "boards.greenhouse.io"}
    assert "SECRET" not in json.dumps(d)
    assert g.describe_call(CH + "navigate", {"url": "back"}) == {"action": "navigate"}
    assert g.describe_call(CH + "computer", {"action": "screenshot"})["action"] == "screenshot"
    assert g.describe_call(CH + "computer", {"action": "left_click", "coordinate": [1, 2], "text": "x"}) == {
        "action": "click"}
    assert g.describe_call(CH + "computer", {"action": "type", "text": "my password"}) == {"action": "type"}
    assert g.describe_call(CH + "form_input", {"ref": "r1", "value": "secret value"}) == {"action": "form_input"}
    assert g.describe_call(CH + "file_upload", {"paths": ["C:/r.pdf"]}) == {"action": "upload"}
    assert g.describe_call(CH + "tabs_context_mcp", {})["action"] == "tabs"
    assert g.describe_call(CH + "read_page", {})["action"] == "read_page"
    assert g.describe_call(CH + "find", {"query": "submit"})["action"] == "find"
    assert g.describe_call(CH + "get_page_text", {})["action"] == "get_page_text"
    assert g.describe_call("Read", {"file_path": "x"})["action"] == "read"
    assert g.describe_call("Write", {"file_path": "x", "content": "SECRET"}) == {"action": "write"}
    assert g.describe_call("SubagentHandback", {"message": "m"}) == {"action": "other"}


def test_describe_call_bash_sub_only():
    d = g.describe_call("Bash", {"command": "python -m scripts.apply_tools check-url acme_1 https://x.io/a?b=c"})
    assert d == {"action": "bash", "sub": "check-url"}
    d = g.describe_call("PowerShell", {"command": 'python -m scripts.sheet add-question KEY --question "SSN?"'})
    assert d == {"action": "bash", "sub": "add-question"}
    assert g.describe_call("Bash", {"command": "curl http://evil"}) == {"action": "bash"}


def test_guard_log_line_has_action_and_no_secrets(tmp_path):
    w = tmp_path / "work"
    jd = w / "apply" / "acme_1"
    jd.mkdir(parents=True)
    cur = {"job_key": "acme_1", "dir": "work/apply/acme_1", "resume": "r", "cover": "", "job_url": "https://a.io/j",
           "ats": "greenhouse", "action_cap": 5, "mode": "live"}
    (w / "apply" / "current.json").write_text(json.dumps(cur), encoding="utf-8")
    inp = {"url": "https://boards.greenhouse.io/acme/jobs/1?gh_src=SECRETQ", "text": "TYPEDSECRET"}
    g._log(w, CH + "navigate", True, "action 1/5", inp)
    g._log(w, CH + "computer", True, "screenshot", {"action": "screenshot"})
    raw = (jd / "guard.log").read_text(encoding="utf-8")
    lines = [json.loads(x) for x in raw.splitlines()]
    assert len(lines) == 2  # one JSON line per call
    assert lines[0]["action"] == "navigate" and lines[0]["host"] == "boards.greenhouse.io"
    assert lines[1]["action"] == "screenshot" and "host" not in lines[1]
    assert "SECRETQ" not in raw and "TYPEDSECRET" not in raw and "/acme/jobs" not in raw


# ── efficiency ───────────────────────────────────────────────────────────────

def ts(sec: int) -> str:
    return datetime(2026, 12, 10, 12, sec // 60 % 60, sec % 60, tzinfo=UTC).isoformat(timespec="seconds")


def write_log(jdir: Path, steps: list[tuple[int, str, str]]):
    jdir.mkdir(parents=True, exist_ok=True)
    lines = []
    for sec, action, decision in steps:
        reason = "action cap reached: stop" if decision == "deny" and action == "click" else "ok"
        lines.append(json.dumps({"ts": ts(sec), "tool": "t", "decision": decision, "reason": reason,
                                 "action": action}))
    (jdir / "guard.log").write_text("\n".join(lines) + "\n", encoding="utf-8")


def test_job_efficiency_metrics(tmp_path):
    d = tmp_path / "work" / "apply" / "acme_1"
    write_log(d, [(0, "tabs", "allow"), (5, "navigate", "allow"), (10, "read_page", "allow"),
                  (12, "read_page", "allow"), (13, "get_page_text", "allow"), (60, "screenshot", "allow"),
                  (65, "click", "allow"), (66, "read_page", "allow"), (70, "click", "deny")])
    (d / "result.json").write_text(json.dumps({"status": "needs_human", "reason": "action cap", "actions": 40,
                                               "ats": "Greenhouse"}), encoding="utf-8")
    m = at.job_efficiency(d)
    assert m["calls"] == 9 and m["browser_actions"] == 2 and m["wall_s"] == 70
    assert m["denied"] == 1 and m["cap_hit"] is True and m["screenshots"] == 1
    assert m["read_pages"] == 3 and m["rereads"] == 2  # 2nd read_page and get_page_text, no action between
    assert m["ats"] == "greenhouse" and m["status"] == "needs_human"
    assert m["longest_gaps"][0] == (47, "screenshot")


def test_efficiency_report_window_and_cli(tmp_path, capsys):
    work = tmp_path / "work"
    write_log(work / "apply" / "a_1", [(0, "navigate", "allow"), (30, "click", "allow")])
    write_log(work / "apply" / "a_2", [(0, "navigate", "allow"), (50, "click", "allow")])
    for k in ("a_1", "a_2"):
        (work / "apply" / k / "result.json").write_text(
            json.dumps({"status": "needs_human", "reason": "captcha", "ats": "ashby", "actions": 2}), encoding="utf-8")
    old = work / "apply" / "old_1"
    old.mkdir()
    (old / "guard.log").write_text(json.dumps({"ts": "2026-01-01T00:00:00+00:00", "tool": "t", "decision": "allow",
                                               "action": "navigate"}) + "\n", encoding="utf-8")
    now = datetime(2026, 12, 11, tzinfo=UTC)
    text, s = at.cmd_efficiency(work, 14, work / "apply" / "efficiency.md", now)
    assert s["jobs"] == 2 and "old_1" not in text and s["median_wall_s"] == "40"
    assert "| ashby | 2 |" in text and "captcha (2)" in text
    assert (work / "apply" / "efficiency.md").is_file()
    # CLI: --dry-run writes nothing
    out = tmp_path / "e2.md"
    rc = at.main(["--work-dir", str(work), "efficiency", "--days", "36500", "--out", str(out), "--dry-run"])
    assert rc == 0 and not out.exists() and "efficiency" in capsys.readouterr().out
    assert at.main(["--work-dir", str(work), "efficiency", "--days", "36500", "--out", str(out)]) == 0
    assert out.is_file()
    assert at.main(["--work-dir", str(work), "efficiency", "--days", "0"]) == 2


def test_efficiency_empty(tmp_path):
    text, s = at.cmd_efficiency(tmp_path / "work", 7, None)
    assert s["jobs"] == 0 and "No guard logs" in text


# ── workday accounts needed ──────────────────────────────────────────────────

def wd(key, tenant, status="ready", pri="5", company=None, ats="workday"):
    return {"job_key": key, "status": status, "ats": ats, "priority": pri, "company": company or tenant.title(),
            "url": f"https://{tenant}.wd5.myworkdayjobs.com/en-US/c/job/{key}"}


def test_workday_accounts_needed(tmp_path):
    work = tmp_path / "work"
    (work / "apply").mkdir(parents=True)
    (work / "apply" / "workday_accounts.jsonl").write_text('{"tenant": "have"}\n', encoding="utf-8")
    rows = [wd("1", "acme", pri="3"), wd("2", "acme", pri="9"), wd("3", "beta", pri="7"), wd("4", "have"),
            wd("5", "gamma", status="rated"), wd("6", "delta", ats="greenhouse"), wd("7", "beta", pri="2")]
    need = at.workday_accounts_needed(rows, work)
    assert [t["tenant"] for t in need] == ["acme", "beta"]  # 2 jobs each; acme has the better priority
    assert need[0]["jobs"] == 2 and need[0]["best_priority"] == 9 and need[0]["example_url"].endswith("/2")
    assert need[0]["company"] == "Acme"
    assert at.workday_accounts(work) == {"have"}


def test_workday_accounts_needed_cli_json(tmp_path, capsys, monkeypatch):
    work = tmp_path / "work"
    monkeypatch.setattr(at, "_open_sheet", lambda: object())
    monkeypatch.setattr(q, "need_tab", lambda sh, name: type("T", (), {"rows": [wd("1", "acme")]})())
    assert at.main(["--work-dir", str(work), "workday-accounts-needed", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)[0]["tenant"] == "acme"


# ── audit_tools ──────────────────────────────────────────────────────────────

def rec(key, fit, dq=False, text="posting"):
    return {"job_key": key, "company": f"Co{key}", "title": "T", "fit": fit, "disqualified": dq, "reason": "r",
            "text": text}


def test_ratings_sample_stratified_trimmed_and_recent(tmp_path):
    work = tmp_path / "work"
    hist = work / "audit" / "history"
    hist.mkdir(parents=True)
    rows = ([rec(f"h{i}", 8) for i in range(6)] + [rec(f"m{i}", 5) for i in range(6)]
            + [rec(f"l{i}", 2) for i in range(3)] + [rec("dq", 9, dq=True, text="x" * 5000)])
    rt.write_jsonl(hist / "2026-12-09_060000.jsonl", rows)
    rt.write_jsonl(hist / "2026-11-01_060000.jsonl", [rec("ancient", 8)])
    now = datetime(2026, 12, 11, 10, 0)
    res = au.cmd_ratings_sample(work, 12, 7, 1, False, now)
    assert res["pool"] == 16 and res["sampled"] == 12 and res["source"].startswith("history")
    assert res["buckets"] == {"high": 4, "mid": 4, "low": 4}
    out = rt.read_jsonl(work / "audit" / "ratings_sample.jsonl")
    keys = {r["job_key"] for r in out}
    assert "ancient" not in keys and len(keys) == 12
    assert set(out[0]) == {"job_key", "company", "title", "fit", "disqualified", "reason", "text"}
    assert all(len(r["text"]) <= 2500 for r in out)
    # dry run writes nothing new
    (work / "audit" / "ratings_sample.jsonl").unlink()
    au.cmd_ratings_sample(work, 5, 7, 1, True, now)
    assert not (work / "audit" / "ratings_sample.jsonl").exists()


def test_ratings_sample_falls_back_to_latest_chunk(tmp_path, capsys):
    work = tmp_path / "work"
    rt.write_jsonl(work / "to_rate.jsonl", [{"job_key": "a", "description": "the posting"}])
    rt.write_jsonl(work / "ratings_full.jsonl", [{"job_key": "a", "company": "A", "title": "T", "fit": 7,
                                                  "disqualified": False, "reason": "ok"}])
    assert au.main(["--work-dir", str(work), "ratings-sample", "--n", "3"]) == 0
    assert "latest chunk" in capsys.readouterr().out
    assert rt.read_jsonl(work / "audit" / "ratings_sample.jsonl")[0]["text"] == "the posting"
    assert au.main(["--work-dir", str(work), "ratings-sample", "--n", "0"]) == 2


def test_finalize_archives_history_and_prunes(tmp_path):
    work = tmp_path / "work"
    hist = work / "audit" / "history"
    hist.mkdir(parents=True)
    (hist / "2020-01-01_000000.jsonl").write_text("{}\n", encoding="utf-8")
    jobs = {"a": {"job_key": "a", "description": "d" * 4000}}
    full = [{"job_key": "a", "company": "A", "title": "T", "fit": 7, "disqualified": False, "reason": "r"}]
    rt.archive_for_audit(work, full, jobs, datetime(2026, 12, 11, 8, 30, 15))
    files = sorted(p.name for p in hist.glob("*.jsonl"))
    assert files == ["2026-12-11_083015.jsonl"]
    row = rt.read_jsonl(hist / files[0])[0]
    assert row["fit"] == 7 and len(row["text"]) == 2500


# ── notify audit ─────────────────────────────────────────────────────────────

def test_audit_counts_and_message(tmp_path):
    f = tmp_path / "audit.md"
    f.write_text("# x\nsecret job text\nAUDIT_SUMMARY: applier_suggestions=3 rating_disagreements=2\n",
                 encoding="utf-8")
    assert notify.audit_counts(f) == (3, 2)
    assert notify.audit_message(3, 2) == "Weekly audit: 3 applier suggestions, 2 rating disagreements"
    f.write_text("nothing", encoding="utf-8")
    assert notify.audit_counts(f) is None
    assert notify.audit_counts(tmp_path / "missing.md") is None


def test_notify_audit_noop_without_topic_and_dry_run(tmp_path, monkeypatch, capsys):
    f = tmp_path / "audit.md"
    f.write_text("AUDIT_SUMMARY: applier_suggestions=1 rating_disagreements=0\n", encoding="utf-8")
    monkeypatch.setattr(notify.config, "load_env", lambda: None)
    monkeypatch.setattr(notify.config, "env", lambda name, default="": "")
    pushed = []
    monkeypatch.setattr(notify, "push", lambda *a, **k: pushed.append(a) or True)
    assert notify.main(["audit", "--file", str(f)]) == 0 and not pushed
    monkeypatch.setattr(notify.config, "env", lambda name, default="": "topic")
    assert notify.main(["audit", "--file", str(f), "--dry-run"]) == 0
    assert pushed == [("Weekly audit", "Weekly audit: 1 applier suggestions, 0 rating disagreements", None, True)]
    assert "topic" not in capsys.readouterr().out


# ── config lint ──────────────────────────────────────────────────────────────

def test_weekly_audit_skill_and_script():
    fm = frontmatter(skill_path("weekly-audit"))
    assert fm["name"] == "weekly-audit" and fm["model"] == "opus"
    allowed = str(fm["allowed-tools"])
    for needed in ("Bash(python -m scripts.apply_tools efficiency*)", "Bash(python -m scripts.audit_tools *)",
                   "PowerShell(python -m scripts.notify audit*)", "Read"):
        assert needed in allowed
    # the only write it may make is its own report (Edit rules cover the Write tool; Write(path) rules never match)
    assert re.findall(r"Edit\([^)]*\)", allowed) == ["Edit(/logs/audit-*.md)"]
    assert "Write(" not in allowed
    for banned in ("WebFetch", "WebSearch", "Agent", "Gmail", "scripts.sheet"):
        assert banned not in allowed
    body = skill_path("weekly-audit").read_text(encoding="utf-8")
    assert "RUN_STATUS: ok" in body and "AUDIT_SUMMARY:" in body and "NEVER edit" in body
    ps = (ROOT / "scripts" / "run_audit.ps1").read_text(encoding="utf-8")
    assert "/weekly-audit" in ps and "--model opus" in ps and "JOBBOT_SCHEDULED" in ps and "scripts.pause check" in ps
    assert "audit-$day.log" in ps and "RUN_STATUS: ok" in ps
    for tool in ("Bash(python -m scripts.audit_tools *)", "PowerShell(python -m scripts.apply_tools efficiency*)"):
        assert tool in ps
    tasks = (ROOT / "scripts" / "install_tasks.ps1").read_text(encoding="utf-8")
    assert "JobBot Weekly Audit" in tasks and "run_audit.ps1" in tasks and "Sunday" in tasks


def test_applier_never_creates_workday_accounts():
    text = (ROOT / ".claude" / "agents" / "applier.md").read_text(encoding="utf-8")
    assert "account needed: <id>" in text
    assert "sign-in: password not autofilled" in text
    assert "account-wall" in text
    assert "generate" not in text.split("## Accounts and sign-in", 1)[1].lower()
    assert "--created" not in text
    batch = skill_path("apply-batch").read_text(encoding="utf-8")
    assert "session-start" in batch and "account exists" in batch
    start = (ROOT / "scripts" / "apply_start.py").read_text(encoding="utf-8")
    assert "skip_without_account=key is None" in start and "account needed" in start


@pytest.mark.parametrize("flag", ["--skip-without-account", "--skip-workday-without-account"])
def test_sheet_claim_has_flag(flag):
    from scripts import sheet

    assert sheet.build_parser().parse_args(["claim", flag]).skip_without_account is True
