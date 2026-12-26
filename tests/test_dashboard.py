from __future__ import annotations

from datetime import date

from jobbot import jobqueue as q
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
    assert c == {"hot": 1, "top_fit": 0, "ready": 2, "referral_manual": 2, "needs_you": 2, "applied": 2,
                 "applied_this_week": 1, "expired": 1, "rated_below_line": 1, "outreach": 2,
                 "rated_backlog_new": 1, "ready_other": 1, "manual_other": 2}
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


def test_top_fit_section():
    sh = FakeSheet()
    sh.add("Jobs", **job("1", hot="yes", fit_score="9", priority="8"))   # hot: not repeated in Top fit
    sh.add("Jobs", **job("2", fit_score="9", priority="4"))
    sh.add("Jobs", **job("3", fit_score="9", priority="6", status="manual"))
    sh.add("Jobs", **job("4", fit_score="8", priority="9"))
    sh.add("Jobs", **job("5", fit_score="9", status="rated"))
    d = dash.collect(sh, TODAY, top_fit_min=9)
    assert [r["job_key"] for r in d["top_fit"]] == ["3", "2"]  # priority desc
    assert dash.section_counts(d)["top_fit"] == 2
    assert [r["job_key"] for r in d["ready"]] == ["1", "4", "2"]  # still in Ready, like hot rows
    page = dash.render(d)
    assert "Top fit" in page and page.index("Hot: apply now") < page.index("Top fit:") < page.index("Other ready (")
    assert [r["job_key"] for r in d["ready_other"]] == ["4"]  # the Ready section leaves out Hot and Top fit rows
    assert "data-token" not in page and 'name="token"' not in page and "<button" not in page  # static: read-only
    d8 = dash.collect(sh, TODAY, top_fit_min=8)
    assert [r["job_key"] for r in d8["top_fit"]] == ["4", "3", "2"]


def test_top_fit_min_default_from_targets(monkeypatch):
    monkeypatch.setattr(dash, "_visa_targets", lambda: {"top_fit_min": 8})
    sh = FakeSheet()
    sh.add("Jobs", **job("4", fit_score="8"))
    assert dash.section_counts(dash.collect(sh, TODAY))["top_fit"] == 1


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
import os  # noqa: E402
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
    assert 'id="clearSel"' in page and 'id="resumeSel"' in page and "unpick(keys)" in page
    assert 'id="toasts"' in page and "function patchBody" in page and "keydown" in page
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
    assert args[0] == ["C:/bin/powershell.exe", "-ExecutionPolicy", "Bypass", "-Command",
                       f"& '{script}' -N 3 -ClaudePath 'C:/bin/claude.exe' -Dry"]
    assert kw["cwd"] == str(tmp_path) and kw["creationflags"] == getattr(dash.subprocess, "CREATE_NEW_CONSOLE", 0x10)
    post(call, {"action": "apply", "n": "10"})
    last = calls[1][0][0][-1]
    assert last == f"& '{script}' -N 10 -ClaudePath 'C:/bin/claude.exe'" and "Unattended" not in last


