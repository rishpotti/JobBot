# Phase 1 build spec: foundation, plus Questions, Runs, accounts and the action log on Supabase

Parent plan: `docs/PLAN_HOSTED_APP.md` (sections 3, 4, 5 and "Phase 1"). Process: `docs/ENGINEERING_LOOP.md`.
Built in the worktree `.claude/worktrees/phase1` (branch `phase1`). Read `CLAUDE.md` first: its rules hold
(no Anthropic API calls, never read `.env`, Windows paths via pathlib, Python 3.11 type hints, every script has
`--dry-run`, ruff line length 120, tests offline by default).

## Goal and exit criteria

The four phase-1 entities can live in Supabase Postgres, chosen per entity by environment, with the Sheet/file
storage still the default until the user switches:

| Entity | Today | Postgres table |
|---|---|---|
| questions | Sheet tab Questions (`jobqueue.add_question`, `answer_question`, `bank_sync`, `requeue_answered`, dashboard) | `public.questions` |
| runs | Sheet tab Runs (`jobqueue.log_run` → `sinks.sheet.append_run`) | `public.runs` |
| accounts | `work/apply/accounts.jsonl` (+ legacy `workday_accounts.jsonl`) via `scripts/apply_tools.py` | `public.ats_accounts` |
| events | `logs/dashboard_actions.jsonl` (dashboard `log` / `last_entry`, Undo reads it) | `public.job_events` |

Exit: with `JOBBOT_STORE=pg` no code path reads or writes those four in the Sheet/files (the scraper's own Runs rows
from GitHub Actions stay in the Sheet until phase 2); with `JOBBOT_STORE=sheet` behaviour is exactly today's; every
existing test passes unchanged; contract tests pass for every backend; RLS tests prove a second user, a signed-out
request and a password-only (aal1) session see nothing, and the agent role sees only its owner's rows.

## Fixed interfaces (written before the build; change only by asking the lead)

- `jobbot/store/base.py`: dataclasses `Question`, `Run`, protocols `QuestionStore`, `RunStore`, `AccountStore`,
  `EventStore`, `Stores`, constants `ENTITIES`, `BACKENDS`, `MAX_ANSWER_CHARS`, `norm_question()`.
- Environment:
  - `JOBBOT_STORE` = `sheet` (default when unset or empty) | `pg` | `memory`; per-entity override
    `JOBBOT_STORE_QUESTIONS` / `_RUNS` / `_ACCOUNTS` / `_EVENTS` (empty = not set). Anything else: `ValueError`.
  - `JOBBOT_PG_DSN`: the agent's connection string (role `jobbot_agent`, Supabase session pooler, port 5432).
  - `JOBBOT_PG_ADMIN_DSN`: the `postgres` role's connection string, used only by `scripts.db setup/migrate`.
  - `JOBBOT_SCRAPER_PG_DSN`: written by `scripts.db setup-scraper` (used in phase 2).
  - Tests: `tests/conftest.py` sets `JOBBOT_STORE=sheet` and blanks the others for every test.
- Postgres test fixtures: `tests/pgutil.py` (`pg_db`, `add_auth_user`, `agent_dsn`, `as_user`); shim of Supabase's
  roles and `auth` schema for plain Postgres: `supabase/tests/shim.sql`. Mark Postgres tests `@pytest.mark.pg`.
- Phase-1 tables (columns are the contract between subprojects A and B):

```sql
public.questions (
  id bigint generated always as identity primary key,
  user_id uuid not null default jobbot_private.current_user_id() references auth.users (id) on delete cascade,
  job_key text not null, company text not null default '', question text not null,
  field_type text not null default '', options text not null default '', answer text not null default '',
  asked_at timestamptz not null default now(), answered_at timestamptz,
  copied_to_bank boolean not null default false,
  unique (user_id, job_key, question)          -- question stored stripped
)
public.runs (
  id bigint generated always as identity primary key,
  user_id uuid not null default jobbot_private.current_user_id() references auth.users (id) on delete cascade,
  run_at timestamptz not null default now(), mode text not null, slot text not null default '',
  status text not null check (status in ('ok', 'error')), note text not null default '',
  sources text not null default '', filters text not null default '', rows_written integer not null default 0,
  errors text not null default '', duration_s integer not null default 0, cost_usd numeric, turns integer,
  unique (user_id, run_at, mode, slot)
)
public.ats_accounts (
  user_id uuid not null default jobbot_private.current_user_id() references auth.users (id) on delete cascade,
  site text not null check (site = lower(site)), created_at timestamptz not null default now(),
  primary key (user_id, site)
)
public.job_events (                             -- append-only: no update/delete for any app role
  id bigint generated always as identity primary key,
  user_id uuid not null default jobbot_private.current_user_id() references auth.users (id) on delete cascade,
  posting_id bigint references public.postings (id),   -- filled from phase 2
  job_key text, action text not null, actor text not null default 'dashboard',
  before jsonb, after jsonb, detail jsonb not null default '{}'::jsonb,   -- detail = the whole entry dict
  at timestamptz not null default now()
)
create unique index job_events_import_key on public.job_events (user_id, at, action, (coalesce(job_key, '')));
jobbot_private.agent_owners (role_name text primary key, user_id uuid not null references auth.users (id))
jobbot_private.current_user_id() returns uuid  -- coalesce(auth.uid(), owner of session_user in agent_owners)
jobbot_private.schema_migrations (version text primary key, applied_at timestamptz not null default now())
public.answer_question(p_id bigint, p_answer text) returns public.questions   -- see subproject A
```

