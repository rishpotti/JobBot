# Running a supervised apply session

Applying is interactive: the user watches Chrome and approves every submit. It is never scheduled.

## Run

    powershell -ExecutionPolicy Bypass -File scripts\apply_session.ps1 -N 10              # supervised
    powershell -ExecutionPolicy Bypass -File scripts\apply_session.ps1 -N 10 -Unattended  # graduated ATSs auto-submit

Both start `claude --chrome --permission-mode default` with the apply tools pre-approved, so nothing prompts (`-Ats X`,
`-Job KEY`, `-Dry` pass through to `/apply-batch`). The submit gate is your `go` in the chat, typed there or from the
Remote Control app: once the applier reports `awaiting_go`, `applier_guard.py` blocks every click and keypress until the
supervisor records your word with `apply_tools approve KEY` (`--fix` for a fix). **Supervised** (the default, and what
the dashboard button starts) sets `JOBBOT_APPLY_SUPERVISED=1`, so every job waits for a go. **Unattended** lets ATSs in
`auto_submit_ats` that passed the scorecard submit without one. Only you start it; scheduled tasks and the dashboard never
do. A plain `claude --chrome` session in auto mode cannot submit: its classifier blocks the Submit click.
`prepare` clears the job dir's action counter, go marker and old result, so every attempt starts fresh.

Options: `--ats greenhouse` (only that ATS), `--job <job_key>` (one specific row), `dry` (rehearsal).
Each job: `sheet claim` -> `apply_tools prepare` (writes `work/apply/<key>/packet.md`) -> a fresh `applier` subagent fills
the form in Chrome and stops before Submit -> you see the presubmit summary.

## Rehearse first

    /apply-batch 1 --job <key> dry

Dry mode never clicks Submit, never writes the Sheet, and records under `work/applications_dry/`. The example candidate
is accepted only in dry mode.

## Go / skip flow

At each `awaiting_go` the session prints the presubmit summary (role, resume, free-text answers, any `generated`
field flagged). Reply:
- `go`: the same applier is resumed, clicks Submit, confirms the thank-you page; the row becomes `applied` and a record is
  written to `applications/<key>.md`.
- `skip`: the row goes back to `ready` (`sheet release`) or to `needs_human` with your reason.
- `fix ...`: your instruction is relayed to the applier, which returns a new summary.

Stops that need you (CAPTCHA, login wall, unknown question, denied URL, 40-action cap) become `needs_human` with a reason.
The batch also stops on a usage-limit error or 3 tool failures in a row.

## Evaluating the first applications

Before every submit the applier runs `apply_tools check`: the uploaded resume must be the packet's resume, and every
critical answer (work authorization, sponsorship, salary, EEO, relocation, start date) must come from your files and
match them. Failures show at the top of the summary.

Grade each one by looking at the actual form in Chrome, not just the summary. Your reply is logged to
`work/apply/reviews.jsonl` (fields filled, fields you fixed, critical errors, check result, actions):
- `go`: all correct.
- `fix <label>: <value>`: the applier changes that field and shows the summary again; the fix is counted.
- `skip <reason>`.

Dry rehearsals are graded the same way (logged as dry) and leave the tab open for you to inspect.

    python -m scripts.apply_tools scorecard

shows field accuracy, critical errors, check failures, needs_human reasons and mean actions, overall and per ATS, and
marks an ATS "auto-submit eligible" after 10+ live reviews with 95%+ field accuracy and no critical errors or check
failures. Spot-check about 1 in 10 auto-submitted records in `applications/` afterwards.

## Auto-submit

`auto_submit_ats` in `targets.yaml` lists ATSs where the applier submits without waiting for `go`. Leave it empty until
the scorecard marks that ATS eligible; you add it yourself. It never applies in dry mode.

## Questions

When the applier meets a question not covered by `profile.yaml` or `answer_bank.md`, it adds it to the Questions tab and
marks the row `needs_human`. Answer them in the Sheet, then run `python -m scripts.sheet bank-sync` to refresh the answer
bank, and re-run the row with `--job <key>`.

## M6: auto-submit and Workday

**Switching on auto-submit per ATS.** Wait until `scorecard` marks the ATS "auto-submit eligible", then add its name to
`auto_submit_ats` in `targets.yaml`. The applier then submits without `go` when presubmit passes and nothing was
`generated`; such results carry `auto_submitted: true`. Never add `workday` there: Workday is always supervised, and
`prepare` forces `auto_submit` false for it.