def test_concurrent_apply_launches_start_one_session(served, monkeypatch):
    import time

    _, call, _, _ = served
    started = []

    class Proc:
        def poll(self):
            return None  # still running

    def slow_popen(*a, **k):
        started.append(1)
        time.sleep(0.2)  # widens the window a check-then-start race would need
        return Proc()

    monkeypatch.setattr(dash.subprocess, "Popen", slow_popen)
    monkeypatch.setattr(dash, "_is_windows", lambda: True)
    monkeypatch.setattr(dash.shutil, "which", lambda name: f"C:/bin/{name}.exe")
    results = []
    threads = [threading.Thread(target=lambda: results.append(post(call, {"action": "apply", "n": 1})[0]))
               for _ in range(2)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert sorted(results) == [200, 409] and len(started) == 1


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


@pytest.mark.parametrize("key", ["ready", "rated", "new", "needs_human"])
def test_manual_only_and_undo(served, key):
    sh, call, _, _ = served
    before = cell(sh, key, "apply_notes")
    status, res = post(call, {"action": "manual", "job_key": key})
    assert (status, res["status"]) == (200, "manual")
    assert cell(sh, key, "status") == "manual"
    assert cell(sh, key, "apply_notes").startswith("manual:user")
    assert "claimed:" not in cell(sh, key, "apply_notes")
    assert post(call, {"action": "undo", "job_key": key})[0] == 200
    assert cell(sh, key, "status") == key and cell(sh, key, "apply_notes") == before


def test_manual_only_rejected_on_other_statuses(served):
    _, call, _, _ = served
    for key in ("applied", "applying", "manual"):
        assert post(call, {"action": "manual", "job_key": key})[0] == 409


def test_page_has_pick_boxes_and_manual_button(served):
    _, call, _, _ = served
    page = call("GET")[1].decode()
    assert 'class="sel" value="ready" data-apply="1"' in page and "Apply to selected" in page
    assert 'data-act="manual"' in page
    assert 'value="manual" data-apply' not in page  # a referral company's manual row cannot be applied to


def test_apply_selected_validates_and_launches(served, monkeypatch, tmp_path):
    sh, call, _, _ = served
    calls = []
    monkeypatch.setattr(dash.subprocess, "Popen", lambda *a, **k: calls.append((a, k)))
    monkeypatch.setattr(dash, "_is_windows", lambda: True)
    monkeypatch.setattr(dash.shutil, "which", lambda name: f"C:/bin/{name}.exe")
    for bad in ([], "ready", [1], ["ready'; calc"], [f"k{i}" for i in range(11)]):
        assert post(call, {"action": "apply", "job_keys": bad})[0] == 400
    assert post(call, {"action": "apply", "job_keys": ["nope"]})[0] == 404
    assert post(call, {"action": "apply", "job_keys": ["ready", "manual"]})[0] == 409
    assert not calls
    status, res = post(call, {"action": "apply", "job_keys": ["ready", "ready"], "dry": True})
    assert (status, res) == (200, {"started": True})
    script = str(tmp_path / "scripts" / "apply_session.ps1")
    assert calls[0][0][0][-1] == f"& '{script}' -N 1 -Job 'ready' -ClaudePath 'C:/bin/claude.exe' -Dry"
    log = [json.loads(x) for x in (tmp_path / "log.jsonl").read_text(encoding="utf-8").splitlines()]
    assert log[-1]["job_keys"] == ["ready"]


# ── cache and lighter page ───────────────────────────────────────────────────

class CountingWS(WritableWS):
    reads = 0

    def get_all_values(self):
        CountingWS.reads += 1
        return super().get_all_values()


def counting_sheet():
    sh = WritableSheet()
    sh.tabs = [CountingWS(t, list(cols)) for t, cols in sink.TABS.items()]
    CountingWS.reads = 0
    return sh


def test_cache_reads_once_and_writes_through():
    sh = counting_sheet()
    sh.add("Jobs", **job("a"))
    cache = dash.SheetCache(sh)
    for _ in range(3):
        assert [r["job_key"] for r in q.need_tab(cache, "Jobs").rows] == ["a"]
    loads = len(dash.CACHE_TABS) + 1  # the cached tabs, plus the Archive tab once for the applied count
    assert CountingWS.reads == loads  # one load, then memory
    q.mark_not_interested(cache, "a", False)
    assert cell(sh, "a", "status") == "skip"  # written to the Sheet
    assert q.need_tab(cache, "Jobs").rows[0]["status"] == "skip"  # and patched in memory
    assert CountingWS.reads == loads
    cache.reload()  # a background reload: the cached tabs again, not the Archive (re-read every 30 min)
    assert CountingWS.reads == loads + len(dash.CACHE_TABS)


def test_reload_reuses_the_tab_list_until_full():
    sh = WritableSheet()
    sh.add("Jobs", **job("a"))
    calls = []
    orig = sh.worksheets
    sh.worksheets = lambda: calls.append(1) or orig()
    cache = dash.SheetCache(sh)
    cache.reload()
    cache.reload()
    assert len(calls) == 1  # one metadata read; later reloads reuse the tab list
    cache.reload(full=True)  # "Reload from the Sheet now"
    assert len(calls) == 2


def test_applied_total_counts_archived_rows():
    sh = WritableSheet()
    sh.add("Jobs", **job("a", status="applied", applied_at="2026-12-20T10:00:00Z"))
    sh.add("Archive", **job("old", status="applied", applied_at="2026-10-01T10:00:00Z"))
    sh.add("Archive", **job("gone", status="skip"))
    cache = dash.SheetCache(sh)
    d = dash.collect(cache, today=date(2026, 12, 25))
    assert d["applied_archived"] == 1
    assert dash.section_counts(d)["applied"] == 2
    assert len(d["applied"]) == 1  # the table lists the Jobs rows; the archived one is a note
    assert "older applications in the Archive tab" in dash.applied_table(d)
    assert dash.section_counts(dash.collect(sh, today=date(2026, 12, 25)))["applied"] == 2  # the static page too


def test_refresh_row_sees_outside_changes_and_moved_rows():
    sh = WritableSheet()
    sh.add("Jobs", **job("a"))
    sh.add("Jobs", **job("b"))
    cache = dash.SheetCache(sh)
    q.need_tab(cache, "Jobs")
    set_cell(sh, "a", "status", "applied")  # a scheduled run changed it
    assert cache.refresh_row("Jobs", 2, "a")
    assert q.need_tab(cache, "Jobs").rows[0]["status"] == "applied"
    assert not cache.refresh_row("Jobs", 3, "a")  # row 3 holds b


def test_write_during_reload_is_kept():
    sh = WritableSheet()
    sh.add("Jobs", **job("a"))
    cache = dash.SheetCache(sh)
    q.need_tab(cache, "Jobs")
    stale = [list(r) for r in jobs_ws(sh).rows]
    col = sink._cell(2, stale[0].index("status") + 1)
    orig = cache._fetch

    def slow_fetch(wss):
        cache.patch("Jobs", [{"range": col, "values": [["skip"]]}])  # a click lands mid-reload
        return {**orig(wss), "Jobs": stale}

    cache._fetch = slow_fetch
    cache.reload()
    assert q.need_tab(cache, "Jobs").rows[0]["status"] == "skip"


def test_values_batch_get_path():
    sh = WritableSheet()
    sh.add("Jobs", **job("a"))
    calls = []

    def batch(ranges):
        calls.append(ranges)
        tabs = {f"'{w.title}'": w.rows for w in sh.tabs}
        return {"valueRanges": [{"values": tabs[r]} for r in ranges]}

    sh.values_batch_get = batch
    cache = dash.SheetCache(sh)
    assert q.need_tab(cache, "Jobs").rows[0]["job_key"] == "a"
    assert len(calls) == 1 and set(calls[0]) == {f"'{t}'" for t in dash.CACHE_TABS}


def test_undo_after_outside_change_is_refused(served):
    sh, call, _, _ = served
    call("GET")  # warm the cache
    assert post(call, {"action": "skip", "job_key": "rated"})[0] == 200
    set_cell(sh, "rated", "status", "ready")
    assert post(call, {"action": "undo", "job_key": "rated"})[0] == 409


def test_live_page_limits_long_tables_and_serves_sections(served, monkeypatch):
    sh, call, _, _ = served
    for i in range(dash.LIVE_ROWS + 5):
        sh.add("Jobs", **job(f"r{i}"))
    call("GET", "/?reload=1")
    page = call("GET")[1].decode()
    total = dash.LIVE_ROWS + 6  # plus the fixture's ready row
    assert f'data-section="ready_other">Show all {total}</button>' in page
    assert 'id="refresh"' in page and "Sheet data from" in page
    status, body = call("GET", "/section?name=ready_other")
    assert status == 200 and body.decode().count('data-apply="1"') == total and "showall" not in body.decode()
    assert call("GET", "/section?name=nope")[0] == 404
    static = dash.render(dash.collect(sh, TODAY))
    assert "showall" not in static  # the static file keeps every row


# ── a Sheet with no tabs yet ─────────────────────────────────────────────────

class BareSheet:
    def worksheets(self):
        return []


def test_dashboard_static_on_fresh_sheet_is_friendly(tmp_path, capsys):
    out = tmp_path / "d.html"
    assert dash.main(["--out", str(out)], sh=BareSheet()) == 2
    assert "Sheet not set up yet" in out.read_text(encoding="utf-8")
    assert "run the scraper once" in capsys.readouterr().err


def test_dashboard_serve_on_fresh_sheet_is_friendly(tmp_path):
    server = dash.make_server(BareSheet(), port=0, token="tok", log_path=tmp_path / "log.jsonl", root=tmp_path)
    t = threading.Thread(target=server.serve_forever, daemon=True)
    t.start()
    port = server.server_address[1]
    try:
        conn = http.client.HTTPConnection("127.0.0.1", port)
        conn.putrequest("GET", "/", skip_host=True)
        conn.putheader("Host", f"127.0.0.1:{port}")
        conn.endheaders()
        resp = conn.getresponse()
        body = resp.read().decode()
        assert resp.status == 200 and "Sheet not set up yet" in body and "run the scraper once" in body
    finally:
        server.shutdown()
        server.server_close()


def test_doc_route_serves_resumes_and_covers_only(served, tmp_path, monkeypatch):
    sh, call, port, _ = served
    (tmp_path / "resumes" / "job1").mkdir(parents=True)
    (tmp_path / "work" / "covers").mkdir(parents=True)
    pdf = tmp_path / "resumes" / "job1" / "Me_Resume_Acme.pdf"
    pdf.write_bytes(b"%PDF-1.4 test")
    (tmp_path / "work" / "covers" / "job1.txt").write_text("Dear team")
    (tmp_path / "secret.pdf").write_bytes(b"%PDF no")
    (tmp_path / "work" / "notes.txt").write_text("x")
    (tmp_path / "resumes" / "job1" / "notes.txt").write_text("x")
    assert call("GET", "/doc?f=resumes/job1/Me_Resume_Acme.pdf") == (200, b"%PDF-1.4 test")
    assert call("GET", "/doc?f=work/covers/job1.txt") == (200, b"Dear team")
    for bad in ("secret.pdf", "resumes/../secret.pdf", "work/notes.txt", "resumes/job1/notes.txt",
                "resumes/missing.pdf", "", str(pdf).replace("\\", "/")):
        assert call("GET", "/doc?f=" + dash.quote(bad))[0] == 404, bad
    assert call("GET", "/doc?f=x.pdf", host="evil.example")[0] == 403
    # live pages link through /doc (file:// links are blocked from an http page); the static page keeps file://
    monkeypatch.setattr(dash, "ROOT", tmp_path)
    row = {"resume_file": "resumes/job1/Me_Resume_Acme.pdf", "cover_letter_file": "work/covers/job1.txt"}
    html_ = dash._docs(row, live=True)
    assert 'href="/doc?f=resumes/job1/Me_Resume_Acme.pdf"' in html_ and 'href="/doc?f=work/covers/job1.txt"' in html_
    assert dash._docs({"resume_file": "secret.pdf"}, live=True) == ""


def test_fit_priority_and_posted_headers_sort():
    page = dash.render(dash.collect(seeded(), TODAY))
    for h in ("Fit", "Pri", "Posted"):
        assert f'title="Sort by {h}">{h}</th>' in page
    assert 'data-type="num"' in page and "function sortTable" in page


# ── Tailor selected (rated rows with no resume) ──────────────────────────────

def test_tailor_checkbox_only_on_untailored_rated_rows_in_live_page(served):
    sh, call, _, _ = served
    sh.add("Jobs", **job("done", status="rated", fit_score="7", resume_file="resumes/x.pdf"))
    page = call("GET")[1].decode()
    assert 'class="sel" value="rated" data-resume="new"' in page and "Build / rebuild resumes" in page
    assert 'value="done" data-resume' not in page and 'value="ready" data-apply="1" data-resume' not in page
    static = dash.render(dash.collect(seeded(), TODAY))
    assert 'class="sel"' not in static and "Build / rebuild" not in static


def test_tailor_selected_validates_and_launches(served, monkeypatch, tmp_path):
    sh, call, _, _ = served
    sh.add("Jobs", **job("done", status="rated", fit_score="7", resume_file="resumes/x.pdf"))
    calls = []
    monkeypatch.setattr(dash.subprocess, "Popen", lambda *a, **k: calls.append((a, k)))
    monkeypatch.setattr(dash, "_is_windows", lambda: True)
    monkeypatch.setattr(dash.shutil, "which", lambda name: f"C:/bin/{name}.exe")
    for bad in ([], "rated", [1], ["rated'; calc"], [f"k{i}" for i in range(26)]):
        assert post(call, {"action": "tailor", "job_keys": bad})[0] == 400
    assert post(call, {"action": "tailor", "job_keys": ["rated"], "dry": 5})[0] == 400
    assert post(call, {"action": "tailor", "job_keys": ["nope"]})[0] == 404
    assert post(call, {"action": "tailor", "job_keys": ["rated", "ready"]})[0] == 409  # ready: has a resume path
    assert post(call, {"action": "tailor", "job_keys": ["done"]})[0] == 409  # already tailored
    assert not calls
    assert post(call, {"action": "tailor", "job_keys": ["rated", "rated"], "dry": True}) == (
        200, {"started": True, "new": 1, "rebuild": 0})
    script = str(tmp_path / "scripts" / "tailor_session.ps1")
    assert calls[0][0][0][-1] == f"& '{script}' -Job 'rated' -ClaudePath 'C:/bin/claude.exe' -Dry"
    log = [json.loads(x) for x in (tmp_path / "log.jsonl").read_text(encoding="utf-8").splitlines()]
    assert log[-1]["action"] == "tailor" and log[-1]["job_keys"] == ["rated"]


def test_tailor_needs_token_windows_idle_lock_and_one_at_a_time(served, monkeypatch):
    from scripts import runlock

    _, call, _, _ = served
    assert call("POST", "/action", {"action": "tailor", "job_keys": ["rated"]}, token="bad")[0] == 403
    started = []

    class Proc:
        def poll(self):
            return None

    monkeypatch.setattr(dash.subprocess, "Popen", lambda *a, **k: started.append(1) or Proc())
    monkeypatch.setattr(dash.shutil, "which", lambda name: f"C:/bin/{name}.exe")
    monkeypatch.setattr(dash, "_is_windows", lambda: False)
    assert post(call, {"action": "tailor", "job_keys": ["rated"]})[0] == 501
    monkeypatch.setattr(dash, "_is_windows", lambda: True)
    monkeypatch.setattr(runlock, "lock_is_live", lambda *a, **k: True)
    assert post(call, {"action": "tailor", "job_keys": ["rated"]})[0] == 409
    monkeypatch.setattr(runlock, "lock_is_live", lambda *a, **k: False)
    assert post(call, {"action": "tailor", "job_keys": ["rated"]})[0] == 200
    assert post(call, {"action": "tailor", "job_keys": ["rated"]})[0] == 409  # first session still running
    assert post(call, {"action": "apply", "n": 1})[0] == 409  # an apply session cannot start next to it
    assert len(started) == 1


# ── Re-tailor selected (ready/manual rows that have a resume) ────────────────

def test_retailor_checkbox_only_on_ready_or_manual_rows_with_a_resume(served):
    sh, call, _, _ = served
    sh.add("Jobs", **job("rdy", status="ready", fit_score="8", resume_file="resumes/r.pdf"))
    sh.add("Jobs", **job("man", status="manual", fit_score="8", resume_file="resumes/m.pdf"))
    sh.add("Jobs", **job("bare", status="manual", fit_score="8", resume_file=""))
    page = call("GET")[1].decode()
    assert 'value="rdy" data-apply="1" data-resume="rebuild"' in page
    assert 'value="man" data-apply="1" data-resume="rebuild"' in page
    assert 'value="bare" data-apply="1" title' in page and 'value="rated" data-resume="rebuild"' not in page


def test_retailor_selected_validates_and_launches_with_force(served, monkeypatch, tmp_path):
    sh, call, _, _ = served
    sh.add("Jobs", **job("url:https://x.com/jobs/1", status="manual", fit_score="8", resume_file="resumes/m.pdf"))
    sh.add("Jobs", **job("rdy", status="ready", fit_score="8", resume_file="resumes/r.pdf"))
    calls = []
    monkeypatch.setattr(dash.subprocess, "Popen", lambda *a, **k: calls.append((a, k)))
    monkeypatch.setattr(dash, "_is_windows", lambda: True)
    monkeypatch.setattr(dash.shutil, "which", lambda name: f"C:/bin/{name}.exe")
    assert post(call, {"action": "retailor", "job_keys": ["rated"]})[0] == 409  # no resume: use Tailor selected
    assert post(call, {"action": "retailor", "job_keys": ["ready"]})[0] == 409  # ready but no resume_file
    assert post(call, {"action": "retailor", "job_keys": ["x'; calc"]})[0] == 400
    assert not calls
    assert post(call, {"action": "retailor", "job_keys": ["rdy", "url:https://x.com/jobs/1"]}) == (
        200, {"started": True, "new": 0, "rebuild": 2})
    script = str(tmp_path / "scripts" / "tailor_session.ps1")
    assert calls[0][0][0][-1] == (f"& '{script}' -Job 'rdy,url:https://x.com/jobs/1' "
                                  "-ClaudePath 'C:/bin/claude.exe' -Force")
    log = [json.loads(x) for x in (tmp_path / "log.jsonl").read_text(encoding="utf-8").splitlines()]
    assert log[-1]["action"] == "retailor" and log[-1]["job_keys"] == ["rdy", "url:https://x.com/jobs/1"]


def test_apply_selected_takes_manual_rows_but_not_referral_ones(served, monkeypatch):
    sh, call, _, _ = served
    sh.add("Jobs", **job("mine", status="manual", apply_notes="manual:user", resume_file="resumes/m.pdf"))
    sh.add("Jobs", **job("ref", status="manual", apply_notes="referral:2026-06-10"))
    page = call("GET")[1].decode()
    assert 'value="mine" data-apply="1"' in page and 'value="ref" data-apply' not in page
    calls = []
    monkeypatch.setattr(dash.subprocess, "Popen", lambda *a, **k: calls.append((a, k)))
    monkeypatch.setattr(dash, "_is_windows", lambda: True)
    monkeypatch.setattr(dash.shutil, "which", lambda name: f"C:/bin/{name}.exe")
    assert post(call, {"action": "apply", "job_keys": ["ref"]})[0] == 409
    assert not calls
    assert post(call, {"action": "apply", "job_keys": ["mine", "ready"]}) == (200, {"started": True})
    assert "-Job 'mine,ready'" in calls[0][0][0][-1]


def test_indeed_link_rows_get_no_tick_and_are_refused(served, monkeypatch):
    sh, call, _, _ = served
    sh.add("Jobs", **job("ind", status="manual", url="https://www.indeed.com/viewjob?jk=1", resume_file="r.pdf"))
    sh.add("Jobs", **job("ind2", url="https://www.indeed.com/viewjob?jk=2"))  # ready, no resume: nothing to start
    page = call("GET")[1].decode()
    assert 'value="ind" data-apply' not in page and "still need the company link" in page
    assert 'value="ind" data-resume="rebuild"' in page  # its resume can still be rebuilt
    assert "disabled title=\"The link is still the Indeed listing" in page
    monkeypatch.setattr(dash, "_is_windows", lambda: True)
    code, body = post(call, {"action": "apply", "job_keys": ["ind"]})
    assert code == 409 and "Indeed listing" in body["error"]


def test_back_to_ready_from_needs_human_and_undo(served, tmp_path):
    sh, call, _, _ = served
    page = call("GET")[1].decode()
    assert 'data-act="ready"' in page
    assert post(call, {"action": "ready", "job_key": "needs_human"})[0] == 200
    assert cell(sh, "needs_human", "status") == "ready"
    assert cell(sh, "needs_human", "apply_notes") == "ready:user"
    assert post(call, {"action": "ready", "job_key": "manual"})[0] == 409  # a referral company's row
    assert post(call, {"action": "ready", "job_key": "rated"})[0] == 409
    assert post(call, {"action": "undo", "job_key": "needs_human"})[0] == 200
    assert cell(sh, "needs_human", "status") == "needs_human"


def test_version_endpoint_bumps_on_a_write_and_page_has_live_wrappers(served):
    sh, call, _, _ = served
    page = call("GET")[1].decode()
    assert 'id="liveTop"' in page and 'id="liveCards"' in page and 'id="recent"' in page and "/version" in page
    assert "function tfetch" in page and "AbortController" in page  # a stuck request never freezes the page
    assert "GONE[a]" in page and "Still saving" in page  # applied/skipped rows leave at once; slow saves say so
    v0 = json.loads(call("GET", "/version")[1])["v"]
    assert post(call, {"action": "skip", "job_key": "ready"})[0] == 200
    v1 = json.loads(call("GET", "/version")[1])["v"]
    assert v1 > v0
    assert call("GET", "/version", host="evil.example")[0] == 403


def test_slow_actions_are_noted_apart_from_the_action_log(tmp_path):
    state = dash.DashboardState(WritableSheet(), token="t", log_path=tmp_path / "actions.jsonl", root=tmp_path)
    state.note_slow({"action": "applied", "job_key": "k"}, 1.0)
    assert not (tmp_path / dash.SLOW_LOG.name).exists()
    state.note_slow({"action": "applied", "job_key": "k"}, dash.SLOW_ACTION_SECONDS + 1)
    line = json.loads((tmp_path / dash.SLOW_LOG.name).read_text(encoding="utf-8"))
    assert line["action"] == "applied" and line["seconds"] >= dash.SLOW_ACTION_SECONDS
    assert not (tmp_path / "actions.jsonl").exists()  # Undo reads the action log; slow notes never land there


class FakeProc:
    def __init__(self, exit_code=None):
        self.returncode = exit_code
        self.stopped = False

    def poll(self):
        return self.returncode

    def terminate(self):
        self.stopped = True
        self.returncode = 0

    def wait(self, timeout=None):
        return self.returncode


def test_supervisor_restarts_the_server_when_code_changes(capsys):
    prints = iter(["a", "a", "b", "b", "b", "b"])  # unchanged, then a save (checked twice: change + settle)
    procs = []

    def spawn():
        procs.append(FakeProc())
        return procs[-1]

    assert dash.supervise(open_browser=False, spawn=spawn, fingerprint=lambda: next(prints),
                          sleep=lambda s: None, cycles=3) == 0
    assert len(procs) == 2  # first start + one restart
    assert procs[0].stopped and procs[1].stopped  # old one stopped before the new one; the last on exit
    assert "restarting" in capsys.readouterr().out


def test_supervisor_waits_for_a_change_after_a_crash(capsys):
    procs = []

    def spawn():
        procs.append(FakeProc(exit_code=1))  # e.g. a half-saved file: the child dies at once
        return procs[-1]

    dash.supervise(open_browser=False, spawn=spawn, fingerprint=lambda: "same", sleep=lambda s: None, cycles=4)
    assert len(procs) == 1  # no restart loop on a crash; the next code change starts it again
    assert capsys.readouterr().out.count("stopped (exit 1)") == 1


def test_child_uses_the_supervisor_token_and_version_has_the_build(monkeypatch, tmp_path):
    monkeypatch.setenv(dash.TOKEN_ENV, "tok123")
    server = dash.make_server(WritableSheet(), port=0, token=os.environ.get(dash.TOKEN_ENV),
                              log_path=tmp_path / "a.jsonl", root=tmp_path)
    try:
        assert server.state.token == "tok123"
    finally:
        server.server_close()
    page = dash.render(dash.collect(seeded()), token="t")
    assert "codeReload" in page and "j.build" in page


def test_code_fingerprint_changes_on_save(tmp_path):
    (tmp_path / "scripts").mkdir()
    f = tmp_path / "scripts" / "x.py"
    f.write_text("a = 1\n", encoding="utf-8")
    before = dash.code_fingerprint(tmp_path)
    st = f.stat()
    os.utime(f, ns=(st.st_atime_ns, st.st_mtime_ns + 2_000_000_000))
    assert dash.code_fingerprint(tmp_path) != before
    (tmp_path / "scripts" / "y.py").write_text("", encoding="utf-8")
    assert dash.code_fingerprint(tmp_path).startswith("2-")


def test_a_client_hanging_up_is_not_reported(capsys, tmp_path):
    server = dash.make_server(WritableSheet(), port=0, log_path=tmp_path / "a.jsonl", root=tmp_path)
    try:
        try:
            raise ConnectionAbortedError(10053, "aborted")
        except ConnectionAbortedError:
            server.handle_error(None, ("127.0.0.1", 1))
        assert capsys.readouterr().err == ""
    finally:
        server.server_close()


# ── quick wins (design review, phase 0) ──────────────────────────────────────

def test_notes_drop_machine_tokens_and_priority_reads_out_of_100():
    assert dash.clean_note("good fit | variant=as | pay_est=120k-150k | DQ: none") == "good fit | DQ: none"
    assert dash.clean_note("") == ""
    assert dash._fmt_pri("0.8234") == "82" and dash._fmt_pri("") == ""
    sh = FakeSheet()
    sh.add("Jobs", **job("1", priority="0.71", fit_notes="strong match | variant=ds"))
    page = dash.render(dash.collect(sh, TODAY))
    assert ">71<" in page and "variant=ds" not in page and 'class="clamp">strong match<' in page


def test_tiles_link_to_sections_and_accounts_start_collapsed(tmp_path):
    page = dash.render(dash.collect(seeded(), TODAY))
    for sec in ("hot", "top_fit", "ready", "manual", "needs", "applied"):
        assert f'data-sec="sec-{sec}"' in page and f'<details id="sec-{sec}"' in page
    assert "Rated backlog" not in page and "1 new rows waiting to be rated" in page
    html_ = dash.render({**dash.collect(seeded(), TODAY),
                         "accounts_needed": [{"site": "acme", "company": "Acme", "jobs": 2}]})
    assert '<details id="sec-accounts"><summary>Accounts needed: 1 sites' in html_
    assert html_.index('id="sec-needs"') < html_.index('id="sec-accounts"') < html_.index('id="sec-applied"')


def test_build_rebuild_resumes_sends_one_session_for_a_mix(served, monkeypatch, tmp_path):
    sh, call, _, _ = served
    sh.add("Jobs", **job("rdy", status="ready", fit_score="8", resume_file="resumes/r.pdf"))
    calls = []
    monkeypatch.setattr(dash.subprocess, "Popen", lambda *a, **k: calls.append((a, k)))
    monkeypatch.setattr(dash, "_is_windows", lambda: True)
    monkeypatch.setattr(dash.shutil, "which", lambda name: f"C:/bin/{name}.exe")
    assert post(call, {"action": "resumes", "job_keys": ["rated", "applied"]})[0] == 409
    assert post(call, {"action": "resumes", "job_keys": ["ready"]})[0] == 409  # ready with no resume: nothing to do
    assert not calls
    assert post(call, {"action": "resumes", "job_keys": ["rated", "rdy"]}) == (
        200, {"started": True, "new": 1, "rebuild": 1})
    script = str(tmp_path / "scripts" / "tailor_session.ps1")
    assert calls[0][0][0][-1] == f"& '{script}' -Job 'rated,rdy' -ClaudePath 'C:/bin/claude.exe' -Force"
    log = [json.loads(x) for x in (tmp_path / "log.jsonl").read_text(encoding="utf-8").splitlines()]
    assert log[-1]["action"] == "resumes" and log[-1]["new"] == ["rated"] and log[-1]["rebuild"] == ["rdy"]
    assert post(call, {"action": "resumes", "job_keys": ["rated"]})[0] == 200  # Popen fake has no poll: not running


def test_answer_a_question_inline_writes_bank_and_requeues(served, tmp_path):
    sh, call, _, server = served
    server.state._bank_path = tmp_path / "answer_bank.md"
    sh.add("Questions", asked_at="2026-06-09T10:00:00Z", job_key="needs_human", company="Coneeds_human",
           question="Are you  willing to relocate?", field_type="select", options="Yes | No", answer="",
           copied_to_bank="FALSE")
    from scripts.rating_tools import safe_key

    apply_dir = tmp_path / "work" / "apply" / safe_key("needs_human")
    apply_dir.mkdir(parents=True)
    (apply_dir / "result.json").write_text(json.dumps({"status": "needs_human", "questions_added": 1}),
                                           encoding="utf-8")
    call("GET", "/?reload=1")
    page = call("GET")[1].decode()
    assert '<form class="answer" data-key="needs_human"' in page and '<option value="Yes">' in page
    assert post(call, {"action": "answer", "job_key": "needs_human", "question": "x", "answer": "Yes"})[0] == 404
    assert post(call, {"action": "answer", "job_key": "needs_human", "question": "Are you willing to relocate?",
                       "answer": " "})[0] == 400
    code, body = post(call, {"action": "answer", "job_key": "needs_human",
                             "question": "Are you willing to relocate?", "answer": "Yes"})
    assert code == 200 and body["back_to_ready"] == ["needs_human"]
    qws = next(w for w in sh.tabs if w.title == "Questions")
    hdr = qws.rows[0]
    assert qws.rows[-1][hdr.index("answer")] == "Yes" and qws.rows[-1][hdr.index("copied_to_bank")] == "TRUE"
    assert "Answer: Yes" in (tmp_path / "answer_bank.md").read_text(encoding="utf-8")
    assert cell(sh, "needs_human", "status") == "ready"
    assert post(call, {"action": "answer", "job_key": "needs_human", "question": "Are you willing to relocate?",
                       "answer": "No"})[0] == 409  # already answered


def test_sessions_strip_and_version_signature(served, monkeypatch):
    _, call, _, server = served

    class Proc:
        code = None

        def poll(self):
            return self.code

    proc = Proc()
    server.state.apply_proc = proc
    assert "Apply session: running" in call("GET")[1].decode()
    sig = json.loads(call("GET", "/version")[1])["s"]
    proc.code = 0
    assert json.loads(call("GET", "/version")[1])["s"] != sig  # the page redraws when the session ends
    assert "Apply session: finished" in call("GET")[1].decode()


def test_first_reload_reads_the_archive_even_right_after_boot(monkeypatch):
    """time.monotonic() counts from boot: on a machine up for less than ARCHIVE_REFRESH_SECONDS the first reload must
    still read the Archive (CI runners are freshly booted)."""
    monkeypatch.setattr(dash.time, "monotonic", lambda: 5.0)
    sh = FakeSheet()
    sh.add("Archive", **job("old", status="applied", applied_at="2026-05-01T10:00:00Z"))
    cache = dash.SheetCache(sh)
    cache.reload()
    assert cache.archived_applied_at() == ["2026-05-01T10:00:00Z"]
