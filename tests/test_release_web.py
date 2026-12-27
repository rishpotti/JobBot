import subprocess

import pytest

from scripts import release_web


def g(cwd, *args):
    return subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@t", *args], cwd=cwd, check=True, capture_output=True, text=True
    ).stdout.strip()


@pytest.fixture
def repo(tmp_path):
    origin = tmp_path / "origin.git"
    subprocess.run(["git", "init", "--bare", "-b", "main", str(origin)], check=True, capture_output=True)
    work = tmp_path / "work"
    work.mkdir()
    g(work, "init", "-b", "main")
    (work / "web").mkdir()
    (work / "web" / "a.txt").write_text("1")
    g(work, "add", "-A")
    g(work, "commit", "-m", "one")
    g(work, "remote", "add", "origin", str(origin))
    g(work, "push", "origin", "main")
    return work, origin


class Npm:
    def __init__(self, fail_on=None):
        self.calls, self.fail_on = [], fail_on

    def __call__(self, args, cwd):
        self.calls.append(args)
        return 1 if args == self.fail_on else 0


def remote(origin, br):
    cmd = ["git", "rev-parse", "--verify", "-q", f"refs/heads/{br}"]
    return subprocess.run(cmd, cwd=origin, capture_output=True, text=True).stdout.strip()


def test_creates_release(repo, capsys):
    work, origin = repo
    npm = Npm()
    assert release_web.release(work, npm=npm) == 0
    assert [c[-1] for c in npm.calls] == ["ci", "lint", "test", "build"]
    assert remote(origin, "release") == g(work, "rev-parse", "HEAD")
    assert "$ git push origin" in capsys.readouterr().out


def test_fast_forwards(repo):
    work, origin = repo
    release_web.release(work, npm=Npm())
    (work / "web" / "b.txt").write_text("2")
    g(work, "add", "-A")
    g(work, "commit", "-m", "two")
    g(work, "push", "origin", "main")
    release_web.release(work, npm=Npm())
    assert remote(origin, "release") == g(work, "rev-parse", "HEAD")


def test_dry_run_changes_nothing(repo, capsys):
    work, origin = repo
    npm = Npm()
    assert release_web.release(work, dry_run=True, npm=npm) == 0
    assert npm.calls == [] and remote(origin, "release") == ""
    out = capsys.readouterr().out
    assert "one" in out and "would run: npm ci" in out


def test_refuses_off_main(repo):
    work, _ = repo
    g(work, "checkout", "-b", "feature")
    with pytest.raises(release_web.ReleaseError, match="releases are made from"):
        release_web.release(work, npm=Npm())


def test_refuses_dirty(repo):
    work, _ = repo
    (work / "web" / "a.txt").write_text("changed")
    with pytest.raises(release_web.ReleaseError, match="not clean"):
        release_web.release(work, npm=Npm())


def test_untracked_files_do_not_block_a_release(repo, capsys):
    work, _ = repo
    (work / "notes.md").write_text("kept beside the repo, never committed")
    assert release_web.release(work, dry_run=True, npm=Npm()) == 0
    assert "would run: npm ci" in capsys.readouterr().out


def test_refuses_unpushed(repo):
    work, origin = repo
    (work / "web" / "b.txt").write_text("2")
    g(work, "add", "-A")
    g(work, "commit", "-m", "local only")
    with pytest.raises(release_web.ReleaseError, match="not equal to HEAD"):
        release_web.release(work, npm=Npm())
    assert remote(origin, "release") == ""


def test_failing_step_stops_and_pushes_nothing(repo):
    work, origin = repo
    npm = Npm(fail_on=["npm", "test"])
    with pytest.raises(release_web.ReleaseError, match="npm test"):
        release_web.release(work, npm=npm)
    assert ["npm", "run", "build"] not in npm.calls and remote(origin, "release") == ""


def test_refuses_non_fast_forward(repo):
    work, origin = repo
    base = g(work, "rev-parse", "HEAD")
    g(work, "checkout", "-b", "other")
    (work / "web" / "x.txt").write_text("x")
    g(work, "add", "-A")
    g(work, "commit", "-m", "diverged")
    g(work, "push", "origin", "other:release")
    g(work, "checkout", "main")
    assert g(work, "rev-parse", "HEAD") == base
    with pytest.raises(release_web.ReleaseError, match="not a fast-forward"):
        release_web.release(work, npm=Npm())


def test_main_returns_1_on_error(repo, capsys):
    work, _ = repo
    g(work, "checkout", "-b", "feature")
    assert release_web.main(["--repo", str(work), "--dry-run"]) == 1


def test_fetches_release_pushed_from_another_clone(repo, tmp_path):
    work, origin = repo
    other = tmp_path / "other"
    subprocess.run(["git", "clone", str(origin), str(other)], check=True, capture_output=True)
    g(other, "config", "user.email", "a@b.c")
    g(other, "config", "user.name", "x")
    base = g(work, "rev-parse", "HEAD")
    g(other, "push", "origin", "HEAD:refs/heads/release")
    (work / "web" / "y.txt").write_text("y")
    g(work, "add", "-A")
    g(work, "commit", "-m", "next")
    g(work, "push", "origin", "main")
    assert release_web.release(work, npm=Npm()) == 0
    assert remote(origin, "release") == g(work, "rev-parse", "HEAD") != base
