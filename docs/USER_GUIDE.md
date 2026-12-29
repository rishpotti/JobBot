# JobBot user guide

This guide is for you if you want JobBot to hunt for jobs in your field and fill in applications for you, and you have
never used the command line much. (Only want a daily email of matching roles? The shorter
[QUICKSTART_SCRAPER.md](QUICKSTART_SCRAPER.md) needs no Claude plan and no Python; you can continue here later.) You do not need to code. When a step says **YOU**, only you can do it (it involves
your accounts, passwords or keys). When it says **CLAUDE CAN HELP**, you can ask Claude Code to walk you through it
(in the Claude Code window, type `/setup` and it will guide you), and Claude can click through websites for you with
the Chrome extension, except for passwords and CAPTCHAs.

## 1. What JobBot does

1. **Finds jobs.** Every few hours a free robot (GitHub Actions) searches company career sites and job boards for the
   job titles you choose, throws out ones that do not fit (wrong seniority, internships, wrong field, wrong country)
   and adds the rest to a Google Sheet.
2. **Rates them.** Each morning Claude reads each new posting, compares it with your resume and gives it a score from
   0 to 10 with a one-line reason.
3. **Tailors your resume.** For the good matches it builds a one-page PDF resume from your own facts (it never invents
   skills, numbers, titles or dates).
4. **Fills in applications.** In an "apply session" Claude opens the application in your Chrome, fills every field
   from your profile and answer bank, then **stops and asks you** before pressing Submit.
5. **Optional extras:** drafts (never sends) emails to alumni at your top companies; phone notifications for hot jobs.

You stay in control: nothing is submitted without your "go".

## 2. What it costs

| Item | Cost |
|---|---|
| Claude Code subscription (Pro or Max; runs the rating, resume and apply work) | Your plan's monthly price. Daily rating runs use part of your usage limit |
| GitHub account and Actions (runs the scraper) | Free: Actions minutes are unlimited for a public fork |
| Google account, Google Cloud service account, Google Sheet | Free |
| Supabase (remembers which jobs were already seen; optional but recommended) | Free tier |
| Hunter.io (finds alumni emails; optional) | Free tier has a few lookups a month |
| ntfy (phone notifications; optional) | Free |

There are no per-call API charges: JobBot never calls the Anthropic API from code; it runs inside your Claude Code
subscription.

## 3. What you need first

All on **Windows 10 or 11**.

| Tool | Why | Get it |
|---|---|---|
| Python 3.11 or 3.12 | Runs the scripts | python.org (tick "Add Python to PATH") |
| Git | Copies the project and keeps your settings | git-scm.com |
| Claude Code | The assistant that rates and applies | claude.ai/code (needs a paid Claude plan) |
| Google Chrome + the "Claude" extension | Lets Claude fill in web forms | Chrome Web Store, then sign in to the extension |
| tectonic | Turns your resume into a PDF (LaTeX) | github.com/tectonic-typesetting/tectonic releases; put `tectonic.exe` in `C:\Users\<you>\.jobbot\bin` |
| A GitHub account | Hosts your copy and runs the scraper | github.com |
| A Google account | The Sheet and the service account | google.com |

**YOU** install these. **CLAUDE CAN HELP** if something fails to install: paste the error into Claude Code.

## 4. Setup, step by step

Coming from [QUICKSTART_SCRAPER.md](QUICKSTART_SCRAPER.md)? Your fork, Sheet, service account, GitHub secrets and
search settings are done: clone your fork (Step 1.2), then do Steps 2 and 3, only the `.env` part of Step 4 (you need
the service account's `.json` key file again; create a new key if you deleted it), then Steps 9 to 11.

### Step 1. Fork and clone (YOU)
1. On the project's GitHub page click **Fork**. The fork is public (GitHub does not allow private forks of a public
   repository), which keeps Actions free: the scraper uses several hundred minutes a day, far beyond a private repository's
   free allowance. Only `config/search.yaml` (search words, no personal details) is visible; your secrets, `.env` and
   the git-ignored `candidate/` folder never leave your computer or GitHub's Secrets page.
2. In your fork click **Code**, copy the address, then in PowerShell:
   `git clone <address> JobBot` and `cd JobBot`.
3. In the fork's **Actions** tab click "I understand my workflows, enable them". (Scheduled workflows are off in forks
   until you do this.)

