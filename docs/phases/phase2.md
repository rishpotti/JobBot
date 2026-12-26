# Phase 2 build spec: Jobs and Archive in Postgres

Parent plan: `docs/PLAN_HOSTED_APP.md` "Phase 2". Process: `docs/ENGINEERING_LOOP.md` (and lessons in
`docs/BUILD_NOTES.md`). Worktree `.claude/worktrees/phase2`, branch `phase2`. `CLAUDE.md` rules hold (never read
`.env`, no Anthropic API calls, pathlib, Python 3.11 type hints, ruff 120, every script `--dry-run`, tests offline).

## Approach (decided by the lead; differs from the plan's wording on purpose)

The plan said "port jobqueue.py operations to SQL". Instead, phase 2 serves the Sheet's **Jobs and Archive tabs from
Postgres behind the same gspread worksheet interface** the code already uses, so the 2k lines of `jobqueue.py`, every
`scripts/*` command and every skill keep working unchanged and cell-for-cell identical. Reasons: lowest risk, exact
parity, testable by running the same operations on a fake Sheet and on Postgres and comparing grids. Typed columns
and SQL functions for user-facing transitions move to phase 3, where the web app needs them.

Measured sizes (2026-12-26): Jobs 1,619 rows / 9.3 MB (8.2 MB descriptions), Archive 2,587 rows / 11.9 MB. Supabase
Free allows 5 GB egress a month, so **no code path may re-download whole tabs repeatedly**: reads go through a sync
cache that fetches only rows changed since the last read.

## Fixed interfaces (written by the lead; change only by asking)

- `jobbot/store/jobs_schema.py`: `JOBS_TABS`, `POSTING_COLUMNS` (22: job_key .. description, source_url),
  `USER_COLUMNS` (25: status .. hot_notified), `jobs_backend()` (`JOBBOT_STORE_JOBS` = sheet default | pg; ignores
  `JOBBOT_STORE`).
- `jobbot/sinks/sheet.py`: `open_sheet()` returns `jobbot.store.jobs_pg.HybridSheet(open_google_sheet)` when
  `jobs_backend() == "pg"`, else the Google Sheet; `open_google_sheet()` always opens the real Google Sheet.
- `supabase/migrations/20261227000100_jobs.sql`: `public.postings` (id, job_key unique, the 21 other posting columns
  as `text not null default ''`, created_at, updated_at) and `public.user_jobs` (user_id default
  `current_user_id()`, posting_id, `seq` identity = row order, `archived_at timestamptz` = in the Archive tab, the 25
  user columns as text, version, updated_at). A trigger sets `updated_at = clock_timestamp()` on every insert/update
  of either table (and bumps `user_jobs.version`). No role may delete rows from either table.
  Privileges: authenticated (aal2) reads postings and its own user_jobs (select/insert/update); `jobbot_agent` and
  `jobbot_scraper` select/insert/update postings (shared) and their linked owner's user_jobs; `jobbot_scraper` also
  select/insert on `runs` for its owner. jobbot_scraper has no access to questions, ats_accounts, job_events,
  answer_bank, outreach, commands, agents, user_settings. The agent's access is unchanged otherwise.
- Tab views: **Jobs** = the user's user_jobs rows with `archived_at is null`, ordered by `seq`; **Archive** = rows
  with `archived_at is not null`, ordered by `(archived_at, seq)`. Header row = `sinks.sheet.JOBS_COLUMNS` exactly.
  Cell values are the stored strings. In the Archive view the `description` cell is always "" (nothing reads Archive
  descriptions; this keeps the Archive download small); the database keeps them.
- Connection: `jobbot.store.pg` (`JOBBOT_PG_DSN`; the scraper in GitHub Actions sets it to the scraper DSN).
- Tests: `tests/conftest.py` pins `JOBBOT_STORE_JOBS=""`. `tests/pgutil.py` has `pg_db`, `add_auth_user`,
  `agent_dsn`, `scraper_dsn`, `as_user`. A shared test Postgres runs for this build: use
  `JOBBOT_TEST_PG_DSN=<given in your brief>` for every pytest run (no per-run pgserver start-up).

## Subprojects

