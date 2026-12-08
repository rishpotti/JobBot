# Outreach (M7)

`/find-contacts` finds alumni at your top-priority companies, looks up their emails, drafts messages and creates Gmail
drafts. It never sends anything and never opens LinkedIn pages.

## Flow

1. `sheet outreach-export` writes `work/outreach_todo.jsonl` (rows with priority >= `outreach_min_priority`).
2. `outreach_tools todo` keeps at most 5 companies (one row each, skipping companies that already have 2 Outreach rows)
   and writes `work/outreach/todo.json` and `work/outreach/brief.md` (your name, schools, proof points, the guide).
3. The skill runs WebSearch queries like `site:linkedin.com/in "Example Corp" ("State University")` and keeps up to 3
   alumni per company whose snippet shows both the company and a school. Only result titles and snippets are used.
4. `find_emails lookup` fills `email`, `email_confidence`, `email_source`.
5. The skill drafts: email (subject + body, at most 90 words), LinkedIn message (at most 300 characters, for after a
   note-less invitation), connection note (at most 200 characters), follow-up (at most 60 words).
6. `outreach_tools validate ... --sheet` checks lengths, schools, invented numbers and the 3-notes rule; problems are
   fixed and re-validated (twice at most).
7. `sheet outreach-import` writes the Outreach tab; `outreach_tools pending-drafts` then `create_draft` and
   `sheet outreach-mark KEY "NAME" --gmail-draft-id ID` create the Gmail drafts.

Run it daily at 07:15 (`scripts\install_tasks.ps1`, see `README_scheduling.md`), or by hand:
`powershell -ExecutionPolicy Bypass -File scripts\run_contacts.ps1 -Dry`. If the Gmail connector was unavailable, run
`/outreach-drafts` in an interactive session to create the pending drafts.

## Hunter setup

Put `HUNTER_API_KEY=<your key>` in `.env` (see `.env.example` if present; the file is git-ignored). The free tier is
enough. Credits are spent sparingly: one `domain-search` per new company domain learns its address pattern (for example
`{first}.{last}`), which is cached in `~/.jobbot/email_patterns.json` (`JOBBOT_EMAIL_CACHE` overrides the path; a
missing pattern is cached for 30 days). Later contacts at that domain cost nothing. An `email-finder` call is used only
when a domain has no pattern, and only while under `hunter.max_lookups_per_day` in `targets.yaml`. Addresses below
`hunter.min_confidence` are dropped (the contact keeps its LinkedIn channel). Check usage with
`python -m scripts.find_emails stats`. Only contact names and company domains are sent to Hunter.

## The 3-notes-a-month rule

LinkedIn limits personalized connection notes, so only the month's top 3 contacts (by priority) get a
`connection_note`; everyone else gets a note-less invitation, then the `linkedin_message` once they accept. `validate`
counts notes already used this calendar month from the Outreach tab.

## Sending and follow-ups

You send everything yourself. Open the Gmail draft, review, send; for LinkedIn paste the text yourself. Then mark it:

    python -m scripts.sheet outreach-mark KEY "Name" --status sent

That sets `follow_up_on` to 7 days later (weekends move to Monday). `python -m scripts.sheet followups` lists rows due;
the next run drafts the follow-up (status becomes `followup_drafted`, so it is not listed twice). When someone answers:
`--status replied`; when you give up: `--status closed` (both clear the follow-up date). Add `--dry-run` to any
`outreach-mark` to preview.
