# Issues log

Every review finding, and every bug found later, goes here. Nothing has to be done with an entry just because it is
listed: it is a record, so patterns show and nothing is lost between sessions. Newest first within each section.

Entry format: `- [phase/area] [severity: bug | risk | nit] [open | fixed <commit> | wontfix] Summary. Where. Why it
matters.`

## Open

- P1-R1-12 [phase1/tests] [nit] [fixed in round 1: spoof, double-append and load_env tests added by A, B, C] [owner: lead] Missing tests for the findings above: no RLS test sets `request.jwt.claim.sub` as jobbot_agent (R1-01), no store test appends the same event twice in one second (R1-02), no test runs `scripts.migrate accounts|events` with the DSN only in `.env` (R1-03). The new tests total ~965 lines / 53 test functions (contract suite runs 14 tests x 3 backends); I saw no clear redundancy, but nothing here covers the three gaps.
- P1-R1-11 [phase1/db] [nit] [fixed in round 1: role attributes dropped; the Supabase pooler session_user and non-superuser create role stay unverifiable without a real project] [owner: lead] Unverified on real Supabase (passes only on the shim): that the pooler login's `session_user` is `jobbot_agent` (the tenant suffix stripped), which `agent_owners.role_name = session_user` relies on; that a non-superuser `postgres` may `create role ... nobypassrls`. `scripts.db setup` self-checks the first, so a failure is loud, not silent.
- P1-R1-10 [phase1/db] [nit] [fixed in round 1] [owner: A] `scripts.db` error handler `main()` (db.py:337-340) scrubs only DSNs present in `os.environ`, not those read from the env file, and not the freshly generated password. psycopg messages normally contain neither, so low risk; the scrub is weaker than the docstring promises. Also `authenticated` keeps Supabase's default ALL on sequences (migration revokes tables only, not sequences from authenticated; foundation.sql grants block): harmless without table INSERT rights, but inconsistent with the stated deny-by-default.
- P1-R1-09 [phase1/db] [risk] [fixed in round 1] [owner: A] `run_migrate` (db.py:146-163) has no drift check or lock: an applied migration file edited later is silently ignored (only the version is compared, no checksum), and two concurrent `migrate`/`setup` runs can both pick the same pending file (one then fails on `create type`). Suggest storing a sha256 per version and refusing on mismatch, plus `pg_advisory_lock`.
- P1-R1-08 [phase1/store] [nit] [fixed in round 1] [owner: B] pg.py: `_run` (72-93) reconnects on every `OperationalError`, which includes QueryCanceled/lock timeouts that are not dropped connections (the statement is re-run once); `import_many` for questions/runs/accounts/events issues one round trip per record (thousands of events over the pooler is slow; use executemany or a batched insert). `PgQuestions.answer` (137) says "change it in the Sheet" even on Postgres.
- P1-R1-07 [phase1/store] [nit] [fixed in round 1] [owner: D] Small sheet-backend differences from before: `jobqueue.add_question` now validates the job key before the duplicate check (a duplicate of a question whose job row is gone used to return False, now raises LookupError); `answer_question` no longer returns `row`, but nothing reads it (grep checked). jobqueue.py:1633-1660.
- P1-R1-06 [phase1/store] [risk] [fixed in round 1] [owner: B] `SheetQuestions.all()` (sheet.py:80-81) sorts by the `asked_at` string, so `bank_sync` appends answers to the answer bank, and the dashboard lists questions, in a different order than the Sheet rows when asked_at is blank or in mixed formats. The spec says sheet-backend behaviour is identical to before; return rows in tab order (the protocol only requires oldest first, and the tab already is).
- P1-R1-05 [phase1/dashboard] [risk] [fixed in round 1] [owner: D] With `JOBBOT_STORE_QUESTIONS=pg` the dashboard still caches and reads the Sheet's Questions tab: `CACHE_TABS` (dashboard.py:49) includes "Questions", so every cache reload reads it (the phase exit says no code path reads Questions from the Sheet). `collect()` (dashboard.py:166) chooses the source with the global `backend_for("questions")` rather than the `stores` argument it was given, so tests/callers passing `stores` get the Sheet if the env says sheet.
- P1-R1-04 [phase1/dashboard] [risk] [fixed in round 1] [owner: D] On pg every dashboard answer writes two `answer` events: `public.answer_question` inserts one (actor web/agent, no `prior`/`time` in detail) and `_do_answer` (dashboard.py:1402) logs its own. The activity log and `last_for` see both; pick one source (e.g. drop the dashboard's on pg, or add `copied`/`back_to_ready` to the function's event).
- P1-R1-03 [phase1/migrate] [bug] [fixed in round 1] [owner: C] `scripts.migrate accounts|events|all-without-sheet` never calls `config.load_env()`: it is only called inside the `if sh is None and any(e in ("questions","runs") ...)` branch (migrate.py:184-189), so `JOBBOT_PG_DSN` kept only in `.env` is not seen and the pg store raises the "run scripts.db setup" RuntimeError. Also: a Runs row with a blank/unparseable `run_at` becomes `NULL` into a NOT NULL column (`_run_params`, pg.py:182) and aborts the whole migration with a traceback, and events whose `time` does not parse are skipped by the store but still counted in the checksum keys (migrate.py:117-127), so they show as MISMATCH. (Verified by reading, not by running.)
- P1-R1-02 [phase1/store] [bug] [fixed in round 1] [owner: B] `PgEvents.append` raises `UniqueViolation` when the same action on the same job is logged twice in one second. `job_events_import_key` is unique on (user_id, at, action, coalesce(job_key,'')) and `at` is the second-precision `iso_now()` time (pg.py:267-275); the plain INSERT has no `on conflict`. The sheet and memory backends accept it. Verified on pgserver: second append raised. In the dashboard `log()` runs after the Sheet write, so a double click returns an error and leaves no undo entry. Fix: give `at` microseconds for live appends (keep `detail.time` as is) and/or `on conflict do nothing`; keep the unique index for imports only (e.g. partial/other key).
- P1-R1-01 [phase1/security] [bug] [fixed in round 1] [owner: A] jobbot_agent can read and write ANY user's rows by setting a session variable. `jobbot_private.current_user_id()` (foundation.sql:49-52) is `coalesce(auth.uid(), <agent_owners lookup>)`, and `auth.uid()` reads `request.jwt.claim.sub`, which any login role may `set_config`. Verified on pgserver: as the agent linked to user A, `select set_config('request.jwt.claim.sub', <B>, false)` made `current_user_id()` return B, showed B's question and inserted a row owned by B. Fix: resolve the `agent_owners` row for `session_user` first and use `auth.uid()` only when there is none (or only when `current_user = 'authenticated'`); add an RLS test for the spoof.

