"""connect_retrying: scheduled jobs ride out a short database blip; only connection failures are retried."""

import psycopg
import pytest

from jobbot.store import pg


class FakeConnect:
    def __init__(self, failures: int, exc=None):
        self.failures, self.calls, self.exc = failures, 0, exc

    def __call__(self, dsn, **kwargs):
        self.calls += 1
        if self.calls <= self.failures:
            raise self.exc or psycopg.OperationalError(f"connection to {dsn} failed: timeout")
        return ("conn", kwargs)


@pytest.fixture
def slept(monkeypatch):
    waits: list[float] = []
    monkeypatch.setattr(pg, "_sleep", waits.append)
    return waits


def test_a_blip_is_ridden_out(monkeypatch, slept, capsys):
    fake = FakeConnect(failures=2)
    monkeypatch.setattr(psycopg, "connect", fake)
    conn = pg.connect_retrying("postgresql://u:secret@h/db", waits=(10, 30), connect_timeout=5)
    assert conn == ("conn", {"connect_timeout": 5})
    assert fake.calls == 3 and slept == [10, 30]
    err = capsys.readouterr().err
    assert "retry in 10s" in err and "secret" not in err  # the DSN never reaches the log


def test_the_last_failure_is_raised(monkeypatch, slept):
    fake = FakeConnect(failures=5)
    monkeypatch.setattr(psycopg, "connect", fake)
    with pytest.raises(psycopg.OperationalError):
        pg.connect_retrying("postgresql://h/db", waits=(1, 2))
    assert fake.calls == 3 and slept == [1, 2]


def test_other_errors_are_not_retried(monkeypatch, slept):
    fake = FakeConnect(failures=1, exc=psycopg.ProgrammingError("bad option"))
    monkeypatch.setattr(psycopg, "connect", fake)
    with pytest.raises(psycopg.ProgrammingError):
        pg.connect_retrying("postgresql://h/db", waits=(1, 2))
    assert fake.calls == 1 and slept == []


def test_default_waits_come_from_the_module(monkeypatch, slept):
    monkeypatch.setattr(pg, "CONNECT_WAITS", (7,))
    monkeypatch.setattr(psycopg, "connect", FakeConnect(failures=1))
    pg.connect_retrying("postgresql://h/db")
    assert slept == [7]


def test_the_agent_turns_connect_retries_off():
    from pathlib import Path

    text = (Path(__file__).resolve().parent.parent / "scripts" / "agent.py").read_text(encoding="utf-8")
    assert "pg.CONNECT_WAITS = ()" in text
