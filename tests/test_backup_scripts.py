"""Backup tooling, offline: restore_backup (fake age/pg_restore), backup_check comparison, and the workflow file."""

from __future__ import annotations

import re
import subprocess
from pathlib import Path

import pytest

from scripts import backup_check, restore_backup

ROOT = Path(__file__).resolve().parent.parent
WORKFLOW = (ROOT / ".github" / "workflows" / "backup.yml").read_text(encoding="utf-8")
LOCAL = "postgresql://postgres:pw@127.0.0.1:5432/postgres"


# ── backup_check ────────────────────────────────────────────────────────────────────────────────────────────────

def test_compare_accepts_small_drift_and_skipped_data():
    live = {"public.user_jobs": 1000, "public.runs": 10, "public.pending_jobs": 500, "jobbot_private.agent_owners": 1}
    restored = {"public.user_jobs": 990, "public.runs": 12, "public.pending_jobs": 0, "jobbot_private.agent_owners": 1}
    assert backup_check.compare(live, restored) == []


def test_compare_flags_missing_empty_and_big_differences():
    live = {"public.a": 1000, "public.b": 5, "public.c": 100, "public.d": 0}
    restored = {"public.a": 800, "public.b": 0, "public.d": 0}
    problems = backup_check.compare(live, restored)
    assert any(p.startswith("public.a:") for p in problems)
    assert any(p.startswith("public.b:") and "none" in p for p in problems)
    assert any(p.startswith("public.c:") and "missing" in p for p in problems)
    assert not any(p.startswith("public.d:") for p in problems)


def test_backup_check_dry_run_connects_to_nothing(capsys, monkeypatch):
    monkeypatch.setenv("JOBBOT_BACKUP_PG_DSN", "postgresql://u:secretpw@host/db")
    monkeypatch.delenv("RESTORE_CHECK_DSN", raising=False)
    assert backup_check.main(["--dry-run"]) == 0
    out = capsys.readouterr().out
    assert "JOBBOT_BACKUP_PG_DSN (set)" in out and "RESTORE_CHECK_DSN (not set)" in out and "secretpw" not in out


def test_backup_check_needs_both_dsns(capsys, monkeypatch):
    monkeypatch.delenv("JOBBOT_BACKUP_PG_DSN", raising=False)
    monkeypatch.delenv("RESTORE_CHECK_DSN", raising=False)
    assert backup_check.main([]) == 1


def test_backup_check_compares_via_counts(monkeypatch, capsys):
    monkeypatch.setenv("JOBBOT_BACKUP_PG_DSN", "live")
    monkeypatch.setenv("RESTORE_CHECK_DSN", "restored")
    data = {"live": {"public.x": 100}, "restored": {"public.x": 100}}
    monkeypatch.setattr(backup_check, "count_tables", lambda dsn: data[dsn])
    assert backup_check.main([]) == 0
    data["restored"] = {"public.x": 10}
    assert backup_check.main([]) == 1
    assert "FAIL public.x" in capsys.readouterr().err


# ── restore_backup ──────────────────────────────────────────────────────────────────────────────────────────────

class FakeRun:
    def __init__(self, fail: str | None = None):
        self.calls: list[list[str]] = []
        self.fail = fail

    def __call__(self, argv, **kw):
        self.calls.append(list(argv))
        if self.fail and argv[0] == self.fail:
            return subprocess.CompletedProcess(argv, 1, "", f"boom {LOCAL}")
        if argv[0] == "age":  # the decrypted file appears where -o points
            Path(argv[argv.index("-o") + 1]).write_bytes(b"PGDMP")
        return subprocess.CompletedProcess(argv, 0, "", "")


@pytest.fixture
def fake(monkeypatch, tmp_path):
    f = FakeRun()
    monkeypatch.setattr(restore_backup.subprocess, "run", f)
    sql: list[str] = []
    monkeypatch.setattr(restore_backup, "run_sql", lambda dsn, s: sql.append(s))
    monkeypatch.setattr(restore_backup, "target_table_count", lambda dsn: 0)
    monkeypatch.setattr(restore_backup, "looks_like_production", lambda dsn, env=None: None)
    f.sql = sql
    return f


def test_restore_plain_dump_runs_three_sections_in_order(fake, tmp_path):
    dump = tmp_path / "jobbot.dump"
    dump.write_bytes(b"PGDMP")
    assert restore_backup.main(["--file", str(dump), "--target-dsn", LOCAL, "--stub-auth"]) == 0
    assert [next(a for a in c if a.startswith("--section=")) for c in fake.calls] == \
        ["--section=pre-data", "--section=data", "--section=post-data"]
    assert all("--no-owner" in c and "--no-privileges" in c for c in fake.calls)
    assert len(fake.sql) == 2  # stub, then the auth.users seed