**Audits.** After each session `/apply-batch` runs `python -m scripts.apply_tools audit` (sample rate `audit_rate` in
`targets.yaml`, default 0.1, at least one when any exist). It lists auto-submitted, not-yet-audited applications in
`work/apply/audit.md` with every critical field and free-text answer. Check each against the real application, then grade:

    python -m scripts.apply_tools review KEY --verdict go --post-submit
    python -m scripts.apply_tools review KEY --verdict fix --fixed "Salary" --critical "Salary" --post-submit

`scorecard` shows per ATS the auto-submitted count, audited count and audit wrong answers, and prints
`AUTO-SUBMIT AT RISK` for an ATS in `auto_submit_ats` with a critical error in a post-submit review: remove it from
`auto_submit_ats` until fixed.

**Accounts.** `prepare` puts `Account site: <id> (account: exists|none|not needed)` and an `Action cap` line (default 40,
Workday 70, set under `action_cap` in `targets.yaml`) in the packet. The applier never creates an account and never types a
password (see "Accounts" below). Workday is always supervised. Email verification during sign-in never happens in the
browser (`mail.google.com` is always denied): the applier returns `awaiting_code`, the `/apply-batch` session reads the
newest email from the site's ATS domain through the read-only Gmail connector tools and relays only the code or link back.

`prepare` refuses a job whose URL is on indeed.com (exit 2, `indeed link: ...`) and `claim` never returns such rows. They
wait for `python -m scripts.backfill_text --resolve-links [--max N] [--max-minutes M] [--dry-run]` (run by
`run_rating.ps1`, log prefix `links:`), which swaps Indeed/aggregator URLs for the company's own posting link when the
job_key carries an ATS id (`workday:<tenant>:<REQ>`, `greenhouse:<id>`, `ashby:<uuid>`, `lever:<uuid>`) and the board is
known from another row of the same company. Indeed itself is never fetched; the new link is verified through the ATS and
must name the company. The old URL goes to the `source_url` column; status is never touched. Rows without an ATS id
(`indeed:` keys) are matched by one unambiguous same-title posting on a board found by company-name slugs (cached in
`work/board_cache.json`, 14 days). An id match whose live title is more senior than the rated title (for example
"Senior Software Engineer" for a "New Grad" row) is flagged in the `links:` log and never written or retried.

### Accounts

Account site ids (`apply_tools.account_site`): Workday keeps the tenant (`nike`); iCIMS `icims:<subdomain>`; Taleo
`taleo:<sub>`; Oracle Cloud HCM `oracle:<sub>`; SuccessFactors `sf:<company or host>`; UKG `ukg:<tenant>`; Dayforce
`dayforce:<tenant>`; ADP `adp:<cid>`; Eightfold `eightfold:<company>`; big-tech single-account sites by domain
(`amazon.jobs`, `microsoft.com`, `apple.com`, `google.com`, `metacareers.com`, `bytedance.com`, `lifeattiktok.com`,
`gs.com`). Guest-apply ATSs (Greenhouse, Lever, Ashby, Workable, Breezy, JazzHR, BambooHR, Recruitee, Teamtailor,
Jobvite, SmartRecruiters) need none. A site we did not predict is learned: when the applier meets a sign-in wall it runs
`apply_tools account-wall <key> <url>`, which records it in `work/apply/account_walls.jsonl`, and stops `needs_human`
with `account needed: <id>`.

Create accounts yourself: open the job, make the account in Brave and let Brave save the password. Then click
**Account created** in the dashboard's "Accounts needed" panel (live dashboard; or run
`python -m scripts.apply_tools account SITE --created`; `workday-account` still works). That records the site id (id and
date only) in `work/apply/accounts.jsonl`; the old `workday_accounts.jsonl` is still read.
`python -m scripts.apply_tools accounts-needed [--json]` lists the sites of ready jobs that still have no account (jobs
waiting, best priority, an example link). `/apply-batch` claims with `--skip-without-account` (alias
`--skip-workday-without-account`), and releases any row whose packet says `account: none` back to ready without
opening the browser.

