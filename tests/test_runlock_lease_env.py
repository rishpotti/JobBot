"""R1-01: the lease CLI loads the env file before deciding whether a lease applies."""

from __future__ import annotations

from jobbot import config
from scripts import runlock


def test_lease_cli_reads_backend_from_env_file_only(monkeypatch, tmp_path, capsys):
    (tmp_path / ".env").write_text("JOBBOT_STORE_JOBS=pg\n", encoding="utf-8")
    monkeypatch.delenv("JOBBOT_STORE_JOBS", raising=False)
    monkeypatch.setattr(config, "ROOT", tmp_path)
    taken = []
    monkeypatch.setattr(runlock, "take_lease", lambda holder, minutes=0, **k: taken.append((holder, minutes)) or True)
    released = []
    monkeypatch.setattr(runlock, "release_lease", lambda holder, **k: released.append(holder))
    try:
        assert runlock.main(["lease-take", "--holder", "h1"]) == 0
        assert runlock.main(["lease-release", "--holder", "h1"]) == 0
    finally:
        monkeypatch.delenv("JOBBOT_STORE_JOBS", raising=False)   # load_dotenv set it in os.environ
    assert taken == [("h1", runlock.LEASE_MINUTES)] and released == ["h1"]
    assert "not needed" not in capsys.readouterr().out
    assert runlock.LEASE_MINUTES == 150  # longer than one rating chunk (P3C-R2-02)


def test_sheet_backend_needs_no_lease(monkeypatch, tmp_path, capsys):
    monkeypatch.setattr(config, "ROOT", tmp_path)
    monkeypatch.delenv("JOBBOT_STORE_JOBS", raising=False)
    assert runlock.main(["lease-take", "--holder", "h1"]) == 0
    assert "not needed" in capsys.readouterr().out