Mapping of an events entry: `action` → action, `job_key` → job_key, `prior` → before, `{"status": after_status}`
→ after when present, the whole entry (with "time") → detail, entry["time"] → at. `last_for` returns `detail`.

## Subprojects

Wave 1 runs A, B and C in parallel; wave 2 runs D after B is merged. Each subproject owns only the files listed;
anything else it needs changed goes in its final report for the lead to do.

### A: database (schema, RLS, setup command, CI)

Files: `supabase/migrations/20261226000100_foundation.sql`, `scripts/db.py`, `tests/test_db.py`,
`tests/test_rls.py`, `.github/workflows/tests.yml`.

1. **Migration** (one file, plain SQL, runs on Supabase and on plain Postgres + shim):
   - Schema `jobbot_private` (not exposed to the API); `agent_owners`; `current_user_id()` (sql, stable, security
     definer, `set search_path = ''`; execute granted to authenticated, jobbot_agent, jobbot_scraper only).
   - Roles `jobbot_agent` and `jobbot_scraper`: `nologin noinherit`, created only if missing (a DO block); never
     superuser, never bypassrls. Login and password are set by `scripts.db setup`.
   - Every table of plan section 3.1, with the phase-1 tables exactly as above: `postings`, `user_jobs` (enums
     `job_status`, `manual_reason`; `version`, `updated_at`; primary key (user_id, posting_id)), `job_events`,
     `questions`, `answer_bank`, `outreach`, `runs`, `ats_accounts`, `commands`, `agents`, `user_settings`. Indexes of
     section 3.3 (the tsvector column can wait for phase 2; leave a comment). Do not touch the existing
     `pending_jobs` table.
   - RLS on every table, deny by default. For each user-owned table: an owner policy for `authenticated`
     (`user_id = auth.uid()`), a **restrictive** policy for `authenticated` requiring `(auth.jwt() ->> 'aal') = 'aal2'`,
     and an agent policy for `jobbot_agent` (`user_id = jobbot_private.current_user_id()`). `job_events`: select and
     insert only. `postings`: select for authenticated (plus the aal2 restrictive policy) and jobbot_agent; select,
     insert, update for jobbot_scraper. `revoke all` from `anon` on every table and function you create.
   - Grants: jobbot_agent gets usage on `public`, `jobbot_private` (functions only) and the DML it needs on the
     user tables (select+insert on job_events, select on postings); jobbot_scraper only what phase 2's scraper needs
     on postings. No grants on `auth` or `storage`.
   - `public.answer_question(p_id bigint, p_answer text)`: security invoker (RLS applies), trims, raises on empty,
     over 2000 chars, unknown id, or already answered; sets answer and answered_at; inserts a `job_events` row
     (action `answer`, actor `web` when auth.uid() is set else `agent`, detail with question_id); returns the row.
     Execute for authenticated and jobbot_agent only.