def test_restore_encrypted_dump_decrypts_to_a_temp_file_and_cleans_up(fake, tmp_path):
    enc, key = tmp_path / "x.dump.age", tmp_path / "key.txt"
    enc.write_bytes(b"x")
    key.write_text("AGE-SECRET-KEY-fake")
    assert restore_backup.main(["--file", str(enc), "--key", str(key), "--target-dsn", LOCAL]) == 0
    age = fake.calls[0]
    assert age[:2] == ["age", "--decrypt"] and str(key) in age
    plain = Path(age[age.index("-o") + 1])
    assert plain.name == "restore.dump" and not plain.exists() and not plain.parent.exists()
    assert fake.sql == []  # no stub unless asked


def test_restore_needs_a_key_for_age_files(fake, tmp_path, capsys):
    enc = tmp_path / "x.dump.age"
    enc.write_bytes(b"x")
    assert restore_backup.main(["--file", str(enc), "--target-dsn", LOCAL]) == 1
    assert fake.calls == []


def test_restore_refuses_production_and_non_empty_targets(fake, monkeypatch, tmp_path, capsys):
    dump = tmp_path / "d.dump"
    dump.write_bytes(b"x")
    monkeypatch.setattr(restore_backup, "looks_like_production", lambda dsn, env=None: "the target host equals X")
    assert restore_backup.main(["--file", str(dump), "--target-dsn", LOCAL]) == 1
    assert "refusing" in capsys.readouterr().err and fake.calls == []
    assert restore_backup.main(["--file", str(dump), "--target-dsn", LOCAL, "--force-production"]) == 0
    monkeypatch.setattr(restore_backup, "target_table_count", lambda dsn: 3)
    assert restore_backup.main(["--file", str(dump), "--target-dsn", LOCAL, "--force-production"]) == 1
    assert "already has 3 table" in capsys.readouterr().err


def test_restore_error_never_shows_the_dsn(monkeypatch, fake, tmp_path, capsys):
    dump = tmp_path / "d.dump"
    dump.write_bytes(b"x")
    fake.fail = "pg_restore"
    assert restore_backup.main(["--file", str(dump), "--target-dsn", LOCAL]) == 1
    err = capsys.readouterr().err
    assert "pg_restore failed" in err and "pw@" not in err and LOCAL not in err


def test_restore_dry_run_touches_nothing(fake, tmp_path, capsys):
    dump = tmp_path / "d.dump"
    dump.write_bytes(b"x")
    assert restore_backup.main(["--file", str(dump), "--target-dsn", LOCAL, "--stub-auth", "--dry-run"]) == 0
    assert fake.calls == [] and fake.sql == []
    assert "pg_restore" in capsys.readouterr().out


def test_production_detection_by_host(monkeypatch, tmp_path):
    monkeypatch.setenv("JOBBOT_PG_DSN", "postgresql://a:b@aws-0-eu.pooler.example.net:5432/postgres")
    for k in ("JOBBOT_PG_ADMIN_DSN", "JOBBOT_SCRAPER_PG_DSN", "JOBBOT_BACKUP_PG_DSN"):
        monkeypatch.delenv(k, raising=False)
    env = tmp_path / ".env"
    assert restore_backup.looks_like_production("postgresql://x:y@aws-0-eu.pooler.example.net:5432/other", env)
    assert restore_backup.looks_like_production("postgresql://x:y@db.abc.supabase.co:5432/postgres", env)
    assert restore_backup.looks_like_production(LOCAL, env) is None


# ── workflow ────────────────────────────────────────────────────────────────────────────────────────────────────

def test_workflow_shape():
    assert "cron: '15 7 * * *'" in WORKFLOW and "workflow_dispatch" in WORKFLOW
    assert "group: jobbot-backup" in WORKFLOW
    assert "--exclude-table-data=public.pending_jobs" in WORKFLOW
    for flag in ("--format=custom", "--no-owner", "--no-privileges", "--enable-row-security", "-n public",
                 "-n jobbot_private"):
        assert flag in WORKFLOW
    assert "retention-days: 14" in WORKFLOW and "image: postgres:17" in WORKFLOW
    assert "postgresql-client-17" in WORKFLOW
    for secret in ("secrets.JOBBOT_BACKUP_PG_DSN", "secrets.BACKUP_AGE_RECIPIENT"):
        assert secret in WORKFLOW


def test_workflow_encrypts_before_upload_and_deletes_the_plain_dump():
    i_dump, i_check = WORKFLOW.index("pg_dump "), WORKFLOW.index("scripts.backup_check")
    i_age, i_rm = WORKFLOW.index("age -r"), WORKFLOW.index('rm -f "$WORK/jobbot.dump"')
    i_up = WORKFLOW.index("upload-artifact")
    assert i_dump < i_check < i_age < i_rm < i_up
    upload = WORKFLOW[i_up:]
    assert ".dump.age" in upload and "jobbot.dump\n" not in upload.split("retention-days")[0]


def test_workflow_never_echoes_secrets_or_traces():
    assert "set -x" not in WORKFLOW
    for line in WORKFLOW.splitlines():
        if re.match(r"\s*(echo|printf)\b", line):
            assert not re.search(r"\$\{?(JOBBOT_BACKUP_PG_DSN|BACKUP_AGE_RECIPIENT|RESTORE_CHECK_DSN)", line)
            assert "secrets." not in line
    assert "env | " not in WORKFLOW and "printenv" not in WORKFLOW
