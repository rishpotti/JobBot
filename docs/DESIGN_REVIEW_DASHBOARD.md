# JobBot dashboard: design review and target concept

Sources: `scripts/dashboard.py` (render, job_table, _action_cell, needs_html, CSS, JS, LIVE_JS) and the live page at
127.0.0.1:8765, viewed at desktop width (1280 px). The window resize to phone width did not take effect in the
browser, so the mobile findings below come from the code (column counts, `overflow-x:auto`, `white-space:nowrap`
action cells). No action buttons were clicked. Company names, titles and notes are left out on purpose.

---

## 1. Diagnosis: top 12 problems, ranked by impact

1. **Nothing tells you what to do next.** The first screen is a toolbar with 9 equal-weight controls, an 80-word help
   paragraph, 8 tiles, and then an 18-row "Accounts needed" table. The first job row only appears after about 1.5
   screens of scrolling. The filter box sits *below* the accounts table, so it is off-screen when you need it.
2. **The same job shows up in several sections.** `collect()` builds Hot and Top fit from ready+manual rows, and Ready
   and Referral & manual then list those rows again. A hot ready job appears twice, and each copy has its own buttons
   and tick boxes (the JS works around this with `rowsFor(key)` syncing). The sections are really filters, but they
   look like separate buckets, so counts and tiles add up to more than the real number of jobs.
3. **Very low density: about 3 jobs per screen.** The Notes column wraps into a narrow column 6-9 lines tall, so each
   row is roughly 150 px. Internal tokens leak into the notes (`| variant=… | pay_est=…`). With 185 ready jobs, that
   is about 60 screens of scrolling.
4. **Three kinds of tick box and five launch controls.** The leftmost box means *apply* on ready/manual rows and
   *tailor* on rated rows: same position, same look, different meaning. A third "re-tailor" box hides inside the
   Actions cell. On top of that come Start apply session (top N + number field + dry run), Apply to selected, Tailor
   selected, Re-tailor selected and Clear selection. The user has to know a row's status to know what its box does.
   This is the root of the Tailor vs Re-tailor confusion.
5. **Feedback shows up far from the click.** Row feedback is a "(saving)" label in the row, but errors and "still
   saving" messages go to `#msg` in the top toolbar, which is usually scrolled out of view. A Sheet write takes 1-5 s
   or more under quota. After each action `refreshLive()` fetches and parses the *whole page*, replaces every section
   and re-runs Show all, so rows jump, disappear and come back. That is the "rows lingering" complaint. When a session
   is launched, the only feedback is "opened in a new terminal window", and the dashboard never shows its progress.
6. **Questions can't be answered here.** "Needs you (3)" opens on "Nothing here." (the needs_human list is empty),
   and below that is a read-only, truncated table of questions. Answering means going to the Sheet, finding the row,
   typing, coming back and pressing "Back to ready" on the blocked job: five steps across two apps.
7. **The "Hot: apply now" section mostly can't be applied to.** Most hot rows show a "no company link" pill where
   the tick box should be, so the section built for urgency is the one the automation can't act on, and the page
   doesn't say what to do about it. The hot pill also appears on rows in "Rated, below the ready line", which
   contradicts "apply now".
8. **The row buttons change from row to row and all look the same.** Mark applied / Manual only / Back to ready /
   Not interested come and go depending on status, so they never sit in the same place. The destructive "Not
   interested" looks exactly like "Mark applied" and sits next to it. There are no keyboard shortcuts.
9. **The scores are hard to read.** Fit is an integer from 1 to 10, priority is a 4-decimal float (0.7989), and the
   sort order depends on priority, which the user can't interpret. Accounts are ranked by "Best priority 0.5273".
10. **No detail view.** To judge a job you open the external posting. To check the resume you open a raw PDF in a new
    tab. The page never shows posting, fit reasoning and tailored resume side by side, and never shows what the
    tailor changed.
11. **No view of the system's health.** You see "scheduled runs: running" and the data age, but not the last scrape or
    rating result, errors, sessions in progress, or whether the laptop is free. "Rated backlog (new) 220" is a tile you
    can't act on. There are two refresh controls (Refresh and "Reload from the Sheet now").
