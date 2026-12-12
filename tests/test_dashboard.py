from __future__ import annotations

from datetime import date

from jobbot.sinks import sheet as sink
from scripts import dashboard as dash

TODAY = date(2026, 6, 10)


class FakeWS:
    def __init__(self, title, columns):
        self.title = title
        self.rows = [list(columns)]
        self.batches = []

    def get_all_values(self):
        return [list(r) for r in self.rows]

    def batch_update(self, *a, **k):  # pragma: no cover - must never be used
        raise AssertionError("dashboard must not write")

    append_rows = append_row = delete_rows = batch_update


class FakeSheet:
    def __init__(self, drop_cols=()):
        self.tabs = [FakeWS(t, [c for c in cols if c not in drop_cols]) for t, cols in sink.TABS.items()]

    def worksheets(self):
        return self.tabs

    def add(self, tab, **rec):
        ws = next(w for w in self.tabs if w.title == tab)
        ws.rows.append([rec.get(c, "") for c in ws.rows[0]])


def job(key, **kw):
    base = {"job_key": key, "company": f"Co{key}", "title": f"Title {key}", "status": "ready",
            "url": f"https://example.com/{key}", "fit_score": "7", "priority": "5"}
    return {**base, **kw}


def seeded():
    sh = FakeSheet()
    sh.add("Jobs", **job("1", hot="yes", priority="3"))
    sh.add("Jobs", **job("2", priority="9"))
    sh.add("Jobs", **job("3", status="manual", apply_notes="referral:2026-06-10"))
    sh.add("Jobs", **job("4", status="manual", apply_notes="manual:2026-06-10"))
    sh.add("Jobs", **job("5", status="needs_human", needs_human_reason="captcha"))
    sh.add("Jobs", **job("6", status="applied", applied_at="2026-06-09T10:00:00Z"))
    sh.add("Jobs", **job("7", status="applied", applied_at="2026-05-01T10:00:00Z"))
    sh.add("Jobs", **job("8", status="expired"))
    sh.add("Jobs", **job("9", status="rated", fit_score="5"))
    sh.add("Jobs", **job("10", status="rated", fit_score="4"))
    sh.add("Jobs", **job("11", status="new"))
    sh.add("Questions", job_key="5", company="Co5", question="Visa?", answer="")
    sh.add("Questions", job_key="5", company="Co5", question="Done?", answer="yes")
    sh.add("Outreach", company="Acme", name="Ann", status="drafted")
    sh.add("Outreach", company="Acme", name="Bob", status="sent", follow_up_on="2026-06-01")
    sh.add("Outreach", company="Acme", name="Cy", status="sent", follow_up_on="2026-07-01")
    return sh


def test_sections_and_counts():
    d = dash.collect(seeded(), TODAY)
    c = dash.section_counts(d)
    assert c == {"hot": 1, "ready": 2, "referral_manual": 2, "needs_you": 2, "applied": 2,
                 "applied_this_week": 1, "expired": 1, "rated_below_line": 1, "outreach": 2,
                 "rated_backlog_new": 1}
    assert [r["job_key"] for r in d["ready"]] == ["1", "2"]  # hot first despite lower priority
    page = dash.render(d)
    assert "ask for referral" in page and "apply manually" in page
    assert page.index("Hot: apply now") < page.index("Outreach")
    assert "https://" in page and "<script src" not in page


def test_escaping_and_unsafe_urls():
    sh = FakeSheet()
    evil = "<script>alert(1)</script>"
    sh.add("Jobs", **job("1", company=evil, title=evil, fit_notes=evil, url="javascript:alert(1)"))
    sh.add("Jobs", **job("2", title="Safe", url="https://ok.example/x"))
    page = dash.render(dash.collect(sh, TODAY))
    assert evil not in page
    assert "&lt;script&gt;" in page
    assert 'href="javascript' not in page
    assert 'href="https://ok.example/x" target="_blank" rel="noopener noreferrer"' in page


def test_dry_run_writes_nothing(tmp_path, capsys):
    out = tmp_path / "d.html"
    assert dash.main(["--dry-run", "--out", str(out)], sh=seeded()) == 0
    assert not out.exists()
    assert "hot=" in capsys.readouterr().out


