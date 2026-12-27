"""scripts/approvals.py: ask / wait / show with the store and the push faked (no network, no database)."""
import json
from datetime import UTC, datetime, timedelta

import pytest

from jobbot import config
from jobbot.store import remote
from scripts import approvals as ap
from scripts import notify

PNG = b"\x89PNG\r\n\x1a\n" + b"0" * 20


@pytest.fixture
def fake(monkeypatch):
    calls = {"create": [], "push": []}
    monkeypatch.setattr(config, "load_env", lambda: None)
    for k in ("JOBBOT_APP_URL", "JOBBOT_COMMAND_ID"):
        monkeypatch.delenv(k, raising=False)

    def create(job_key, kind, title, body="", **kw):
        calls["create"].append({"job_key": job_key, "kind": kind, "title": title, "body": body, **kw})
        return 41

    monkeypatch.setattr(remote, "create_approval", create)
    monkeypatch.setattr(notify, "push", lambda title, msg, url=None, dry_run=False:
                        calls["push"].append((title, msg, url, dry_run)) or True)
    return calls


def run(capsys, *argv):
    code = ap.main(list(argv))
    out = capsys.readouterr()
    return code, out.out, out.err


def test_ask_creates_and_pushes_with_link(fake, capsys, monkeypatch):
    monkeypatch.setenv("JOBBOT_APP_URL", "https://jobs.example.com/")
    monkeypatch.setenv("JOBBOT_COMMAND_ID", "7")
    code, out, _ = run(capsys, "ask", "ashby:x", "--kind", "submit", "--title", "Acme: Engineer", "--body", "hi")
    assert code == 0 and json.loads(out) == {"approval_id": 41}
    c = fake["create"][0]
    assert (c["job_key"], c["kind"], c["title"], c["body"], c["command_id"]) == ("ashby:x", "submit", "Acme: Engineer",
                                                                                 "hi", 7)
    assert fake["push"] == [("JobBot: approve Acme: Engineer", "Tap to review and answer",
                             "https://jobs.example.com/approvals/41", False)]


def test_ask_question_push_and_options(fake, capsys, monkeypatch):
    monkeypatch.setenv("JOBBOT_APP_URL", "https://jobs.example.com")
    code, _, _ = run(capsys, "ask", "k", "--kind", "question", "--title", "Visa?", "--options", "Yes| No |")
    assert code == 0
    assert fake["create"][0]["options"] == ["Yes", "No"] and fake["create"][0]["command_id"] is None
    assert fake["push"][0][0] == "JobBot: question" and fake["push"][0][2] == "https://jobs.example.com/approvals/41"


def test_ask_without_app_url_pushes_without_link(fake, capsys):
    run(capsys, "ask", "k", "--kind", "confirm", "--title", "ok?")
    assert fake["push"][0][2] is None


def test_bad_command_id_is_ignored(fake, capsys, monkeypatch):
    monkeypatch.setenv("JOBBOT_COMMAND_ID", "abc")
    code, _, err = run(capsys, "ask", "k", "--kind", "confirm", "--title", "t")
    assert code == 0 and fake["create"][0]["command_id"] is None and "JOBBOT_COMMAND_ID" in err


def test_body_file_truncated_to_20000(fake, capsys, tmp_path):
    f = tmp_path / "presubmit.md"
    f.write_text("CHECKS: pass\n" + "x" * 30000, encoding="utf-8")
    run(capsys, "ask", "k", "--kind", "submit", "--title", "t", "--body-file", str(f))
    body = fake["create"][0]["body"]
    assert len(body) == 20000 and body.startswith("CHECKS: pass")


def test_screenshot_read_with_mime(fake, capsys, tmp_path):
    f = tmp_path / "shot.jpeg"
    f.write_bytes(b"\xff\xd8\xff" + b"1" * 10)
    run(capsys, "ask", "k", "--kind", "submit", "--title", "t", "--screenshot", str(f))
    c = fake["create"][0]
    assert c["screenshot"] == f.read_bytes() and c["mime"] == "image/jpeg"


@pytest.mark.parametrize("name", ["a.png", "a.jpg", "a.webp"])
def test_screenshot_mimes(fake, capsys, tmp_path, name):
    f = tmp_path / name
    f.write_bytes(b"RIFF\0\0\0\0WEBP" if name.endswith("webp") else PNG if name.endswith("png") else b"\xff\xd8\xff!")
    run(capsys, "ask", "k", "--kind", "submit", "--title", "t", "--screenshot", str(f))
    assert fake["create"][0]["mime"] == {"png": "image/png", "jpg": "image/jpeg", "webp": "image/webp"}[name[2:]]


