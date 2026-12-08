# JobBot

Finds new entry-level, full-time AI/ML/data/software roles in the **US and Europe** and appends them to a Google Sheet (the `Jobs` tab). Supabase remembers what was already scraped so nothing is added twice.

## What runs where (GitHub Actions)

| Workflow | When (UTC) | Does |
|---|---|---|
| `ats_poll.yml` | every 2 hours (fast set), 00:30/06:30/12:30/18:30 (Workday) | Polls the active boards in `data/ats_boards.csv`: Greenhouse, Lever, Ashby, SmartRecruiters, Workable every 2 h (`--ats` split, about 25-40 min), Workday every 6 h as its own job (about 25 min; 500 tenants x 7 search terms) |
| `boards.yml` | 11:00, 17:00, 23:00 | `--mode boards,lists`: Indeed (US) via jobspy for one third of the keywords per run (slots 1-3), up to 8 LinkedIn queries (capped; LinkedIn throttles hard; Google is off in `config.py`), plus the curated lists (SimplifyJobs, speedyapply, zapply, landedjobs), the HN "Who is hiring" thread, and YC Work at a Startup pages. YC companies without an ATS board are split by slot (every third company, sorted), so each run covers a third and the three runs cover all of them daily. The 11:00 run also emails the last 24 h of new rows |
| `weekly.yml` | Sundays 08:00 | In order: `scripts.harvest_boards` (boards found in list-source links, re-checks existing ones), `yc.refresh_companies`, `scripts.discover_ats` (finds boards for companies without one; incremental, 30-day cache), then commits `data/ats_boards.csv`, `data/yc_companies.csv`, `data/discovery_cache.json` and the heartbeat. Steps continue on error |

`ats_poll` and `boards` share a concurrency group so two runs never write at once.

Pipeline: scrape, merge duplicates across sources, drop locations outside US/Europe, filter (company, title, employment type, seniority, years of experience), drop rows seen in Supabase or already in the Sheet, enrich only the new rows (LinkedIn descriptions; Greenhouse/Workday/SmartRecruiters/Workable detail pages for description and pay, capped by `DETAIL_FETCH_MAX`; salary from text; YC batch; clearance/citizenship/sponsorship flags) and re-check full-time/experience on what the detail pages revealed, then write the Sheet, then Supabase history.

## Setup

### Google Sheet
1. Create a Google Cloud service account, enable the **Google Sheets API**, and download its JSON key.
2. Create a Sheet and share it with the service account's email as **Editor**. Tabs and headers are created automatically on the first real run.
3. GitHub secrets: `GOOGLE_SERVICE_ACCOUNT` (the full JSON text) and `JOBS_SHEET_ID` (the id in the Sheet URL).

### Supabase (history)
Run `migrations/001_job_key.sql` in the Supabase SQL Editor **before the first new run**. It adds the `job_key` column, backfills it, and drops the old `enriched_jobs` / `contacted_history` tables. Secrets: `SUPABASE_URL`, `SUPABASE_SERVICE_KEY`.

### Email (fallback digest)
Secrets: `EMAIL_USER`, `EMAIL_PASS` (Gmail app password), `EMAIL_RECEIVER` (optional, defaults to `EMAIL_USER`).

## Local use

```
pip install -r requirements-dev.txt
```
Put the local settings in `.env` (git-ignored):
```
GOOGLE_SERVICE_ACCOUNT_FILE=C:\path\to\key.json
JOBS_SHEET_ID=...
```
Without `SUPABASE_*` set, history dedup is skipped (a warning is printed).

```
python job_bot.py --mode ats|boards|lists|all|digest [--slot 1|2|3|all] [--ats workday,lever,...]
                  [--dry-run] [--email] [--save-raw PATH] [--load-raw PATH]
```
- `--mode` takes a comma list (`boards,lists`). `--ats` limits `--mode ats` to some ATS (greenhouse, lever, ashby, workday, smartrecruiters, workable). `--slot` also picks the third of YC companies in `lists` mode.
- `--dry-run` does everything except write (no Sheet, Supabase or email) and prints a summary plus the first 15 new rows.
- `--email` emails this run's new rows after writing. Without a Sheet it is the only way history is written.
- `--mode digest` emails the Sheet rows scraped in the last 24 h.
- `--save-raw` / `--load-raw` pickle the raw rows so filter changes can be compared on the same data.

Tests and lint: `python -m pytest -q` and `ruff check .`

## Tuning
- `data/companies.csv`: the company allow-list (name, category, priority).
- `data/ats_boards.csv`: ATS boards to poll (`active`, `fail_count`). Maintained by the weekly scripts (a board goes inactive after 3 failed weekly checks); Workday rows use `slug_or_tenant` = `<tenant>.wd<N>` plus `site`. Run the scripts locally with `python -m scripts.harvest_boards [--dry-run] [--limit N]` and `python -m scripts.discover_ats [--only yc|companies] [--max-companies N] [--dry-run]` (never run both at once; both write the CSV).
- `data/yc_companies.csv`: YC companies hiring (refreshed weekly); matched by exact name only, giving `match_type=yc`, `yc_batch` and `yc_team:<n>` flags. Work at a Startup rows have `apply_channel=waas`.
- `data/discovery_cache.json`: outcome of each discovery attempt, so weekly runs only recheck companies after 30 days.
- `jobbot/config.py`: `DETAIL_FETCH_MAX`, `WORKDAY_SEARCH_TERMS`, `WORKDAY_MAX_PAGES_PER_TERM`, keywords and slots, `HOURS_OLD`, `RESULTS_WANTED`, sleeps, size thresholds, Europe query.
- `jobbot/filters.py`: title, seniority, location and experience rules.
