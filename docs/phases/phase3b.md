# Phase 3b build spec: run everything from the phone

Parent plan: `docs/PLAN_HOSTED_APP.md` "Phase 3" (decision 8 below). Process: `docs/ENGINEERING_LOOP.md`, lessons in
`docs/BUILD_NOTES.md`. Worktree `.claude/worktrees/phase3b`, branch `phase3b`. `CLAUDE.md` rules hold (never read
`.env`; no Anthropic API calls; Python 3.11 + pathlib; every script `--dry-run`; tests offline; ruff 120; Windows paths).

**Goal (user decision 2026-12-27):** "I should be able to run everything from my phone." From the web app the user can
queue tailoring, re-tailoring, apply sessions (live or dry), a rating run and pause/resume, and **approve each
application's Submit, answer the session's questions and see the filled form**, with the laptop closed or away.
The laptop runs a small agent (registered in Task Scheduler at logon, approved) that picks up the queue and starts the
same Claude Code sessions as the dashboard does today.

**Changed after the build (2026-12-27, the user):** "the approvals are just in the Claude code app". The agent's
sessions run in chat mode with Remote Control on (`JobBot apply #N`, `JobBot tailor #N`); the Submit go, its
permission prompt and any question are answered in the Claude app. The in-app approval sections below are built
but unused (ISSUES P3B-D-01).

**Phase split:** 3b = phone control (this spec). 3c (later) = moving non-Claude jobs to Actions, encrypted backups,
web push. Pushes in 3b reuse the existing ntfy channel (`scripts/notify.py`, `NTFY_TOPIC` is already set).

**Safety model (unchanged in spirit, new channel):** nothing is ever submitted without the user's own "go" for that
job. In phone mode the go is an **approval row the user answered in the web app** (aal2 session, RLS), verified in the
database by the submit gate at click time. The agent's database role **cannot** answer or alter an approval's
verdict (trigger + column grants), so neither Claude nor page text nor a compromised agent can forge a go. One go =
one click (consumed atomically). CAPTCHAs and login walls still end in `needs_human`.

**Storage decision:** resume/cover-letter PDFs and approval screenshots are stored as `bytea` in Postgres and served
through security-invoker RPCs (RLS, aal2), not Supabase Storage: Storage uploads from the laptop would need the
Supabase secret key in `.env`. Lists never carry bytes; content is fetched on demand only.

**Egress budget (Free plan 5 GB/month shared with everything):** realtime payloads never include `bytea` (bytes live in
separate tables not in the publication); approval lists ~1 KB/row; commands list capped at 30 rows; agents 1 row;
a PDF ~60-120 KB base64 per view; a screenshot capped at 1.5 MB raw. Heartbeat writes every 30 s cost no egress to the
phone unless the Health/Activity screen is open (realtime update of 1 small row).

## Fixed interfaces

### Database: migration `supabase/migrations/20261228000200_agent.sql` (subproject S)

End with `insert into jobbot_private.schema_migrations (version) values ('20261228000200_agent') on conflict do
nothing;` (every migration records itself). All functions `security invoker`, `set search_path = ''`, grants per
function (`revoke all ... from public, anon, authenticated, service_role, jobbot_agent, jobbot_scraper` then grant).
RLS on every new table with the same owner + restrictive aal2 pattern as the foundation migration (owner =
`jobbot_private.current_user_id()`; `authenticated` also needs aal2; `jobbot_agent` resolves its owner via
`agent_owners`).

1. `public.commands` (exists): add `agent_id text`, `error text not null default ''`, `cancel_requested boolean not
   null default false`, `updated_at timestamptz not null default now()` (trigger keeps it current). Constraints:
   `kind in ('apply','tailor','rate','pause','resume')`, `status in ('queued','running','done','failed','cancelled',
   'expired')`. Grants: `authenticated` select only (inserts/updates only through the functions below);
   `jobbot_agent` select, update (status, picked_at, finished_at, result, error, agent_id, updated_at).
   Payload shapes (validated by `queue_command` and again by the agent):
   - `apply`: `{"n": 1..10, "job_keys": [<=10 keys, optional], "dry": bool}` (n >= len(job_keys)).
   - `tailor`: `{"job_keys": [1..25 keys], "force": bool}` (force = re-tailor ready/manual rows that have a resume).
   - `rate`: `{"fresh": bool}`. `pause`: `{"hours": number 0.5..168 or null}`. `resume`: `{}`.
   Job keys: `^[A-Za-z0-9:._\-/%?=~+]{1,300}$` and present in the caller's `user_jobs` (any status, not archived).
