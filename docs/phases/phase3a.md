# Phase 3a build spec: the hosted web app (triage from anywhere)

Parent plan: `docs/PLAN_HOSTED_APP.md` "Phase 3" (decisions in section 9), design: `docs/DESIGN_REVIEW_DASHBOARD.md`
section 2. Process: `docs/ENGINEERING_LOOP.md`, lessons in `docs/BUILD_NOTES.md`. Worktree `.claude/worktrees/phase3a`,
branch `phase3a`. `CLAUDE.md` rules hold (never read `.env`; no Anthropic API calls; Python 3.11 + pathlib; every
script `--dry-run`; tests offline; ruff 120).

Phase 3 is built in two halves. **3a (this spec)**: a web app (React + TypeScript + Vite, PWA) on Cloudflare Pages
that talks to Supabase directly: sign-in with password + TOTP (RLS already requires aal2), job sections and search,
job detail, the five job actions with Undo, answering questions, the Applied list, a health page, live updates, local
staging and a release script. **3b (later)**: the laptop agent and command queue (queue apply/resume sessions from
the phone), resume viewer, moving non-Claude jobs to Actions, encrypted backups, web push.

Decisions: sign-in is **email + password + TOTP** (not email OTP: Supabase's free mail sending is rate-limited; the
user already has a password). The rules for user-facing transitions move into **SQL functions** that mirror
`jobbot/jobqueue.py` exactly, proven by parity tests; the local dashboard keeps calling jobqueue for now.

## Fixed interfaces

### Database (migration `supabase/migrations/20261227000200_web.sql`, owned by subproject S)

- `public.jobs_board` view, `with (security_invoker = true)` so RLS applies, one row per user_jobs row of the caller
  (no description): `posting_id bigint, job_key, company, title, location, region, url, ats, source, apply_channel,
  posted_at text, scraped_at text, salary_min text, salary_max text, salary_currency text, status text,
  fit_score numeric, pay_score numeric, priority numeric` (each `null` when the text is not a number),
  `fit_notes, must_haves, nice_to_haves, missing_reqs, tailor_decision, coverage, resume_file, cover_letter_file,
  apply_notes, needs_human_reason, confirmation, outcome, outcome_date, my_notes, rated_at` (text),
  `applied_at timestamptz` (null when not parseable), `hot boolean` (hot cell non-empty), `archived boolean`,
  `section text`, `version int, updated_at timestamptz`.
  `section` mirrors `scripts/dashboard.py collect()`: `hot` (status ready/manual and hot), `top_fit` (ready/manual,
  not hot, fit >= top_fit_min), `ready`, `manual` (the rest of those statuses), `needs` (needs_human), `applied`,
  `below` (rated and fit >= 5; the dashboard's "top 50" cut is the client's job), `new`, `other` (everything else,
  incl. skip/expired). Archived rows keep their section by status (applied stays `applied`).
  `top_fit_min` comes from `user_settings.targets ->> 'top_fit_min'` (default 9 when unset).
- `public.user_settings` gains nothing new; `scripts/sync_settings.py [--dry-run]` upserts the caller's
  `targets` subset `{top_fit_min, min_fit_ready, min_fit_tailor}` from `jobqueue.get_targets()` (agent DSN).
