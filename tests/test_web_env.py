import base64
import json

import pytest

from scripts import web_env


def _env(tmp_path, text):
    p = tmp_path / ".env"
    p.write_text(text, encoding="utf-8")
    return p


def test_writes_keys_without_printing_values(tmp_path, capsys):
    env = _env(tmp_path, "SUPABASE_URL=https://x.supabase.co\nSUPABASE_PUBLISHABLE_KEY=sb_publishable_pk123\nOTHER=zzz\n")
    out = tmp_path / "web" / ".env.local"
    assert web_env.main(["--env-file", str(env), "--out", str(out)]) == 0
    text = out.read_text()
    assert "VITE_SUPABASE_URL" in text and "sb_publishable_pk123" in text and "OTHER" not in text
    cap = capsys.readouterr()
    assert "pk123" not in cap.out + cap.err and "supabase.co" not in cap.out + cap.err
    assert "VITE_SUPABASE_URL" in cap.out


def test_dry_run_writes_nothing(tmp_path, capsys):
    env = _env(tmp_path, "VITE_SUPABASE_URL=http://localhost:54321\nVITE_SUPABASE_PUBLISHABLE_KEY=sb_publishable_k\n")
    out = tmp_path / "web" / ".env.local"
    assert web_env.main(["--dry-run", "--env-file", str(env), "--out", str(out)]) == 0
    assert not out.exists() and "would write" in capsys.readouterr().out


def test_missing_key_reported(tmp_path, capsys):
    env = _env(tmp_path, "SUPABASE_URL=https://a.supabase.co\n")
    out = tmp_path / ".env.local"
    assert web_env.main(["--env-file", str(env), "--out", str(out)]) == 1
    cap = capsys.readouterr()
    assert "VITE_SUPABASE_PUBLISHABLE_KEY" in cap.err
    assert out.read_text().startswith("VITE_SUPABASE_URL")


def test_refuses_secret_names(tmp_path, capsys):
    env = _env(tmp_path, "VITE_SUPABASE_URL=http://localhost:54321\nVITE_SUPABASE_PUBLISHABLE_KEY=sb_publishable_k\nSUPABASE_SERVICE_ROLE_KEY=s3cret\n")
    out = tmp_path / ".env.local"
    assert web_env.main(["--env-file", str(env), "--out", str(out), "--key", "SUPABASE_SERVICE_ROLE_KEY"]) == 2
    assert not out.exists()
    assert "s3cret" not in capsys.readouterr().err
    assert web_env.looks_secret("MY_SECRET") and not web_env.looks_secret("VITE_SUPABASE_URL")


def test_no_env_file(tmp_path):
    assert web_env.main(["--env-file", str(tmp_path / "nope"), "--out", str(tmp_path / "o")]) == 1


def _jwt(role):
    enc = lambda d: base64.urlsafe_b64encode(json.dumps(d).encode()).decode().rstrip("=")  # noqa: E731
    return f"{enc({'alg': 'HS256'})}.{enc({'role': role})}.sig"


@pytest.mark.parametrize("key", ["sb_secret_abc123", "plainkey", _jwt("service_role")])
def test_refuses_bad_publishable_values(tmp_path, capsys, key):
    env = _env(tmp_path, f"SUPABASE_URL=https://x.supabase.co\nSUPABASE_PUBLISHABLE_KEY={key}\n")
    out = tmp_path / ".env.local"
    assert web_env.main(["--env-file", str(env), "--out", str(out)]) == 2
    cap = capsys.readouterr()
    assert key not in cap.out + cap.err and not out.exists()


def test_accepts_anon_jwt(tmp_path):
    env = _env(tmp_path, f"SUPABASE_URL=https://x.supabase.co\nSUPABASE_PUBLISHABLE_KEY={_jwt('anon')}\n")
    assert web_env.main(["--env-file", str(env), "--out", str(tmp_path / "o")]) == 0


@pytest.mark.parametrize("url", ["http://evil.example", "https://x.supabase.co.evil.com", "ftp://x.supabase.co"])
def test_refuses_bad_url(tmp_path, capsys, url):
    env = _env(tmp_path, f"SUPABASE_URL={url}\nSUPABASE_PUBLISHABLE_KEY=sb_publishable_k\n")
    assert web_env.main(["--env-file", str(env), "--out", str(tmp_path / "o")]) == 2
    assert url not in capsys.readouterr().err
