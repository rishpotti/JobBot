"""Posted dates are computed in config.LOCAL_TZ, not UTC."""

from __future__ import annotations

from datetime import UTC, datetime

from jobbot.sources import common, greenhouse, lever, speedyapply, workday

# 01:37 UTC on Dec 10 is 20:37 on Dec 9 in New York.
NOW = datetime(2026, 12, 10, 1, 37, tzinfo=UTC)
EPOCH = int(NOW.timestamp())


class _FrozenDatetime(datetime):
    @classmethod
    def now(cls, tz=None):
        return NOW.astimezone(tz) if tz else NOW.replace(tzinfo=None)


def test_to_local_date_forms():
    assert common.to_local_date(EPOCH) == "2026-12-09"
    assert common.to_local_date(EPOCH * 1000) == "2026-12-09"
    assert common.to_local_date(str(EPOCH * 1000)) == "2026-12-09"
    assert common.to_local_date("2026-12-10T01:37:00Z") == "2026-12-09"
    assert common.to_local_date("2026-12-10T01:37:00.000+00:00") == "2026-12-09"
    assert common.to_local_date("2026-12-09T20:37:00-05:00") == "2026-12-09"
    assert common.to_local_date(NOW) == "2026-12-09"


def test_to_local_date_keeps_plain_dates_and_blanks():
    assert common.to_local_date("2026-12-10") == "2026-12-10"
    assert common.to_local_date("2026-12-10T01:37:00") == "2026-12-10"  # naive: untouched
    assert common.to_local_date(None) == ""
    assert common.to_local_date("garbage") == ""


def test_local_today():
    assert common.local_today(NOW).isoformat() == "2026-12-09"


def test_lever_and_greenhouse():
    assert lever._posted(EPOCH * 1000) == "2026-12-09"
    assert greenhouse._date(None, "2026-12-10T01:37:00+00:00") == "2026-12-09"


def test_relative_ages_use_local_today(monkeypatch):
    monkeypatch.setattr(common, "datetime", _FrozenDatetime)
    assert workday.parse_posted("Posted Today") == "2026-12-09"
    assert workday.parse_posted("Posted Yesterday") == "2026-12-08"
    assert speedyapply.parse_age("2d") == "2026-12-07"
