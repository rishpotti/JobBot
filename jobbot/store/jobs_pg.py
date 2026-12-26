"""The Sheet's Jobs and Archive tabs served from Postgres behind the gspread worksheet interface (phase 2).

`jobqueue.py`, the scraper sinks and every script keep working unchanged: `open_sheet()` returns a `HybridSheet` when
JOBBOT_STORE_JOBS=pg. Its Jobs and Archive worksheets are `PgWorksheet`s, which implement exactly the gspread subset the
code uses (cell for cell: the Sheet's string layout, jobbot/store/jobs_schema.py); every other tab stays in the real
Google Sheet.

Reads go through a `SyncCache` (one per process per DSN): a snapshot of the user's rows that is refreshed with a delta
(rows changed since a high-water mark of the server's `updated_at`), so nothing re-downloads whole tabs. Rows are never
deleted: the Archive tab is `user_jobs.archived_at is not null`.
"""

from __future__ import annotations

import hashlib
import math
import os
import pickle
import re
import tempfile
import threading
from datetime import UTC, datetime, timedelta
from pathlib import Path

from jobbot.sinks.sheet import JOBS_COLUMNS
from jobbot.store import pg
from jobbot.store.jobs_schema import JOBS_TABS, POSTING_COLUMNS, USER_COLUMNS

HEADER = tuple(JOBS_COLUMNS)
WIDTH = len(HEADER)
_POSTING = frozenset(POSTING_COLUMNS)
OVERLAP = timedelta(minutes=5)  # re-checked on every delta (keys only); later commits are caught by the sweep
FULL_RELOAD = timedelta(hours=24)
CACHE_ENV = "JOBBOT_PG_CACHE_DIR"
_ROOT = Path(__file__).resolve().parent.parent.parent
INSERT_BATCH = 200
_CELL = re.compile(r"([A-Za-z]+)(\d+)")


def _utcnow() -> datetime:
    return datetime.now(UTC)


def _text(value) -> str:
    """The string a cell holds: what the Sheet shows for a RAW write (None = empty, whole floats without '.0')."""
    if value is None:
        return ""
    if isinstance(value, bool):
        return "TRUE" if value else "FALSE"
    if isinstance(value, float):
        if math.isnan(value):
            return ""
        return str(int(value)) if value.is_integer() else str(value)
    return str(value)


def _col_number(letters: str) -> int:
    n = 0
    for ch in letters.upper():
        n = n * 26 + ord(ch) - 64
    return n


def _select_expr(name: str, tab: str | None = None) -> str:
    """SQL for one Sheet column; `tab` None = decide per row (archived rows never ship their description)."""
    if name == "description":
        if tab == "Archive":
            return "''"
        if tab == "Jobs":
            return "p.description"
        return "case when u.archived_at is not null then '' else p.description end"
    return f"p.{name}" if name in _POSTING else f"u.{name}"


def _tab_clause_where(tab: str) -> str:
    return "u.archived_at is null" if tab == "Jobs" else "u.archived_at is not null"


def _tab_clause(tab: str) -> str:
    if tab == "Jobs":
        return "u.archived_at is null order by u.seq"
    return "u.archived_at is not null order by u.archived_at, u.seq"


_ROW_COLUMNS = ", ".join(f"{_select_expr(c)} as {c}" for c in HEADER)
_STAMP = "(extract(epoch from greatest(p.updated_at, u.updated_at)) * 1000000)::bigint"
_FROM = "from public.user_jobs u join public.postings p on p.id = u.posting_id"
_ROW_SELECT = (f"select p.id as pid, u.seq as seq, u.archived_at as archived_at, u.version as version, "
               f"{_STAMP} as stamp, greatest(p.updated_at, u.updated_at) as changed, {_ROW_COLUMNS} {_FROM}")
_KEYS_SELECT = f"select p.id as pid, u.version as version, {_STAMP} as stamp {_FROM}"  # no descriptions
_AGG_SELECT = (f"select count(*)::numeric as pid, coalesce(sum(u.version), 0)::numeric as version, "
               f"coalesce(sum({_STAMP}), 0)::numeric as stamp {_FROM}")
FORMAT = 2


