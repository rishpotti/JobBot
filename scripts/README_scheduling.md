# Scheduling the rating and contacts loops

Scraping runs in GitHub Actions. The Claude-driven rating loop runs on the laptop under Windows Task Scheduler,
because `claude` signs in with the user's subscription and the candidate files live there.

## Rehearse first

    powershell -ExecutionPolicy Bypass -File scripts\run_rating.ps1 -Dry -CandidateDir E:\path\to\candidate

`-Dry` runs `/rate-jobs dry`: it reads the Sheet and writes only under `work\` and `logs\`. Check
`logs\rating-YYYY-MM-DD.log` and the saved `logs\rating-YYYY-MM-DD.json` (has `total_cost_usd`, a list-price
estimate, not your Pro limit).

## Install / remove

    powershell -ExecutionPolicy Bypass -File scripts\install_tasks.ps1 [-At 06:30] [-CandidateDir <dir>]
    powershell -ExecutionPolicy Bypass -File scripts\install_tasks.ps1 -Uninstall

Registers "JobBot Rating" (daily 06:30) and "JobBot Contacts" (daily 07:15, `-ContactsAt`; runs `run_contacts.ps1`,
i.e. `claude -p "/find-contacts"`; see `README_outreach.md`), each with: wake to run, run as soon as possible after a missed start, only while you
are logged on, start in the repo, full path to `claude` resolved at install time (re-run the installer after
reinstalling Claude Code). `-WhatIf` shows what would happen.

## What a run does

`run_rating.ps1` cd's to the repo, sets `JOBBOT_CANDIDATE_DIR` (if `-CandidateDir` given), puts
`%USERPROFILE%\.jobbot\bin` (tectonic) on PATH, runs
`claude -p "/rate-jobs" --model sonnet --permission-mode default --max-turns 200 --output-format json --allowedTools ...`,
then calls `python -m scripts.sheet log-run --mode rating --status ok|error --note "exit=.. cost_usd=.. turns=.."`.
Anything not in `--allowedTools` (the `$AllowedTools` list at the top of the script; keep it equal to the skills'
`allowed-tools`) is denied without prompting, so a new tool need shows up as an error in the log.

If `claude` exits non-zero (e.g. a usage limit) the Runs tab gets an `error` row and the next run picks up the rows
still `new` (rows beyond the daily cap or the top N are never marked `skip`).
Logs: `logs\rating-YYYY-MM-DD.log`. Don't run two sessions at once; stop other Claude Code sessions before 06:30.

## Contacts run

    powershell -ExecutionPolicy Bypass -File scripts\run_contacts.ps1 -Dry -CandidateDir E:\path\to\candidate

Same mechanics as the rating run (`--model sonnet`, `--allowedTools` list at the top of `run_contacts.ps1`, which adds
WebSearch and the Gmail `create_draft` tool but no WebFetch and no send tool; a denial or a missing
`RUN_STATUS: ok` line is logged as an error), logging to `logs\contacts-YYYY-MM-DD.log` and a `contacts` row in the Runs
tab. It starts 45 minutes after rating so the two never overlap.