2. `public.queue_command(p_kind text, p_payload jsonb) returns public.commands`: validates as above (errcode
   `22023` for bad input, `P0002` for unknown keys), refuses when the caller has >= 20 `queued` commands (`54000`),
   returns an existing identical `queued` command instead of a duplicate. Logs `job_events` action `queue:<kind>`,
   actor `web` for each job key (or one row with job_key `''` for keyless kinds).
3. `public.cancel_command(p_id bigint) returns public.commands`: `queued` -> `cancelled` (finished_at now);
   `running` -> `cancel_requested = true`; anything else `55000`.
4. `public.agents` (exists): add `host text not null default ''`, `paused boolean not null default false`,
   `paused_until timestamptz`, `running jsonb not null default '[]'` (list of `{command_id, kind, started_at,
   job_keys}`), `info jsonb not null default '{}'`. Grants: `authenticated` select only; `jobbot_agent` select,
   insert, update.
5. `public.approvals` (new): `id bigint identity pk, user_id uuid default current_user_id() fk, command_id bigint
   null references commands on delete set null, job_key text not null, kind text check in ('submit','question',
   'confirm'), title text not null (<= 300), body text not null default '' (<= 20000), options jsonb not null
   default '[]' (choices for question/confirm), has_screenshot boolean not null default false, status text not null
   default 'pending' check in ('pending','answered','expired','cancelled'), verdict text check in
   ('go','fix','skip','answer','yes','no'), answer text not null default '' (<= 2000), answered_at timestamptz,
   answered_by text not null default '', consumed_at timestamptz, created_at timestamptz default now(),
   expires_at timestamptz not null default now() + interval '2 hours'`.
   Grants: `authenticated` select only (answers go through the function); `jobbot_agent` select, insert, update
   (status, consumed_at). **Trigger** `approvals_guard` (before update): when `current_user <> 'authenticated'` (the
   agent), any change to verdict, answer, answered_at or answered_by, or setting status to `answered`, raises
   `42501`; `consumed_at` may only be set once, only on an `answered` + `go` row. The agent may set status
   `expired` / `cancelled` only from `pending`.
6. `public.approval_media` (new, not in the realtime publication): `approval_id bigint pk references approvals on
   delete cascade, user_id uuid default current_user_id(), screenshot bytea not null (octet_length <= 1572864),
   mime text not null default 'image/png'`. `jobbot_agent` insert/select; `authenticated` no direct access.
   `public.approval_screenshot(p_id bigint) returns text`: `data:<mime>;base64,<...>` or null (RLS via a security
   invoker join on approvals; grant authenticated, jobbot_agent).
7. `public.answer_approval(p_id bigint, p_verdict text, p_answer text default '') returns public.approvals`
   (grant **authenticated only**): row must be the caller's, `pending`, not past `expires_at` (else sets `expired`
   and raises `55000`). Verdicts by kind: submit `go|fix|skip`, question `answer|skip`, confirm `yes|no`. `fix` and
   `answer` need a non-empty trimmed answer (<= 2000). Sets status `answered`, answered_at now(), answered_by `web`.
   Logs `job_events` (action `approval:<verdict>`, actor `web`, detail `{"approval_id":..}`).
8. `public.documents` (new, not in the publication): `id bigint identity pk, user_id default current_user_id(),
   job_key text not null, kind text check in ('resume','cover_letter'), file_name text not null, sha256 text not
   null, size int not null, content bytea not null (<= 2 MB), updated_at timestamptz default now(), unique (user_id,
   job_key, kind)`. `jobbot_agent` select, insert, update, delete. `authenticated`: column-level select on everything
   except `content`. `public.document_content(p_id bigint) returns text` (base64 of content, RLS-checked, grant
   authenticated + jobbot_agent).
9. Realtime publication: add `commands`, `approvals`, `agents` (shim publication too).
10. `supabase/tests/shim.sql`: whatever the tests need for the new objects (keep it minimal).

### Python store: `jobbot/store/remote.py` (subproject S)

Postgres only (uses `jobbot.store.pg` connection helpers and `JOBBOT_PG_DSN`); raises `RuntimeError(pg.NO_DSN)`
without a DSN. Plain dicts out. All times ISO-8601 UTC strings.

