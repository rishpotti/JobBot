# Build notes: inefficiencies seen while building

Running notes on how the engineering loop (`docs/ENGINEERING_LOOP.md`) costs time or tokens, so the loop can be
refined. Newest first. Each entry: what happened, what it cost, what to try instead.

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