def _transaction(fn):
    """Runs fn(cursor) in one transaction on the process's connection; commits on return, rolls back on any error."""
    import psycopg

    dsn = pg._dsn()
    with pg._lock:
        conn = pg._conn(dsn)
        try:
            with conn.transaction(), conn.cursor() as cur:
                return fn(cur)
        except (psycopg.OperationalError, psycopg.InterfaceError):
            if conn.closed or conn.broken:
                pg._drop(dsn)
            raise


def _insert_many(cur, prefix: str, template: str, rows: list[tuple], returning: str = "") -> list[tuple]:
    out: list[tuple] = []
    for i in range(0, len(rows), INSERT_BATCH):
        chunk = rows[i : i + INSERT_BATCH]
        cur.execute(f"{prefix} values {', '.join([template] * len(chunk))} {returning}",
                    tuple(v for r in chunk for v in r))
        if returning:
            out += cur.fetchall()
    return out


class SyncCache:
    """Snapshot of every row of the user's Jobs and Archive tabs: posting id -> [seq, archived_at, 47 values]."""

    def __init__(self, dsn: str):
        self.dsn = dsn
        self.lock = threading.RLock()
        self.rows: dict[int, list] = {}  # posting id -> [seq, archived_at, 47 values, version, stamp]
        self.high_water: datetime | None = None
        self.full_at: datetime | None = None
        self._loaded = False
        self._identity: str | None = None

    # ── disk cache ───────────────────────────────────────────────────────────
    def identity(self) -> str:
        """Who and what this cache is of: the owner the role is linked to plus the database's identity (cluster id and
        database oid), so a relinked owner or a restored/recreated database never reads another's snapshot."""
        if self._identity is None:
            owner = pg._run("select jobbot_private.current_user_id()::text as o")[0]["o"]
            try:
                sysid = pg._run("select system_identifier::text as i from pg_control_system()")[0]["i"]
            except Exception:  # noqa: BLE001 - not readable by this role: the database oid still tells databases apart
                sysid = ""
            oid = pg._run("select oid::text as o from pg_database where datname = current_database()")[0]["o"]
            self._identity = f"{owner}/{sysid}/{oid}"
        return self._identity

    def _path(self) -> Path | None:
        raw = os.environ.get(CACHE_ENV)
        if raw is not None and not raw.strip():
            return None
        from psycopg.conninfo import conninfo_to_dict

        info = conninfo_to_dict(self.dsn)
        ident = f"{info.get('host', '')}:{info.get('port', '')}/{info.get('dbname', '')}/{info.get('user', '')}"
        digest = hashlib.sha256(f"{ident}/{self.identity()}".encode()).hexdigest()[:12]
        return (Path(raw) if raw else _ROOT / "work" / ".pgcache") / f"jobs-{digest}.pkl"

    def _load_disk(self) -> bool:
        path = self._path()
        if path is None or not path.exists():
            return False
        try:
            data = pickle.loads(path.read_bytes())  # noqa: S301 - our own cache file
            if data["header"] != HEADER or data["format"] != FORMAT or data["identity"] != self.identity():
                return False
            self.rows, self.high_water, self.full_at = data["rows"], data["high_water"], data["full_at"]
        except Exception:  # noqa: BLE001 - a corrupt or foreign cache is just ignored
            self.rows, self.high_water, self.full_at = {}, None, None
            return False
        return True

    def _save_disk(self) -> None:
        path = self._path()
        if path is None:
            return
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            fd, tmp = tempfile.mkstemp(dir=path.parent, suffix=".tmp")
            with os.fdopen(fd, "wb") as f:
                pickle.dump({"header": HEADER, "format": FORMAT, "identity": self.identity(), "rows": self.rows,
                             "high_water": self.high_water, "full_at": self.full_at}, f,
                            protocol=pickle.HIGHEST_PROTOCOL)
            os.replace(tmp, path)
        except OSError:
            pass  # the cache is an optimisation

    # ── loading ──────────────────────────────────────────────────────────────
    def _merge(self, fetched: list[dict]) -> bool:
        changed = False
        for r in fetched:
            rec = [r["seq"], r["archived_at"], [r[c] for c in HEADER], r["version"], r["stamp"]]
            if self.rows.get(r["pid"]) != rec:
                self.rows[r["pid"]] = rec
                changed = True
            if self.high_water is None or r["changed"] > self.high_water:
                self.high_water = r["changed"]
        return changed

    def _full(self) -> None:
        self.rows, self.high_water = {}, None
        self._merge(pg._run(_ROW_SELECT))
        self.full_at = _utcnow()
        self._loaded = True
        self._save_disk()

    def _stale(self) -> bool:
        return self.full_at is None or _utcnow() - self.full_at > FULL_RELOAD

    def _differs(self, k: dict) -> bool:
        rec = self.rows.get(k["pid"])
        return rec is None or rec[3] != k["version"] or rec[4] != k["stamp"]

    def _fetch(self, pids: list[int]) -> bool:
        changed = False
        for i in range(0, len(pids), 500):
            changed |= self._merge(pg._run(f"{_ROW_SELECT} where p.id = any(%s)", (pids[i : i + 500],)))
        return changed

    def _delta(self) -> bool:
        """Rows changed since the high-water mark (minus the overlap), compared by version/stamp so only real
        changes are downloaded; then a consistency check of the whole snapshot (count, versions, stamps: one
        aggregate, no descriptions) that sweeps the keys and re-fetches the rows that differ when a transaction
        committed later than the overlap after its trigger stamped the row."""
        if self.high_water is None:  # an empty snapshot: anything at all is new
            return self._merge(pg._run(_ROW_SELECT))
        since = self.high_water - OVERLAP
        # one round trip: the aggregate of the whole snapshot first, then the keys of the rows in the window
        rows = pg._run(f"select 0 as kind, a.* from ({_AGG_SELECT}) a union all select 1, p.id::numeric, "
                       f"u.version::numeric, {_STAMP}::numeric {_FROM} where u.updated_at > %s or p.updated_at > %s "
                       "order by 1", (since, since))
        agg = {k: int(v) for k, v in rows[0].items() if k != "kind"}
        keys = [{"pid": int(r["pid"]), "version": int(r["version"]), "stamp": int(r["stamp"])} for r in rows[1:]]
        changed = self._fetch([k["pid"] for k in keys if self._differs(k)])
        have = (len(self.rows), sum(r[3] for r in self.rows.values()), sum(r[4] for r in self.rows.values()))
        if (agg["pid"], agg["version"], agg["stamp"]) != have:
            sweep = pg._run(_KEYS_SELECT)
            changed |= self._fetch([k["pid"] for k in sweep if self._differs(k)])
            gone = set(self.rows) - {k["pid"] for k in sweep}
            for pid in gone:
                del self.rows[pid]
            changed |= bool(gone)
        return changed

    def refresh(self) -> None:
        """Brings the snapshot up to date: a full load the first time (or past 24 h), else a delta."""
        with self.lock:
            if not self._loaded:
                self._loaded = self._load_disk()
            if not self._loaded or self._stale():
                self._full()
                return
            if self._delta():
                self._save_disk()

    def refresh_if_loaded(self) -> None:
        """After a write: a delta when a snapshot is already loaded, else nothing (a write must never trigger the
        full download of every description; the next read loads what it needs)."""
        with self.lock:
            if self._loaded and not self._stale() and self._delta():
                self._save_disk()

    def view(self, tab: str) -> list[tuple[int, list[str]]]:
        """(posting id, row values) of a tab in tab order, after a delta refresh."""
        self.refresh()
        with self.lock:
            if tab == "Jobs":
                picked = sorted((r[0], pid, r[2]) for pid, r in self.rows.items() if r[1] is None)
            else:
                picked = sorted(((r[1], r[0]), pid, r[2]) for pid, r in self.rows.items() if r[1] is not None)
            return [(pid, list(vals)) for _, pid, vals in picked]

    def patch(self, cells: dict[int, dict[str, str]], keys: dict[int, tuple[int, int]] | None = None) -> None:
        """Own writes show up in the snapshot at once. keys (posting id -> (version, stamp) after the write) lets
        the next delta see the row as unchanged instead of downloading it again."""
        with self.lock:
            for pid, changes in cells.items():
                rec = self.rows.get(pid)
                if rec is None:
                    continue
                vals = list(rec[2])
                for name, value in changes.items():
                    if name == "description" and rec[1] is not None:
                        continue  # archived rows never hold their description here
                    vals[HEADER.index(name)] = value
                version, stamp = (keys or {}).get(pid, (rec[3], rec[4]))
                self.rows[pid] = [rec[0], rec[1], vals, version, stamp]


