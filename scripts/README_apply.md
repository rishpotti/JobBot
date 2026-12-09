# Running a supervised apply session

Applying is interactive: Rish watches Chrome and approves every submit. It is never scheduled.

## Run

    claude --chrome
    /apply-batch 10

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

**Workday.** `prepare` puts `Workday tenant: X (account: exists|none)` and an `Action cap` line (default 40, Workday 70,
set under `action_cap` in `targets.yaml`) in the packet. For a new tenant the applier creates an account with the profile
email; Chrome's password manager generates and saves the password (the bot never types, sees or stores one) and the
tenant is recorded in `work/apply/workday_accounts.jsonl` (tenant and date only) via
`python -m scripts.apply_tools workday-account TENANT --created`. Email verification opens one Gmail search tab
(`from:myworkday newer_than:1h`), reads the newest message's code or link and closes it. If Chrome does not offer to save
the password, or sign-in needs a password it cannot autofill, the row stops `needs_human` ("workday sign-in"); sign in
yourself once and re-run it.

## Applier guard hook
`.claude/agents/applier.md` runs `python -m scripts.applier_guard` as a PreToolUse hook while the applier is active.
`apply_tools prepare` writes `work/apply/current.json` (job dir, resume/cover paths, job URL, ATS, action cap). The guard
fails closed (exit 2) and enforces: only single `apply_tools` (check-url, presubmit, check, workday-account) or
`sheet add-question` commands with no chaining or redirection; Read/Write/Edit only inside the current job dir;
browser URLs through `url_allowed`; `file_upload` only of the packet's resume/cover; the action cap (counted in
`<job dir>/actions.count`); every other tool (Gmail, WebFetch, ...) blocked. Decisions are logged to `guard.log`.
It cannot see what a click does: clicking a link to another site, or clicking Submit early, is not caught. Also restrict
the Claude in Chrome extension's site permissions to the job and ATS domains. Run from the repo root so `-m` resolves
(a failed import exits 1, which does not block).

## Referral companies

Companies listed under `manual_companies` in `targets.yaml` (matched by whole-word name or alias) are applied to by hand with a referral. When rating makes such a row ready, `reserve-manual` and `import-ratings` set it to `manual` and add the `referral:<date>` tag to `apply_notes`. These rows do not count toward the daily `manual_top_n` picks, and `claim` never takes them.