- Transition functions, all `security invoker` (RLS applies), `set search_path = ''`, execute granted to
  `authenticated` and `jobbot_agent` only, each returning `text` = the new status:
  `public.mark_applied(p_job_key text)`, `public.mark_not_interested(p_job_key text)`,
  `public.mark_manual_only(p_job_key text)`, `public.back_to_ready(p_job_key text)`, `public.undo_last(p_job_key
  text)`. Each changes exactly the columns, with exactly the values, that `jobqueue.mark_manual_applied`,
  `mark_not_interested`, `mark_manual_only`, `mark_back_to_ready` and the dashboard's `_do_undo` + `restore_row`
  change (same allowed source statuses, same `apply_notes`/`fit_notes` text, same timestamps format
  `YYYY-MM-DDTHH:MM:SSZ` UTC), on the caller's active (not archived) row. Errors: unknown job_key → SQLSTATE
  `P0002`; status not allowed → `55000` with jobqueue's message text. Each writes one `job_events` row whose
  `detail` has the same shape the dashboard's event store writes (`{"time", "action", "job_key", "prior": {<the
  UNDO_COLUMNS values before>}, "after_status"}`, action names `applied`, `skip`, `manual`, `ready`, `undo`), with
  `before`/`after` jsonb and actor `web` (`current_user = 'authenticated'`) or `agent`. `undo_last` takes the
  latest event of those four actions for that job_key, refuses (`55000`) if the row's status is no longer its
  `after_status`, restores `prior`, logs `undo`. So Undo works across the dashboard and the web app.
- Realtime: `public.user_jobs`, `public.questions`, `public.runs` added to the `supabase_realtime` publication
  (create the publication in `supabase/tests/shim.sql` if missing; RLS filters change events per user).
- `scripts/gen_types.py [--check]`: introspects a database (admin DSN or the test Postgres) and writes
  `web/src/data/db-types.ts` (row types for `jobs_board`, `questions`, `runs`, `postings` description lookup, and
  the function names/args). `--check` exits 1 when the committed file differs (used by tests).

### Web app data contract (`web/src/data/api.ts`, written by W1 exactly like this; W2 codes against it)

```ts
export type Section = 'hot' | 'top_fit' | 'ready' | 'manual' | 'needs' | 'applied' | 'below' | 'new' | 'other';
export type JobAction = 'applied' | 'skip' | 'manual' | 'ready' | 'undo';
export interface JobRow { posting_id: number; job_key: string; company: string; title: string; location: string;
  region: string; url: string; ats: string; source: string; posted_at: string; scraped_at: string;
  salary_min: string; salary_max: string; salary_currency: string; status: string; fit_score: number | null;
  pay_score: number | null; priority: number | null; fit_notes: string; must_haves: string; nice_to_haves: string;
  missing_reqs: string; tailor_decision: string; coverage: string; resume_file: string; cover_letter_file: string;
  apply_notes: string; needs_human_reason: string; confirmation: string; outcome: string; outcome_date: string;
  my_notes: string; applied_at: string | null; hot: boolean; archived: boolean; section: Section; version: number;
  updated_at: string }
export interface QuestionRow { id: number; job_key: string; company: string; question: string; field_type: string;
  options: string; answer: string; asked_at: string; answered_at: string | null; copied_to_bank: boolean }
export interface RunRow { id: number; run_at: string; mode: string; slot: string; status: 'ok' | 'error';
  note: string; rows_written: number; errors: string; duration_s: number }
