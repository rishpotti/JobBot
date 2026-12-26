# Engineering loop for each build phase (draft)

Status: draft, adopted 2026-12-26 for the hosted-app phases (`docs/PLAN_HOSTED_APP.md`). Refine after a couple of
phases; not yet referenced from CLAUDE.md on purpose.

## The loop

1. **Unblock.** Claude lists every action the user must take so the phase can be finished without waiting (accounts,
   sign-ins, keys, settings in other services, approvals). Work that does not need them starts at once.
2. **Divide.** Claude turns the phase spec into subprojects that can be built in parallel: each with its own files,
   a fixed interface to the others (written by Claude before any subagent starts), and its own tests. Work that
   depends on another subproject's output goes in a later wave.
3. **Build.** One Sonnet subagent per subproject builds it, tests included.
4. **Review.** When every subproject is done, one Sonnet code-review agent reviews the whole phase. Every finding goes
   into `docs/ISSUES.md` (nothing else has to happen with that file now). Bugs found later, and earlier ones worth
   remembering, go there too.
5. **Fix.** The subagents (or fresh ones with the same brief) fix the review findings. Review → fix runs at most
   **twice**.
6. **Inspect.** Claude reads over the whole phase's code and makes sure it looks right. The review agents will have
   run the tests, so a full re-run is usually not needed.
7. **Stop** and report to the user once the phase is built and reviewed.

## How it is run (practical notes)

- **Isolation:** the phase is built in a git worktree (`.claude/worktrees/<phase>` on branch `<phase>`), so the live
  repository, which scheduled runs and the dashboard execute, never holds half-built code. The branch is merged
  only when the user says so.
- **Ownership:** every subagent is told exactly which files it may create or change. Shared files (CLAUDE.md,
  OPERATOR.md, requirements) are changed by Claude after the build waves, to avoid conflicting edits.
- **Spec in the repo:** the phase's breakdown lives in `docs/phases/<phase>.md` (interfaces, file ownership, test
  plan), so subagents and the reviewer read the same text instead of long prompts.
- **Tests per subproject:** subagents run their own test files and ruff on their files; the reviewer runs the full
  suite once.
- Inefficiencies seen while building (token waste, excess tests, slow steps) are noted in `docs/BUILD_NOTES.md`.