_syncs: dict[str, SyncCache] = {}
_syncs_lock = threading.Lock()


def get_sync() -> SyncCache:
    """The process's SyncCache for the current JOBBOT_PG_DSN."""
    dsn = pg._dsn()
    with _syncs_lock:
        if dsn not in _syncs:
            _syncs[dsn] = SyncCache(dsn)
        return _syncs[dsn]


def reset_caches() -> None:
    """Forgets every in-memory snapshot (tests; the disk cache is left alone)."""
    with _syncs_lock:
        _syncs.clear()


class PgWorksheet:
    """One of the Jobs / Archive tabs with the gspread worksheet methods the code uses."""

    col_count = WIDTH

    def __init__(self, tab: str, sync: SyncCache | None = None):
        if tab not in JOBS_TABS:
            raise ValueError(f"{tab!r} is not a Postgres-backed tab ({', '.join(JOBS_TABS)})")
        self.title = tab
        self.sync = sync or get_sync()
        self._local = threading.local()  # per thread: the row map of that thread's latest read

    @property
    def _map(self) -> list[int] | None:
        """Posting id of sheet row n at index n - 2, from this thread's latest read."""
        return getattr(self._local, "map", None)

    def _set_map(self, ids: list[int]) -> None:
        self._local.map = ids

    # ── reads ────────────────────────────────────────────────────────────────
    def _grid(self) -> list[list[str]]:
        view = self.sync.view(self.title)
        self._set_map([pid for pid, _ in view])
        return [vals for _, vals in view]

    def get_all_values(self) -> list[list[str]]:
        return [list(HEADER), *self._grid()]

    def get_all_records(self, **kw) -> list[dict[str, str]]:
        return [dict(zip(HEADER, vals, strict=True)) for vals in self._grid()]

    def row_values(self, n: int) -> list[str]:
        if n == 1:
            return list(HEADER)
        grid = self._grid()
        return grid[n - 2] if 2 <= n <= len(grid) + 1 else []

    def _query(self, names: list[str]) -> tuple[list[int], list[tuple]]:
        for name in names:
            if name not in HEADER:
                raise ValueError(f"unknown column {name!r}")
        cols = ", ".join(_select_expr(c, self.title) for c in names)
        rows = pg._run(f"select p.id as pid, array[{cols}]::text[] as v from public.user_jobs u "
                       f"join public.postings p on p.id = u.posting_id where {_tab_clause(self.title)}")
        ids = [r["pid"] for r in rows]
        self._set_map(ids)
        return ids, [tuple(r["v"]) for r in rows]

    def col_values(self, col: int) -> list[str]:
        if not 1 <= col <= WIDTH:
            raise ValueError(f"column {col} is outside 1..{WIDTH}")
        _, rows = self._query([HEADER[col - 1]])
        return [HEADER[col - 1], *(r[0] for r in rows)]

    def columns(self, names: list[str]) -> list[list[str]]:
        """Just these columns for every row, in tab order, from a single query (no whole-tab download)."""
        return [list(r) for r in self._query(list(names))[1]]

    def records_since(self, since_iso: str) -> list[dict[str, str]]:
        """Records of the rows whose scraped_at >= since_iso (ISO strings compare lexically, hence collate "C"), by a
        filtered query: only those rows' cells are downloaded, never the whole tab."""
        if self.title == "Jobs":
            cols = ", ".join(f"{_select_expr(c, 'Jobs')} as {c}" for c in HEADER)
        else:
            cols = ", ".join(f"{_select_expr(c, 'Archive')} as {c}" for c in HEADER)
        order = "u.seq" if self.title == "Jobs" else "u.archived_at, u.seq"
        rows = pg._run(f"select {cols} {_FROM} where {_tab_clause_where(self.title)} "
                       f'and p.scraped_at collate "C" >= %s order by {order}', (since_iso,))
        return [{c: r[c] for c in HEADER} for r in rows]

    # ── writes ───────────────────────────────────────────────────────────────
    def batch_update(self, updates: list[dict], value_input_option=None) -> None:
        cells: list[tuple[int, str, str]] = []
        for u in updates:
            m = _CELL.fullmatch(str(u.get("range", "")).strip())
            values = u.get("values")
            if m is None or not (isinstance(values, list) and len(values) == 1 and len(values[0]) == 1):
                raise ValueError(f"only single-cell updates are supported, got {u.get('range')!r}")
            col, row = _col_number(m.group(1)), int(m.group(2))
            if row < 2:
                raise ValueError(f"row {row} is the header")
            if not 1 <= col <= WIDTH:
                raise ValueError(f"column {m.group(1)} is not a column of the {self.title} tab")
            if col == 1:
                raise ValueError("the job_key column is never written")
            cells.append((row, HEADER[col - 1], _text(values[0][0])))
        if not cells:
            return
        if self._map is None:
            self.col_values(1)
        ids = self._map or []
        by_post: dict[int, dict[str, str]] = {}
        for row, name, value in cells:
            if row - 2 >= len(ids):
                raise ValueError(f"row {row} is beyond the {self.title} tab ({len(ids) + 1} rows read)")
            by_post.setdefault(ids[row - 2], {})[name] = value

        def work(cur) -> dict[int, tuple[int, int]]:
            for pid, changes in by_post.items():
                for table, key, group in (("postings", "id", [c for c in changes if c in _POSTING]),
                                          ("user_jobs", "posting_id", [c for c in changes if c not in _POSTING])):
                    if not group:
                        continue
                    sets = ", ".join(f"{c} = %s" for c in group)
                    cur.execute(f"update public.{table} set {sets} where {key} = %s",
                                (*(changes[c] for c in group), pid))
                    if cur.rowcount != 1:
                        raise RuntimeError(f"{self.title} row for posting {pid} is gone or not writable "
                                           f"({table}: {cur.rowcount} rows); nothing written")
            cur.execute(f"select p.id, u.version, {_STAMP} {_FROM} where p.id = any(%s)", (list(by_post),))
            return {int(i): (int(v), int(st)) for i, v, st in cur.fetchall()}

        keys = _transaction(work)
        self.sync.patch(by_post, keys)

    def _pad(self, row) -> list[str]:
        vals = [_text(v) for v in row]
        if len(vals) > WIDTH:
            if any(vals[WIDTH:]):
                raise ValueError(f"row has {len(vals)} cells; the tab has {WIDTH} columns")
            vals = vals[:WIDTH]
        return vals + [""] * (WIDTH - len(vals))

    def append_rows(self, rows: list, value_input_option=None, table_range=None) -> None:
        prepared = [self._pad(r) for r in rows]
        if not prepared:
            return
        keys = [r[0].strip() for r in prepared]
        if not all(keys):
            raise ValueError("every appended row needs a job_key")
        if len(set(keys)) != len(keys):
            raise ValueError("the same job_key appears twice in one append")
        archive = self.title == "Archive"
        post_cols = list(POSTING_COLUMNS)
        post_index = [HEADER.index(c) for c in post_cols]
        user_index = [HEADER.index(c) for c in USER_COLUMNS]

        def work(cur) -> None:
            cur.execute("select id, job_key from public.postings where job_key = any(%s)", (keys,))
            ids = {k: i for i, k in cur.fetchall()}
            new_posts = [tuple(r[i] for i in post_index) for r in prepared if r[0].strip() not in ids]
            marks = "(" + ", ".join(["%s"] * len(post_cols)) + ")"
            for pid, key in _insert_many(cur, f"insert into public.postings ({', '.join(post_cols)})", marks,
                                         new_posts, "returning id, job_key"):
                ids[key] = pid
            cur.execute("select posting_id, archived_at is not null from public.user_jobs where posting_id = any(%s)",
                        ([ids[k] for k in keys],))
            have = dict(cur.fetchall())
            if have and not archive:
                dup = [k for k in keys if ids[k] in have]
                raise ValueError(f"the user already has a Jobs row for {dup[:5]}; nothing written")
            if archive:
                moving = [p for p, archived in have.items() if not archived]
                sets = ", ".join(f"{c} = %s" for c in USER_COLUMNS)
                for r in prepared:  # the archived row carries the appended row's values, like an appended Sheet row
                    if ids[r[0].strip()] in moving:
                        cur.execute(f"update public.user_jobs set archived_at = now(), {sets} where posting_id = %s",
                                    (*(r[i] for i in user_index), ids[r[0].strip()]))
            fresh = [r for r in prepared if ids[r[0].strip()] not in have]
            cols = ", ".join(USER_COLUMNS)
            if archive:
                _insert_many(cur, f"insert into public.user_jobs (posting_id, archived_at, {cols})",
                             "(%s, now(), " + ", ".join(["%s"] * len(user_index)) + ")",
                             [(ids[r[0].strip()], *(r[i] for i in user_index)) for r in fresh])
            else:
                _insert_many(cur, f"insert into public.user_jobs (posting_id, {cols})",
                             "(%s, " + ", ".join(["%s"] * len(user_index)) + ")",
                             [(ids[r[0].strip()], *(r[i] for i in user_index)) for r in fresh])

        _transaction(work)
        self.sync.refresh_if_loaded()

    def append_row(self, row: list, **kw) -> None:
        self.append_rows([row])

    def delete_rows(self, start: int, end: int | None = None) -> None:
        if self.title != "Jobs":
            raise RuntimeError("Archive rows are never deleted")
        end = end or start
        ids = self._map
        if ids is None or start < 2 or end < start or end - 2 >= len(ids):
            raise ValueError(f"rows {start}..{end} are not rows of the {self.title} tab as last read")
        span = ids[start - 2 : end - 1]
        active = pg._run("select posting_id from public.user_jobs where posting_id = any(%s) and archived_at is null",
                         (span,))
        if active:
            raise RuntimeError(f"{len(active)} of rows {start}..{end} are still active in Jobs: Postgres rows are "
                               "archived (append to Archive first), never deleted; nothing changed")
        del ids[start - 2 : end - 1]  # the rows left the Jobs view: later row numbers shift down, like a Sheet

    def update(self, values=None, range_name=None, **kw) -> None:
        m = _CELL.match(str(range_name or ""))
        if m and int(m.group(2)) == 1 and values and all(isinstance(v, str) and v in HEADER for v in values[0]):
            return
        raise NotImplementedError(f"{self.title} (Postgres) supports only a header write of existing columns")

    def add_cols(self, n: int = 1) -> None:
        return None

    def freeze(self, **kw) -> None:
        return None


