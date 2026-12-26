import pytest
from pgutil import pg_db, pg_template  # noqa: F401 - fixtures for the tests marked pg


@pytest.fixture(autouse=True)
def _no_apply_session(monkeypatch):
    """Tests use the shared work/apply/current.json and claim.json unless a test sets a session id itself
    (running pytest from inside an apply session must not change the paths)."""
    monkeypatch.delenv("JOBBOT_APPLY_SESSION", raising=False)


@pytest.fixture(autouse=True)
def _sheet_store_backend(monkeypatch):
    """Tests use the Sheet/file backends unless a test asks for another. Set (not deleted) so that a local .env
    loaded by config.load_env() (python-dotenv never overrides a variable that is already set) cannot point a test
    run at the real Postgres."""
    monkeypatch.setenv("JOBBOT_STORE", "sheet")
    for name in ("QUESTIONS", "RUNS", "ACCOUNTS", "EVENTS"):
        monkeypatch.setenv(f"JOBBOT_STORE_{name}", "")
    monkeypatch.setenv("JOBBOT_PG_DSN", "")
    monkeypatch.setenv("JOBBOT_PG_ADMIN_DSN", "")
    monkeypatch.setenv("JOBBOT_STORE_JOBS", "")  # phase 2: the Jobs/Archive backend (sheet unless a test says pg)
