"""scripts.sync_settings: the section thresholds land in user_settings.targets, idempotently."""

from __future__ import annotations

import json

import psycopg
import pytest
from pgutil import add_auth_user, agent_dsn

from jobbot import jobqueue
from jobbot.store import jobs_pg, pg
from scripts import sync_settings

TARGETS = {**jobqueue.DEFAULTS, "top_fit_min": 8, "min_fit_ready": 6.5, "min_fit_tailor": 8, "pay_floor_usd": 1}


def test_subset_takes_only_the_web_keys():
    assert sync_settings.subset(TARGETS) == {"top_fit_min": 8, "min_fit_ready": 6.5, "min_fit_tailor": 8}
    assert sync_settings.subset({**TARGETS, "timezone": "Europe/Paris"})["timezone"] == "Europe/Paris"


def test_bad_value_is_refused():
    with pytest.raises(ValueError, match="top_fit_min"):
        sync_settings.sync({**TARGETS, "top_fit_min": "high"}, dry_run=True)


@pytest.mark.pg
def test_sync_upserts_merges_and_dry_run_writes_nothing(pg_db, monkeypatch, capsys):
    owner = add_auth_user(pg_db, "owner@example.com")
    monkeypatch.setenv("JOBBOT_PG_DSN", agent_dsn(pg_db, owner))
    monkeypatch.setattr(jobqueue, "get_targets", lambda: TARGETS)
    jobs_pg.reset_caches()

    def stored():
        with psycopg.connect(pg_db, autocommit=True) as conn:
            row = conn.execute("select targets from public.user_settings").fetchone()
        return row[0] if row else None

    try:
        assert sync_settings.main(["--dry-run"]) == 0 and stored() is None
        assert sync_settings.main([]) == 0 and stored() == {"top_fit_min": 8, "min_fit_ready": 6.5, "min_fit_tailor": 8}
        with psycopg.connect(pg_db, autocommit=True) as conn:
            conn.execute("update public.user_settings set targets = targets || %s::jsonb",
                         (json.dumps({"other": 1, "top_fit_min": 3}),))
        assert sync_settings.main([]) == 0
        assert stored() == {"top_fit_min": 8, "min_fit_ready": 6.5, "min_fit_tailor": 8, "other": 1}
        assert "synced" in capsys.readouterr().out
    finally:
        pg.close_all()