def test_writes_page(tmp_path):
    out = tmp_path / "sub" / "d.html"
    assert dash.main(["--out", str(out)], sh=seeded()) == 0
    assert "JobBot dashboard" in out.read_text(encoding="utf-8")


def test_missing_hot_column(tmp_path):
    sh = FakeSheet(drop_cols=("hot",))
    sh.add("Jobs", **job("1"))
    assert dash.main(["--out", str(tmp_path / "d.html")], sh=sh) == 0
    assert dash.section_counts(dash.collect(sh, TODAY))["hot"] == 0


def test_empty_sheet(tmp_path):
    out = tmp_path / "d.html"
    assert dash.main(["--out", str(out)], sh=FakeSheet()) == 0
    assert "Nothing here." in out.read_text(encoding="utf-8")


# ── serve mode ───────────────────────────────────────────────────────────────

import http.client  # noqa: E402
import json  # noqa: E402
import re  # noqa: E402
import threading  # noqa: E402

import pytest  # noqa: E402


class WritableWS(FakeWS):
    def batch_update(self, updates, value_input_option=None):
        for u in updates:
            m = re.fullmatch(r"([A-Z]+)(\d+)", u["range"])
            col = 0
            for ch in m.group(1):
                col = col * 26 + ord(ch) - 64
            self.rows[int(m.group(2)) - 1][col - 1] = u["values"][0][0]


class WritableSheet(FakeSheet):
    def __init__(self):
        self.tabs = [WritableWS(t, list(cols)) for t, cols in sink.TABS.items()]


def jobs_ws(sh):
    return next(w for w in sh.tabs if w.title == "Jobs")


def cell(sh, key, col):
    ws = jobs_ws(sh)
    header = ws.rows[0]
    row = next(r for r in ws.rows[1:] if r[header.index("job_key")] == key)
    return row[header.index(col)]


def set_cell(sh, key, col, value):
    ws = jobs_ws(sh)
    header = ws.rows[0]
    row = next(r for r in ws.rows[1:] if r[header.index("job_key")] == key)
    row[header.index(col)] = value


@pytest.fixture(autouse=True)
def _no_real_pause_or_lock(tmp_path, monkeypatch):
    from scripts import runlock

    monkeypatch.setattr(dash.pause, "PAUSE_FILE", tmp_path / "PAUSE")
    monkeypatch.setattr(runlock, "LOCK_FILE", tmp_path / "rating.lock")


@pytest.fixture
def served(tmp_path):
    sh = WritableSheet()
    for st in ("ready", "manual", "rated", "new", "needs_human", "applied", "applying"):
        sh.add("Jobs", **job(st, status=st, apply_notes="referral:2026-06-10 | claimed:x" if st == "manual" else "",
                             fit_notes="good fit"))
    server = dash.make_server(sh, port=0, token="tok123", log_path=tmp_path / "log.jsonl", root=tmp_path)
    t = threading.Thread(target=server.serve_forever, daemon=True)
    t.start()
    port = server.server_address[1]

    def call(method, path="/", body=None, headers=None, host=None, token="tok123", raw=None):
        conn = http.client.HTTPConnection("127.0.0.1", port)
        conn.putrequest(method, path, skip_host=True)
        conn.putheader("Host", host or f"127.0.0.1:{port}")
        data = raw if raw is not None else (json.dumps(body).encode() if body is not None else b"")
        hdrs = {"Content-Type": "application/json", **(headers or {})}
        if token:
            hdrs["X-Dashboard-Token"] = token
        for k, v in hdrs.items():
            conn.putheader(k, v)
        conn.putheader("Content-Length", str(len(data)))
        conn.endheaders(data)
        resp = conn.getresponse()
        payload = resp.read()
        conn.close()
        return resp.status, payload

    yield sh, call, port, server
    server.shutdown()
    server.server_close()


def post(call, body, **kw):
    status, payload = call("POST", "/action", body, **kw)
    return status, json.loads(payload)


def test_get_page_has_token_and_buttons(served):
    sh, call, port, _ = served
    status, payload = call("GET")
    page = payload.decode()
    assert status == 200 and 'content="tok123"' in page
    assert 'data-act="applied"' in page and "Start apply session" in page and 'data-key="ready"' in page
    assert call("GET", host="evil.example")[0] == 403
    assert call("GET", host=f"localhost:{port}")[0] == 200
    assert call("GET", "/other")[0] == 404