```python
def heartbeat(agent_id: str, *, version: str, host: str, paused: bool, paused_until: str | None,
              running: list[dict], info: dict | None = None) -> None
def claim_next_command(agent_id: str) -> dict | None   # oldest queued -> running (FOR UPDATE SKIP LOCKED);
                                                        # first expires queued commands older than 24 h
def finish_command(command_id: int, status: str, *, result: dict | None = None, error: str = "") -> None
def command_state(command_id: int) -> dict             # {status, cancel_requested}
def fail_stale_running(agent_id: str, note: str) -> int   # running rows of this agent -> failed (agent restarted)
def owned_job_keys(keys: list[str]) -> set[str]
def create_approval(job_key: str, kind: str, title: str, body: str = "", *, options: list[str] | None = None,
                    command_id: int | None = None, screenshot: bytes | None = None, mime: str = "image/png",
                    expires_minutes: int = 120) -> int
def get_approval(approval_id: int) -> dict             # all approvals columns
def consume_go(approval_id: int, job_key: str, max_age_s: int = 1800) -> bool
    # atomically sets consumed_at; True only for: caller's row, job_key matches, status answered, verdict go,
    # answered_by 'web', consumed_at null, answered_at within max_age_s
def close_approvals(command_id: int, status: str = "cancelled") -> int   # pending -> cancelled/expired
def upsert_document(job_key: str, kind: str, path: Path) -> bool   # False when the stored sha256 is the same
def delete_documents(job_key: str) -> int
```

### Agent: `scripts/agent.py` (subproject A)

`python -m scripts.agent run [--once] [--poll 5] [--dry-run]`, `python -m scripts.agent status`. One instance
(lock `work/agent.lock` with pid, stale when the pid is gone). Agent id: `<hostname>`. Logs to `logs/agent.log`
(rotated at 1 MB, 3 files; never payload secrets). Loop:
- Heartbeat every 30 s and on every state change (`paused` from `scripts.pause.state()`, `running` sessions).
- On start: `fail_stale_running`. Then poll `claim_next_command` every `--poll` s (no claim while an exclusive
  session runs and the next command is apply/tailor: leave it queued; claim pause/resume/rate any time subject to
  their own rules).
- Re-validate every payload (kind allow-list, key regex, caps, `owned_job_keys`), never build a shell string from
  payload text: argument lists only, keys passed as one comma-joined argument after the regex check.
- `apply` -> `powershell -ExecutionPolicy Bypass -File scripts/apply_session.ps1 -Phone -CommandId <id> -N <n>
  [-Job k1,k2] [-Dry]` in a new console (`CREATE_NEW_CONSOLE`, same as the dashboard), refused (failed, error text)
  when paused or `runlock.lock_is_live()`. One apply or tailor session at a time (same exclusion rules as
  `scripts/dashboard.py _launch` / tailor start).
- `tailor` -> `scripts/tailor_session.ps1 -Phone -CommandId <id> -Job k1,k2 [-Force]` (eligibility as the dashboard's
  `resumes` mode: `tailorable` / `retailorable`; ineligible keys reported in `result.skipped`, all ineligible =
  failed).
- `rate` -> `scripts/run_rating.ps1 [-Fresh]` (refused when the runlock is live or paused).
- `pause` -> `scripts.pause.pause_on(hours)`; `resume` -> `pause_off()`; done immediately.
- While a session runs: poll `command_state`; on `cancel_requested` kill the process tree (`taskkill /T /F /PID`),
  `close_approvals(id)`, finish `cancelled`. When the process exits: finish `done` (exit 0) or `failed` (error
  `exit <code>`), `close_approvals(id, "expired")`, then sync documents for the command's job keys.
- Documents: `python -m scripts.docs_sync [--keys K1,K2] [--all] [--dry-run]` (same package, subproject A): for each
  active row with a `resume_file` / `cover_letter_file` whose `.pdf` exists, `upsert_document`. The agent runs it
  after every apply/tailor/rate command and every 30 minutes (`--all`, sha-skipped, so cheap).
- ntfy pushes (`scripts.notify.push`) when a command finishes or fails (title `JobBot: <kind> done|failed`, url =
  `JOBBOT_APP_URL` + `/activity` when that env var is set, else none).
- `scripts/install_agent.ps1` / `scripts/uninstall_agent.ps1`: Task Scheduler task `JobBot Agent`, at logon of the
  current user, hidden window, restart on failure (3 times, 1 min), working dir = repo, runs
  `python -m scripts.agent run`; `-DryRun` prints what it would register. Mirror the style of
  `scripts/install_tasks.ps1`.
- `apply_session.ps1 -Phone -CommandId N` and `tailor_session.ps1 -Phone -CommandId N`: set
  `JOBBOT_APPROVAL_CHANNEL=app` and `JOBBOT_COMMAND_ID=N`, add `Bash(python -m scripts.approvals *)` and
  `PowerShell(python -m scripts.approvals *)` to the allowed tools, keep supervised mode (every job waits for a go),
  and close the window when the session ends (as today).

### Approvals and the submit gate (subproject G)