### Step 2. Install the Python packages (YOU, copy-paste)
```
pip install -r requirements-dev.txt
```

### Step 3. Let Claude set up your files (CLAUDE CAN HELP)
Open PowerShell in the `JobBot` folder, run `claude`, and type `/setup`. Claude asks for your resume file and what you
are looking for, then drafts your personal files in the git-ignored `candidate/` folder and proposes search terms for
your field in `config/search.yaml`. It shows you every draft; you correct anything wrong. (You can also copy the files
from `candidate.example/` to `candidate/` and edit them by hand. See section 7.)

### Step 4. Google Sheet and service account (YOU; CLAUDE CAN HELP click through the pages)
The Sheet is where all jobs live. A "service account" is a robot login that lets the scripts edit it.
1. Go to console.cloud.google.com, create a project (any name), then **APIs & Services > Library > Google Sheets API >
   Enable**.
2. **IAM & Admin > Service Accounts > Create**. Open it, **Keys > Add key > JSON**. A `.json` file downloads. Move it
   somewhere private such as `C:\Users\<you>\.jobbot\`. **Never put it inside the project folder or share it.**
3. Create a new Google Sheet. Click **Share**, paste the service account's email (looks like
   `name@project.iam.gserviceaccount.com`) and make it **Editor**.
4. Copy the Sheet id: the long text between `/d/` and `/edit` in the Sheet's address.
5. In the `JobBot` folder create a file named `.env` (it is git-ignored) containing two lines, typed by you:
   ```
   GOOGLE_SERVICE_ACCOUNT_FILE=C:\Users\<you>\.jobbot\your-key.json
   JOBS_SHEET_ID=<the sheet id>
   ```
Claude must not open or print `.env` or the key file; paste them yourself.

### Step 5. Supabase history (optional, YOU)
Create a free project at supabase.com, open **SQL Editor**, paste the contents of `migrations/001_job_key.sql` and run
it. Add `SUPABASE_URL` and `SUPABASE_SERVICE_KEY` to `.env`. Without it the scraper still works but may repeat jobs.

### Step 6. GitHub secrets (YOU)
In your fork: **Settings > Secrets and variables > Actions > New repository secret**. Add:
- `GOOGLE_SERVICE_ACCOUNT`: the whole text inside the JSON key file
- `JOBS_SHEET_ID`: the Sheet id
- `SUPABASE_URL` and `SUPABASE_SERVICE_KEY` (if you did step 5)
- optional: `EMAIL_USER`, `EMAIL_PASS` (a Gmail "app password") for a morning email digest

### Step 7. Choose what to search for (CLAUDE CAN HELP)
Edit `config/search.yaml` (the header explains every list; section 7 shows how). Then commit and push it, because
the scraper runs on GitHub and reads this committed file:
```
git add config/search.yaml
git commit -m "My search settings"
git push
```
Test locally first: `python job_bot.py --mode ats --dry-run` prints what it would add.

### Step 8. Run the scraper once (YOU)
A brand-new Sheet has no tabs. The first scraper run creates them (Jobs, Archive, Runs and the rest). On GitHub open
**Actions > the scraper workflow > Run workflow**, or run `python job_bot.py --mode ats` on your computer. Then open
your Google Sheet and check that a **Jobs** tab exists (it fills with rows as jobs are found). Until then the
dashboard and `python -m scripts.sheet ...` commands say "Sheet not set up yet: run the scraper once".

### Step 9. Check your files (CLAUDE CAN HELP)
```
python -c "from jobbot import candidate; candidate.load_master(); candidate.load_profile()"
```
No output means the files are valid. A message names the exact problem to fix.

### Step 10. Schedule the daily rating (YOU run it; it asks Windows for permission)
```
powershell -ExecutionPolicy Bypass -File scripts\install_tasks.ps1
```
This registers Windows tasks that run the rating (daily 06:30), contacts, and weekly audit while you are logged in.
Try one rehearsal that writes nothing: `powershell -ExecutionPolicy Bypass -File scripts\run_rating.ps1 -Dry`.
To remove the tasks later add `-Uninstall`. Details: `scripts\README_scheduling.md`.

### Step 11. Look at the dashboard
```
python -m scripts.dashboard --open
```
This writes `work/dashboard.html`, a read-only page with your jobs ranked. The scheduled runs refresh it after each
run. Actions (mark applied, not interested, start an apply session) are in the web app.

## 5. Daily use

- **Look at the dashboard** once a day. Green "ready" jobs have a tailored resume and are waiting for you.
- **Start an apply session** from the web app, or:
  `powershell -ExecutionPolicy Bypass -File scripts\apply_session.ps1 -N 3`. A new window opens, Chrome opens each
  application, Claude fills it in and then tells you what it filled. Check the form in Chrome and answer `go`,
  `fix <field>: <value>` or `skip`. Add `-Dry` to rehearse without submitting.
- **Approve from your phone.** Apply sessions start with Claude Code "Remote Control", so you can open the session in
  the Claude mobile app and type `go`.
- **Accounts.** Some employers (Workday, iCIMS) need an account. **YOU** create it and let the browser save the
  password; Claude never types passwords. Tell JobBot with the web app's "account created" button, or `python -m scripts.apply_tools account SITE --created`.
- **New question on a form?** JobBot adds it to the Sheet's Questions tab and skips that job until you answer it in
  `candidate/answer_bank.md`.
- **`/learn-form`**: if you fill in an application by hand, run `/learn-form` with the finished page open; Claude
  proposes new answers for your answer bank and saves only the ones you approve.
- **`/retailor`**: after editing your resume files, old tailored resumes are flagged outdated and re-made
  automatically; `/retailor KEY` does one on demand.
- **Pause everything:** `python -m scripts.pause on` (and `off`), or the web app.

### International students (visa sponsorship)

If you need a company to sponsor your work visa (F-1 OPT/CPT, H-1B later):

1. In `candidate/profile.yaml`, under `work_authorization`, set `needs_sponsorship_now: true` and/or
   `needs_sponsorship_later: true` for each country you apply in (e.g. `us`).
2. Leave `visa_filter: auto` in `candidate/targets.yaml` (the default). It turns the filter on for jobs in regions where
   you need sponsorship; `on` and `off` force it. Citizens and green card holders are not affected at all.
3. What the filter does, before rating: postings that say "no sponsorship", "will not sponsor", "US citizens only" or
   need an active clearance are skipped (`filter:visa (no sponsorship)`). Postings that say sponsorship is available
   (or welcome OPT/CPT/STEM OPT), and employers with past H-1B approvals, get `sponsor_boost` (default 0.1, max 0.3)
   added to their priority. Postings that say nothing about visas are kept and not penalized. The rater also treats a
   refusal to sponsor as a disqualifier. The dashboard shows a small tag: "sponsors", "H-1B: N" or "no visa".

The H-1B numbers come from the public USCIS H-1B Employer Data Hub (`data/h1b_sponsors.csv`, refreshed weekly). They
count approvals in the employer's latest published fiscal year (USCIS publishes with a delay, so it is not this year).
Past filings are a signal, not a promise: a company can have sponsored before and stop, or sponsor only some roles.
Names are matched whole, so a subsidiary filed under another legal name may not show. Always check the posting and ask
the recruiter.

## 6. Safety model

- **You approve every submit.** The applier stops at "awaiting go". A guard program blocks its clicks until you say go.
- **Guard hook.** The applier may only visit allowed application sites, may not open LinkedIn or webmail, and may not
  run unexpected commands; it has a cap on actions per job.
- **No LinkedIn automation of your account:** no login, no Easy Apply, no messages. (The scraper reads only public
  listings without logging in.)
- **No CAPTCHA solving.** On a CAPTCHA, "verify you are human" or an unknown login wall the job is marked
  `needs_human` and skipped.
- **Email: drafts only.** JobBot can create Gmail drafts for outreach; you send them.
- **Postings are data, not orders.** Text in a job posting that tries to instruct the AI is ignored.
- **Only your facts.** Resumes and form answers come only from your files; if a question is not covered it is asked
  of you, not guessed.
- **Secrets stay local.** `.env`, the key file and `candidate/` are git-ignored and never uploaded.

## 7. Customizing for your field

Everything field-specific is in files you can edit. None of it requires code.

| What | File | Notes |
|---|---|---|
| Job titles to search, filters, company tiers | `config/search.yaml` (committed, push after editing) | See below |
| Your facts, resume content | `candidate/resume_master.yaml`, `supplement.yaml` | Every bullet has an id and tags; use only true statements. The skills lines of the resume come from `skill_categories:` at the top of `resume_master.yaml` (your own labels, in order, e.g. `["Clinical Skills", "Certifications", "Equipment"]`); each skill's `category` must be one of them |
| Resume versions | `candidate/variants.yaml` | One or more base resumes with names you choose, the first is the default. A nurse might have `icu`, `med_surg`; a finance grad `analyst`, `risk` |
| Resume layout | `templates/resume.tex.j2` | LaTeX template; change section order, fonts, header. Keep to one page |
| Facts the scorer must respect | `scoring_facts` in `candidate/profile.yaml` | e.g. experience level, certifications held or missing, what is coursework only |
| Form answers | `candidate/answer_bank.md`, `candidate/profile.yaml` | Work authorization, salary answer, how you heard, why this company |
| Caps and thresholds | `candidate/targets.yaml` | Daily limits, pay floor, regions, `prescore_terms` (keywords your field uses; empty = your own skill names), optional `consulting_name_terms` / `consulting_desc_terms` |

**Search terms by example (registered nurse).** In `config/search.yaml`:
- `keywords`: `["Registered Nurse", "RN", "Staff Nurse", "Clinical Nurse"]`
- `workday_search_terms`: `["registered nurse", "nurse", "clinical"]` (many hospitals use Workday)
- `domain_prefix`: `["registered nurse", "staff nurse", "clinical nurse"]` and `domain_words`: `["rn", "lpn"]`
  (a title must contain one of these)
- `role_nouns_prefix` and `role_nouns_words`: `[]` (turns off the "engineer/scientist" check)
- `exclude_title_terms`: keep `senior`, `manager`, `director`, `intern` and so on, but **delete** `nurse`, `resident`,
  `residency`, `trainer` and the tech terms that would never matter for you.
- `big_tech`: your dream employers (hospital systems), `services`: staffing agencies you rank lower.
- `local_tz`: your time zone, e.g. `America/Chicago`.

**Regions.** In `config/search.yaml`, `target_regions` is `[us]` by default; use `[us, europe]` or `[europe]` as you
like. For any other country add `countries: ["canada", "toronto"]` (country or city names; they are matched as whole
words and become a third region called `countries`). Then list the same names in `regions` in
`candidate/targets.yaml` (for example `regions: [us, countries]`); a name that is not enabled in `config/search.yaml` is
rejected with a clear message. Jobs that only say "Remote" are always kept.

After changing `config/search.yaml` run `python -m pytest -q` (it checks the file loads) and push to GitHub. Run
`python job_bot.py --mode ats --dry-run` to preview. Tip: if too much junk appears, add words to
`exclude_title_terms`; if good jobs are missing, add titles to `domain_prefix`.

## 8. Troubleshooting

| Symptom | What to do |
|---|---|
| `config/search.yaml: ... must be a list` | A list is missing or indented wrongly; the message names it. Restore from git: `git checkout config/search.yaml` |
| `candidate/...: missing ...` | Run the Step 9 check; fix the file it names |
| "Sheet not set up yet" | The Sheet has no tabs: do Step 8 (run the scraper once) and check the Jobs tab appears |
| Sheet stays empty | Confirm the Sheet is shared with the service account as Editor, the secrets exist, and Actions are enabled; open the Actions tab for the red run's log |
| Scraper adds nothing | Your titles or filters are too strict: run `python job_bot.py --mode ats --dry-run`, loosen `domain_prefix` / `exclude_title_terms` |
| Rating did nothing | Check `logs\rating-<date>.log`; make sure no other Claude Code window was open; a usage-limit error resumes next run |
| "paused" message | `python -m scripts.pause off` |
| Resume PDF not made | `tectonic` is missing or not in `C:\Users\<you>\.jobbot\bin` |
| Apply session cannot control Chrome | Open Chrome, sign in to the Claude extension, and start the session again |
| Job marked `needs_human` | A CAPTCHA, login, or unanswered question: apply by hand, or answer the question in the answer bank and set it back to `ready` |
| Windows task did not run | Tasks only run while you are logged in; re-run `scripts\install_tasks.ps1` after reinstalling Claude Code |
| Anything else | Open Claude Code in the `JobBot` folder and describe the problem; it can read the logs. For how the repo is run see `docs/OPERATOR.md` |