def test_screenshot_skipped_with_warning(fake, capsys, tmp_path):
    big = tmp_path / "big.png"
    big.write_bytes(PNG + b"0" * remote.MAX_SCREENSHOT)
    txt = tmp_path / "notes.txt"
    txt.write_text("secret", encoding="utf-8")
    fake_png = tmp_path / "fake.png"
    fake_png.write_text("not an image", encoding="utf-8")
    for path, word in ((tmp_path / "missing.png", "not found"), (big, "larger"), (txt, "png/jpg"),
                       (fake_png, "not an image")):
        fake["create"].clear()
        code, out, err = run(capsys, "ask", "k", "--kind", "submit", "--title", "t", "--screenshot", str(path))
        assert code == 0 and json.loads(out)["approval_id"] == 41
        assert fake["create"][0]["screenshot"] is None and word in err


def test_ask_dry_run_touches_nothing(fake, capsys):
    code, out, _ = run(capsys, "ask", "k", "--kind", "submit", "--title", "t", "--body", "b", "--dry-run")
    assert code == 0 and json.loads(out)["dry_run"] is True
    assert fake["create"] == [] and fake["push"][0][3] is True


def row(**kw):
    exp = (datetime.now(UTC) + timedelta(hours=1)).isoformat()
    return {"id": 5, "status": "pending", "verdict": None, "answer": "", "expires_at": exp, **kw}


def test_wait_exit_codes(monkeypatch, capsys):
    monkeypatch.setattr(config, "load_env", lambda: None)
    monkeypatch.setattr(ap.time, "sleep", lambda s: None)
    monkeypatch.setattr(remote, "get_approval", lambda i: row(status="answered", verdict="fix", answer="Name: Al"))
    code, out, _ = run(capsys, "wait", "5")
    assert code == 0 and json.loads(out) == {"status": "answered", "verdict": "fix", "answer": "Name: Al"}
    for status in ("expired", "cancelled"):
        monkeypatch.setattr(remote, "get_approval", lambda i, s=status: row(status=s))
        code, out, _ = run(capsys, "wait", "5")
        assert code == 4 and json.loads(out)["status"] == status
    old = (datetime.now(UTC) - timedelta(minutes=1)).isoformat().replace("+00:00", "Z")
    monkeypatch.setattr(remote, "get_approval", lambda i: row(expires_at=old))
    code, out, _ = run(capsys, "wait", "5")
    assert code == 4 and json.loads(out)["status"] == "expired"  # pending past its time can never be answered
    monkeypatch.setattr(remote, "get_approval", lambda i: row())
    code, out, _ = run(capsys, "wait", "5", "--timeout", "0")
    assert code == 3 and json.loads(out)["status"] == "pending"


def test_wait_polls_until_answered(monkeypatch, capsys):
    monkeypatch.setattr(config, "load_env", lambda: None)
    monkeypatch.setattr(ap.time, "sleep", lambda s: None)
    seq = iter([row(), row(), row(status="answered", verdict="go")])
    monkeypatch.setattr(remote, "get_approval", lambda i: next(seq))
    code, out, _ = run(capsys, "wait", "5", "--timeout", "600")
    assert code == 0 and json.loads(out)["verdict"] == "go"


def test_wait_unknown_approval_is_an_error(monkeypatch, capsys):
    monkeypatch.setattr(config, "load_env", lambda: None)

    def missing(i):
        raise LookupError("approval 9 not found")

    monkeypatch.setattr(remote, "get_approval", missing)
    code, _, err = run(capsys, "wait", "9")
    assert code == 2 and "not found" in err


def test_wait_dry_run_does_not_pretend_a_go(capsys):
    code, out, _ = run(capsys, "wait", "5", "--dry-run")
    assert code == 0 and json.loads(out)["status"] == "dry_run" and json.loads(out)["verdict"] is None


def test_show_prints_row(monkeypatch, capsys):
    monkeypatch.setattr(config, "load_env", lambda: None)
    monkeypatch.setattr(remote, "get_approval", lambda i: {"id": i, "status": "pending", "title": "t"})
    code, out, _ = run(capsys, "show", "3")
    assert code == 0 and json.loads(out)["id"] == 3


def test_there_is_no_answer_command(capsys):
    with pytest.raises(SystemExit):
        ap.main(["answer", "5", "go"])
