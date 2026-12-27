"""scripts/docs_sync.py: which files are uploaded, the sha skip (real database) and the CLI."""

from __future__ import annotations

import json

import pytest

from scripts import docs_sync


class FakeStore:
    def __init__(self, same=()):
        self.calls, self.same, self.deleted = [], set(same), []

    def delete_documents(self, key):
        self.deleted.append(key)
        return 1

    def upsert_document(self, key, kind, path):
        self.calls.append((key, kind, path.name))
        if path.name == "big.pdf":
            raise ValueError("too large")
        return (key, kind) not in self.same


@pytest.fixture
def tree(tmp_path):
    (tmp_path / "resumes" / "a").mkdir(parents=True)
    (tmp_path / "resumes" / "a" / "A_Resume.pdf").write_bytes(b"%PDF a")
    (tmp_path / "resumes" / "a" / "A_Resume.tex").write_text("x")
    (tmp_path / "resumes" / "a" / "cover.pdf").write_bytes(b"%PDF c")
    (tmp_path / "resumes" / "a" / "big.pdf").write_bytes(b"%PDF big")
    (tmp_path / "work").mkdir()
    (tmp_path / "work" / "w.pdf").write_bytes(b"%PDF w")
    (tmp_path / "outside.pdf").write_bytes(b"%PDF o")
    return tmp_path


def rows():
    return [
        {"job_key": "k1", "resume_file": "resumes/a/A_Resume.pdf", "cover_letter_file": "resumes/a/cover.pdf"},
        {"job_key": "k2", "resume_file": "resumes/a/A_Resume.tex", "cover_letter_file": ""},  # .pdf next to the .tex
        {"job_key": "k3", "resume_file": "resumes/a/missing.pdf"},
        {"job_key": "k4", "resume_file": "outside.pdf"},                                     # not under resumes/ work/
        {"job_key": "k5", "resume_file": "work/w.pdf"},
        {"job_key": "k6", "resume_file": "resumes/a/big.pdf"},
        {"job_key": "bad key", "resume_file": "work/w.pdf"},
        {"job_key": "k7"},
    ]


def test_sync_all(tree):
    store = FakeStore(same={("k5", "resume")})
    out = docs_sync.sync(None, rows=rows(), store=store, root=tree)
    assert store.calls == [("k1", "resume", "A_Resume.pdf"), ("k1", "cover_letter", "cover.pdf"),
                           ("k2", "resume", "A_Resume.pdf"), ("k5", "resume", "w.pdf"), ("k6", "resume", "big.pdf")]
    assert (out["uploaded"], out["unchanged"], out["missing"], out["errors"]) == (3, 1, 2, 1)
    assert out["files"][0]["error"] == "too large"


def test_sync_keys_only(tree):
    store = FakeStore()
    docs_sync.sync(["k5", "bad key", "zzz"], rows=rows(), store=store, root=tree)
    assert store.calls == [("k5", "resume", "w.pdf")]


def test_dry_run_uploads_nothing(tree):
    store = FakeStore()
    out = docs_sync.sync(None, rows=rows(), store=store, root=tree, dry_run=True)
    assert store.calls == [] and len(out["files"]) == 5


def test_cli(tree, capsys):
    store = FakeStore()
    assert docs_sync.main(["--keys", "k5", "--dry-run"], rows=rows(), store=store, root=tree) == 0
    assert json.loads(capsys.readouterr().out)["files"][0]["job_key"] == "k5"
    assert docs_sync.main([], rows=rows(), store=store, root=tree) == 2
    assert docs_sync.main(["--all", "--keys", "k1"], rows=rows(), store=store, root=tree) == 2
    assert docs_sync.main(["--keys", "bad key"], rows=rows(), store=store, root=tree) == 2


def test_cli_error_exit(tree):
    store = FakeStore()
    assert docs_sync.main(["--keys", "k6"], rows=rows(), store=store, root=tree) == 1


# ── pruning documents of jobs that are no longer active ──────────────────────

STORED = {("k1", "resume"): "x", ("gone", "resume"): "x", ("gone", "cover_letter"): "x", ("sk", "resume"): "x",
          ("ap", "resume"): "x"}
PRUNE_ROWS = [{"job_key": "k1", "status": "ready"}, {"job_key": "sk", "status": "skip"},
              {"job_key": "ex", "status": "Expired"}, {"job_key": "ap", "status": "applied"}]


