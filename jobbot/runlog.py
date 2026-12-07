"""Per-run counters (sources, pipeline stages, filter drops) and the Runs-tab row."""

from __future__ import annotations

import time
from datetime import UTC, datetime

ERRORS_MAX_CHARS = 1000


class RunLog:
    def __init__(self, mode: str, slot: str):
        self.mode = mode
        self.slot = slot
        self._started = time.monotonic()
        self._started_at = datetime.now(UTC)
        self._sources: dict[str, int] = {}
        self._filters: list[tuple[str, int]] = []   # ordered: stages positive, drops negative
        self._errors: list[str] = []

    def source(self, name: str, n: int) -> None:
        self._sources[name] = self._sources.get(name, 0) + int(n)

    def stage(self, name: str, n: int) -> None:
        self._filters.append((name, int(n)))

    def drop(self, name: str, n: int) -> None:
        self._filters.append((name, -int(n)))

    def error(self, msg: str) -> None:
        self._errors.append(str(msg))
        print(f"   ERROR: {msg}", flush=True)

    @property
    def errors(self) -> list[str]:
        return list(self._errors)

    def _sources_str(self) -> str:
        return " ".join(f"{k}={v}" for k, v in self._sources.items())

    def _filters_str(self) -> str:
        return " ".join(f"{k}={v}" for k, v in self._filters)

    def duration_s(self) -> int:
        return int(time.monotonic() - self._started)

    def summary(self) -> str:
        lines = [f"Run summary (mode={self.mode} slot={self.slot})"]
        lines.append(f"  sources: {self._sources_str() or '-'}")
        lines.append(f"  filters: {self._filters_str() or '-'}")
        lines.append(f"  errors: {len(self._errors)}")
        lines.extend(f"    - {e}" for e in self._errors)
        lines.append(f"  duration: {self.duration_s()}s")
        return "\n".join(lines)

    def runs_row(self, rows_written: int) -> dict:
        return {
            "run_at": self._started_at.strftime("%Y-%m-%dT%H:%M:%SZ"),
            "mode": self.mode,
            "slot": self.slot,
            "sources": self._sources_str(),
            "filters": self._filters_str(),
            "rows_written": rows_written,
            "errors": "; ".join(self._errors)[:ERRORS_MAX_CHARS],
            "duration_s": self.duration_s(),
        }