Wave 1: B2, C2, A2 in parallel (none needs another's code to run its tests). Wave 2: D2 after B2 is merged.

### B2: Postgres-backed worksheets (core)

Files: `jobbot/store/jobs_pg.py` (new), `jobbot/sinks/sheet.py` (only `existing_title_keys` / `drop_known_roles` /
`existing_keys` read paths, see 4), `tests/test_jobs_pg.py`, `tests/test_jobs_parity.py`.

1. `PgWorksheet(tab, sync)` for `tab` in `JOBS_TABS`, implementing exactly the gspread subset the code uses:
   - `title`, `col_count` (= len(JOBS_COLUMNS)). No `spreadsheet` and no `id` attribute (so
     `jobqueue._delete_spans` falls back to `delete_rows`).
   - `get_all_values()` → `[header, *rows]`, every cell a str, every row full width.
   - `get_all_records(**kw)` → list of dicts header→str (kwargs such as `numericise_ignore` accepted, ignored).
   - `row_values(n)`: n = 1 header; else that row (full width); beyond the end `[]`.
   - `col_values(c)`: header + that column for every row, from a **single-column query** (no full download), in tab
     order. It also refreshes the worksheet's row map (see batch_update).
   - `batch_update(updates, value_input_option=None)`: `updates` are `{"range": "<col letters><row>", "values":
     [[v]]}` single cells. Row n is resolved through the row map from this worksheet's most recent read in this process
     (get_all_values, row_values or col_values; if none yet, read the key column first). Row 1, the `job_key` column,
     an unknown column or a row beyond the map: `ValueError`, nothing written. Values are `str(v)` (`None` → "").
     All cells of one call are written in **one transaction**, posting columns to `postings`, user columns to
     `user_jobs`, grouped per row. Returns None.
   - `append_rows(rows, value_input_option=None, table_range=None)`: each row is a list in header order (may be
     shorter: missing cells = ""). **Jobs**: insert the posting (if a posting with that job_key exists, reuse it and
     leave its columns alone) and a user_jobs row (if the user already has one for it: `ValueError` for the whole
     call, nothing written). **Archive**: if the user's row exists, set `archived_at = now()` (the archive move:
     jobqueue appends to Archive, then deletes from Jobs); otherwise insert posting + user_jobs with `archived_at`
     set. One transaction per call. `append_row(row, **kw)` = `append_rows([row])`.
   - `delete_rows(start, end=None)`: **Jobs**: every row in the span (by the row map) must already be archived
     (archive() appended it to Archive first): then a no-op; any row still active: `RuntimeError`, nothing changed.
     **Archive**: always `RuntimeError` (rows are never deleted).
   - `update(values=None, range_name=None, **kw)`: only a header write (range on row 1) whose values are columns the
     header already has → no-op; anything else `NotImplementedError`. `add_cols(n)`, `freeze(**kw)`: no-ops.
2. `SyncCache` (one per process per DSN, thread-safe, shared by both tabs): a snapshot of all the user's rows
   (posting_id, seq, archived_at, the 47 values) plus a high-water mark = the largest server `updated_at` seen.
   - First use: load from the disk cache `work/.pgcache/jobs-<sha256(dsn host/db/user)[:12]>.pkl` if present (dir
     from `JOBBOT_PG_CACHE_DIR`, default repo `work/.pgcache`; empty string disables the disk cache, as in CI), else
     a full load. Then a **delta**: rows of either table with `updated_at > high_water - interval '10 seconds'`,
     merged by posting_id. A full reload instead when the snapshot is older than 24 h. Save the disk cache
     atomically (write temp, `os.replace`) after a load or a delta that changed something.
   - Every `get_all_values` / `row_values` refreshes with a delta first (one small query when nothing changed).
   - The Archive view never downloads descriptions: the full-load and delta queries select `''` as description for
     archived rows.
   - Writes through `batch_update` / `append_rows` update the snapshot immediately (and the next delta confirms).