`scripts/approvals.py` (CLI, `--dry-run` everywhere):
- `ask KEY --kind submit|question|confirm --title T (--body T | --body-file F) [--options "a|b"] [--screenshot PNG]
  [--expires-min 120]` -> prints `{"approval_id": N}`. Uses `JOBBOT_COMMAND_ID` when set. Sends an ntfy push
  (`JobBot: approve <title>` / `JobBot: question`) with click URL `JOBBOT_APP_URL/approvals/<id>` when set.
  `--body-file` for submit: the job's `work/apply/<safe_key>/presubmit.md` (CHECKS block first; truncated to 20000).
- `wait ID [--timeout 540] [--poll 3]` -> prints `{"status":..,"verdict":..,"answer":..}`; exit 0 answered, 3 still
  pending at timeout (call again), 4 expired/cancelled.
- `show ID` (debug, prints the row without bytes).
- Only the **app** answers; this CLI has no `answer` command.

`scripts/apply_tools.py approve KEY --submit --approval ID`: in phone mode (`JOBBOT_APPROVAL_CHANNEL=app`) `--approval`
is required and checked **without consuming**: the approval is the caller's, `job_key` matches, status answered,
verdict go, answered_by web, not consumed, answered within 30 min. The armed record gets `approval_id`. Outside phone
mode `--approval` is refused (the chat go stays the only channel there).

`scripts/submit_gate.py`: when the armed record has `approval_id` and the channel is `app`: `consume_go(approval_id,
job_key)` -> `allow` (no prompt: nobody is at the laptop), else `deny`. Any error -> `deny`. Without `approval_id`
the existing `ask` path is unchanged.

`.claude/skills/apply-batch/SKILL.md`: a **phone mode** section (session-start prints `approval channel: app` when
the env var is set; the skill then never asks in chat and never ends its turn waiting for the user):
- awaiting_go / dry_done: `approvals ask KEY --kind submit --title "<company>: <title>" --body-file
  work/apply/<safe_key>/presubmit.md [--screenshot <result.json screenshot_path>]`, then `approvals wait ID` in a loop
  until exit 0 or 4. go -> `apply_tools review ...` then `apply_tools approve KEY --submit --approval ID` and the one
  click (no prompt). fix (answer "label: value") -> same fix flow as chat, then a NEW approval for the next
  awaiting_go. skip -> release as today. Expired -> `sheet release KEY` and continue. Dry: go = looks right; no probe
  (there is no prompt to test in phone mode).
- Every other place the skill asks the user (packet gaps, UNTICKED agreements, account walls, "please click
  Submit"): `approvals ask --kind question|confirm` + wait. Unanswerable from the phone (CAPTCHA, a login only the
  user can do) -> `needs_human` as today.
- Add `Bash(python -m scripts.approvals *)` / `PowerShell(...)` to `allowed-tools`.
- `.claude/agents/applier.md`: at awaiting_go, take one screenshot of the filled form with
  `mcp__claude-in-chrome__computer` `{"action":"screenshot","save_to_disk":true}` (only when the packet says
  `Approval channel: app`) and record the returned file path as `screenshot_path` in `result.json`; if no path is
  returned, leave it out. `apply_tools prepare` writes `Approval channel: app` into the packet in phone mode.
  `scripts/applier_guard.py` must allow that screenshot call at awaiting_go (it is not a click).

### Web app (subproject W)

`DataApi` additions (Supabase + Fake, both tested):

```ts
export type CommandKind = 'apply' | 'tailor' | 'rate' | 'pause' | 'resume';
export type CommandStatus = 'queued' | 'running' | 'done' | 'failed' | 'cancelled' | 'expired';
export interface CommandRow { id: number; kind: CommandKind; payload: Record<string, unknown>; status: CommandStatus;
  created_at: string; picked_at: string | null; finished_at: string | null; result: Record<string, unknown> | null;
  error: string; cancel_requested: boolean }
export interface AgentStatus { online: boolean; last_seen_at: string | null; host: string; paused: boolean;
  paused_until: string | null; running: { command_id: number; kind: string; started_at: string; job_keys: string[] }[] }
export type ApprovalKind = 'submit' | 'question' | 'confirm';
export interface ApprovalRow { id: number; command_id: number | null; job_key: string; kind: ApprovalKind; title: string;
  body: string; options: string[]; has_screenshot: boolean; status: 'pending' | 'answered' | 'expired' | 'cancelled';
  verdict: string | null; answer: string; answered_at: string | null; created_at: string; expires_at: string }
export interface DocumentRow { id: number; job_key: string; kind: 'resume' | 'cover_letter'; file_name: string;
  size: number; updated_at: string }
// DataApi:
queueCommand(kind: CommandKind, payload: Record<string, unknown>): Promise<CommandRow>;   // rpc queue_command
listCommands(limit?: number): Promise<CommandRow[]>;                                      // newest first, <= 30
cancelCommand(id: number): Promise<CommandRow>;
agentStatus(): Promise<AgentStatus>;            // online = last_seen_at within 90 s; newest agent row
listApprovals(opts?: { pendingOnly?: boolean }): Promise<ApprovalRow[]>;   // no bytes
approvalScreenshot(id: number): Promise<string | null>;                    // data URL
answerApproval(id: number, verdict: string, answer?: string): Promise<ApprovalRow>;
listDocuments(jobKey: string): Promise<DocumentRow[]>;
documentContent(id: number): Promise<string>;                              // base64
// subscribe(): tables also 'commands' | 'approvals' | 'agents'
```

