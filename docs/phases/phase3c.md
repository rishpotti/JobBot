# Phase 3c build spec: backups, web push, maintenance in Actions, approval cleanup, speed

Parent plan: `docs/PLAN_HOSTED_APP.md` "Phase 3" item 4 and decision 8. Process: `docs/ENGINEERING_LOOP.md`, lessons in
`docs/BUILD_NOTES.md`. Worktree `.claude/worktrees/phase3c`, branch `phase3c`. `CLAUDE.md` rules hold (never read
`.env`; no Anthropic API calls; Python 3.11 + pathlib; every script `--dry-run`; tests offline; ruff 120; Windows paths;
the repo is public: no secret, DSN, topic, key or personal data in code, tests, logs or workflow output).

**Goal (user, 2026-12-28): "Do both"**: build phase 3c and remove the unused in-app approval path (ISSUES P3B-D-01).
Also (user, same day): make the web app much faster, starting with the job drawer ("job details load slowly when
opened"); a Sonnet review writes `docs/perf/web_perf_review.md`, and its fixes are subproject F below.

## Safety invariants

- Nothing is ever submitted without the user's own go in the chat (terminal or the Claude app over Remote Control).
  After the cleanup, the only submit path is chat mode: `apply_tools approve KEY --submit` + the submit gate's "ask"
  permission prompt. The cleanup must not loosen anything in chat mode; it removes the phone branch only.
- Backups leave GitHub's runner only encrypted with `age` to the public key in secret `BACKUP_AGE_RECIPIENT`. The
  private key is never on GitHub or in the repo. Plain dumps exist only inside the job's temp directory.
- The backup role is read-only (select on tables, usage on schemas and sequences); it cannot write anything.
- The VAPID private key lives only in `.env` (laptop). Push payloads carry what ntfy carries today (title, short
  message, a URL) and nothing else: no description, no candidate data.
- Actions maintenance and the laptop's rating runs never write Jobs at the same time (shared database lease).

## Egress budget (Supabase Free: 5 GB/month, shared)

- Nightly backup: dump of `public` + `jobbot_private` **excluding the data of `public.pending_jobs`** (17 MB transient
  scraper queue; its schema is kept), about 10-20 MB/night, under 0.6 GB/month. The restore check runs against a
  service-container Postgres inside the job (no extra Supabase egress).
- Maintenance: backfill/resolve-links read only rows that need text (lean selects, no whole-table description
  download); reprioritize and archive read lean columns. Target under 20 MB/day.
- Web push: subscriptions are tiny rows; the sender reads them once per notify run.
- Perf work (F) must lower egress, never raise it (e.g. a cache instead of re-downloads).

## Fixed interfaces

Every migration ends with `insert into jobbot_private.schema_migrations (version) values ('<file stem>') on conflict
do nothing;`. Functions `security invoker` unless stated, `set search_path = ''`, explicit grants after `revoke all ...
from public, anon, authenticated, service_role, jobbot_agent, jobbot_scraper`. New tables get RLS with the foundation
pattern (owner = `jobbot_private.current_user_id()`, restrictive aal2 for `authenticated`).

### C: remove the in-app approval path (P3B-D-01). Migration `20261229000100_drop_approvals.sql`

- SQL (migration 20261228000200 is applied in production: do not edit it; drop in the new one): drop
  `public.answer_approval`, `jobbot_private.answer_approval_w`, `remote.consume_go`/its function name as defined,
  `public.approval_screenshot`, the `approvals_guard` trigger + function, tables `public.approval_media` and
  `public.approvals` (remove from the realtime publication first), and any grants/policies tied to them. Keep
  `commands`, `agents`, `documents`, `queue_command`, `cancel_command`. Read 20261228000200 for exact names.
- Python: delete `scripts/approvals.py` and its tests; remove the phone branch from `scripts/submit_gate.py`,
  `apply_tools approve --approval`, `verify_go`, the `--probe` phone refusal, packet line `Approval channel: app`,
  `guard_helpers.approval_channel()`/`APPROVAL_CHANNEL_ENV` and every caller (`apply_start.py`, `apply_tools.py`),
  the applier_guard screenshot allowance and its `scripts.approvals` deny rule, `jobbot/store/remote.py` approval
  functions, `scripts/agent.py` approval closing (`close_approvals`, `_close_approvals`) and their tests. The agent
  still records command outcomes. `tests/test_phone_mode.py`, `test_approvals_cli.py`, `test_submit_gate_pg.py`: delete
  or cut to what still applies (chat-mode gate tests stay and must still pass unchanged).
- Web: remove `ApprovalDetail.tsx`, the `/approvals/:id` route, Inbox's Approvals section, Today's approvals tile,
  the Shell badge's approvals part, `useApprovals`/`getApproval`/`answerApproval` in `api.ts`, `supabase.ts`,
  `fake.ts`, `seed.ts`, `queries.ts`, `remote.ts`, the realtime subscription to approvals, and their tests. Inbox
  shows Questions and Blocked jobs, with one line: "Submit approvals are answered in the Claude app." Regenerate
  `web/src/data/db-types.ts` with `python -m scripts.gen_types` (update its FUNCTIONS/TABLES lists).
- Docs owned by the lead (OPERATOR, ISSUES, plan, 3b spec note). Skill text was already cleaned in 3b.

### B: nightly encrypted backup. Migration `20261229000200_backup.sql`

- Role `jobbot_backup` (nologin noinherit, created like `jobbot_scraper` in the foundation migration; login +
  password are set by the setup command, not the migration). Grants: usage on `public`, `jobbot_private`; select on
  all tables and sequences in both schemas (and default privileges for future tables, so new tables are not
  forgotten). For every RLS table, a permissive `for select to jobbot_backup using (true)` policy, created by a
  `do` loop over `pg_tables where rowsecurity` in both schemas. Add the same loop pattern as a reusable function
  `jobbot_private.grant_backup_policies()` that later migrations call (document this in the migration header).
- `python -m scripts.db setup-backup [--env-file PATH] [--dry-run]`, modelled on `setup-scraper`: sets the login and a
  random password, writes `JOBBOT_BACKUP_PG_DSN` (session pooler, port 5432, so pg_dump works) into `.env` with the
  existing env writer, checks it with a read-only query, prints only names and shapes, never the value.
- `.github/workflows/backup.yml`: nightly (`15 7 * * *`) + `workflow_dispatch`; `concurrency: group: jobbot-backup`;
  needs secrets `JOBBOT_BACKUP_PG_DSN`, `BACKUP_AGE_RECIPIENT` (skip with a notice if either is missing). Steps:
  install `postgresql-client-17` (PGDG apt) and `age`; `pg_dump --format=custom --no-owner --no-privileges
  --enable-row-security -n public -n jobbot_private --exclude-table-data=public.pending_jobs`; restore check into a
  `postgres:17` service container (create stub `auth` schema/`auth.users`/`auth.uid()` and the roles the dump
  references, `pg_restore --no-owner`), then `python -m scripts.backup_check` compares per-table row counts between
  live (via the same DSN) and the restored copy and fails on any difference larger than rows written during the
  dump window (allow live >= restored); encrypt `age -r "$BACKUP_AGE_RECIPIENT"`; upload artifact
  `jobbot-backup-<UTC date>` (`retention-days: 14`). The plain dump is deleted before upload. No secret is echoed;
  `set +x` around DSN use.
- `scripts/backup_check.py` (counts, `--dry-run`) and `scripts/restore_backup.py` (laptop: `--file X.dump.age --key
  PATH --target-dsn DSN [--dry-run]`, decrypts with the local `age` binary to a temp file and runs pg_restore; refuses
  a target DSN that equals `JOBBOT_PG_DSN`/production host unless `--force-production`). Docs section in
  `docs/OPERATOR.md` is written by the lead from B's notes.
- Tests: offline unit tests for both scripts (fake subprocess), SQL test on the shared test Postgres that
  `jobbot_backup` can select every table (RLS on) and cannot insert/update/delete anything, and that
  `grant_backup_policies()` covers a newly created RLS table. A test that the workflow YAML has the exclude flag,
  retention 14, encryption before upload and no `echo` of secrets.

### M: maintenance in GitHub Actions. Migration `20261229000300_leases.sql`

- Table `jobbot_private.leases (name text pk, holder text not null, expires_at timestamptz not null)`; functions
  `jobbot_private.take_lease(p_name text, p_holder text, p_minutes int) returns boolean` (atomic: takes it when free
  or expired or already held by p_holder) and `jobbot_private.release_lease(p_name text, p_holder text) returns
  void`, security definer, granted to `jobbot_agent` and `jobbot_scraper` only. Lease name `jobs-writer`.
- `scripts/runlock.py`: when the Jobs backend is pg, taking the rating lock also takes the `jobs-writer` lease
  (holder `laptop:<host>:<pid>`, minutes = the lock's max age), released with the lock; a lease held by Actions makes
  the laptop wait/skip exactly as a busy local lock does today. Sheet backend: unchanged.
- `scripts/maintenance.py` (`python -m scripts.maintenance [--dry-run] [--only backfill,links,reprioritize,archive]`):
  takes the lease (holder `actions:<run id>`), runs, in order, `backfill_text --max 150 --max-minutes 12`,
  `backfill_text --resolve-links` (its usual caps), `sheet reprioritize`, `sheet archive`, each guarded (a failure
  logs a warning and the rest continue; exit non-zero if any failed), releases the lease. Skips with exit 0 and a
  notice when the lease is busy or `JOBBOT_STORE_JOBS` is not pg. Pause switch: honour the same pause state the
  laptop uses if it is in Postgres (`user_settings`/agent pause); if pause is only local, document that Actions
  maintenance ignores it (it writes no applications).
- `.github/workflows/maintenance.yml`: cron `40 10,14,18,22 * * *` (before the fresh rating runs at 09-ish local)
  + dispatch; `concurrency: group: jobbot-writer` (same group as the mirror); `if: vars.JOBBOT_CLOUD_STORE == 'pg'`;
  env like the scraper workflows (`JOBBOT_STORE_JOBS=pg`, `JOBBOT_STORE_RUNS=pg`, `JOBBOT_PG_DSN` from secret
  `JOBBOT_SCRAPER_PG_DSN`, Sheet secrets for tabs still in the Sheet). Verify the scraper role has the grants these
  steps need (select/update on `postings`, `user_jobs`; anything else they touch); add missing grants in the
  migration rather than switching roles.
- `scripts/run_rating.ps1`: keep its backfill/links/reprioritize/archive steps as the fallback, but skip
  backfill/links when the last Actions maintenance succeeded within 6 hours (record a `runs` row with source
  `maintenance` from `maintenance.py`, read it back cheaply). Laptop behaviour with the Sheet backend is unchanged.
- Tests: lease SQL tests on the shared test Postgres (take/expire/steal refused/release by holder only/role grants),
  runlock + lease unit tests with a fake store, maintenance orchestration with fakes, workflow YAML text test.

### P: web push (wave 2, after C). Migration `20261229000400_push.sql`

- Table `public.push_subscriptions (id bigint identity pk, user_id uuid default jobbot_private.current_user_id() fk,
  endpoint text unique not null, p256dh text not null, auth text not null, user_agent text not null default '',
  created_at timestamptz default now(), last_ok_at timestamptz, failures int not null default 0)`; RLS: authenticated
  inserts/selects/deletes its own (aal2); `jobbot_agent` select + update (last_ok_at, failures) + delete (gone
  endpoints, 404/410). RPC `public.save_push_subscription(p_endpoint text, p_p256dh text, p_auth text, p_user_agent
  text)` upserts by endpoint; `public.delete_push_subscription(p_endpoint text)`. Call
  `jobbot_private.grant_backup_policies()` if B's function exists at apply time (order migrations so it does).
- `scripts/webpush.py`: `keygen [--env-file PATH] [--dry-run]` creates a VAPID key pair, writes
  `VAPID_PRIVATE_KEY` and `VAPID_PUBLIC_KEY` to `.env` with the env writer and writes the public key to
  `web/src/push-key.ts` (`export const VAPID_PUBLIC_KEY = '...'`; public by design; committed). Refuses to overwrite
  an existing key unless `--rotate`. `send(title, message, url)` sends to every subscription of the agent's owner
  with `pywebpush` (add to `requirements.txt`, pinned), TTL 1 day, urgency normal; deletes 404/410 endpoints; never
  raises; returns counts. `test` subcommand sends one test push.
- `scripts/notify.py`: `push()` fans out to ntfy (when `NTFY_TOPIC`) and web push (when `VAPID_PRIVATE_KEY` and the
  pg store are configured); returns True if either channel sent. The tap URL for web push: the job URL as today, or,
  when `JOBBOT_APP_URL` is set and the push is about a job, `JOBBOT_APP_URL/jobs?job=<key>` (the drawer deep link the
  app already supports; check the route) — F may refine.
- Web: service worker push handler via workbox `importScripts: ['push-sw.js']` (file in `web/public/`), showing
  `title`/`body`, `data.url` opened on `notificationclick` (focus an existing client if open). Settings screen:
  "Notifications on this device" toggle: requests permission, subscribes with `VAPID_PUBLIC_KEY`, calls
  `save_push_subscription`; off unsubscribes + `delete_push_subscription`; shows the state and an iOS hint (install
  to home screen first). Fake backend support + tests. Regenerate db-types after C's regeneration.
- CSP: no new origins are needed for the page (push services are contacted by the browser itself); verify headers.

### F: speed (wave 2, after C, alongside P)

Input: `docs/perf/web_perf_review.md` (Sonnet review). F implements the ranked fixes the lead selects from it (the
lead adds the selected list here before F starts), with before/after measurements where possible and no egress
increase. File ownership is set by the lead when the list is known; F and P must not edit the same files at the same
time (P owns Settings, the service worker, push code; F owns the data layer and list/drawer screens; shared
`queries.ts`/`supabase.ts` edits are F's, P adds its two RPC calls in a separate file `web/src/data/push.ts`).

**Selected for F (lead, 2026-12-28; numbers are the report's table, see its "Lead measurements"):**
1. Drawer opens instantly from the list row (`placeholderData` from cached list rows; header, status and actions
   render at once; heavy fields show a small skeleton until the full row arrives). Target: open-to-paint < 20 ms.
2. No waterfall: documents and the description are requested in parallel with the row, from the URL key.
3. One RPC `public.job_detail(p_job_key text) returns jsonb` (row + documents list + description), migration
   `20261229000500_job_detail.sql` (security invoker, stable, owner checks via RLS as everything else; call
   `jobbot_private.grant_backup_policies()` is not needed: no new table); `getJob` uses it and seeds the
   `documents`/`description` caches. Fake backend mirrors it. Regenerate db-types after P (or coordinate: F runs
   `gen_types` last).
4. Prefetch on intent: pointer enter/focus/touchstart (debounced ~80 ms), j/k next/previous, and the top ~10 rows of
   the visible section once the list is idle, in ONE batched request (lean egress: under 60 KB per list load).
5. Persist the React Query cache in IndexedDB (`@tanstack/query-sync-storage-persister` or the async persister +
   `idb-keyval`; pinned), maxAge 24 h, only `jobs`/`counts`/`job`/`documents` metadata (never PDF bytes), buster =
   app version, cleared on sign-out; lists render from it at launch and revalidate in the background.
6. Realtime churn: coalesce `user_jobs` events (300-500 ms) and update the open drawer from the payload when its
   version is newer instead of refetching `select *` per event.
7. Route-level code splitting for non-Jobs screens (`React.lazy` + Suspense fallbacks).
8. `preconnect` + `dns-prefetch` for the Supabase origin, generated from `VITE_SUPABASE_URL` at build time (CSP
   unchanged).
Not now: count/paging changes and trigram search indexes (no gain at this size).
Measure before/after with Playwright on the fake backend (time from click to drawer header visible) and report
request counts per drawer open (target: 0 requests for a prefetched job, 1 otherwise).

## Subprojects and waves

- **Wave 1 (parallel):** **C** (cleanup), **B** (backup), **M** (maintenance). File sets are disjoint: C owns the
  approval code and web approval screens and `db-types.ts`; B owns `scripts/db.py` setup-backup additions,
  `scripts/backup_check.py`, `scripts/restore_backup.py`, `backup.yml`, its migration and tests; M owns `runlock.py`,
  `maintenance.py`, `maintenance.yml`, `run_rating.ps1`, its migration and tests. `scripts/db.py`: B only.
  `scripts/gen_types.py`: C only (P edits it in wave 2).
- **Wave 2 (parallel, after C):** **P** (push), **F** (speed).
- Lead: docs (OPERATOR sections, CLAUDE.md map lines, plan, ISSUES/BUILD_NOTES), review loop, inspection, go-live
  (user runs `scripts.db migrate` and `scripts.db setup-backup`, adds the GitHub secrets; lead runs `webpush keygen`,
  release).

Commits: each builder commits only its own files with `git add <paths>` then `git commit` (no pathspec commit, no
`-a`), message ending with the two attribution lines from the lead's prompt. ISSUES.md status flips are the lead's.

Tests: Python offline with the shared test Postgres (`JOBBOT_TEST_PG_DSN`, given in the prompt); web Vitest +
Playwright (fake backend). Builders run their own test files and ruff on their files; the full suite runs once in
review. No test may make a network call, start a real Claude session, PowerShell window, Task Scheduler change,
`age` or `pg_dump` against a real database (fake subprocess or the test Postgres only).