def test_prune_deletes_archived_and_skipped_but_keeps_applied(tree):
    store = FakeStore()
    out = docs_sync.sync(None, rows=PRUNE_ROWS, store=store, root=tree, stored=STORED)
    # "gone" is not in the Jobs tab (archived); "sk" is skip; "k1" open; "ap" applied (kept until archived)
    assert sorted(store.deleted) == ["gone", "sk"] and out["pruned"] == 2


def test_prune_dry_run_deletes_nothing(tree):
    store = FakeStore()
    out = docs_sync.sync(None, rows=PRUNE_ROWS, store=store, root=tree, stored=STORED, dry_run=True)
    assert store.deleted == [] and out["pruned"] == 2
    assert {"job_key": "gone", "prune": True} in out["files"]


def test_prune_only_with_all_and_never_on_an_empty_read(tree):
    store = FakeStore()
    docs_sync.sync(["k1"], rows=PRUNE_ROWS, store=store, root=tree, stored=STORED)
    assert store.deleted == []                      # --keys never prunes
    docs_sync.sync(None, rows=[], store=store, root=tree, stored=STORED)
    assert store.deleted == []                      # no rows read: refuse to wipe the table


def test_inactive_rows_are_not_uploaded(tree):
    store = FakeStore()
    row = {"job_key": "sk", "status": "skip", "resume_file": "work/w.pdf"}
    docs_sync.sync(None, rows=[row], store=store, root=tree)
    assert store.calls == []


def test_stored_sha_skips_the_per_file_round_trip(tree):
    import hashlib

    store = FakeStore()
    sha = hashlib.sha256((tree / "work" / "w.pdf").read_bytes()).hexdigest()
    out = docs_sync.sync(None, rows=[{"job_key": "k5", "resume_file": "work/w.pdf"}], store=store, root=tree,
                         stored={("k5", "resume"): sha})
    assert store.calls == [] and out["unchanged"] == 1


def test_leading_dash_key_rejected():
    assert not docs_sync.KEY_RE.fullmatch("-Unattended") and docs_sync.KEY_RE.fullmatch("lever:1-2")


@pytest.mark.pg
def test_prune_and_stored_hashes_against_postgres(pg_db, tree, monkeypatch):
    from pgutil import add_auth_user, agent_dsn
    from test_agent_sql import seed_jobs

    from jobbot.store import pg, remote

    owner = add_auth_user(pg_db, "p@example.com")
    seed_jobs(pg_db, owner, "k1", "k5", "old")
    monkeypatch.setenv("JOBBOT_PG_DSN", agent_dsn(pg_db, owner))
    try:
        remote.upsert_document("old", "resume", tree / "work" / "w.pdf")
        docs_sync.sync(None, rows=rows(), store=remote, root=tree)
        have = docs_sync.stored_hashes()
        assert ("old", "resume") in have and ("k5", "resume") in have
        out = docs_sync.sync(None, rows=rows(), store=remote, root=tree, stored=have)
        assert out["pruned"] == 1 and ("old", "resume") not in docs_sync.stored_hashes()
        assert ("k5", "resume") in docs_sync.stored_hashes()
    finally:
        pg.close_all()


# ── against the real database: the sha skip ──────────────────────────────────

@pytest.mark.pg
def test_sha_skip_against_postgres(pg_db, tree, monkeypatch):
    from pgutil import add_auth_user, agent_dsn
    from test_agent_sql import seed_jobs

    from jobbot.store import pg, remote

    owner = add_auth_user(pg_db, "d@example.com")
    seed_jobs(pg_db, owner, "k1", "k5")
    monkeypatch.setenv("JOBBOT_PG_DSN", agent_dsn(pg_db, owner))
    try:
        first = docs_sync.sync(None, rows=rows(), store=remote, root=tree)
        assert first["uploaded"] >= 2 and first["errors"] >= 0
        again = docs_sync.sync(["k1", "k5"], rows=rows(), store=remote, root=tree)
        assert again["uploaded"] == 0 and again["unchanged"] == 3
        (tree / "work" / "w.pdf").write_bytes(b"%PDF changed")
        changed = docs_sync.sync(["k5"], rows=rows(), store=remote, root=tree)
        assert changed["uploaded"] == 1
    finally:
        pg.close_all()
