# Build notes: inefficiencies seen while building

Running notes on how the engineering loop (`docs/ENGINEERING_LOOP.md`) costs time or tokens, so the loop can be
refined. Newest first. Each entry: what happened, what it cost, what to try instead.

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
