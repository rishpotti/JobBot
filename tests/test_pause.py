from datetime import datetime, timedelta, timezone

from scripts import pause

NOW = datetime(2026, 12, 10, 9, 0, tzinfo=timezone(timedelta(hours=-5)))


def test_not_paused_without_file(tmp_path):
    assert pause.state(tmp_path / "PAUSE", NOW) == (False, None)


def test_pause_until_off(tmp_path):
    f = tmp_path / "w" / "PAUSE"
    assert pause.pause_on(None, f, NOW) is None
    assert pause.state(f, NOW + timedelta(days=30)) == (True, None)
    assert "until 'pause off'" in pause.describe(f, NOW)
    pause.pause_off(f)
    assert pause.state(f, NOW) == (False, None)


def test_pause_hours_expires_and_removes_file(tmp_path):
    f = tmp_path / "PAUSE"
    until = pause.pause_on(3, f, NOW)
    assert until == NOW + timedelta(hours=3)
    assert pause.state(f, NOW + timedelta(hours=2)) == (True, until)
    assert pause.state(f, NOW + timedelta(hours=3)) == (False, None)
    assert not f.exists()


def test_bad_hours_rejected(tmp_path):
    import pytest
    with pytest.raises(ValueError):
        pause.pause_on(0, tmp_path / "PAUSE", NOW)


def test_unreadable_content_stays_paused(tmp_path):
    f = tmp_path / "PAUSE"
    f.write_text("garbage", encoding="utf-8")
    assert pause.state(f, NOW) == (True, None)


def test_check_exit_code(tmp_path, monkeypatch):
    f = tmp_path / "PAUSE"
    monkeypatch.setattr(pause, "PAUSE_FILE", f)
    assert pause.main(["check"]) == 0
    f.write_text("", encoding="utf-8")
    assert pause.main(["check"]) == pause.PAUSED_EXIT
    assert pause.main(["off"]) == 0 and not f.exists()
    assert pause.main(["on", "--dry-run"]) == 0 and not f.exists()
