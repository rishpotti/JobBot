"""scripts.gen_types: the committed web/src/data/db-types.ts is what the migrations produce."""

from __future__ import annotations

import pytest

from scripts import gen_types


@pytest.mark.pg
def test_committed_types_match_the_database(pg_db, tmp_path, capsys):
    assert gen_types.main(["--dsn", pg_db, "--check"]) == 0, "run: python -m scripts.gen_types --dsn <test db>"
    text = gen_types.generate(pg_db)
    assert "export interface JobsBoardRow {" in text and "  section: Section;" in text
    assert "  fit_score: number | null;" in text and "  applied_at: string | null;" in text
    assert "  hot: boolean;" in text and "description" not in text.split("export interface QuestionsRow")[0].split(
        "export interface JobsBoardRow")[1]
    assert "  mark_applied: { Args: { p_job_key: string }; Returns: string };" in text
    assert "  answer_question: { Args: { p_id: number; p_answer: string }; Returns: QuestionsRow };" in text
    assert "  job_counts: { Args: {}; Returns: Json };" in text
    assert "export interface CommandsRow {" in text and "  cancel_requested: boolean;" in text
    assert "  payload: Json;" in text and "  paused_until: string | null;" in text and "  running: Json;" in text
    assert "Approval" not in text and "approval" not in text
    assert "export interface DocumentsRow {" in text and "  sha256: string;" in text
    assert "content" not in text.split("export interface DocumentsRow")[1].split("}")[0]
    assert "  screenshot:" not in text
    assert "  queue_command: { Args: { p_kind: string; p_payload: Json }; Returns: CommandsRow };" in text
    assert "  cancel_command: { Args: { p_id: number }; Returns: CommandsRow };" in text
    assert "  document_content: { Args: { p_id: number }; Returns: string | null };" in text
    assert "  job_detail: { Args: { p_job_key: string }; Returns: Json };" in text
    assert "  job_details: { Args: { p_job_keys: string[] }; Returns: Json };" in text
    assert "export interface PushSubscriptionsRow {" in text
    assert ("  save_push_subscription: { Args: { p_endpoint: string; p_p256dh: string; p_auth: string; "
            "p_user_agent: string }; Returns: void };") in text
    assert "  delete_push_subscription: { Args: { p_endpoint: string }; Returns: void };" in text
    assert "export interface PostingDescription {" in text and text.endswith("\n")

    out = tmp_path / "t.ts"
    assert gen_types.main(["--dsn", pg_db, "--out", str(out), "--dry-run"]) == 0 and not out.exists()
    assert gen_types.main(["--dsn", pg_db, "--out", str(out), "--check"]) == 1  # missing = out of date
    assert gen_types.main(["--dsn", pg_db, "--out", str(out)]) == 0 and out.read_text(encoding="utf-8") == text
    out.write_text(text + "// x\n", encoding="utf-8")
    assert gen_types.main(["--dsn", pg_db, "--out", str(out), "--check"]) == 1
    assert "out of date" in capsys.readouterr().err


def test_no_dsn_is_an_error(monkeypatch, capsys):
    monkeypatch.delenv(gen_types.ADMIN_ENV, raising=False)
    monkeypatch.setattr("jobbot.config.load_env", lambda: None)
    assert gen_types.main([]) == 2 and "no database" in capsys.readouterr().err