## Fixed or historical (reconstructed from git history and session notes)

- [dashboard] [bug] [fixed fbcf9cf] A browser that hung up during the first Sheet read printed a
  ConnectionAbortedError traceback at start-up. The child server listened before its first Sheet reload; the
  supervisor's 2 s probe gave up. Now the reload happens before binding, and client hang-ups are not reported.
- [dashboard] [bug] [fixed fbcf9cf] Two dashboard servers could bind the same port on Windows (SO_REUSEADDR has
  different semantics there), so a restart could leave an old server answering. `allow_reuse_address` is off on win32.
- [dashboard] [bug] [fixed fbcf9cf] Rows marked applied or not interested went dark but stayed until clicked again;
  saves could take 45 s+ when the Sheet read quota was exhausted (gspread backoff). Rows now leave at once; fewer
  Sheet reads; a slow-action log.
- [dashboard] [bug] [fixed fbcf9cf] "Applied total" missed applications moved to the Archive tab after 30 days.
- [rating] [bug] [fixed fbcf9cf] The daily rating orchestrator grepped `work/to_tailor.jsonl` directly; the permission
  check denied it and the run was recorded as an error. Added `rating_tools row-status`.
- [rating] [bug] [fixed dc8ce7e, b77af2e] The tailor guard refused `url:` job keys (and later double-quoted ones) in
  coverage keywords, so every daily run stopped after chunk 1.
- [resumes] [bug] [fixed f67eaac] Tailored PDFs kept an old LinkedIn URL after the profile changed; 392 PDFs were
  re-rendered. Follow-up (75438fe): `profile.yaml` changes now mark resumes outdated.
- [resumes] [bug] [fixed a06b208] New resumes did not follow the current master resume's format (candidate files and
  renderer options were out of sync with the master).
- [apply] [bug] [fixed aa52b07] "Accounts needed" left out manual rows, though apply sessions can be started for them.
- [apply] [bug] [fixed 61fa054] Closed Workday postings were dispatched to the applier; the guard misread a safe_key
  ending in "cd" as a `cd` command.
- [guard] [bug] [fixed d2af7ff] Backslash was not treated as a path separator on Linux, so CI failed on Windows-style
  paths the applier writes.