class HybridSheet:
    """The spreadsheet with its Jobs and Archive tabs in Postgres and every other tab in the real Google Sheet."""

    def __init__(self, open_real, sync: SyncCache | None = None):
        self._open_real = open_real
        self._real = None
        self._sync = sync
        self._pg: dict[str, PgWorksheet] = {}
        self._lock = threading.Lock()

    @property
    def real(self):
        with self._lock:
            if self._real is None:
                self._real = self._open_real()
            return self._real

    def _pgws(self, tab: str) -> PgWorksheet:
        with self._lock:
            if tab not in self._pg:
                self._pg[tab] = PgWorksheet(tab, self._sync)
            return self._pg[tab]

    def worksheets(self) -> list:
        out = [self._pgws(ws.title) if ws.title in JOBS_TABS else ws for ws in self.real.worksheets()]
        have = {ws.title for ws in out}
        return out + [self._pgws(t) for t in JOBS_TABS if t not in have]

    def add_worksheet(self, title: str, *args, **kw):
        if title in JOBS_TABS:
            return self._pgws(title)
        return self.real.add_worksheet(title, *args, **kw)

    def values_batch_get(self, ranges: list[str], **kw) -> dict:
        titles = [str(r).split("!")[0].strip().strip("'") for r in ranges]
        others = [r for r, t in zip(ranges, titles, strict=True) if t not in JOBS_TABS]
        real = iter(self.real.values_batch_get(others, **kw).get("valueRanges", [])) if others else iter(())
        return {"valueRanges": [{"values": self._pgws(t).get_all_values()} if t in JOBS_TABS else next(real)
                                for t in titles]}

    def __getattr__(self, name: str):
        if name.startswith("_"):
            raise AttributeError(name)
        return getattr(self.real, name)
