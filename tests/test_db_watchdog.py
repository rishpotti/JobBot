"""db_watchdog: restart only a real stall, at most once per cooldown, never leak a secret."""

from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from scripts import db_watchdog as wd

REF = "abcdefghijklmnopqrst"
ENV = {"JOBBOT_PG_DSN": "postgresql://u:pw@h/db", "SUPABASE_URL": f"https://{REF}.supabase.co",
       "SUPABASE_ACCESS_TOKEN": "sbp_secret", "GITHUB_TOKEN": "ghs_secret", "GITHUB_REPOSITORY": "o/r"}
NOW = datetime(2027, 1, 1, 17, 0, tzinfo=UTC)


@pytest.fixture(autouse=True)
def _fast(monkeypatch, tmp_path):
    monkeypatch.setattr(wd, "_sleep", lambda s: None)
    monkeypatch.setattr(wd, "_now", lambda: NOW)
    monkeypatch.setattr(wd, "MARKER_FILE", tmp_path / "marker.txt")


class Probe:
    """Scripted probe results: True = healthy."""

    def __init__(self, *results):
        self.results, self.calls = list(results), 0

    def __call__(self, dsn):
        self.calls += 1
        ok = self.results.pop(0) if self.results else True
        return ok, "scripted"


class Http:
    def __init__(self, restarts_at=None, restart_code=200, latest=("failure", "success")):
        self.calls, self.restarts_at, self.restart_code, self.latest = [], restarts_at, restart_code, latest

    def __call__(self, method, url, token, body=None, timeout=30):
        self.calls.append((method, url, token))
        if "/health" in url:
            return 200, [{"name": "db", "status": "UNHEALTHY"}]
        if url.endswith("/restart"):
            return self.restart_code, {}
        if "artifacts" in url:
            arts = [] if self.restarts_at is None else [{"created_at": self.restarts_at.isoformat(), "expired": False}]
            return 200, {"artifacts": arts}
        if url.endswith("/runs?per_page=1"):
            wf = "backup.yml" if "backup.yml" in url else "sheet_mirror.yml"
            return 200, {"workflow_runs": [{"conclusion": self.latest[0 if wf == "backup.yml" else 1]}]}
        if url.endswith("/dispatches"):
            return 204, {}
        raise AssertionError(url)

    def posted(self, suffix):
        return [u for m, u, _ in self.calls if m == "POST" and u.endswith(suffix)]


def test_healthy_database_does_nothing():
    http = Http()
    assert wd.run(ENV, check=Probe(True), http=http) == 0
    assert http.calls == []


def test_one_failed_probe_is_a_blip_not_a_stall():
    http = Http()
    assert wd.run(ENV, check=Probe(False, True), http=http) == 0
    assert not http.posted("/restart")


def test_stall_restarts_waits_and_reruns_the_failed_workflows(capsys):
    http, probe = Http(), Probe(False, False, False, False, True)
    assert wd.run(ENV, check=probe, http=http) == 1   # red run = the owner is emailed
    assert http.posted(f"/projects/{REF}/restart")
    assert http.posted("backup.yml/dispatches") and not http.posted("sheet_mirror.yml/dispatches")
    assert wd.MARKER_FILE.exists()
    out = capsys.readouterr().out
    assert "healthy again" in out and "sbp_secret" not in out and "pw@" not in out


def test_no_second_restart_within_the_cooldown(capsys):
    http = Http(restarts_at=NOW - timedelta(hours=2))
    assert wd.run(ENV, check=Probe(False, False, False), http=http) == 1
    assert not http.posted("/restart")
    assert "needs a look" in capsys.readouterr().out


def test_an_old_restart_does_not_block_a_new_one():
    http = Http(restarts_at=NOW - timedelta(hours=wd.RESTART_COOLDOWN_H + 1))
    wd.run(ENV, check=Probe(False, False, False, True), http=http)
    assert http.posted("/restart")


def test_without_a_token_it_only_reports(capsys):
    http = Http()
    env = {k: v for k, v in ENV.items() if k != "SUPABASE_ACCESS_TOKEN"}
    assert wd.run(env, check=Probe(False, False, False), http=http) == 1
    assert http.calls == [] and "not set" in capsys.readouterr().out