12. **Mobile and accessibility.** Tables of 9-11 columns scroll sideways and the action cells don't wrap, so the page
    is unusable on a phone (and it only works on localhost anyway). Red (#e0393e) is the brand, link, badge and accent
    color at once, so counts look like errors. Red link text on the card background is about 4.3:1, below AA for 14 px
    text. Sorting means clicking a `th` (no button, no `aria-sort`). Tick boxes are labelled only "select". The page is
    dark-only.

---

## 2. Target concept

### 2.1 Core idea: one job, one lifecycle, views instead of buckets

Each job is one record with one status:
`new → rated → (building resume) → ready | manual | referral → queued → applying → applied → interviewing | offer | rejected`,
plus the side states `needs_you`, `not_interested` and `expired`. Hot and top fit become **flags and sort boosts**,
not sections. Every list is a filtered view of the same table, so a job appears once, anywhere.

The two scores become one **Match** number from 0 to 100, with Fit 1-10 shown as a secondary badge. Priority is used
internally and never shown with decimals.

### 2.2 Information architecture

| Screen | Purpose | Mobile tab |
|---|---|---|
| **Today** (home) | Blockers first, then the jobs to decide on, then queue status | Today |
| **Jobs** | Every job: saved views (Ready, Hot, Manual, Referral, Below line, All), search, bulk actions | Jobs |
| **Inbox** | Questions, accounts to create, blocked submits: everything that needs *you* | Inbox (badge) |
| **Activity** | Command queue (apply/resume/rate runs), live session progress, recent actions with undo | Activity |
| **Applied** | Applications as a pipeline (applied → interview → outcome), weekly chart, outreach follow-ups | More |
| **Health** | Run history (scrape, rate, contacts), errors, laptop agent online/offline, pause, data freshness | More |
| **Settings** | Caps, pause defaults, notifications, theme, MFA, (later) users | More |

A job **detail drawer** opens from anywhere (right pane on desktop, full sheet on mobile) with the tabs Overview
(match breakdown, gaps, salary estimate, posting summary, apply route), Resume, Cover letter, Posting and History.

### 2.3 Desktop layout (Today)

```
┌──────────────────────────────────────────────────────────────────────────────────────────────┐
│ JobBot   Today  Jobs  Inbox(3)  Activity  Applied  Health      [⌘K search]   ● Laptop online │
├──────────────────────────────────────────────────────────────────────────────────────────────┤
│ NEEDS YOU (3)                                                         [Open inbox →]         │
│ ┌ Question blocks 2 jobs ─────────────────┐ ┌ Account needed ───────┐ ┌ Submit blocked ────┐ │
│ │ "Are you currently enrolled…"           │ │ Workday · 1 job       │ │ Click Submit in     │ │
│ │ ( Yes )  ( No )   ☑ save to answer bank │ │ [Open site] [Created] │ │ the open tab        │ │
│ └─────────────────────────────────────────┘ └───────────────────────┘ └─────────────────────┘ │
├──────────────────────────────────────────────┬───────────────────────────────────────────────┤
│ DECIDE  12 new since yesterday   [Ready ▾]   │  DETAIL                                        │
│ ☐ 92  Company · Title        Remote  2d  🔥  │  Match 92  · Fit 9/10 · resume: swe (current)  │
│▶☐ 88  Company · Title        NYC     1d      │  Strong: retrieval, evals, Python             │
│ ☐ 85  Company · Title        SF      3d  ⚠link│  Gaps: chip design                             │
│ ☐ 81  Company · Title        Remote  5d      │  Est. pay $…   Apply via: Greenhouse           │
│   …15-20 rows visible, 44 px each            │  [Resume preview thumbnail]  [Open posting]    │
│                                              │  ─────────────────────────────────────────     │
│                                              │  [A Queue apply] [M Manual] [X Not interested] │
├──────────────────────────────────────────────┴───────────────────────────────────────────────┤
│ 3 selected ·  [Queue apply (3)]  [Resumes ▾]  [Manual]  [Not interested]  [Clear]   Esc      │
└──────────────────────────────────────────────────────────────────────────────────────────────┘
```

### 2.4 Mobile layout (PWA)

```
┌──────────────────────────┐      ┌──────────────────────────┐
│ Today          ● laptop  │      │ ← Job               ⋯    │
│ ┌ 3 things need you ───┐ │      │ Match 88 · Fit 8/10      │
│ │ 1 question · 2 accts │ │      │ Company · Title          │
│ └──────────────────────┘ │      │ NYC · posted 1d · 🔥     │
│ Decide (12)              │      │ Strong: …  Gaps: …       │
│ ┌──────────────────────┐ │      │ [Resume ▸] [Posting ▸]   │
│ │ 92 Company           │ │ tap→ │                          │
│ │ Title · Remote · 2d  │ │      │                          │
│ └──────────────────────┘ │      │ ┌──────────────────────┐ │
│  ← swipe: not interested │      │ │ Queue apply │ Manual │ │
│    swipe: queue apply →  │      │ └──────────────────────┘ │
├──────────────────────────┤      └──────────────────────────┘
│ Today Jobs Inbox Activity│
└──────────────────────────┘
```

Cards are 72 px tall with 44 px touch targets. A swipe always shows a labelled background (green "Queue",
gray "Not interested") and is followed by an undo toast.

### 2.5 The five workflows, redesigned

**A. Daily triage (about 3 minutes instead of about 15)**
1. Open Today. The Needs you strip is at the top; each blocker is resolved inline (see C).
2. The Decide list shows jobs that are new since your last visit, ranked by Match. The first row is focused and the
   detail pane is already filled in.
3. `j/k` move between rows. `a` queues an apply, `m` marks manual, `x` marks not interested, `o` opens the posting,
   `r` opens the resume. The row slides out at once and a toast shows "Not interested · Undo (z)".
4. When the list is empty, the page says "All caught up. Next rating run 07:00. 4 applies queued", with no blank
   table.

**B. Applying and queuing**
1. Select jobs (click, `space`, shift-click for a range, or "Select top 5"), then **Queue apply (n)**.
2. The selection bar checks eligibility *before* queuing: "5 selected · 4 will be queued · 1 skipped: no company link
   [why?]". Caps are explained the same way ("10 max per session; 3 will wait for the next one").
3. The commands go into the queue. Activity shows each one: Queued → Laptop claimed → Filling 2/4 → **Waiting for
   your OK in the terminal** → Submitted / Needs you. If the laptop is offline, the card reads "Runs when your laptop
   is online" and nothing fails.
4. "Start apply session for top N" becomes **Queue next N ready** on Activity, the same command with a different
   source.
5. Submit approval stays in the terminal (the current safety model). The phone only gets a notification that a
   session is waiting. Remote approval with a screenshot preview could come later as an opt-in, after a security
   review.

**C. Answering questions**
1. An Inbox card shows the full question, the field type rendered as the real control (radio buttons from the options,
   text box, yes/no), the company, and "blocks 2 jobs".
2. Suggestions come from similar answered questions in the answer bank ("You answered a similar one: No").
3. Save writes the answer, offers "Save to answer bank (all companies)" or "This company only", and **puts the
   blocked jobs back to ready automatically**, with an undo. The separate "Back to ready" button goes away for this
   case.

**D. Reviewing a tailored resume**
1. Detail drawer → Resume tab: an inline PDF preview at one-page scale and the variant name.
2. A **"What changed" panel** beside it lists bullets swapped in or out and reworded lines (from the tailor plan in
   `work/plans/`), plus the posting keywords it covers. An "Outdated" badge appears when master/supplement/variants
   changed after the build.
3. Actions: **Looks good** (marks it reviewed), **Rebuild** (optional note such as "lean on the eval work"; queued),
   **Open PDF**. A cover letter tab appears only when one exists.

**E. Monitoring runs and health**
1. The Health screen shows a timeline of runs (scraper in Actions, daily rating, contacts, weekly audit), each with
   counts (scraped, deduped, rated, tailored) and its error, linked to the log.
2. Status lights: data freshness, laptop agent heartbeat, queue depth, Sheet/DB quota.
3. Pause offers a duration choice (1 h, 4 h, until tomorrow, until resumed) and shows the resume time. The backlog
   tile becomes **"220 waiting to be rated · Queue a rating run"**.

### 2.6 One selection and action model (replaces Tailor vs Re-tailor)

- **One tick box per row, always in the same place, always meaning "select".** A ticked job stays selected across
  views and filters and survives reloads (stored per user). The bar shows "n selected" and an "only show selected"
  toggle.
- **One bulk bar** with verbs that apply to the selection. Each verb works out per job what to do and shows the
  split before running:
  - **Queue apply**: ready or manual jobs with a company link. Others are skipped, with the reason.
  - **Resume ▸ Build / Rebuild**: *one* command. A job with no resume gets built (tailor). A job with an outdated or
    any existing resume gets rebuilt (retailor). The confirmation reads "3 new resumes, 2 rebuilds", and an option
    "keep status / make manual" replaces the current implicit rule that tailored rated jobs end up manual.
  - **Mark manual**, **Back to ready**, **Not interested**, **Mark applied (by hand)**.
- The row's own actions show the same verbs, so the single-job and bulk paths match. Verbs that don't apply are
  disabled with a reason, never silently missing.

### 2.7 Interaction model

- **Optimistic and local.** Every state change shows within 100 ms, the row leaves its view, and an undo toast
  stays for 8 s. A server error puts the row back *in place* with an inline red note and a Retry button.
- **Realtime patches, not page swaps.** Supabase realtime pushes row-level changes and the client patches only the
  rows that changed (keyed by job_key). The scroll position, focus and selection never move.
- **Keyboard first on desktop.** `j/k`, `space` select, `x/a/m/r/o`, `z` undo, `/` search, `g t` / `g j` / `g i`
  jump to Today / Jobs / Inbox, `?` lists the shortcuts, `⌘K` opens a command palette for any job or action.
- **Bulk:** shift-click ranges, "select all in view (n)", caps enforced with an explanation.
- **Mobile:** swipe actions, long-press to select, pull to refresh. Commands made offline are queued and synced, with
  an offline banner.

### 2.8 Density and visual system

- **Density:** compact rows (44 px) by default on desktop, with a comfortable option (56 px). Notes become a one-line
  summary of strengths and gaps; the full text lives in the detail pane. Dates are relative ("2d") with the absolute
  date on hover. Numbers use tabular figures and are right-aligned.
- **Type scale:** 12 / 14 / 16 / 20 / 28 px, system UI font, weights 400/600. One H1 per screen.
- **Color semantics (red is no longer the brand):** a neutral base (light and dark themes, following the system
  setting) and one calm accent (indigo or teal) for focus and primary buttons. Status colors: **blue** queued or
  running, **amber** needs you, **green** applied or done, **red** only for errors or blocked, **gray** archived or
  not interested. The hot flag gets a flame icon plus a label, never color alone. Match score badges use a
  single-hue ramp.
- **Spacing:** 4 pt grid, 8 px radius, one elevation level for the drawer and toasts.

### 2.9 Accessibility

WCAG 2.2 AA contrast in both themes. Visible focus rings. Sort headers are buttons with `aria-sort`. Each tick box is
labelled "Select {company} {title}". Toasts sit in an `aria-live="polite"` region. Swipe actions have a button
equivalent. `prefers-reduced-motion` turns off the slide animations. Touch targets are at least 44 px. Status is
never shown by color alone.

### 2.10 Empty, loading, error and offline states

- **Loading:** skeleton rows matching the final layout, with cached data shown first (stale-while-revalidate) and a
  "updated 12 s ago" note.
- **Empty:** every empty view says why it is empty and what happens next ("No questions. Applies will add any they
  can't answer").
- **Error:** inline, on the affected row or card, with Retry. A global banner appears only for auth or connection
  loss.
- **Laptop offline:** commands queue with a neutral "waiting for laptop" chip, never an error.

### 2.11 Notifications (PWA web push, replacing the current pushes)

- **Digest** after each rating run: "8 new matches, 2 hot, 1 question blocking 2 jobs". One push, which opens Today.
- **Urgent only:** a session is waiting for your OK, a run failed, a submit is blocked.
- **Actionable pushes:** "Account created" and "Not interested" can be tapped from the notification.
- Quiet hours and per-type toggles in Settings.

---

## 3. Quick wins for the current server-rendered page

| # | Change | Effort |
|---|---|---|
| 1 | Collapse "Accounts needed" by default and show it as a one-line summary ("18 accounts needed"), placed after the job sections | S |
| 2 | Make the toolbar plus filter sticky at the top, and move the filter box into it | S |
| 3 | Put the help paragraph behind a "?" toggle; merge Refresh and "Reload from the Sheet now" into one control | S |
| 4 | Remove the `\| key=value` tokens from notes; CSS `line-clamp:2` with the full text on hover or click; widen Notes. Row height drops by about 3× | S |
| 5 | Show priority as an integer from 0 to 100 (or hide it); right-align and use tabular numbers | S |
| 6 | Remove duplicates: Ready and Referral & manual leave out rows already shown in Hot or Top fit (or retitle them "Other ready") | S |
| 7 | Fixed bottom-right toast for every action result and error (with Undo), replacing `#msg` in the toolbar | S |
| 8 | Make tiles clickable (scroll to the section and open it); drop tiles that can't be acted on, or link them to the action | S |
| 9 | Hot section: a header note such as "8 of 11 still need the company link" and a disabled tick box with a tooltip instead of the "no company link" pill | S |
| 10 | Fix contrast (lighter link color), add a `prefers-color-scheme: light` theme, and use red only for errors | S |
| 11 | **One Resume tick and one "Build/rebuild resumes (n)" button.** The server sends rows without a resume to tailor and rows with one to retailor, and reports the split | M |
| 12 | **Answer questions inline:** a select or text box per question row; the POST writes the Questions answer and offers to move the blocked jobs back to ready | M |
| 13 | Keyboard shortcuts on a focused row (`j/k/a/x/m/z`) | M |
| 14 | Patch only changed rows (diff by `data-key`) instead of swapping whole sections in `refreshLive` | M |
| 15 | Card layout below 700 px (rows as blocks, actions wrapping, 44 px buttons) | M |
| 16 | Live session status: a small "Sessions" strip read from the apply watcher's records (running, waiting for OK, done) | M |

Doing 1-10 (one afternoon) would roughly triple the useful content above the fold. Doing 11 and 12 removes the two
complaints the user raises most.

---

## 4. What "10x better" means, measurably

| Metric | Today (estimate) | Target | Gain |
|---|---|---|---|
| Jobs visible per desktop screen | ~3 | 15-20 | 5-7× |
| Scroll distance to the first actionable job | ~1.5 screens | 0 (first row focused) | ∞ |
| Daily triage of 20 new jobs | ~15 min, ~20 clicks + ~40 scrolls + 1-5 s waits | ~3 min, ~20 keystrokes, no waits | 5× time, 3× inputs |
| Time from click to confirmed feedback | 1-5 s+ (message often off-screen) | <100 ms optimistic, <1 s ack, shown where you clicked | 10-50× |
| Answering a blocking question | ~2 min, 5 steps, 2 apps | ~15 s, 1 step, in place, auto-requeue | 8× |
| Tick-box types and launch buttons to learn | 3 boxes + 5 controls | 1 box + 1 bulk bar | 4× fewer ideas |
| Places a job appears | up to 2 | 1 | duplication gone |
| Tasks possible from the phone | 0 (localhost; tables not responsive) | triage, answer questions, queue applies/resumes, mark accounts, review resumes, pause runs, view health (all but the Chrome session itself) | 0 → ~90% |
| Starting an apply while away from the laptop | impossible | queue it from anywhere; it runs when the laptop is online | new ability |
| Knowing whether the system is healthy | not shown | one screen with run history, errors, agent heartbeat | new ability |

How to check: log `action_latency_ms` (click → ack) and `triage_session_seconds` (first action to inbox zero) in
the new app, and compare one week of the current `logs/dashboard_actions.jsonl` timestamps (gaps between successive
actions) as the baseline.
