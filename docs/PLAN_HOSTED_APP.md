# Plan: from Google Sheet to Supabase and a hosted, phone-ready JobBot

Status: **approved 2026-12-25 (decisions in section 9).** In progress: phase 0 (dashboard quick wins), then phase 1.

Priorities, in order: **security** (it holds a real person's job search and personal data), **maintainability**
(one place for each rule, typed, tested), **performance** (every click feels instant), **scalability** (the data model
is multi-user from day one, even while there is one user).

Goal state: the laptop only has to be on for Claude Code sessions (rating, tailoring, supervised applying). Everything
else (scraping, the dashboard, answering questions, queueing applications, notifications, backups) runs in the cloud
on free tiers, and the user can sign in from a phone.

---

## 1. Where we are today

| Piece | Today | Problem |
|---|---|---|
| Records | Google Sheet: Jobs (~1.2k live rows), Archive (~2.5k), Questions, Outreach, Runs | ~60 reads/min quota shared by everything; 1-2 s per write; rows addressed by row number (`_verify_rows` guards against moves); state packed into strings (`apply_notes` segments such as `manual:`, `claimed:`, `ready:user`); no transactions; the 30-day Archive move hides old rows from counts |
| Dedup history | Supabase table `pending_jobs` (scraper, GitHub Actions) | Fine; the only Supabase use today |
| Dashboard | Local Python server on the laptop (`scripts/dashboard.py`, 1.6k lines, server-rendered HTML + inline JS) | Laptop must be on; no phone access; polls; cannot answer questions |
| Scraper | GitHub Actions (`ats_poll.yml`, `boards.yml`) | Fine; writes to the Sheet and `pending_jobs` |
| Claude work | Claude Code sessions on the laptop: `/rate-jobs` (Task Scheduler), `/retailor`, `/apply-batch` in Chrome, `/find-contacts`, `/weekly-audit` | Stays on the user's machine with their own Claude Code (decided); an opt-in Claude API executor is added in phase 4 |
| Business rules | `jobbot/jobqueue.py` (2k lines): statuses, claims, undo, reserve-manual, archive | Tied to Sheet mechanics (A1 ranges, row numbers) |
| Tests | 813 offline tests with fake gspread | Must stay offline-by-default |

Repository visibility: **public**. Consequences: no secret, personal data or private URL may ever be committed; the
web app's source is public (fine: security must come from auth + Row Level Security, never from obscurity); GitHub
Actions artifacts of a public repo are downloadable by others, so backups must be encrypted before they leave a job.

---

## 2. Target architecture

```
                 ┌──────────────────────── Cloud (free tiers) ────────────────────────┐
 phone / desktop │  Cloudflare Pages: static web app (PWA)                              │
 browser ───────►│     │  HTTPS, strict CSP, optional Cloudflare Access gate           │
                 │     ▼                                                                │
                 │  Supabase                                                            │
                 │   • Auth (email OTP + TOTP MFA, sign-ups disabled)                   │
                 │   • Postgres: postings, user_jobs, questions, events, commands, ...  │
                 │     Row Level Security on every table; rules as SQL functions (RPC)  │
                 │   • Realtime: live updates to the app (no polling)                   │
                 │   • Storage: private buckets (resumes, cover letters, backups)       │
                 │   • Edge Functions: only where a secret is needed (push notification)│
                 │  GitHub Actions: scraper, posting-text backfill, notifications,      │
                 │   nightly encrypted backup, DB migrations, CI                        │
                 └──────────────────────────────▲────────────────────────────────────────┘
                                                │ least-privilege DB role, pooled connection
                 ┌──────────── Laptop (only when on) ─┴──────────────────────────────────┐
                 │  jobbot agent (Task Scheduler at logon, hidden): heartbeat, runs      │
                 │  queued commands (apply / tailor sessions), uploads PDFs, syncs the   │
                 │  answer bank. Claude Code sessions: rating, tailoring, applying.      │
                 └───────────────────────────────────────────────────────────────────────┘
```

Key decision: **no always-on application server.** The web app is static files on a CDN, and it talks to Supabase
directly with the signed-in user's token. Every user action is either a row update allowed by RLS or a call to a
Postgres function that enforces the business rule. This is why hosting can be free and why nothing sleeps or
cold-starts: Cloudflare serves the files, Supabase is the backend.

### Why these services

| Need | Choice | Why | Alternatives considered |
|---|---|---|---|
| Database | **Supabase Postgres** (existing project) | Already used by the scraper; real transactions, indexes, constraints; Auth + RLS + Realtime + Storage in one place, all free at this size | Neon (Postgres only; would need separate auth/storage), Firebase (document model fits a relational job/status/user schema badly), self-hosted Postgres (upkeep) |
| Web hosting | **Cloudflare Pages** | Free static hosting with unlimited bandwidth on all plans, 500 builds/month, `_headers` file for CSP/security headers, pairs with Cloudflare Access | GitHub Pages (works for a public repo but no header control or access gate), Vercel Hobby / Netlify free (good, but no reason to split vendors) |
| Extra login gate (optional) | **Cloudflare Access** free plan (up to 50 users) | An email-OTP wall in front of the whole site, before any app code loads: defence in depth while there is a single user | None needed later if MFA + RLS are proven |
| Server-side compute | **Postgres functions** first, **Supabase Edge Functions** only when a secret is needed | Rules live next to the data; no server to host | Cloudflare Workers (fine, but another place for logic) |
| Scheduled non-Claude jobs | **GitHub Actions** (already used) | Free for public repos, already holds the scraper secrets | Supabase cron (pg_cron) for pure-SQL maintenance jobs |
| Always-on Python hosts (Render, Koyeb, etc.) | **Not needed** | Free tiers of such hosts typically sleep when idle, which is exactly the slowness we are removing | |

Free-tier facts that shape the plan (checked 2026-12-25; re-check before relying on them):
- Supabase Free: 2 active projects, **500 MB database** and **1 GB file storage** per project; a project is **paused
  after a week of low activity** (the daily scraper keeps it active; the agent heartbeat adds more). Plan on **no
  backups you can rely on** at the Free tier: we take our own (section 6.6).
- Supabase is replacing the legacy `anon` / `service_role` keys with **publishable** / **secret** keys (deprecation of
  the legacy keys around end of 2026 / early 2027). New code uses the new keys from the start.
- Cloudflare Pages Free: unlimited bandwidth and requests, 500 builds/month, 1 concurrent build, 20k files per site.
- Cloudflare Access Free: up to 50 users, 24 h log retention.

Size estimate: ~4k job rows today, with descriptions averaging a few KB, is ~20-40 MB/year of postings. With a
retention rule (section 3.4) this stays far below 500 MB for years for one user. Resume PDFs are ~60 KB each:
400 PDFs ~ 25 MB of the 1 GB storage.

---

## 3. Data model (multi-user shaped from day one)

Principle: **a posting is shared, a user's relationship to it is private.** The scraper writes a posting once; each
user has their own rating, status, resume and notes for it. With one user nothing changes in practice, but phase 4
becomes configuration instead of a rewrite.

### 3.1 Tables (abridged; full DDL goes in `supabase/migrations/`)

```sql
-- shared, written by the scraper
postings (
  id            bigint generated always as identity primary key,
  job_key       text unique not null,          -- e.g. greenhouse:123, workday:tenant:R1
  company, title, location, region, url, source_url, ats, source, apply_channel text,
  posted_at, scraped_at timestamptz,
  salary_min, salary_max numeric, salary_currency, salary_interval, salary_source text,
  flags text[], description text, description_fetched_at timestamptz,
  is_priority boolean, yc_batch text,
  search_vector tsvector generated always as (...) stored     -- server-side search
)

-- private, one row per (user, posting)
user_jobs (
  user_id uuid references auth.users, posting_id bigint references postings,
  status job_status not null default 'new',   -- enum: new, rated, ready, applying, applied, needs_human, manual, skip, expired
  fit_score, pay_score, priority numeric, hot boolean, hot_notified_at timestamptz,
  fit_notes, must_haves, nice_to_haves, missing_reqs jsonb/text,
  variant, tailor_decision, coverage text,
  resume_path, cover_letter_path text,       -- Storage object paths, never public URLs
  manual_reason manual_reason,               -- enum: user, daily_pick, referral, company_rule (was apply_notes "manual:...")
  pinned_ready boolean default false,        -- was "ready:user"
  claimed_by text, claimed_at timestamptz,   -- was "claimed:..."; set only by claim_job()
  needs_human_reason text, applied_at timestamptz, confirmation text, record_path text,
  outcome text, outcome_date date, my_notes text, rated_at timestamptz,
  version int not null default 1,            -- optimistic locking: every update bumps it
  updated_at timestamptz not null default now(),
  primary key (user_id, posting_id)
)

job_events (           -- append-only audit log + undo source (replaces logs/dashboard_actions.jsonl)
  id bigint identity pk, user_id uuid, posting_id bigint, action text, actor text,  -- 'web', 'agent', 'rating', 'apply'
  before jsonb, after jsonb, at timestamptz default now()
)

questions (id, user_id, posting_id null, question, field_type, options text[], answer, answered_at, synced_to_bank_at, asked_at)
answer_bank (id, user_id, question_norm, question, answer, source, updated_at)     -- phase 3; md file stays the applier's input until then
outreach (id, user_id, posting_id, name, role, profile_url, tie, channel, email, ..., status, gmail_draft_id, ...)
runs (id, user_id null, mode, slot, started_at, finished_at, status, cost_usd, turns, rows_written, errors, note)
ats_accounts (user_id, site, created_at)                 -- the "accounts needed" ledger
commands (id, user_id, kind, payload jsonb, status, created_at, picked_at, finished_at, result jsonb)  -- laptop queue
agents (user_id, agent_id, last_seen_at, version)        -- "laptop online?" for the app
user_settings (user_id pk, targets jsonb, search jsonb)  -- phase 4 (targets.yaml / search.yaml per user)
seen_history -> keep `pending_jobs` as is in phase 1; fold into postings in phase 2
```

### 3.2 Rules live in one place

User-facing transitions become **Postgres functions** called by both the web app and the Python scripts, so the
rule exists exactly once:

`mark_applied`, `mark_not_interested`, `mark_manual_only`, `back_to_ready`, `undo_last(posting)`,
`claim_jobs(keys[], session)` (atomic `update ... where status in ('ready','manual') ... returning`),
`release_claim`, `answer_question`, `queue_command`.

Each one: checks `auth.uid()` ownership, checks the allowed `from` statuses, bumps `version`, writes a `job_events`
row with `before`/`after`, all in one transaction. Undo = apply the last event's `before`.

Batch pipeline logic (rating import, tailor plan, reprioritize, reserve-manual, retention) stays in **Python**,
operating through the storage layer with set-based SQL, because it is large, already tested, and runs only from
scripts.

### 3.3 Indexes and queries
- `user_jobs (user_id, status, priority desc)`; `user_jobs (user_id, hot) where hot`; `postings (job_key)` unique;
  `postings using gin (search_vector)`; `job_events (user_id, posting_id, at desc)`.
- The app reads through a few **views** (`v_dashboard_sections`, `v_counts`) so the frontend never re-implements
  grouping rules; counts include every applied row ever (no Archive problem).

### 3.4 Retention instead of an Archive tab
Rows never move. A weekly job clears `description` of `skip`/`expired` postings older than 30 days (the key and
company/title stay for dedup), keeping the database small. Applied rows are kept forever.

---

## 4. Security model

Threats that matter for a single-user app holding personal data: account takeover, leaked keys, data readable by
anyone (misconfigured RLS or public buckets), and the injection paths the repo already guards against (job postings
are untrusted text).

1. **Authentication.** Supabase Auth with email one-time code, **TOTP MFA required** (authenticator app on the
   phone). Public sign-ups **disabled**; the user account is created once from the Supabase dashboard. Short access
   tokens, refresh-token rotation on (Supabase default), "sign out everywhere" button.
2. **MFA enforced in the database, not just the UI:** every table gets a `restrictive` RLS policy requiring
   `(auth.jwt() ->> 'aal') = 'aal2'`, so a stolen password alone reads nothing.
3. **Row Level Security on every table, deny by default.** Owner policies `user_id = auth.uid()`. Shared `postings`
   are readable by authenticated users only. Automated test: a second test user can read none of the first user's
   rows (runs in CI).
4. **Keys.** The browser gets only the **publishable** key (safe by design with RLS). The **secret** key is never in
   the browser or the repo; it lives only in GitHub Actions secrets for the scraper and in local `.env` if needed.
   Python scripts on the laptop use a dedicated Postgres role `jobbot_agent` (login, **no BYPASSRLS**, grants only on
   app tables, policies scoped to its owner) through the Supabase connection pooler; the scraper uses its own role
   `jobbot_scraper` that can only upsert `postings` and the seen history. A leaked agent password cannot touch auth,
   storage config or other users. Rotation is documented in OPERATOR.md.
5. **Optional outer gate:** Cloudflare Access (email OTP) in front of the site while there is one user. It costs one
   extra code roughly once a month per device; recommended until phase 4.
6. **Browser hardening** (`_headers`): strict Content-Security-Policy (`default-src 'self'`; `connect-src` only the
   Supabase project), no third-party scripts or fonts, `frame-ancestors 'none'`, HSTS, `Referrer-Policy: no-referrer`,
   `Permissions-Policy` minimal. Dependencies pinned with lockfile, Dependabot alerts on.
7. **Untrusted text stays inert.** Posting descriptions and notes are rendered as text, never HTML (React escapes by
   default; no `dangerouslySetInnerHTML`). Links are allow-listed to http(s) (as `safe_url` does today).
8. **Storage.** Private buckets only (`resumes/{user_id}/...`, `backups/`); the app shows files through
   **signed URLs valid ~60 s**; storage RLS mirrors table RLS.
9. **No personal data in URLs or logs.** IDs in URLs are numeric posting IDs, never names or emails. `job_events` is
   the audit trail; auth logs are Supabase's.
10. **Commands from the phone are bounded.** The agent only executes an allow-list of command kinds with validated
    payloads (job keys matched against the user's rows, max counts as today: 10 to apply, 25 to tailor). Applying
    still stops before Submit and needs the user at the laptop: queueing never submits anything on its own.
11. **Backups encrypted** with `age` before leaving the GitHub runner (public repo), private key only on the laptop.

---

## 5. Engineering approach (maintainability)

- **Storage layer:** new package `jobbot/store/` with a typed `Protocol` (`JobStore`, `QuestionStore`, ...) and
  dataclasses (`Job`, `Question`, `Event`). Three backends: `SheetStore` (wraps today's code, for the transition),
  `PgStore` (psycopg 3 over the pooler, explicit transactions), `MemoryStore` (tests). Backend chosen per entity by
  config (`JOBBOT_STORE=sheet|pg`, overridable per table during migration). Scripts and skills call the store, never
  gspread or SQL directly.
- **Tests stay offline by default:** a shared **contract test suite** runs against `MemoryStore` and the fake-gspread
  `SheetStore` in every `pytest` run; the same suite runs against real Postgres (local `supabase start` or a Postgres
  service container in CI) behind a `pg` marker. RLS and SQL-function tests run in CI only (pgTAP or pytest with
  `set role authenticated` + JWT claims). Existing 813 tests keep passing at every step.
- **Migrations as code:** `supabase/migrations/*.sql` via the Supabase CLI, reviewed in PRs, applied by a GitHub
  Action on merge (or `supabase db push` manually); never click-ops schema changes. Types for the web app are
  generated from the schema (`supabase gen types typescript`), so a column rename breaks the build, not production.
- **Web app stack:** TypeScript, Vite, React, TanStack Query (cache + optimistic updates), supabase-js, Tailwind +
  Radix primitives (accessible components), vite-plugin-pwa (installable, offline shell). Lives in `web/`. Unit tests
  with Vitest, end-to-end with Playwright against a local Supabase. Final framework choice is open (section 9).
- **One repo:** `jobbot/` (Python), `scripts/`, `web/`, `supabase/`, `docs/`. CLAUDE.md and OPERATOR.md updated each
  phase (new commands, keys, runbooks).
- **Feature flags + reversible steps:** every phase has a rollback that is one config flip plus a documented command.

### Performance targets
| Metric | Today | Target |
|---|---|---|
| Button click to visible result | 0.3 s to 45+ s (Sheet quota backoff) | < 100 ms visible (optimistic), < 300 ms confirmed (one RPC) |
| Outside change (apply session marks applied) to screen | 4-20 s polling | < 1 s (Realtime) |
| App open on phone (4G, warm) | n/a (laptop only) | < 1.5 s to usable (CDN + service worker cache) |
| Script claim / status write | 1-2 s, quota-bound | single-digit ms in a transaction |
| Sheet reads per minute | ~6 baseline + bursts | 0 |

---

## 6. Phases

Each phase ends in a working system. Estimates are Claude Code sessions of the size we have been doing.

Each phase opens with **Your actions**: the steps only the user can do (accounts, sign-ins, keys, settings in other
services, approvals). Claude cannot create accounts, handle passwords or keys, or change security settings in other
services, so the rest of a phase waits on these. Secrets go straight into the local `.env` or the service's own
settings page, never into chat or a commit.

### Phase 0 — Dashboard quick wins (1 session)

> **Your actions:** none to start. Keep the dashboard running (it restarts itself on code changes) and try each change
> when told; say what to keep or undo.

The quick wins in `docs/DESIGN_REVIEW_DASHBOARD.md` section 3, on the current local dashboard (`scripts/dashboard.py`).

### Phase 1 — Foundation, plus Questions, Runs and accounts on Supabase (2-3 sessions)

> **Your actions** (Claude builds and tests everything else offline first; these unblock the live switch):
> 1. Supabase dashboard, the existing project: **Authentication → Sign In / Providers**: turn off "Allow new users to
>    sign up" (keep Email on). **Authentication → Multi-Factor**: check TOTP is enabled.
> 2. **Authentication → Users → Add user**: create your own user with your email ("Auto Confirm User" on; keep the
>    password in your password manager). Claude cannot create accounts.
> 3. Copy the **Session pooler** connection string for the `postgres` user (the **Connect** button; reset the database
>    password under Database settings if you don't have it) into the local `.env` as `JOBBOT_PG_ADMIN_DSN=...`.
>    Not in chat. It is used only by the one-time setup command, never by GitHub or scheduled runs.
> 4. Run `! python -m scripts.db setup` once: it applies the migrations, creates the `jobbot_agent` login with a random
>    password, links it to your user, and writes `JOBBOT_PG_DSN` into `.env` (it prints no secret).
> 5. GitHub repository → **Settings → Advanced Security**: check that secret scanning and push protection are on.
> 6. Say go: Claude runs the record migration (dry run first, then real, and shows the counts), then you switch the
>    backend with `! python -m scripts.db use pg` (rollback: `! python -m scripts.db use sheet`).

1. **Supabase project setup** (reuse the existing project): enable the new API keys, MFA (TOTP), disable sign-ups,
   create the user, create roles `jobbot_agent` and `jobbot_scraper`. Secrets: local `.env` (never read by Claude,
   per the existing deny rule) and GitHub secrets.
2. **Schema migration v1:** all tables from section 3 (even those filled later), enums, RLS + restrictive MFA policies,
   indexes, the SQL functions for questions and events. CI job that applies migrations to a throwaway Postgres and
   runs RLS tests.
3. **`jobbot/store/`** with the Protocol, `MemoryStore`, `SheetStore` (adapter over today's `Tab`), `PgStore` for
   questions/runs/accounts/events. Contract tests.
4. **Move Questions, Runs, ats_accounts and the dashboard action log** to Postgres: `sheet add-question`,
   `log-run`, bank-sync, the accounts ledger and the dashboard read and write through the store.
5. **One-time migration script** `python -m scripts.migrate questions|runs|accounts [--dry-run]`: idempotent upserts,
   prints counts and a checksum per table, never deletes from the Sheet.
6. **Interim win:** the local dashboard gets an answer box for open questions (writes through the store; bank-sync
   copies to `answer_bank.md` and moves jobs back to ready, as today).

Exit criteria: no code path reads Questions/Runs from the Sheet; questions answerable from the dashboard; all tests
green; RLS test proves a second user sees nothing. Rollback: `JOBBOT_STORE_QUESTIONS=sheet`.

### Phase 2 — Jobs cutover (3-5 sessions)

> **Your actions:**
> 1. Run `! python -m scripts.db setup-scraper` (creates the `jobbot_scraper` login and writes its connection string
>    into `.env`), then copy that value into the GitHub repository secret `JOBBOT_SCRAPER_PG_DSN` (Settings → Secrets
>    and variables → Actions). After the cutover is verified, delete the old `SUPABASE_SERVICE_KEY` secret.
> 2. Pick the cutover evening; scheduled runs are paused for about an hour.
> 3. Read the verification report (counts per status, checksums, 20 spot-checked rows) and say go before the switch.
> 4. During the soak week, use the dashboard as usual and report anything that looks wrong.

1. **`postings` + `user_jobs` live:** the scraper (GitHub Actions) upserts postings by `job_key` with the
   `jobbot_scraper` role; `pending_jobs` history is folded into postings (dedup reads one table).
2. **Port `jobqueue.py` operations** to the store: the user-facing transitions call the SQL functions (section 3.2);
   batch operations (import-ratings, export-new, export-tailor-backlog, reprioritize, reserve-manual, retention) run
   as set-based SQL through `PgStore`. `apply_notes` segments become typed columns (`manual_reason`, `pinned_ready`,
   `claimed_by`, ...). Row-number logic (`_row`, `_verify_rows`) disappears; optimistic locking uses `version`.
3. **Skills and scripts unchanged at the command line:** `scripts.sheet` subcommands keep their names and outputs (the
   rate-jobs / apply-batch / retailor skills keep working), only the backend changes. Rename to `scripts.jobs` later,
   with aliases.
4. **Cutover runbook** (one evening): pause scheduled runs (`scripts.pause on`), final migration of Jobs + Archive
   (Archive rows become `skip`/`expired`/`applied` rows; nothing is lost), verification report (counts per status,
   checksums, spot-check 20 rows), flip `JOBBOT_STORE=pg`, dry-run `/rate-jobs dry` and `/apply-batch dry`, unpause.
5. **Read-only Sheet mirror** for 30 days: nightly GitHub Action exports the main views to the Sheet (one write
   batch) so there is a familiar fallback; then retire it (or keep it if you like having it).
6. The local dashboard switches to `PgStore` immediately: instant actions, live counts, no quota.

Exit criteria: zero Sheet reads in any hot path; dedup, claims and undo work on Postgres; 1-week soak with daily runs
green. Rollback: flip back to `sheet` and run `scripts.migrate export-to-sheet` (written and tested before cutover).

### Phase 3 — Hosted app, phone access, laptop agent (4-6 sessions)

> **Your actions:**
> 1. Create a free **Cloudflare** account; in **Workers & Pages → Create → Pages → Connect to Git**, grant access to this
>    repository (build settings: Claude supplies them). Set the production branch to `release`, turn preview
>    deployments off, and set the build watch path to `web/**`. Add the build variables `VITE_SUPABASE_URL` and
>    `VITE_SUPABASE_PUBLISHABLE_KEY`.
> 2. Supabase **Project Settings → API Keys**: create the new publishable and secret keys (the publishable one goes in
>    step 1; the secret one only where Claude names it, never in the browser).
> 3. Cloudflare **Zero Trust** (free plan): pick a team name, add an **Access application** for the Pages domain and its
>    preview domains, with a policy allowing only your email (one-time PIN).
> 4. Supabase **Authentication → URL Configuration**: set the Site URL and redirect URL to the Pages domain.
> 5. Install `age`, run `age-keygen -o` to a file kept off the repo (password manager or offline), and put the
>    **public** key in the GitHub secret `BACKUP_AGE_RECIPIENT`. Claude never sees the private key.
> 6. Approve registering the laptop agent in Task Scheduler (`scripts/install_agent.ps1`, runs at logon).
> 7. On the phone: open the site, pass the Access check, sign in, enroll TOTP in an authenticator app, and add the app
>    to the home screen; allow notifications if you want hot-job pushes.

1. **Web app (`web/`) on Cloudflare Pages**, built by Cloudflare's GitHub integration. Free `*.pages.dev` domain (a
   custom domain is optional).
   - **Builds are spent only on releases** (the free plan has 500 builds/month): the Pages production branch is a
     separate `release` branch, preview builds for other branches are turned off, and build watch paths are limited
     to `web/**`. Pushing to `main` (Python, docs, skills) never triggers a build.
   - **Local staging page for every feature change:** `npm run staging` (in `web/`) does the same production build
     and serves it on `http://127.0.0.1:4173` with the same security headers as `_headers`, against the same
     Supabase project (or a local `supabase start` stack for risky schema work). The Playwright end-to-end tests run
     against this page. Iterate there as often as needed.
   - **Release when a batch of changes is ready:** `python -m scripts.release_web` checks that the tests and the build
     pass on a clean tree, then fast-forwards `release` to `main` and pushes it: one build per release, not per
     commit. Rollback: Cloudflare's "Rollback to this deployment" on the previous build, or reset `release`.
2. **Feature parity + new:** sections and triage, every row action with optimistic update and undo toast, bulk
   select, apply/tailor queueing (one merged "Prepare / Apply" model, per the design review), **answer questions
   in-app**, resume and cover letter viewer (signed URLs), accounts-needed list, runs and health page (last runs,
   cost, errors, laptop online/offline), pause/resume scheduled runs. Realtime subscriptions replace polling. PWA
   install on the phone.
3. **`jobbot agent`** (`python -m scripts.agent`, Task Scheduler at logon, hidden window): heartbeats to `agents`,
   picks up `commands` (allow-listed kinds), opens the same apply / tailor terminals as today, uploads rendered PDFs to
   Storage, runs bank-sync. Replaces `scripts.dashboard serve`, which stays as a read-only fallback for one release. `serve` was retired on 2026-12-28 and the static `work/dashboard.html` page kept.
4. **Move non-Claude scheduled work to GitHub Actions:** posting-text backfill (`backfill_text`), hot-job push
   notifications (`notify`), retention job, the Sheet mirror, **nightly encrypted backup** (`pg_dump` → `age` →
   private Storage bucket, keep 14 days; monthly restore test into a scratch database).
5. **Design system and UX** from the design review (section 8), including desktop keyboard shortcuts and phone
   gestures.

Exit criteria: with the laptop closed, from the phone you can triage, mark applied, answer questions, view resumes and
queue an apply session; when the laptop wakes, the queue runs (still stopping before every Submit). Security checklist
in section 4 verified (CSP report clean, RLS tests, MFA enforced, no secret in the bundle, scanned with a header
checker). Rollback: the local dashboard on `PgStore` keeps working throughout.

### Phase 4 — Multi-user readiness (3-5 sessions, only when wanted)

> **Your actions:**
> 1. Decide when other people should get access and who; invite them yourself from Supabase (Claude does not create
>    accounts) and add them to the Access policy (or decide to retire the Access gate).
> 2. Approve the privacy note and the data export / account deletion behaviour.
> 3. Decide on the Supabase paid plan once others depend on it (billing is yours to set up).
> 4. Decide whether to revisit the API executor option (section 9, decision 6).

1. **Accounts:** invite-only sign-up (admin creates or invites users), per-user onboarding (the `setup` skill writes to
   the user's settings and private storage instead of local files).
2. **Per-user configuration:** `targets.yaml` and `search.yaml` become `user_settings`; the scraper runs the union of all
   users' searches and writes shared postings once; each user's rating is private.
3. **Candidate data:** `resume_master.yaml`, `supplement.yaml`, `profile.yaml`, the answer bank move to the user's private
   storage/table, with a local cache the Claude sessions read (so skills keep reading files).
4. **How Claude work runs (decided 2026-12-25): the user's own local Claude Code by default, the Claude API as an
   opt-in option. The API option is deferred until phases 1-4 are built (section 9).**
   - **Default, Claude Code executor:** each user's laptop agent runs the existing skills (`/rate-jobs`, `/retailor`,
     `/apply-batch`, ...) with that user's own Claude Code. No API calls, no AI cost to the operator, supervised
     applying stays in the user's own Chrome.
   - **Option, API executor:** for users who choose it, the same agent can run the judging steps (scoring, tailoring
     judgments, notes) through the Claude API instead. Design rules:
     - An `Executor` interface in the agent (`ClaudeCodeExecutor`, `ApiExecutor`), chosen per user in `user_settings`
       (default `claude_code`). Skills' deterministic Python steps are shared; only the model call differs.
     - **The user's own API key stays on the user's machine** (local `.env` / OS keychain), used by their local agent.
       The cloud never stores or sees API keys, so there is no key custody and no operator billing. A hosted API worker
       (keys in Supabase Vault) is possible later but is out of scope.
     - Applying stays supervised in a local browser in both modes; the API option covers rating and tailoring only.
     - CLAUDE.md's "no Anthropic API calls in code" rule gets one scoped exception: the opt-in `ApiExecutor` module
       only, off by default, with its own tests (offline, mocked client) and a per-run cost cap.
5. **Operations:** per-user quotas and rate limits on commands, data export and account deletion, a privacy note, error
   monitoring, and a move to the **Supabase paid plan** once other people depend on it (backups, no pausing, more
   space; check current pricing). Cloudflare can stay free.

Exit criteria: a second test user can sign up by invite, configure searches, see shared postings and only their own
ratings/statuses; RLS tests cover every table.

---

## 7. Risks and mitigations

| Risk | Mitigation |
|---|---|
| Migration loses or corrupts rows | Idempotent migration with dry-run, per-status counts and checksums, Sheet left untouched, export-back script tested before cutover |
| Supabase Free project pauses | Daily scraper writes + agent heartbeat count as activity; pause emails go to the owner; resume is one click |
| Free-tier limits change | Usage is far below limits; the only paid fallback needed is Supabase's, and the code does not depend on a free-only feature |
| Logic drift between SQL functions and Python | Contract tests call both paths; user-facing transitions exist only in SQL |
| Secret leak in a public repo | Secret scanning + push protection on, `.env` git-ignored and deny-listed, keys rotatable, least-privilege roles |
| The big `jobqueue.py` port breaks skills | Command-line interface kept identical; phase 2 soak week; per-entity flags |
| Phone convenience weakens security | MFA enforced by RLS, Access gate, queued commands can never submit an application |

---

## 8. UX direction

A design review of the current dashboard is in `docs/DESIGN_REVIEW_DASHBOARD.md`. Phase 3's app implements its
target concept; its quick wins can land on the local dashboard earlier (before or during phase 1).

Summary of the review:
- **Biggest problems today:** the first job is ~1.5 screens down (toolbar, help text, tiles and the accounts table come
  first); jobs appear twice (Hot/Top fit repeat rows from Ready/Manual, each copy with its own buttons); rows are
  ~150 px tall (~3 per screen) and notes leak internal tokens; the leftmost tick box means "apply" on some rows and
  "tailor" on others, plus a third "re-tailor" box, feeding five launch controls; feedback goes to a toolbar message
  that is usually off-screen; once a session is launched the dashboard shows nothing about it; "Needs you" counts
  questions it cannot answer.
- **Target concept:** one job = one record with one status; sections become filtered views. Screens: Today, Jobs,
  Inbox (questions + blocked jobs), Activity (queue and live sessions), Applied (pipeline), Health, Settings, and a
  job detail drawer. Phone: bottom tab bar, swipe actions, installable PWA.
- **One action model:** a single tick box that always means "select" (kept across views); one bulk bar with Queue
  apply and one **Resume ▸ Build / Rebuild** command that decides per job and shows the split ("3 new, 2 rebuilds"),
  with "keep status / make manual" made explicit. Jobs that cannot take an action show why instead of vanishing.
- **Interaction:** optimistic updates with undo toasts at the bottom, keyboard triage on desktop (j/k move, a applied,
  x not interested, m manual, z undo), only changed rows patched (no jumping), questions answered inline and the
  blocked job returned to ready automatically, resume review with a "what changed" panel.
- **Visual system:** red only for errors, status colors with text labels, light and dark themes, WCAG AA, clear empty,
  loading and offline states; push notifications as a digest plus urgent-only alerts.
- **Quick wins for the current page (mostly small):** sticky toolbar with the filter, collapse the accounts table,
  clamp notes to two lines and hide internal tokens, remove duplicate rows, bottom toasts; medium: one Build/Rebuild
  button routed server-side, inline question answers, keyboard shortcuts, patch only changed rows, card layout under
  700 px.
- **"10x" targets:** jobs per screen ~3 → 15-20; daily triage of 20 jobs ~15 min → ~3 min; click-to-feedback 1-5 s →
  < 100 ms; answering a question ~2 min / 5 steps → ~15 s / 1 step; tasks possible from the phone 0% → ~90%.

---

## 9. Decisions (made 2026-12-25)

1. **Phase order approved:** Questions/Runs first, then Jobs, then the hosted app, then multi-user.
2. **Cloudflare Access gate: yes**, in front of the app (and preview deployments) while single-user.
3. **Web stack: React + TypeScript + Vite** (with TanStack Query, supabase-js, Tailwind + Radix, vite-plugin-pwa).
4. **Keep the read-only Sheet mirror** after the 30-day safety period, as a standing safety copy (nightly export from
   GitHub Actions; nothing reads it back).
5. **Design quick wins first:** apply the design review's quick wins to the current local dashboard, then start
   phase 1.
6. **Claude execution:** local Claude Code by default (decided). The opt-in API executor (phase 4.4) is **deferred**:
   revisit it only after phases 1-4 are built.

7. **Phase 2 approach (2026-12-26):** Jobs/Archive are served from Postgres behind the existing worksheet interface (Sheet-shaped text columns, a delta-sync local cache for egress), not a SQL port of `jobqueue.py`; typed columns and SQL functions for user-facing transitions move to phase 3 (spec: `docs/phases/phase2.md`).
8. **Run everything from the phone (2026-12-27):** the user wants every laptop job startable and completable from the
   phone, including each application's Submit approval. Phase 3b (spec `docs/phases/phase3b.md`) replaces "Submit
   needs the user at the laptop" with an in-app approval that the submit gate verifies in the database (the agent's
   role cannot answer approvals; one go = one click). The laptop agent is registered in Task Scheduler (approved).
   PDFs and approval screenshots are stored in Postgres (`bytea`, RLS RPCs), not Supabase Storage, so no Supabase
   secret key is needed on the laptop. Actions moves, encrypted backups and web push move to phase 3c.
   Changed after the build (2026-12-27): approvals are answered in the Claude app over Remote Control, not in the
   web app (waiting in Remote Control costs no usage; an in-app approval polls). The web app starts the work, the
   agent's sessions run in chat mode with Remote Control on. The in-app approval code is unused (ISSUES P3B-D-01).

Build order from here: dashboard quick wins → phase 1 → phase 2 → phase 3 → phase 4 → revisit the API option.

---

Sources (checked 2026-12-25): Supabase pricing and project pausing
(https://supabase.com/pricing, https://supabase.com/docs/guides/platform/free-project-pausing.md,
https://supabase.com/changelog/33121-relaxing-database-size-limit-on-free-plan-0-5-gb-database-size-per-project),
Supabase API keys (https://supabase.com/docs/guides/getting-started/migrating-to-new-api-keys),
Supabase MFA via RLS (https://supabase.com/docs/guides/auth/auth-mfa, https://supabase.com/blog/mfa-auth-via-rls),
Cloudflare Pages limits (https://developers.cloudflare.com/pages/platform/limits/, https://www.cloudflare.com/products/pages),
Cloudflare Access plans (https://www.cloudflare.com/plans/sase-zero-trust.md).