def test_post_guards(served):
    sh, call, port, _ = served
    body = {"action": "applied", "job_key": "ready"}
    assert post(call, body, token=None)[0] == 403
    assert post(call, body, token="wrong")[0] == 403
    assert post(call, body, host="evil.example")[0] == 403
    assert post(call, body, headers={"Origin": "http://evil.example"})[0] == 403
    assert cell(sh, "ready", "status") == "ready"
    assert post(call, body, headers={"Origin": f"http://127.0.0.1:{port}"})[0] == 200


def test_form_body_with_token_in_body(served):
    sh, call, _, _ = served
    status, payload = call("POST", "/action", token=None, raw=b"action=skip&job_key=new&token=tok123",
                           headers={"Content-Type": "application/x-www-form-urlencoded"})
    assert status == 200 and cell(sh, "new", "status") == "skip"


def test_unknown_action_is_400(served):
    _, call, _, _ = served
    assert post(call, {"action": "explode"})[0] == 400
    assert post(call, {"action": "applied"})[0] == 400  # no job_key
    assert post(call, {"action": "applied", "job_key": "nope"})[0] == 404


@pytest.mark.parametrize("key", ["ready", "manual", "rated", "new", "needs_human"])
def test_applied_from_each_status(served, key):
    sh, call, _, _ = served
    status, res = post(call, {"action": "applied", "job_key": key})
    assert status == 200 and res["status"] == "applied"
    assert cell(sh, key, "status") == "applied"
    assert cell(sh, key, "applied_at").endswith("Z")
    notes = cell(sh, key, "apply_notes")
    assert re.search(r"manual-apply:\d{4}-\d\d-\d\d$", notes)
    if key == "manual":
        assert "referral:2026-06-10" in notes and "claimed:" not in notes


def test_applied_rejected_on_applied_and_applying(served):
    _, call, _, _ = served
    assert post(call, {"action": "applied", "job_key": "applied"})[0] == 409
    assert post(call, {"action": "applied", "job_key": "applying"})[0] == 409


def test_skip_and_not_on_applied(served):
    sh, call, _, _ = served
    assert post(call, {"action": "skip", "job_key": "ready"})[0] == 200
    assert cell(sh, "ready", "status") == "skip"
    assert cell(sh, "ready", "fit_notes") == "user: not interested | good fit"
    assert post(call, {"action": "skip", "job_key": "applied"})[0] == 409
    assert cell(sh, "applied", "status") == "applied"


def test_undo_restores_and_logs(served, tmp_path):
    sh, call, _, _ = served
    post(call, {"action": "applied", "job_key": "manual"})
    assert post(call, {"action": "undo", "job_key": "manual"})[0] == 200
    assert cell(sh, "manual", "status") == "manual"
    assert cell(sh, "manual", "applied_at") == ""
    assert cell(sh, "manual", "apply_notes") == "referral:2026-06-10 | claimed:x"
    post(call, {"action": "skip", "job_key": "rated"})
    assert post(call, {"action": "undo", "job_key": "rated"})[0] == 200
    assert cell(sh, "rated", "fit_notes") == "good fit" and cell(sh, "rated", "status") == "rated"
    assert post(call, {"action": "undo", "job_key": "rated"})[0] == 409  # already undone
    assert post(call, {"action": "undo", "job_key": "applied"})[0] == 409  # not a dashboard action
    lines = [json.loads(x) for x in (tmp_path / "log.jsonl").read_text(encoding="utf-8").splitlines()]
    assert [e["action"] for e in lines] == ["applied", "undo", "skip", "undo"]
    assert lines[0]["prior"]["status"] == "manual" and lines[0]["time"] and lines[0]["job_key"] == "manual"


def test_undo_refuses_when_row_changed(served):
    sh, call, _, _ = served
    post(call, {"action": "skip", "job_key": "new"})
    set_cell(sh, "new", "status", "ready")
    assert post(call, {"action": "undo", "job_key": "new"})[0] == 409