From the phone: after each rating run `python -m scripts.notify accounts` sends one push per site that needs an
account (capped by `notify_max_per_run`; a site is pushed again only after 3 days; the tap opens the job's posting URL as stored, and a Workday job that no longer exists is replaced by the tenant's next ready job; the "N more" summary is not repeated within 24 h; a failed push is retried once). Turn on Brave Sync with passwords on
both phone and desktop, and make Brave the default mobile browser (or long-press the link, Open in Brave). Tap the
push, create the account with Brave's suggested password, verify the email, then tap **Created**. That posts
`created:<site id>` to the ack topic, which is derived from your private topic (`NTFY_TOPIC` + `-ack`; never printed or
logged). `python -m scripts.notify ack-poll` (run by the rating script and at the start of `/apply-batch`) records those
replies in the ledger; replies for sites never pushed are ignored.

For a site with an account, unattended runs sign in only if the browser autofills the password;
otherwise the row stops `needs_human` ("workday sign-in: password not autofilled").

## Efficiency and weekly audit

The guard hook logs one JSON line per call to `work/apply/<job>/guard.log` (time, tool, decision, reason, plus `action`,
the host of navigations and the apply_tools subcommand; never typed text, form values, file contents or URL paths).
`python -m scripts.apply_tools efficiency [--days 14] [--out work/apply/efficiency.md]` summarizes calls, wall time,
denied calls, screenshots vs read_page, re-reads and stop reasons per job and per ATS (the time between lines is the
duration proxy). The "JobBot Weekly Audit" task (Sunday 10:00, `scripts/run_audit.ps1`, `/weekly-audit`) turns that and a
12-job ratings sample (`python -m scripts.audit_tools ratings-sample`, drawn from `work/audit/history/`, which
`rating_tools finalize` fills and prunes at 30 days) into `logs/audit-YYYY-MM-DD.md` with proposed instruction changes
(proposals only) and one ntfy push with the counts.

## Applier guard hook
`.claude/agents/applier.md` runs `python -m scripts.applier_guard` as a PreToolUse hook while the applier is active.
`apply_tools prepare` writes `work/apply/current.json` (`current-<id>.json` when `JOBBOT_APPLY_SESSION` is set, as `apply_session.ps1` does, so parallel sessions never share it; `claim.json` likewise) (job dir, resume/cover paths, job URL, ATS, action cap). The guard
fails closed (exit 2) and enforces: only single `apply_tools` (check-url, presubmit, check, account-wall) or
`sheet add-question` commands with no chaining or redirection; Read only inside the current job dir, Write/Edit only that dir's `result.json`;
browser URLs through `url_allowed`; `file_upload` only of the packet's resume/cover; the action cap. The go gate (`awaiting.json`/`go.ok`) and the action counter (`actions.count`) live in
`work/apply/.guard/<job dir>/`, which the applier cannot write: `apply_tools presubmit` stamps the awaiting state,
`approve` answers it, `prepare` resets both (and the budgets below, per job and per attempt). After a stamp every computer action except screenshot, zoom, scroll,
scroll_to, hover, wait and mouse_move is blocked (dry sessions too; there `approve` accepts only `--fix`);
arguments may use only letters, digits, spaces and `_ : . / \ = , ' " ? ! + -`; every other tool (Gmail, WebFetch, ...) blocked, and `mail.google.com` URLs denied. Decisions are logged to `guard.log`.
It cannot see what a click does: clicking a link to another site, or clicking Submit early, is not caught. Also restrict
the Claude in Chrome extension's site permissions to the job and ATS domains. Run from the repo root so `-m` resolves
(a failed import exits 1, which does not block).

## Referral companies

Companies listed under `manual_companies` in `targets.yaml` (matched by whole-word name or alias) are applied to by hand with a referral. When rating makes such a row ready, `reserve-manual` and `import-ratings` set it to `manual` and add the `referral:<date>` tag to `apply_notes`. These rows do not count toward the daily `manual_top_n` picks, and `claim` never takes them. Only rows with fit >= `min_fit_ready` (default 6) are ever ready: lower-fit rows stay `rated`, so they are never referral-tagged, picked as manual, tailored or claimed.

## Hot jobs and phone push

A rated job with fit >= `hot_min_fit` (default 7) that is not disqualified and was posted within `hot_max_age_hours`
(default 48) is marked hot (the `hot` column holds the time). Hot rows are claimed first by `/apply-batch`
and ahead of the others in the manual top-N; `python -m scripts.sheet hot --json` lists the ones not yet applied.

`/rate-jobs fresh` (scheduled every 2 hours, 08:00-22:00 as "JobBot Fresh Rating", `run_rating.ps1 -Fresh`) rates only
postings from the last 24 hours (at most `fresh_max_per_run`, default 10) and tailors only hot rows. Every rating run ends with
`python -m scripts.notify hot`, which pushes each new hot row to your phone once (recorded in `hot_notified`), as soon
as it is rated: a hot row below the tailor floor (`min_fit_tailor`) says "no resume yet" (Tailor it from the web app).

