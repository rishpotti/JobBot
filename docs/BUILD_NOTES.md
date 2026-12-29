# Build notes: inefficiencies seen while building

Running notes on how the engineering loop (`docs/ENGINEERING_LOOP.md`) costs time or tokens, so the loop can be
refined. Newest first. Each entry: what happened, what it cost, what to try instead.

## Cleanup pass after phase 3c (2026-12-28/29, a small loop: lead + one builder + one review round)

Subagents: docs fetch 43k, dashboard builder 136k, review 112k; the lead made the permission fix and all round-1
fixes itself. About 0.35M tokens.

- **The worst bug was found in a run log, not in code review:** `logs/audit-2026-12-27.log` said `denied: Write`, which
  led to `Write(path)` rules being dead everywhere (CL-01). Five phases of review missed it because the rule *looks*
  right. Try: at the start of each phase, grep the scheduled runs' logs for `denied:` and `status=error` lines.
- **Check tool semantics against the docs, not memory:** one web-fetch of the permissions page settled `Write` vs
  `Edit` and path anchoring in a single call. Cheap; do it whenever a rule's meaning is in doubt.
- **A builder that runs the full suite, then edits tests, reports a stale count.** Ask builders to re-run the files
  they touched after the last edit and say so; the lead runs the full suite once at the end.

## Phase 3c: cleanup, backups, maintenance in Actions, web push, speed (2026-12-28, fifth run of the loop)

Subagents: perf review 85k; builders C 195k, B 103k, M 146k, P 131k, F 186k; review 170k + 112k; fixers 67k + 75k
+ 67k + 72k, round 2 web 67k. About 1.5M tokens; the lead did the three one-line round-2 fixes itself.

- **A measurement-first perf pass paid off:** the Sonnet review could not reach the database (worktrees have no `.env`),
  so the lead ran the EXPLAIN and latency checks from the main checkout in two calls; that settled "network, not SQL"
  and let F's list be chosen with confidence. Try: give investigation agents a lead-run measurement step up front.
- **Scratch copies inside the worktree:** F copied the old app to `web/_before` to measure "before" and could not
  delete it (auto mode blocks `rm -r`), which broke `npm run lint` for everyone until the user removes it. Try: tell
  builders to put scratch copies in the session scratchpad, never inside the repo.
- **Parallel builders still swept each other's staged files** (C's deletions landed in M's commit) despite the
  `git add <paths>` rule: `git add` of a directory or a staged-by-another state does it. Harmless; try telling each
  builder to `git status` and `git diff --cached --stat` right before committing.
- **Editing an unreleased migration in place is fine only before any persistent apply:** round 2 flagged it; keep
  "unreleased: edit in place" in fixer prompts only while production is behind.
- **Small fixes cost less inline:** three round-2 one-liners by the lead instead of three more subagents (~200k saved).

## Phase 3b: run everything from the phone (2026-12-27, fourth run of the loop)

Token use (subagents): S 143k, W 193k, A 132k, G 137k, review 156k + 85k, fixers 112k + 127k + 113k, round 2 76k +
59k. About 1.33M tokens for ~6k lines (Python, SQL, TypeScript, PowerShell, skill text).

- **The spec checklist worked:** the 3b spec had an egress budget and a safety model up front; round 1 found no safety
  break and only one egress item (a `select *` poll), versus 3a's two egress bugs. Keep "egress budget" and "safety
  invariant" as required spec sections.
- **Waves by dependency again paid off:** S and W in wave 1 (W only needed the SQL contract and the fake backend), A
  and G in wave 2 on S's store. Nobody idled.
- **Parallel builders in one worktree share an index:** one fixer's `git commit -- <paths>` swept the other fixers'
  ISSUES.md edits into its commit, and a builder saw another's uncommitted lint error. Harmless here; try: each fixer
  commits only `git add <paths>` + `git commit` (no pathspec commit), and ISSUES.md status flips are done by the lead.
- **Prompt hygiene:** the lead's round-1 prompt for A thought aloud ("no — that loses it") instead of stating the
  rule; the fixer chose well anyway. Write the decision, not the deliberation.
- **Full-suite runs are the long pole** (~12 minutes with Postgres tests); three agents each ran it once and one was
  cut off by its own 590 s timeout. Try: run the full suite once in the review only, builders run their own files.
- **Spec gap found in inspection:** the spec made apply all-or-nothing on refused keys but tailor skip-and-continue;
  with the web app unable to see the private referral list, a Select batch could fail whole. State one rule for both.

## Phase 3a: the web app (2026-12-26, third run of the loop)

Token use: S 131k, R 50k, W1 118k build + 193k resumed fix, W2 108k, review 140k + 97k (fresh), fixers 59k + final.
About 0.95M tokens for ~6k lines of TypeScript/SQL/Python (excluding the lockfile).

- **A lesson from phase 2 was not carried into the spec.** Phase 2's notes said "state an egress budget per path"; the
  3a spec gave the web app no budget, and the first build downloaded every job (incl. 2.6k archived) on each open and
  again on every change (~6-8 MB). The review caught it; the fix cost W1's most expensive round (193k). Try: a
  standing checklist the lead runs over every spec (egress budget, ordering, dry-run returns, privileges, offline).
- **A missing tool blocked a subproject.** No Node.js on the machine: W1/W2 waited for the user's install, and the
  winget prompt needed a second try. Try: step 1 of the loop checks tools (node, git, psql...) and lists installs.
