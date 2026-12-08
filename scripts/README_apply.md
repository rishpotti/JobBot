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