3. `HybridSheet(open_real)`: `open_real` is a zero-argument callable returning the Google Sheet, called on first
   need. `worksheets()` → the real worksheets with Jobs and Archive replaced by PgWorksheets (appended if the real
   Sheet lacks them). `values_batch_get(ranges, **kw)` (the dashboard cache uses `["'Jobs'", "'Questions'", ...]`) →
   `{"valueRanges": [{"values": grid}, ...]}` in request order, Jobs/Archive from Postgres, others from the real
   Sheet in one call. `add_worksheet(title, ...)` for Jobs/Archive → the PgWorksheet; any other attribute → the real
   Sheet.
4. Scraper read paths in `jobbot/sinks/sheet.py`: `existing_keys` keeps using `col_values(1)` (cheap on Postgres);
   `existing_title_keys` must not download whole tabs: when the worksheet has a `columns(names)` method (add it to
   PgWorksheet: list of row lists for just those columns, tab order, single query), use it; the Google Sheet path is
   unchanged. `drop_known_roles` likewise re-reads only job_key + location before writing.
5. Tests: unit tests per method (incl. every error case above, the delta merge, the 24 h full reload, the disk cache
   round trip, the Archive move, delete_rows refusal, values_batch_get mixing). **Parity suite**
   (`test_jobs_parity.py`): seed the same rows into a fake Google Sheet (like `tests/test_dashboard.py`'s
   `WritableSheet`) and into Postgres behind a HybridSheet (whose real sheet is a fake holding the other tabs); run
   the real jobqueue/sink operations on both: `append_jobs`, `drop_known_roles` (location merge), `import_ratings`,
   `claim`/`finish`, `mark_manual_applied`, `mark_not_interested`, `mark_manual_only`, `mark_back_to_ready`,
   `restore_row`, `reprioritize`, `reserve_manual` (or whatever it is named), `requeue_answered`, `expire` (fake
   fetch), `archive`; then compare the Jobs grids cell for cell and the Archive (job_key, status) lists. Keep it one
   parametrized scenario, not one test per operation per backend.

### C2: Jobs migration and the Sheet mirror

Files: `scripts/migrate.py` (add entity `jobs`), `scripts/sheet_mirror.py` (new), `tests/test_migrate.py` (add),
`tests/test_sheet_mirror.py` (new). Use direct SQL through `jobbot.store.pg` (not PgWorksheet: B2 builds it in
parallel) and `jobs_schema` for the column split. Open the Sheet with `sinks.sheet.open_google_sheet()`.

1. `python -m scripts.migrate jobs [--update] [--dry-run]` (also part of `all`): reads the Google Sheet's Archive tab
   then its Jobs tab; inserts, in that order and in each tab's row order (so `seq` keeps the Sheet order), a posting
   (reuse an existing job_key's posting) and a user_jobs row per job_key; Archive rows get `archived_at = now()` (all
   the same timestamp within one run). Idempotent: a job_key the user already has is left alone, unless `--update`,
   which overwrites its 47 values (and `archived_at` to match the tab it is in) from the Sheet. A key that appears
   twice in the Sheet (in one tab, or in both): the Jobs row wins over Archive, the first row wins within a tab; the
   rest are counted as duplicates and skipped. Batched inserts (a few hundred rows per statement). Dry run: reads,
   prints "would insert/update" counts, writes nothing, returns the counts.
   Output line, e.g. `jobs: 1619 in Jobs + 2587 in Archive, 4206 inserted, 0 updated, 0 already there, 0 duplicates,
   4206 in Postgres (1619 active, 2587 archived), checksum ok`. Checksum: sha256 over the sorted lines
   `job_key|tab|<all 47 values joined by \x1f>` for the Sheet (description "" for Archive rows) versus the same from
   Postgres. Exit 1 on mismatch.
2. `python -m scripts.sheet_mirror [--tabs Jobs,Archive] [--dry-run] [--force]`: the read-only safety copy and the
   rollback export. Reads the Jobs view and the Archive view from Postgres (direct SQL, with descriptions for both)
   and rewrites the Google Sheet's tabs of the same names: header + rows in tab order, written in chunks small
   enough for the Sheets API (≤ 500 rows and ≤ 8 MB per request, RAW), then clears leftover rows below; resizes the
   tab if needed. **Refuses unless `jobs_backend() == "pg"` or `--force`** (before the cutover the Sheet is the live
   store and must not be overwritten). Dry run: prints the row counts per tab, writes nothing. Prints `mirrored Jobs:
   N rows, Archive: M rows`.
