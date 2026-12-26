from scripts import web_env


def _env(tmp_path, text):
    p = tmp_path / ".env"
    p.write_text(text, encoding="utf-8")
    return p


def test_writes_keys_without_printing_values(tmp_path, capsys):
    env = _env(tmp_path, "VITE_SUPABASE_URL=https://x.supabase.co\nVITE_SUPABASE_PUBLISHABLE_KEY=pk123\nOTHER=zzz\n")
    out = tmp_path / "web" / ".env.local"
    assert web_env.main(["--env-file", str(env), "--out", str(out)]) == 0
    text = out.read_text()
    assert "VITE_SUPABASE_URL" in text and "pk123" in text and "OTHER" not in text
    cap = capsys.readouterr()
    assert "pk123" not in cap.out + cap.err and "supabase.co" not in cap.out + cap.err
    assert "VITE_SUPABASE_URL" in cap.out


def test_dry_run_writes_nothing(tmp_path, capsys):
    env = _env(tmp_path, "VITE_SUPABASE_URL=u\nVITE_SUPABASE_PUBLISHABLE_KEY=k\n")
    out = tmp_path / "web" / ".env.local"
    assert web_env.main(["--dry-run", "--env-file", str(env), "--out", str(out)]) == 0
    assert not out.exists() and "would write" in capsys.readouterr().out


def test_missing_key_reported(tmp_path, capsys):
    env = _env(tmp_path, "VITE_SUPABASE_URL=u\n")
    out = tmp_path / ".env.local"
    assert web_env.main(["--env-file", str(env), "--out", str(out)]) == 1
    cap = capsys.readouterr()
    assert "VITE_SUPABASE_PUBLISHABLE_KEY" in cap.err
    assert out.read_text().startswith("VITE_SUPABASE_URL")


def test_refuses_secret_names(tmp_path, capsys):
    env = _env(tmp_path, "VITE_SUPABASE_URL=u\nVITE_SUPABASE_PUBLISHABLE_KEY=k\nSUPABASE_SERVICE_ROLE_KEY=s3cret\n")
    out = tmp_path / ".env.local"
    assert web_env.main(["--env-file", str(env), "--out", str(out), "--key", "SUPABASE_SERVICE_ROLE_KEY"]) == 2
    assert not out.exists()
    assert "s3cret" not in capsys.readouterr().err
    assert web_env.looks_secret("MY_SECRET") and not web_env.looks_secret("VITE_SUPABASE_URL")


def test_no_env_file(tmp_path):
    assert web_env.main(["--env-file", str(tmp_path / "nope"), "--out", str(tmp_path / "o")]) == 1
