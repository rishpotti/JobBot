import pytest
from pgutil import pg_db, pg_template  # noqa: F401 - fixtures for the tests marked pg


@pytest.fixture(autouse=True)
def _no_apply_session(monkeypatch):
    """Tests use the shared work/apply/current.json and claim.json unless a test sets a session id itself
    (running pytest from inside an apply session must not change the paths)."""
    monkeypatch.delenv("JOBBOT_APPLY_SESSION", raising=False)


@pytest.fixture(autouse=True)
def _no_real_env_file(monkeypatch):
    """config.load_env() never reads the checkout's real .env in tests: on the main checkout it would put the ntfy
    topic, the app URL and the web-push key into os.environ for every later test (python-dotenv writes os.environ
    directly, so monkeypatch cannot undo it) and a test could push to the phone. Tests that point config.ROOT at a
    tmp dir still get their own .env loaded."""
    from jobbot import config

    real_root, real_load = config.ROOT, config.load_env

    def guarded() -> None:
        if config.ROOT != real_root:
            real_load()

    monkeypatch.setattr(config, "load_env", guarded)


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
