# Issues log

Every review finding, and every bug found later, goes here. Nothing has to be done with an entry just because it is
listed: it is a record, so patterns show and nothing is lost between sessions. Newest first within each section.

Entry format: `- [phase/area] [severity: bug | risk | nit] [open | fixed <commit> | wontfix] Summary. Where. Why it
matters.`

## Open

(none yet; the phase 1 review adds the first entries)

## Fixed or historical (reconstructed from git history and session notes)

- [dashboard] [bug] [fixed fbcf9cf] A browser that hung up during the first Sheet read printed a
  ConnectionAbortedError traceback at start-up. The child server listened before its first Sheet reload; the
  supervisor's 2 s probe gave up. Now the reload happens before binding, and client hang-ups are not reported.
- [dashboard] [bug] [fixed fbcf9cf] Two dashboard servers could bind the same port on Windows (SO_REUSEADDR has
  different semantics there), so a restart could leave an old server answering. `allow_reuse_address` is off on win32.
- [dashboard] [bug] [fixed fbcf9cf] Rows marked applied or not interested went dark but stayed until clicked again;
  saves could take 45 s+ when the Sheet read quota was exhausted (gspread backoff). Rows now leave at once; fewer
  Sheet reads; a slow-action log.
- [dashboard] [bug] [fixed fbcf9cf] "Applied total" missed applications moved to the Archive tab after 30 days.
- [rating] [bug] [fixed fbcf9cf] The daily rating orchestrator grepped `work/to_tailor.jsonl` directly; the permission
  check denied it and the run was recorded as an error. Added `rating_tools row-status`.
- [rating] [bug] [fixed dc8ce7e, b77af2e] The tailor guard refused `url:` job keys (and later double-quoted ones) in
  coverage keywords, so every daily run stopped after chunk 1.
- [resumes] [bug] [fixed f67eaac] Tailored PDFs kept an old LinkedIn URL after the profile changed; 392 PDFs were
  re-rendered. Follow-up (75438fe): `profile.yaml` changes now mark resumes outdated.
- [resumes] [bug] [fixed a06b208] New resumes did not follow the current master resume's format (candidate files and
  renderer options were out of sync with the master).
- [apply] [bug] [fixed aa52b07] "Accounts needed" left out manual rows, though apply sessions can be started for them.
- [apply] [bug] [fixed 61fa054] Closed Workday postings were dispatched to the applier; the guard misread a safe_key
  ending in "cd" as a `cd` command.
- [guard] [bug] [fixed d2af7ff] Backslash was not treated as a path separator on Linux, so CI failed on Windows-style
  paths the applier writes.