3. Tests: migrate with a fake Sheet into `pg_db` (agent DSN): first run, re-run is a no-op, `--update`, duplicates,
   dry run writes nothing, checksum mismatch exits 1; mirror into a fake Google Sheet: rows and order match, leftover
   rows cleared, chunking (small chunk size via a parameter), refusal without pg/--force, dry run.

### A2: roles, ops commands, CI

Files: `scripts/db.py`, `tests/test_db.py`, `tests/test_rls.py`, `.github/workflows/ats_poll.yml`,
`.github/workflows/boards.yml`, `.github/workflows/sheet_mirror.yml` (new), and any other workflow that reads or
writes the Jobs tab (check `weekly.yml` and where the morning digest runs).

1. `setup-scraper` now links jobbot_scraper to the owner (same owner rules as `setup`, upsert in `agent_owners`)
   and its self-check verifies `current_user_id()` = owner and that it can read postings. `use {pg,sheet} --entity
   jobs` sets `JOBBOT_STORE_JOBS`; a global `use` (no --entity) never touches it; `status` prints `jobs: <backend>`
   and counts of postings and user_jobs (active / archived).
2. Tests: update the counts that changed (two migrations now; the agent may update postings by design). RLS
   (table-driven, small): for postings and user_jobs, owner aal2 / other user / aal1 / anon / agent / scraper; the
   scraper inserts postings and its owner's user_jobs and runs, cannot read another user's user_jobs, cannot touch
   questions/ats_accounts/job_events; nobody (agent, scraper, authenticated) can delete user_jobs or postings.
3. Workflows: every job that runs the scraper (or anything that reads/writes Jobs or Runs) gets
   `JOBBOT_STORE_JOBS: ${{ vars.JOBBOT_CLOUD_STORE || 'sheet' }}`, `JOBBOT_STORE_RUNS: ${{ vars.JOBBOT_CLOUD_STORE ||
   'sheet' }}`, `JOBBOT_PG_DSN: ${{ secrets.JOBBOT_SCRAPER_PG_DSN }}`, `JOBBOT_PG_CACHE_DIR: ""`. Nothing changes
   until the user sets the repository variable `JOBBOT_CLOUD_STORE=pg` at cutover. New `sheet_mirror.yml`:
   `workflow_dispatch` plus a nightly schedule (Jobs) and a weekly one (Jobs and Archive); the job runs only when
   `vars.JOBBOT_CLOUD_STORE == 'pg'`; same env as above; runs `python -m scripts.sheet_mirror --tabs ...`.

### D2: integration (wave 2, after B2)

Files: `scripts/dashboard.py`, the scripts that touch worksheets directly (`scripts/consolidate_locations.py`,
`organize_resumes.py`, `outreach_tools.py`, `notify.py`, `apply_start.py`, `backfill_text.py`,
`recheck_experience.py`, `jobbot/pipeline.py`'s digest path) only where needed, `jobbot/jobqueue.py` only if a path
cannot work through PgWorksheet, `tests/test_jobs_wiring.py` (new).

- With `JOBBOT_STORE_JOBS=pg` every one of those paths works through HybridSheet: run each script's main code path
  against `pg_db` (agent DSN, fake real sheet for the other tabs) in `test_jobs_wiring.py`: dashboard page + an
  action + Undo, `scripts.sheet` export-new / import-ratings / claim / finish / reprioritize / archive / bank-sync,
  the digest's `read_jobs_since`, `notify`'s hot rows. Fix what breaks with the smallest change, preferring a fix in
  `jobs_pg.py` (tell the lead) over special cases in callers.
- Dashboard: with Jobs on pg, the background reload must cost one delta query when nothing changed (no full
  download); check with a counting fake or by asserting on the SyncCache.
- Run the full suite once at the end.

## After the waves (lead)

`CLAUDE.md`, `docs/OPERATOR.md` (cutover runbook: pause, migrate, set the Actions variable, migrate again, `use pg
--entity jobs`, restart the dashboard, dry runs, unpause; rollback: `sheet_mirror --force` then back to sheet),
review/fix loop, inspection. The cutover itself happens with the user after the merge.