export interface DataApi {
  listJobs(opts?: { sections?: Section[]; includeArchived?: boolean }): Promise<JobRow[]>;
  jobDescription(postingId: number): Promise<string>;
  act(jobKey: string, action: JobAction): Promise<string>;          // resolves to the new status
  listQuestions(opts?: { openOnly?: boolean }): Promise<QuestionRow[]>;
  answerQuestion(id: number, answer: string): Promise<QuestionRow>;
  listRuns(limit?: number): Promise<RunRow[]>;
  subscribe(onChange: (table: 'user_jobs' | 'questions' | 'runs') => void): () => void;  // returns unsubscribe
}
export interface AuthApi {
  session(): Promise<{ email: string; aal: 'aal1' | 'aal2'; hasTotp: boolean } | null>;
  signIn(email: string, password: string): Promise<void>;
  enrollTotp(): Promise<{ factorId: string; qrSvg: string; secret: string }>;
  verifyTotp(factorId: string, code: string): Promise<void>;      // enroll confirm or sign-in challenge
  signOut(scope: 'local' | 'global'): Promise<void>;
  onChange(cb: () => void): () => void;
}
```

Amended in review round 1 (egress, P3A-R1-02/03): `DataApi` also has `jobsByPostingIds`, `getJob`, `countJobs` and a
`JobsQuery` (lean list columns, active rows by default), and `subscribe` passes the changed ids; see `web/src/data/api.ts`.

Two implementations: `SupabaseApi`/`SupabaseAuth` (supabase-js v2; `act` calls the five RPCs; `subscribe` uses one
Realtime channel with `postgres_changes` on the three tables) and `FakeApi`/`FakeAuth` (in-memory, seeded with
realistic sample rows, same semantics incl. errors; used by unit tests, Playwright and `npm run demo`). The app picks
Fake when `VITE_FAKE_BACKEND=1`.

### Web app technical frame (W1)

`web/` with pinned `package.json` + `package-lock.json`: React 18+, TypeScript strict, Vite, TanStack Query,
`@supabase/supabase-js` v2, Tailwind CSS, Radix UI primitives (only those used), `vite-plugin-pwa`, Vitest +
Testing Library, Playwright (Chromium only), ESLint. Env: `VITE_SUPABASE_URL`, `VITE_SUPABASE_PUBLISHABLE_KEY` (from
`web/.env.local`, git-ignored, written by `scripts/web_env.py` from the repo `.env` keys `SUPABASE_URL` and
`SUPABASE_PUBLISHABLE_KEY`; the publishable key is browser-safe by design). Security headers: a build step writes
`dist/_headers` (Cloudflare Pages format) with a strict CSP (`default-src 'self'`; `connect-src 'self'` + the
Supabase https and wss origins from `VITE_SUPABASE_URL`; no inline scripts; `frame-ancestors 'none'`), HSTS,
`Referrer-Policy: no-referrer`, `X-Content-Type-Options: nosniff`, minimal `Permissions-Policy`. `npm run staging` =
production build + `vite preview` on `127.0.0.1:4173` serving the same headers. Untrusted text (postings, notes) is
rendered as text only (no `dangerouslySetInnerHTML`); links only http(s), `rel="noopener noreferrer"`.

### Design direction (W1 tokens and components, W2 screens)

Follow the review's target concept (section 2): one job = one record; views are filters; Today / Jobs / Inbox
(questions + blocked jobs) / Applied / Health / Settings; a job drawer; on phones a bottom tab bar, cards and 44 px
touch targets. Keep the local dashboard's identity (dark red accent on near-black, with a light theme via
`prefers-color-scheme`), WCAG AA contrast, status colours always with text labels, optimistic updates with an undo
toast at the bottom, keyboard triage on desktop (j/k move, a applied, x not interested, m manual only, r back to
ready, z undo, / search, o open the posting), clear empty / loading / error / offline states.

## Subprojects

Wave 1 (parallel, independent): **S**, **R**, **W1**. Wave 2: **W2** after W1 is merged. A shared test Postgres runs
for the build (DSN in your brief) for every pytest run.

### S: database functions, views, settings sync, types

Files: `supabase/migrations/20261227000200_web.sql`, `supabase/tests/shim.sql` (only the publication addition),
`scripts/sync_settings.py`, `scripts/gen_types.py`, `web/src/data/db-types.ts` (generated), `tests/test_web_sql.py`,
`tests/test_sync_settings.py`, `tests/test_gen_types.py`. Read `jobbot/jobqueue.py` (`UNDO_COLUMNS`,
`NOT_INTERESTED_NOTE`, `MANUAL_ONLY_FROM`, `BACK_TO_READY_FROM`, the four `mark_*` functions, `restore_row`, and
helpers they call such as `_segments`, `_join`, `back_status`) and `scripts/dashboard.py` (`collect`, `_do_undo`).
Tests: **parity** — seed identical rows, run each jobqueue function through a HybridSheet (phase 2,
`JOBBOT_STORE_JOBS=pg`) on one database and the SQL function on another (or the same row reset), compare all 47
values (timestamps compared to the minute); `jobs_board.section` equals the section `dashboard.collect` puts each row
in for a seeded mix; RLS: the functions do nothing for another user's rows, need aal2, anon cannot execute; undo
across sources (a dashboard-style event written by the events store is undone by `undo_last`).

### R: release, staging env, CI for the web app

Files: `scripts/release_web.py`, `scripts/web_env.py`, `.github/workflows/web.yml`, `tests/test_release_web.py`,
`tests/test_web_env.py`, `.gitignore` (add `web/node_modules`, `web/dist`, `web/.env.local`, `web/test-results`,
`web/playwright-report`).
- `python -m scripts.release_web [--dry-run]`: refuses unless on `main` with a clean tree and `origin/main` equal to
  HEAD; runs `npm ci`, `npm run lint`, `npm test`, `npm run build` in `web/` (a failing step stops it); then
  fast-forwards the `release` branch to `main` (creates it from main if missing) and pushes `release` only. Dry run:
  prints the steps and the commits `release` would gain, changes nothing. Tests mock subprocess (no npm, no network).
- `python -m scripts.web_env [--dry-run]`: writes `web/.env.local` with `VITE_SUPABASE_URL` and
  `VITE_SUPABASE_PUBLISHABLE_KEY` from the repo `.env` via python-dotenv (never printing values; prints which keys
  were written or missing); refuses to write a key whose name looks secret (`service`, `secret`).
- `web.yml`: on pushes and PRs touching `web/**`: Node LTS, `npm ci`, lint, unit tests, build with
  `VITE_FAKE_BACKEND=1`, Playwright smoke (`npm run e2e`) against the fake backend; upload the Playwright report only
  on failure.

### W1: web app foundation (needs Node; starts when Node is installed)

Files: everything under `web/` except `web/src/screens/**` and `web/src/data/db-types.ts`. Scaffold and config as
in the technical frame; `src/data/api.ts` (the contract above), `src/data/supabase.ts`, `src/data/fake.ts` (+ seed),
`src/data/queries.ts` (TanStack Query hooks: `useJobs`, `useJobDescription`, `useAct` with optimistic update and
rollback, `useQuestions`, `useAnswer`, `useRuns`, Realtime → query invalidation); `src/auth/` (sign-in, TOTP enroll
with QR, TOTP challenge, an aal2 gate that shows nothing else until verified, sign out / sign out everywhere);
`src/ui/` design system (tokens, Button, IconButton, Badge/StatusPill, Checkbox, Toast + toaster with Undo,
Drawer/Sheet, Tabs, ListRow/Card, EmptyState, Spinner, Kbd, Dialog) with light/dark themes; `src/app/` (router, app
shell: desktop top bar + left nav, phone bottom tabs, offline banner, error boundary), placeholder routes for the six
screens; PWA (manifest, icons, service worker caching the app shell only, never Supabase responses); headers build
step; `npm run dev|build|staging|demo|test|e2e|lint`; unit tests for api fake semantics, queries (optimistic +
rollback), auth gate, toaster; one Playwright smoke (sign in on the fake backend → shell visible).

### W2: screens (wave 2)

Files: `web/src/screens/**`, their tests, and additions to Playwright specs. Today (counts, Hot and Top fit lists,
Needs you), Jobs (section filter chips, search, sort by priority/fit/posted, top-50 cut for `below`, archived toggle),
job drawer (all fields, description on demand, posting link, actions), Inbox (open questions with inline answer +
needs_human jobs with reasons), Applied (pipeline list with dates, weekly counts), Health (last runs, last scraper
run age, errors), Settings (theme, sign out everywhere, MFA status). Keyboard shortcuts, optimistic actions with undo
toasts, card layout on phones. Playwright: triage a job with keys, answer a question, undo, phone viewport smoke.

## After the build (lead)

`CLAUDE.md`, `docs/OPERATOR.md` (web app section, staging, release, env), review/fix loop, inspection; then the
user's Cloudflare steps and the first release.