2. **`scripts/db.py`** (argparse subcommands, each with `--dry-run`, exit non-zero on any error; prints no secret,
   ever; reads `.env` only through python-dotenv/its own line parser, never echoing values):
   - `migrate [--dsn-env JOBBOT_PG_ADMIN_DSN]`: creates `jobbot_private.schema_migrations` if missing, applies the
     pending `supabase/migrations/*.sql` in name order, each in its own transaction, records the version; lists what
     it would apply under `--dry-run`.
   - `setup [--owner-email EMAIL] [--env-file PATH]`: `migrate`, then the owner = the auth user with that email, or
     the only auth user if exactly one exists (otherwise stop with a clear message); upsert `agent_owners`; generate
     a password (`secrets.token_urlsafe(32)`), `alter role jobbot_agent with login password ...` (psycopg.sql.Literal,
     never string formatting of user input); build the agent DSN from the admin DSN (user `postgres.<ref>` becomes
     `jobbot_agent.<ref>`, plain `postgres` becomes `jobbot_agent`; same host, port, database, options); write
     `JOBBOT_PG_DSN=` into the env file (default repo `.env`); connect with it and check
     `jobbot_private.current_user_id()` equals the owner. Prints only "wrote JOBBOT_PG_DSN to .env" style lines.
   - `setup-scraper [--env-file PATH]`: same for `jobbot_scraper` → `JOBBOT_SCRAPER_PG_DSN` (no owner row).
   - `use {pg,sheet} [--entity questions|runs|accounts|events] [--env-file PATH]`: sets `JOBBOT_STORE` (or
     `JOBBOT_STORE_<ENTITY>`) in the env file; refuses `pg` when `JOBBOT_PG_DSN` is missing there and in the
     environment.
   - `status [--env-file PATH]`: backend per entity, whether each DSN is set (yes/no only), and with the agent DSN:
     applied migrations and row counts of questions, runs, ats_accounts, job_events.
   - The env-file editor replaces or appends exactly one `KEY=value` line and leaves every other byte alone.
3. **Tests**: `tests/test_db.py` (offline unit tests: DSN rewriting, env-file editing, `use` rules, dry runs print
   and change nothing; pg tests: migrate twice is a no-op, setup against `pg_db` with a temp env file and
   `JOBBOT_PG_ADMIN_DSN` pointing at it, then the written DSN connects as jobbot_agent and sees its owner).
   `tests/test_rls.py` (pg): two users with rows in every phase-1 table; as owner (aal2) sees only own rows; aal1
   sees nothing and cannot insert; anon sees nothing; jobbot_agent sees and writes only its owner's rows and cannot
   update or delete job_events; `answer_question` works for the owner, not for the other user, rejects a second
   answer. Keep the RLS test table-driven and small.
4. **CI** (`tests.yml`): a `postgres:16` service (user/password/db `postgres`), `JOBBOT_TEST_PG_DSN` set for the
   pytest step, healthcheck; nothing else changes.

### B: store layer

Files: `jobbot/store/__init__.py`, `jobbot/store/sheet.py`, `jobbot/store/memory.py`, `jobbot/store/pg.py`,
`tests/test_store_contract.py`, `tests/test_store_factory.py`. (`base.py` is given; do not change it.)

- `__init__.py`: re-exports base; `backend_for(entity) -> str` (env rules above); `make_store(entity, backend=None,
  *, sh=None, work=None, events_path=None)`; `get_stores(sh=None, work=None, events_path=None) -> Stores`;
  `reset_memory()`. Defaults: `work` = repo `work/`, `events_path` = repo `logs/dashboard_actions.jsonl`. `sh` is
  needed only by the sheet backend of questions/runs (it may be a zero-argument callable that opens the Sheet,
  called on first use). Importing `jobbot.store` must not import psycopg (only `pg.py` does, lazily).
- `sheet.py`: today's behaviour, moved behind the protocols without changing the Sheet layout:
  questions via `jobqueue.need_tab(sh, "Questions")` / `append_rows(..., sink.QUESTIONS_COLUMNS, ...)` /
  `Tab.set` + `flush` (copy the logic of `jobqueue.add_question`, `answer_question`, `bank_sync`'s marking; do not
  edit jobqueue: subproject D rewires it); `copied_to_bank` stored as "TRUE"/"FALSE"; `answered_at` is not a Sheet
  column (always ""); `signature()` = count + count answered + count copied. Runs via `sinks.sheet.append_run`
  with the row dict `jobqueue.log_run` builds today (sources `status=<status>`; note in filters when ok, in errors
  when error); `recent` reads the tab. Accounts via the ledger files exactly as `apply_tools.accounts()` /
  `cmd_account` do (read both files; append `{"site", "created_at"}` lines). Events via the JSONL file exactly as
  `DashboardState.log` / `last_entry` do (skip unreadable lines).
- `memory.py`: same semantics in process memory; one shared set per process (so `JOBBOT_STORE=memory` in a test
  makes every caller share it); used by D's and C's tests.