Setup:
1. Install the ntfy app and subscribe to a long random topic (for example 30 random characters).
2. Put `NTFY_TOPIC=<that topic>` in `.env` (git-ignored; never commit it or paste it in logs).
3. Check it: `python -m scripts.notify test`.

Only "<Company> - <Title> (fit N)" and the job URL (the tap target) go through ntfy.sh: no description, no candidate
information. Without `NTFY_TOPIC` the push is skipped with a warning. The Sheet's `hot` and `hot_notified` columns are
added by the next scraper run (or by `notify hot` itself).

## Dashboard

`python -m scripts.dashboard --open` (or `start work\dashboard.html`) builds a local, read-only page from the Sheet: hot, ready, referral/manual, needs-you, applied, rated-below-the-line and outreach. `--dry-run` prints the section counts only. `run_rating.ps1` and `run_contacts.ps1` regenerate it after each run; a failure there only logs a warning.

### Live dashboard

`python -m scripts.dashboard serve [--port N] [--no-open]` runs the same page live from the Sheet on `127.0.0.1` (default port 8765, a free port if taken) and opens the browser. Each job row gets buttons:
- **Mark applied**: only for applications you did by hand. Sets `applied`, `applied_at` now and adds `manual-apply:<date>` to `apply_notes` (also `python -m scripts.sheet mark-applied KEY`). Works from ready, manual, rated, new and needs_human.
- **Not interested**: status `skip`, `fit_notes` prefixed `user: not interested` (also `sheet not-interested KEY`). Not allowed on applied rows.
- **Undo** (shown after either action) puts the previous status, notes and applied_at back.
- **Account created** (panel "Accounts needed", only shown when ready jobs lack an account): records the site like `account SITE --created`; the site must be on the current list. The static page shows the list without the button, and nothing at all if the Sheet cannot be read for it.
- **Start apply session** (header, 1-10 jobs, optional dry run) opens a new PowerShell window running `scripts\apply_session.ps1 -N <n>` (supervised mode). That terminal is where you approve each submit; the dashboard never submits anything. Windows only.

Safety: bad `Host` headers are rejected (DNS rebinding), actions are POST-only with a per-process random token and a same-origin check, and every action is appended to `logs/dashboard_actions.jsonl` with the prior values. The static `work/dashboard.html` stays read-only.

## Posting-text backfill

`python -m scripts.backfill_text [--max N] [--dry-run]` (default 150) fills the `description` of `new` rows that have none, so `export-new` stops deferring and then skipping them as "no posting text". It reads public posting pages only (ATS detail APIs, amazon.jobs, capped/paced public LinkedIn pages, JSON-LD, a link out to a known ATS, else readable page text of 400+ characters), waits at least 1s per host, and stops a host on 401/403/429/captcha or after 5 failures in a row. It fills `posted_at` and pay only when empty and never changes `status`. Failed rows are remembered in `work/backfill_state.json` (retry after 2 days, give up after 3 tries). `run_rating.ps1` runs it before the chunk loop (150 daily, 25 fresh; not on -Dry, not while paused); a failure only logs a warning.

## Pause switch

Scheduled runs (daily rating, fresh rating, contacts) share your Claude usage limit. To keep it for other work:

- `python -m scripts.pause on --hours 4`: pause for 4 hours, then resume on its own. Leave out `--hours` to pause until you turn it off.
- `python -m scripts.pause on --now`: also stop a JobBot task that is running right now. The chunk in progress is lost; rows already rated are kept.
- `python -m scripts.pause off` to resume, `python -m scripts.pause status` to check.
- The live dashboard (`python -m scripts.dashboard serve`) has a Pause/Resume button (4 hours).

While paused, a rating run stops before its next chunk and the contacts run skips. The flag is the file `work/PAUSE`.