def test_apply_validates_and_launches(served, monkeypatch, tmp_path):
    _, call, _, _ = served
    calls = []
    monkeypatch.setattr(dash.subprocess, "Popen", lambda *a, **k: calls.append((a, k)))
    monkeypatch.setattr(dash, "_is_windows", lambda: True)
    monkeypatch.setattr(dash.shutil, "which", lambda name: f"C:/bin/{name}.exe")
    for bad in (0, 11, "3; calc", True, None, 2.5):
        assert post(call, {"action": "apply", "n": bad})[0] == 400
    assert post(call, {"action": "apply", "n": 3, "dry": 5})[0] == 400
    assert not calls
    status, res = post(call, {"action": "apply", "n": 3, "dry": True})
    assert (status, res) == (200, {"started": True})
    ((args, kw),) = calls
    script = str(tmp_path / "scripts" / "apply_session.ps1")
    assert args[0] == ["C:/bin/powershell.exe", "-NoExit", "-ExecutionPolicy", "Bypass", "-Command",
                       f"& '{script}' -N 3 -ClaudePath 'C:/bin/claude.exe' -Dry"]
    assert kw["cwd"] == str(tmp_path) and kw["creationflags"] == getattr(dash.subprocess, "CREATE_NEW_CONSOLE", 0x10)
    post(call, {"action": "apply", "n": "10"})
    last = calls[1][0][0][-1]
    assert last == f"& '{script}' -N 10 -ClaudePath 'C:/bin/claude.exe'" and "Unattended" not in last


def test_apply_not_windows_is_501(served, monkeypatch):
    _, call, _, _ = served
    monkeypatch.setattr(dash, "_is_windows", lambda: False)
    assert post(call, {"action": "apply", "n": 2})[0] == 501


def test_static_page_has_no_actions():
    page = dash.render(dash.collect(seeded(), TODAY))
    assert "data-act" not in page and "Start apply session" not in page


WD_URL = "https://acme.wd5.myworkdayjobs.com/en-US/c/job/1"


def test_workday_panel_static_and_hidden_when_empty(tmp_path):
    sh = FakeSheet()
    sh.add("Jobs", **job("w1", ats="workday", url=WD_URL, company="Acme"))
    d = dash.collect(sh, TODAY, work=tmp_path / "work")
    assert [t["site"] for t in d["accounts_needed"]] == ["acme"]
    page = dash.render(d)
    assert "Accounts needed" in page and "open job" in page and "<button data-site" not in page
    assert "scripts.apply_tools account acme --created" in page and "scripts.dashboard serve" in page
    assert "Accounts needed" not in dash.render(dash.collect(FakeSheet(), TODAY, work=tmp_path / "work"))
    (tmp_path / "work" / "apply").mkdir(parents=True)
    (tmp_path / "work" / "apply" / "workday_accounts.jsonl").write_text('{"tenant": "acme"}\n', encoding="utf-8")
    assert dash.collect(sh, TODAY, work=tmp_path / "work")["accounts_needed"] == []


def test_workday_panel_survives_failure(monkeypatch):
    monkeypatch.setattr(dash.apply_tools, "accounts_needed", lambda *a: 1 / 0)
    assert dash.accounts_needed([{"status": "ready"}]) == []


def test_workday_account_button_and_action(served, tmp_path):
    sh, call, _, _ = served
    sh.add("Jobs", **job("wd1", ats="workday", url=WD_URL, company="Acme"))
    page = call("GET")[1].decode()
    assert 'data-site="acme"' in page and "Account created" in page
    assert post(call, {"action": "account_created", "site": "nope"})[0] == 409
    assert post(call, {"action": "account_created"})[0] == 400
    assert post(call, {"action": "account_created", "site": "acme"}, token="wrong")[0] == 403
    assert not (tmp_path / "work" / "apply" / "accounts.jsonl").exists()
    status, body = post(call, {"action": "account_created", "site": "ACME"})
    assert status == 200 and body["site"] == "acme"
    assert '"acme"' in (tmp_path / "work" / "apply" / "accounts.jsonl").read_text(encoding="utf-8")
    logged = [json.loads(x) for x in (tmp_path / "log.jsonl").read_text(encoding="utf-8").splitlines()]
    assert logged[-1]["action"] == "account_created" and logged[-1]["site"] == "acme"
    assert post(call, {"action": "workday_account", "tenant": "acme"})[0] == 409  # legacy name, no longer needed
    assert 'data-site="acme"' not in call("GET")[1].decode()