def test_dry_run_and_report_never_restart():
    for kw in ({"dry_run": True}, {"no_restart": True}):
        http = Http()
        assert wd.run(ENV, check=Probe(False, False, False), http=http, **kw) == 1
        assert not http.posted("/restart") and not http.posted("/dispatches")


def test_a_rejected_restart_is_reported_without_reruns(capsys):
    http = Http(restart_code=403)
    assert wd.run(ENV, check=Probe(False, False, False), http=http) == 1
    assert not http.posted("/dispatches") and "Project settings write" in capsys.readouterr().out


def test_still_down_after_the_restart_is_reported(monkeypatch, capsys):
    monkeypatch.setattr(wd, "RECOVER_WAIT_S", 0)
    http = Http()
    assert wd.run(ENV, check=Probe(*([False] * 10)), http=http) == 1
    assert not http.posted("/dispatches") and "still down" in capsys.readouterr().out


def test_cooldown_check_failing_blocks_the_restart():
    class NoArtifacts(Http):
        def __call__(self, method, url, token, body=None, timeout=30):
            if "artifacts" in url:
                return 500, {}
            return super().__call__(method, url, token, body, timeout)

    http = NoArtifacts()
    assert wd.run(ENV, check=Probe(False, False, False), http=http) == 1
    assert not http.posted("/restart")


def test_project_ref_comes_only_from_a_supabase_url():
    assert wd.project_ref(f"https://{REF}.supabase.co/") == REF
    for bad in ("", "https://evil.example.com", f"http://{REF}.supabase.co", f"https://{REF}.supabase.co.evil.io"):
        with pytest.raises(ValueError):
            wd.project_ref(bad)


def test_slow_select_counts_as_failed(monkeypatch):
    import psycopg

    class Conn:
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def execute(self, sql):
            return self

        def fetchone(self):
            return (1,)

    ticks = iter([0.0, wd.SLOW_S + 5])
    monkeypatch.setattr(wd.time, "monotonic", lambda: next(ticks))
    monkeypatch.setattr(psycopg, "connect", lambda *a, **k: Conn())
    ok, why = wd.probe("postgresql://h/db")
    assert not ok and "took" in why


def test_workflow_wiring():
    text = (Path(__file__).resolve().parent.parent / ".github" / "workflows" / "db_watchdog.yml").read_text("utf-8")
    assert "secrets.SUPABASE_ACCESS_TOKEN" in text and "secrets.JOBBOT_SCRAPER_PG_DSN" in text
    assert "actions: write" in text and f"name: {wd.MARKER_ARTIFACT}" in text
    assert "work/db-watchdog-restart.txt" in text


def test_dry_run_on_a_healthy_database_checks_the_token_read_only(capsys):
    http = Http()
    assert wd.run(ENV, dry_run=True, check=Probe(True), http=http) == 0
    assert [m for m, _, _ in http.calls] == ["GET"] and "/health" in http.calls[0][1]
    assert "token check" in capsys.readouterr().out


def test_dry_run_flags_a_token_that_does_not_work():
    class Rejected(Http):
        def __call__(self, method, url, token, body=None, timeout=30):
            return (401, {}) if "/health" in url else super().__call__(method, url, token, body, timeout)

    assert wd.run(ENV, dry_run=True, check=Probe(True), http=Rejected()) == 1


def test_dry_run_treats_a_non_auth_error_as_an_accepted_token(capsys):
    class BadRequest(Http):
        def __call__(self, method, url, token, body=None, timeout=30):
            if "/health" in url:
                return 400, {"message": "invalid services"}
            return super().__call__(method, url, token, body, timeout)

    assert wd.run(ENV, dry_run=True, check=Probe(True), http=BadRequest()) == 0
    out = capsys.readouterr().out
    assert "400: invalid services" in out and "accepted" in out


def test_health_asks_for_the_database_only():
    http = Http()
    code, text = wd.api_health(REF, "sbp_x", http)
    assert code == 200 and text == "db=UNHEALTHY" and http.calls[0][1].endswith("/health?services=db")