## Budgets, fill plan, preflight, resume (apply-audit fixes)
- **Guard budgets** (per job, reset by `prepare`; the block message says what to do instead): screenshots (`targets.yaml`
  `screenshot_budget: {default: 8, workday: 15}`, also on the packet's "Screenshot budget" line; `zoom` counts), the third
  identical state-changing call in a row, Backspace/Delete unless the previous state-changing call was typing, and any
  `computer` call without `tabId`. Reading (`find`, `read_page`, scroll) is never limited, and none of this touches the
  go gate: after `presubmit` every click and key still waits for `approve`. The applier may also Write `page.txt`
  (read_page text, 80k characters max) next to `result.json`.
- **Fill plan**: `apply_tools fill-plan KEY` maps the packet's Form facts onto the fields in `page.txt` and prints one
  `form_input` line per field (values only from the packet; checkboxes, buttons and unknown questions are left to the
  applier; the resume upload is listed last). Advisory.
- **Preflight** (Greenhouse, Lever, Ashby; part of `session-start`, or `apply_tools preflight KEY [--add-questions]`):
  fetches the posting's public form (Greenhouse boards API `?questions=true`, the Lever `/apply` page, Ashby's public
  job-board GraphQL), and lists REQUIRED questions that Form facts, profile-backed topics (authorization, EEO, salary,
  relocation) and `answer_bank.md` headings do not cover word for word. Those are NOT gaps: `session-start` returns
  them in `preflight.unmatched` (status ready). The supervisor (apply-batch step a2) reads the packet and splits them
  into derived answers (clearly determined by packet facts, with a cited source) and real gaps, writes
  `work/apply/<key>/derived.json` and runs `apply_tools derived-answers KEY --file ... --finish-gaps [--dry-run]`: it
  appends a "Derived answers" section to that packet (answers over 500 chars, empty sources and EEO questions are
  rejected; `parse_packet` treats the section like approved answers) and, only for real gaps, adds Questions-tab rows
  and finishes the row `needs_human` before any browser work. A failed fetch or an unknown response shape means
  "skipped": the browser path runs as before. `apply_tools preflight KEY [--add-questions]` still reports raw gaps.
  Lever and Ashby parsers are best effort; Greenhouse is the reliable one.
- **Resume**: the applier lists saved pages in result.json `progress`; the next `prepare` for the SAME job (same resume
  file version, under 2 days old, not applied) writes `progress.json` and the packet's "Previous attempt" section.
  Workday packets also inline `docs/playbooks/workday.md`. `prepare` prints packet-completeness warnings for Workday
  (address, phone, work experience, education, languages, terms consent).
- **session-start**: `apply_tools session-start [--next] [--ats X] [--job KEY[,KEY]] [--exclude KEY ...]` does ack-poll,
  bank-sync (+ requeue), reclaim, expire (first call only), then claim, alive, resume-check, the account check, `prepare`
  and preflight for ONE job and prints one JSON line (`status` ready, retailor or none). Every step also still works
  alone. One job per call; each job keeps its own claim, applier and Submit approval.
- **Submit blocked**: `apply_tools submit-blocked KEY` marks a job whose Submit click was refused; the dashboard shows
  "Submit blocked: click in the open tab" until `record` or `--clear`.

## Reclaim and dry runs

Only `/apply-batch` runs `sheet reclaim` (scheduled rating runs never do). An `applying` row is handed back after 12 hours (`RECLAIM_HOURS`); a row with no claim stamp, or with any file under `work/apply/<key>/` (the applier may have submitted), goes to `needs_human` ("possible submit before crash; check") instead of back to `ready`. `finish --status applied` clears a stale `needs_human_reason`. A dry `claim` changes nothing, so pass `--exclude KEY ...` with the keys already handled to move on to the next row. The dashboard "Start apply session" button refuses while JobBot is paused, while a rating/contacts run holds `work/rating.lock`, or while an apply session it launched is still open.

## Submit approval (supervised runs)
The applier stops at the end of the form and reports the Submit button (`submit_tab_id`, `submit_ref` in result.json).
On the user's go the supervisor runs `python -m scripts.apply_tools approve KEY --submit`, which records the go and arms
exactly one click (tab, ref, action; used once, 15 minutes). The supervisor makes that click; the skill hook
`scripts/submit_gate.py` returns permissionDecision "ask", so Claude Code shows a permission prompt in the terminal and
the Remote Control app, and the click runs only when the user allows it. Any other browser call by the supervisor is
denied; calls from subagents are left to `applier_guard`. Dry: `approve KEY --probe` arms a harmless hover instead.
If arming fails or the prompt is declined, the user clicks Submit in the tab and replies `submitted`.

## Window closes itself
The skill's last step runs `apply_tools session-done` (writes `work/apply/session-<id>.done`). A hidden
`scripts/apply_session_watch.ps1`, started by `apply_session.ps1`, stops that window's claude about 30 seconds later, and
the window closes. Pass `-KeepOpen` to keep it.