- **Disjoint file ownership across fixers worked** (W1 data layer vs a fresh fixer on two screens + scripts); the only
  leftover (demo seed mode) was a two-line lead fix.
- **The lead's own demo walk-through** (fake backend in Chrome: sign-in, Today, Jobs, drawer via keyboard) took a few
  calls and confirmed the UX before review; phone layout could not be checked by resizing (window minimum width), so
  Playwright's phone viewport remains the check.
- **Reviewers keep finding real issues in round 2** (search scope, missed-event reconcile): two rounds are worth it.

## Phase 2: Jobs and Archive in Postgres (2026-12-26, second run of the loop)

Token use: B2 131k build + 160k resumed fix, C2 84k, A2 84k, D2 89k, review 106k (round 1) + 75k (round 2, fresh),
small fixers 52k + round 2. About 0.85M tokens for ~2.4k lines; fewer findings than phase 1 (8 + 3, no security hole).

- **Applied from phase 1 and it worked:** a shared long-lived test Postgres (no 13 s start-up per run); the spec
  stated ordering, dry-run returns and role privileges (no failed rounds from spec gaps); wave 1 had no dependent
  subproject (nobody idled); fixers replied with status and the lead updated ISSUES.md once; a fresh round-2 reviewer
  (75k) instead of a resumed one (139k in phase 1).
- **The design choice paid off:** emulating the gspread worksheet meant D2 (integration) changed no production code;
  the parity test made the backend swap checkable in one scenario.
- **Measure data sizes before designing.** One aggregate-only script (Jobs 9.3 MB, Archive 11.9 MB) changed the design
  (delta sync cache) before any code was written; the reviewer still found the one path (writes in a fresh process)
  where the cache fell back to a full download. Try: the spec states an egress budget per path and a test spies on
  queries for each hot path.
- **Resuming B2 for deep fixes cost 160k** (its transcript was the largest). Still the right call for five changes in
  one 470-line core file, but splitting the core earlier (sync cache vs worksheet emulation) would have made both the
  build and the fix cheaper.
- **Agents' reported test counts are sometimes inconsistent** (e.g. "16 tests ... 9 + 5"); the lead's own full-suite
  run is the number to trust.

## Phase 1: Supabase foundation (2026-12-26, first run of the loop)

Token use (subagent totals reported by the harness): A 90k build + 97k fix, B 102k + 111k, C 63k + 67k, D 95k + 100k,
review 120k + 139k (round 2), fix round 2 45k. About 1.05M tokens for ~3.7k lines.

- **Resuming a subagent for a small fix costs about as much as its build.** C's round-1 fix took 3 tool calls but
  67k tokens, because resuming reloads the whole earlier transcript. Try: for fixes of a few lines, a fresh agent
  with the finding text and the file list (cheap context), or the lead fixes trivial ones directly; resume only
  when the fix needs the builder's knowledge.
- **A dependent subproject ran in wave 1.** C (migrate) needed B's memory backend to run its tests and idled ~5 min.
  Try: put a subproject in wave 1 only if it can run its tests without another wave-1 output; ship a minimal
  in-memory double with the interface when that is cheap.
- **Spec gaps found by building, not by reading.** `recent()` order, what `import_many(dry_run=True)` returns, and
  that the agent role has no `auth` schema access each cost a failed round. Try: the spec states order, dry-run return
  values and role privileges for every interface method.
- **Postgres test cost.** Every pgserver process pays ~13 s start-up, and each pg test clones a database (~1-3 s);
  four agents each paid that on every run. The RLS and contract suites were kept small, which helped. Try: one
  shared, long-lived pgserver for a build session (started by the lead, DSN passed via JOBBOT_TEST_PG_DSN).
- **The reviewer found a real security hole** (agent could spoof `auth.uid()`), confirmed by running it. Worth the
  review cost; ask reviewers to reproduce security findings by default.
- **Measured: a fresh fixer is cheaper.** Fix round 2 (three small fixes) went to one fresh agent with the finding
  text: 45k tokens, versus 63-111k per resumed builder in round 1. Review round 2 (resumed reviewer) cost ~139k.
  Default for small fixes: one fresh fixer per round with all findings; resume only for deep ones.
- **Concurrent edits to docs/ISSUES.md** by four fixers worked (each edited only its own bullets), but it is a race.
  Try: fixers report status in their reply and the lead updates the file once.

## Phase 0: dashboard quick wins (2026-12-26, built directly, before the loop existed)

- **Whole-file reads of a 1.6k-line file.** `scripts/dashboard.py` was read in three large chunks (~1,400 lines) to
  find the render, JS and server parts. Try: a short module map at the top of big files, or grep for section markers
  first and read only the ranges needed.
- **JS cannot be checked without a browser.** The page's JS lives in Python strings; there is no Node in the
  environment, so syntax errors only show in Chrome. Each check meant restarting a hand-run fake server (no auto
  restart) and reloading the tab. Try: run the fake server under the same supervisor (`serve` with a fake Sheet
  flag), or extract the JS to a static file that a linter can read.
- **Test churn from string asserts.** 11 dashboard tests asserted exact HTML fragments (class names, button labels)
  and all needed rewriting when the selection model changed. Try: assert on data attributes and behaviour (POST
  results), not on wording.