UI:
- **Approvals** (most important; route `/approvals/:id`, list in Inbox first, a banner on Today "N waiting for you",
  Inbox badge = open questions + pending approvals). Detail: title, "Filled form on the laptop" screenshot (tap to
  open full size) when `has_screenshot`, the body as preformatted text (CHECKS first, it is already first), expiry
  countdown. Submit kind: **Go** (primary, confirm dialog "Submit the application to <title>?"), **Fix** (field label
  + value -> answer `"<label>: <value>"`), **Skip** (reason). Question: text box (or option buttons when `options`)
  + Send / Skip. Confirm: Yes / No. Answered / expired states read-only. Note under Go: "This is the applier's own
  summary of the form; the screenshot is the form itself."
- **Queue actions:** Jobs list gets a **Select** mode (checkbox per row, phone and desktop) with an action bar:
  "Tailor (n)", "Re-tailor (n)", "Apply (n)" (live; "Dry run" toggle), Clear. Drawer: Tailor / Apply buttons for the
  one job. Today: "Apply to top N" (1-10, dry toggle) and "Rate new jobs now". Every queue action shows a toast
  "Queued: <what>. The laptop is offline; it runs when it wakes." when the agent is offline.
- **Activity** screen (`/activity`, replaces the Health nav item; Health content moves into it): Laptop card (online
  dot, host, last seen, paused state with Pause 1h / 8h / Resume buttons that queue pause/resume), Running now,
  Queue (last 30 commands: kind, keys or N, status pill, time, error; Cancel on queued/running), then the existing
  Health sections (last scraper run, failed runs, recent runs).
- **Documents** in the drawer: "Resume (PDF)" / "Cover letter (PDF)" buttons when listed; tap fetches content and opens
  a Blob URL in a new tab (revoke after 60 s). Nothing is cached by the service worker.
- Nav: Today, Jobs, Inbox, Applied, Activity, Settings (6 items, phone tabs unchanged in count). Settings gets the
  pause controls too.
- Realtime: approvals and commands patch the cache from the payload (small rows); agents row likewise.
- Fake backend: seeds 1 pending submit approval with a tiny PNG, 1 question approval, a few commands, an online agent
  and one document. e2e: approve Go on the submit approval (confirm dialog) and see it answered; queue "Apply (1)"
  from Select mode and see it in Activity.

## Subprojects and waves

- **Wave 1 (parallel):** **S** (migration, `jobbot/store/remote.py`, SQL + RLS + forgery tests, `scripts/gen_types.py`
  covering the new tables/functions, regenerated `web/src/data/db-types.ts`), **W** (all web work against the Fake
  backend and the contract above; `supabase.ts` methods written to the SQL names above).
- **Wave 2 (parallel, after S):** **A** (`scripts/agent.py`, `scripts/docs_sync.py`, install/uninstall scripts,
  `-Phone` switches on the two session scripts, tests with fakes for Popen/taskkill and the remote store on the shared
  test Postgres), **G** (`scripts/approvals.py`, `apply_tools approve --approval`, `submit_gate.py`, `applier_guard.py`
  screenshot allowance, `apply_tools prepare` packet line, the apply-batch skill and applier agent text, tests).
- Lead: docs (`docs/OPERATOR.md` section, `CLAUDE.md` map line, plan decision 8, ISSUES/BUILD_NOTES), review loop,
  inspection, go-live (migration, `JOBBOT_APP_URL` in `.env` via `scripts.db`'s env writer, agent registration,
  release).

Tests: Python offline with the shared test Postgres (`JOBBOT_TEST_PG_DSN`); web Vitest + Playwright (fake backend).
No test may start a real Claude session, PowerShell window, Task Scheduler change or network call.
