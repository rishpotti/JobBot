# JobBot

Finds new entry-level, full-time AI/ML/data/software roles in the **US and Europe** and appends them to a Google Sheet (the `Jobs` tab). Supabase remembers what was already scraped so nothing is added twice.

## What runs where (GitHub Actions)

| Workflow | When (UTC) | Does |
|---|---|---|
| `ats_poll.yml` | every 2 hours | Polls the Greenhouse / Lever / Ashby boards in `data/ats_boards.csv` |
| `boards.yml` | 11:00, 17:00, 23:00 | Indeed (US) via jobspy for one third of the keywords per run (slots 1-3), plus up to 8 LinkedIn queries alternating US/Europe (LinkedIn throttles hard, so it is capped; Google is off in `config.py` because jobspy's Google scraper returned nothing). The 11:00 run also emails the last 24 h of new rows |
| `weekly.yml` | Sundays 08:00 | Writes `.github/heartbeat` so GitHub never disables the schedules. Discover/harvest/archive steps arrive in M2/M3 |

`ats_poll` and `boards` share a concurrency group so two runs never write at once.

Pipeline: scrape, merge duplicates across sources, drop locations outside US/Europe, filter (company, title, employment type, seniority, years of experience), drop rows seen in Supabase or already in the Sheet, enrich only the new rows (LinkedIn descriptions, Greenhouse pay, salary from text, clearance/citizenship/sponsorship flags), then write the Sheet, then Supabase history.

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
python job_bot.py --mode ats|boards|lists|all|digest [--slot 1|2|3|all]
                  [--dry-run] [--email] [--save-raw PATH] [--load-raw PATH]
```
- `--mode` takes a comma list (`boards,lists`); `lists` is a placeholder until M2.
- `--dry-run` does everything except write (no Sheet, Supabase or email) and prints a summary plus the first 15 new rows.
- `--email` emails this run's new rows after writing. Without a Sheet it is the only way history is written.
- `--mode digest` emails the Sheet rows scraped in the last 24 h.
- `--save-raw` / `--load-raw` pickle the raw rows so filter changes can be compared on the same data.

Tests and lint: `python -m pytest -q` and `ruff check .`

## Tuning
- `data/companies.csv`: the company allow-list (name, category, priority).
- `data/ats_boards.csv`: ATS boards to poll (`active`, `fail_count`).
- `jobbot/config.py`: keywords and slots, `HOURS_OLD`, `RESULTS_WANTED`, sleeps, size thresholds, Europe query.
- `jobbot/filters.py`: title, seniority, location and experience rules.
