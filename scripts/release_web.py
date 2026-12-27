"""Releases the web app: checks, then fast-forwards the `release` branch to `main` and pushes `release` only.

    python -m scripts.release_web [--dry-run]

Refuses unless on `main` with a clean tree and origin/main equal to HEAD. Runs `npm ci`, lint, test and build in
web/. Never force-pushes and never touches a branch other than `release` (on the remote).
"""

from __future__ import annotations

import argparse
import shutil
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
REMOTE = "origin"
MAIN = "main"
RELEASE = "release"
NPM_STEPS = (["npm", "ci"], ["npm", "run", "lint"], ["npm", "test"], ["npm", "run", "build"])


class ReleaseError(Exception):
    pass


def git(repo: Path, *args: str, check: bool = True) -> subprocess.CompletedProcess:
    print("$ git " + " ".join(args))
    res = subprocess.run(["git", *args], cwd=repo, capture_output=True, text=True)
    if check and res.returncode != 0:
        raise ReleaseError(f"git {' '.join(args)} failed: {(res.stderr or res.stdout).strip()}")
    return res


def run_npm(args: list[str], cwd: Path) -> int:
    print("$ " + " ".join(args) + f"   (in {cwd})")
    exe = shutil.which(args[0]) or args[0]
    return subprocess.run([exe, *args[1:]], cwd=cwd).returncode


def remote_sha(repo: Path, branch: str) -> str:
    out = git(repo, "ls-remote", REMOTE, f"refs/heads/{branch}").stdout.split()
    return out[0] if out else ""


def release(repo: Path, dry_run: bool = False, npm=run_npm) -> int:
    branch = git(repo, "rev-parse", "--abbrev-ref", "HEAD").stdout.strip()
    if branch != MAIN:
        raise ReleaseError(f"on branch {branch!r}; releases are made from {MAIN!r}")
    # Tracked changes only: the release pushes a commit, so untracked files (notes beside the repo) cannot reach it.
    if git(repo, "status", "--porcelain", "--untracked-files=no").stdout.strip():
        raise ReleaseError("working tree is not clean (uncommitted changes to tracked files)")
    head = git(repo, "rev-parse", "HEAD").stdout.strip()
    origin_main = remote_sha(repo, MAIN)
    if origin_main != head:
        raise ReleaseError(
            f"{REMOTE}/{MAIN} ({origin_main[:9] or 'missing'}) is not equal to HEAD ({head[:9]}); push or pull"
        )
    old = remote_sha(repo, RELEASE)
    if old:
        fetched = git(repo, "fetch", REMOTE, RELEASE, check=False)
        if fetched.returncode != 0 and "couldn't find remote ref" not in (fetched.stderr or ""):
            raise ReleaseError(f"git fetch {REMOTE} {RELEASE} failed: {(fetched.stderr or '').strip()}")
        if git(repo, "cat-file", "-e", f"{old}^{{commit}}", check=False).returncode != 0:
            raise ReleaseError(f"{RELEASE} ({old[:9]}) is unknown locally; run git fetch {REMOTE} and retry")
        if git(repo, "merge-base", "--is-ancestor", old, head, check=False).returncode != 0:
            raise ReleaseError(f"{RELEASE} is not an ancestor of {MAIN}: not a fast-forward, refusing")
        rng = f"{old}..{head}"
    else:
        rng = head
    log = git(repo, "log", "--oneline", rng).stdout.strip()
    print(f"{RELEASE} would gain:\n{log or '(nothing: already up to date)'}")
    web = repo / "web"
    if dry_run:
        for step in NPM_STEPS:
            print(f"[dry-run] would run: {' '.join(step)} (in {web})")
        print(f"[dry-run] would run: git push {REMOTE} {head}:refs/heads/{RELEASE}")
        return 0
    if not web.is_dir():
        raise ReleaseError("web/ does not exist")
    for step in NPM_STEPS:
        if npm(step, web) != 0:
            raise ReleaseError(f"step failed: {' '.join(step)}")
    if old == head:
        print(f"{RELEASE} is already at {head[:9]}; nothing to push")
        return 0
    git(repo, "push", REMOTE, f"{head}:refs/heads/{RELEASE}")  # plain push: a non-fast-forward is refused
    print(f"released {head[:9]} to {REMOTE}/{RELEASE}")
    return 0


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--dry-run", action="store_true", help="print the steps and the commits, change nothing")
    ap.add_argument("--repo", type=Path, default=ROOT)
    args = ap.parse_args(argv)
    try:
        return release(args.repo, args.dry_run)
    except ReleaseError as e:
        print(f"release_web: {e}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