- `pg.py`: psycopg 3, one lazily opened connection per process per DSN (autocommit, `connect_timeout=10`,
  `application_name=jobbot`, `prepare_threshold=None` for the pooler), reconnect once on a dropped connection.
  Rows are written with explicit columns; `user_id` comes from the column default (never passed). `answer()` looks
  the id up by job_key + normalized question and calls `public.answer_question`, mapping its errors to
  LookupError/ValueError. `import_many` uses `on conflict ... do nothing` (questions: fill an empty answer).
  `signature()`: one query (count, count answered, count copied, max asked_at, max answered_at). Timestamps out as
  `jobqueue.iso()` strings. Missing `JOBBOT_PG_DSN`: a clear `RuntimeError` naming `python -m scripts.db setup`.
- Tests: one contract suite parametrized over memory, sheet (fake gspread like `tests/test_dashboard.py`'s
  `WritableSheet` plus tmp files) and pg (`pg_db` + `agent_dsn`, marked pg), covering every protocol method incl.
  dry_run, dedup, idempotent import, answer errors, signature changes. Factory tests: env parsing, overrides, bad
  values, lazy `sh` callable, psycopg not imported for sheet/memory.

### C: record migration command

Files: `scripts/migrate.py`, `tests/test_migrate.py`. Depends only on the interfaces (use `make_store`); write the
tests with the memory backend as target and fake-Sheet/tmp-file sources, plus one pg test.

- `python -m scripts.migrate {questions,runs,accounts,events,all} ... [--dry-run]`: source = backend `sheet`
  (opens the Sheet like `scripts/sheet.py` does, `config.load_env()` first), target = backend `pg` (override with
  `--to memory` for tests only, hidden from help). Reads every source record, calls the target's `import_many`,
  never deletes or changes the source.
- Output per entity, one line each: source count, inserted, already present, target count, and a checksum match
  (sha256 of the sorted natural keys: questions `job_key|question|answer`, runs `run_at|mode|slot`, accounts `site`,
  events `time|action|job_key`), e.g. `questions: 14 in Sheet, 14 inserted, 0 already there, 14 in Postgres,
  checksum ok`. Exit 1 if any checksum differs.
- Runs from the Sheet: status `error` when `errors` is non-empty or `sources` says `status=error`, else `ok`.
  Events from the log: `time` or `ts`; lines without either are skipped and counted.
- Re-running is safe (idempotent) and is how new scraper Runs rows get copied until phase 2.

### D: rewire callers (wave 2, after B)

Files: `jobbot/jobqueue.py` (question functions, `log_run`), `scripts/apply_tools.py` (accounts ledger functions),
`scripts/dashboard.py` (questions read, answer, events, redraw signal), `scripts/sheet.py` (only if needed), and
their tests (`tests/test_jobqueue*.py`, `tests/test_apply_tools*.py`, `tests/test_dashboard.py`, new
`tests/test_store_wiring.py`).

- Every read/write of the four entities goes through `jobbot.store` (`get_stores(sh=...)` or `make_store`). The
  public function signatures and CLI outputs stay the same, so skills and scripts are untouched.
- `jobqueue.add_question` keeps validating the job key against Jobs and filling company, then `questions.add`.
  `answer_question`, `bank_sync`, `requeue_answered` use the store; `log_run` → `runs.append`.
  `MAX_ANSWER_CHARS` comes from `jobbot.store`.
- `apply_tools.accounts/account_exists/cmd_account` → accounts store; `account_walls.jsonl` stays a file.
- Dashboard: questions from the store (the sheet backend must still read through the dashboard's SheetCache so a
  page load costs no extra Sheet read); `_do_answer` → `questions.answer` + bank sync + requeue; `log`/`last_entry`
  → events store (the slow log stays a file); `/version`'s `v` also changes when `questions.signature()` changes
  (checked at most every few seconds, not on every poll, when the backend is pg).
- Tests: the existing suite passes unchanged on the sheet backend; `tests/test_store_wiring.py` runs the main paths
  (add question → answer in dashboard → bank sync → requeue; log_run; account created; dashboard undo) with
  `JOBBOT_STORE=memory`.

## After the waves (lead)

`requirements*.txt`, `pyproject.toml`, `CLAUDE.md`, `docs/OPERATOR.md` (new commands, env vars, rollback), the
review/fix loop, the inspection pass. The user's switch (`scripts.db setup`, `scripts.migrate`, `scripts.db use pg`)
happens only after the user's actions in the plan's phase-1 box.
