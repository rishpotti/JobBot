from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta

import pytest

from jobbot import jobqueue as q
from jobbot.sinks import sheet as sink
from scripts import sheet as cli

NOW = datetime(2026, 6, 10, 12, 0, tzinfo=UTC)
AI_TERMS = [
    "llm", "large language model", "agent", "agentic", "rag", "retrieval", "python", "machine learning", "ml",
    "nlp", "evaluation", "evals", "pytorch", "langchain", "data pipeline", "sql", "generative ai", "genai",
    "transformer", "fine-tuning", "prompt",
]
TARGETS = {**q.DEFAULTS, "blocklist": ["Evilcorp"], "prescore_terms": AI_TERMS}


@pytest.fixture(autouse=True)
def _clock(monkeypatch):
    monkeypatch.setattr(q, "now", lambda: NOW)


class FakeWS:
    def __init__(self, title, columns):
        self.title = title
        self.rows = [list(columns)]
        self.batches = []
        self.deleted = []

    def get_all_values(self):
        return [list(r) for r in self.rows]

    def batch_update(self, data, value_input_option=None):
        self.batches.append(data)
        for item in data:
            letters = "".join(c for c in item["range"] if c.isalpha())
            row = int("".join(c for c in item["range"] if c.isdigit()))
            col = 0
            for ch in letters:
                col = col * 26 + ord(ch) - 64
            while len(self.rows[row - 1]) < col:
                self.rows[row - 1].append("")
            self.rows[row - 1][col - 1] = item["values"][0][0]

    def append_rows(self, rows, **kw):
        self.rows.extend([list(r) for r in rows])

    def row_values(self, n):
        return list(self.rows[n - 1])

    def update(self, values=None, range_name=None, **kw):
        row = int("".join(c for c in range_name if c.isdigit()))
        col = 0
        for ch in "".join(c for c in range_name if c.isalpha()):
            col = col * 26 + ord(ch) - 64
        for i, rv in enumerate(values):
            while len(self.rows) < row + i:
                self.rows.append([])
            line = self.rows[row + i - 1]
            while len(line) < col - 1 + len(rv):
                line.append("")
            line[col - 1 : col - 1 + len(rv)] = list(rv)

    def append_row(self, row, **kw):
        self.rows.append(list(row))

    def delete_rows(self, start, end=None):
        end = end or start
        del self.rows[start - 1 : end]


class FakeSheet:
    def __init__(self):
        self.tabs = [FakeWS(t, c) for t, c in sink.TABS.items()]

    def worksheets(self):
        return self.tabs

    def ws(self, title):
        return next(w for w in self.tabs if w.title == title)

    def add(self, tab, /, **rec):
        ws = self.ws(tab)
        ws.rows.append([rec.get(c, "") for c in ws.rows[0]])

    def jobs(self):
        ws = self.ws("Jobs")
        return {r[0]: dict(zip(ws.rows[0], r, strict=False)) for r in ws.rows[1:]}


def job(key, **kw):
    base = {"job_key": key, "scraped_at": "2026-06-10T08:00:00Z", "posted_at": "2026-06-10",
            "company": f"Co{key}", "title": "ML Engineer", "location": "San Francisco, CA",
            "url": f"https://boards.greenhouse.io/co{key}/jobs/{key}", "ats": "greenhouse",
            "match_type": "unlisted", "is_priority": "FALSE", "status": "new",
            "description": "Build Python and LLM things."}
    return {**base, **kw}


def fake_guard(text, kind="text"):
    if "UNSCREENABLE" in text:
        return {"verdict_line": "gate failed", "clean_text": "", "flags": [], "exit_code": 2}
    if not text.strip():
        return {"verdict_line": "no text", "clean_text": "", "flags": [], "exit_code": 1}
    return {"verdict_line": "clean", "clean_text": text, "flags": [], "exit_code": 0}


# ── scoring ──────────────────────────────────────────────────────────────────

def test_recency_halves_every_three_days():
    assert q.recency_score({"posted_at": "2026-06-10T06:00:00Z"}, NOW) == 1.0
    r = q.recency_score({"posted_at": "2026-06-07T12:00:00Z"}, NOW)
    r6 = q.recency_score({"posted_at": "2026-06-04T12:00:00Z"}, NOW)
    assert r6 == pytest.approx(r / 2)
    assert q.recency_score({}, NOW) == 0.5


def test_pay_score_usd_and_other_currencies():
    t = TARGETS
    assert q.pay_score({}, t) == 0.5
    assert q.pay_score({"salary_min": "110000", "salary_max": "110000"}, t) == 0.0
    assert q.pay_score({"salary_min": 155000, "salary_max": 155000}, t) == pytest.approx(0.5)
    assert q.pay_score({"salary_min": 300000}, t) == 1.0
    eur = {"salary_min": 80000, "salary_max": 100000, "salary_currency": "EUR"}
    assert q.pay_score(eur, t) == 0.5
    t2 = {**t, "pay_floor_by_currency": {"EUR": 60000}, "pay_stretch_by_currency": {"EUR": 120000}}
    assert q.pay_score(eur, t2) == pytest.approx(0.5)


def test_tier_and_priority_formula():
    t = TARGETS
    assert q.tier_score({"is_priority": "TRUE"}, t) == 0.8
    assert q.tier_score({"match_type": "yc"}, t) == 0.7
    assert q.tier_score({"match_type": "list"}, t) == 0.6
    assert q.tier_score({"match_type": "size"}, t) == 0.5
    assert q.tier_score({"match_type": "unlisted"}, t) == 0.4
    assert q.tier_score({"company": "Acme", "match_type": "unlisted"}, {**t, "company_tiers": {"acme": 1.0}}) == 1.0
    row = {"posted_at": "2026-06-10T10:00:00Z", "is_priority": "TRUE"}
    assert q.priority(8, row, t, NOW) == pytest.approx(0.50 * 0.8 + 0.25 * 0.8 + 0.15 * 0.5 + 0.10)


def test_trim_jd_keeps_requirement_sections():
    jd = ("About us\nWe are a company with a long story.\n\nResponsibilities:\nShip models.\n\n"
          "Benefits\nFree lunch.\n\nQualifications\nPython.\nPyTorch.\n")
    out = q.trim_jd(jd)
    assert "Ship models." in out and "PyTorch." in out
    assert "long story" not in out and "Free lunch" not in out
    assert len(q.trim_jd("x" * 9000)) == q.JD_CAP


# ── export-new ───────────────────────────────────────────────────────────────

def test_export_new_filters_and_trims(tmp_path):
    sh = FakeSheet()
    rows = [
        job("1", company="Evilcorp"),
        job("2", location="Mumbai, India"),
        job("3", posted_at="2026-04-01", scraped_at="2026-04-01T00:00:00Z"),
        job("4", salary_max="90000", salary_currency="USD"),
        job("5", salary_max="90000", salary_currency="EUR"),            # non-USD never trips the USD floor
        job("6", description="UNSCREENABLE"),                           # guard gate failed: stays new
        job("7", description="Requirements:\nPython\n\nPerks\nPizza"),
        job("8", status="rated"),
        job("9", company="Capped"),
        job("10", status="applied", company="Capped", applied_at="2026-06-01T00:00:00Z"),
        job("11", status="applied", company="Capped", applied_at="2026-06-02T00:00:00Z"),
    ]
    for r in rows:
        sh.add("Jobs", **r)
    out = tmp_path / "to_rate.jsonl"
    res = q.export_new(sh, 60, out, False, targets=TARGETS, guard=fake_guard)
    exported = {r["job_key"] for r in res["exported"]}
    assert exported == {"5", "7"}
    assert res["held_guard_failed"] == 1
    jobs = sh.jobs()
    assert jobs["1"]["status"] == "skip" and "blocklist" in jobs["1"]["fit_notes"]
    assert "outside" in jobs["2"]["fit_notes"]
    assert "older" in jobs["3"]["fit_notes"]
    assert "below floor" in jobs["4"]["fit_notes"]
    assert jobs["6"]["status"] == "new"
    assert "cap" in jobs["9"]["fit_notes"]
    assert jobs["8"]["status"] == "rated"
    assert jobs["7"]["guard"] == "clean"
    lines = [json.loads(x) for x in out.read_text().splitlines()]
    assert {x["job_key"] for x in lines} == exported
    seven = next(x for x in lines if x["job_key"] == "7")
    assert seven["description"].endswith("Python") and "Pizza" not in seven["description"]


def test_export_new_top_n_leaves_rest_new_and_dry_run_writes_scratch_only(tmp_path):
    sh = FakeSheet()
    sh.add("Jobs", **job("a", is_priority="TRUE"))
    sh.add("Jobs", **job("b", posted_at="2026-06-03"))
    sh.add("Jobs", **job("c", posted_at="2026-06-05"))
    before = [list(r) for r in sh.ws("Jobs").rows]
    out = tmp_path / "o.jsonl"
    res = q.export_new(sh, 1, out, True, targets=TARGETS, guard=fake_guard)
    assert sh.ws("Jobs").rows == before and not sh.ws("Jobs").batches  # no Sheet writes
    assert [json.loads(x)["job_key"] for x in out.read_text().splitlines()] == ["a"]  # scratch file still written
    assert res["deferred"] == 2
    res = q.export_new(sh, 1, out, False, targets=TARGETS, guard=fake_guard)
    assert [r["job_key"] for r in res["exported"]] == ["a"]
    jobs = sh.jobs()
    assert jobs["b"]["status"] == "new" and jobs["c"]["status"] == "new"
    assert jobs["b"]["fit_notes"] == ""


def test_export_new_in_batch_company_cap_leaves_extra_rows_new(tmp_path):
    sh = FakeSheet()
    for k in "abc":
        sh.add("Jobs", **job(k, company="Same"))
    res = q.export_new(sh, 10, tmp_path / "o.jsonl", False, targets=TARGETS, guard=fake_guard)
    assert len(res["exported"]) == 2  # per_company_per_30d = 2
    assert [s for s in sh.jobs().values() if s["status"] == "skip"] == []
    assert sum(1 for s in sh.jobs().values() if s["status"] == "new") == 3


def test_export_new_30d_company_cap_still_skips(tmp_path):
    sh = FakeSheet()
    for i in (1, 2):
        sh.add("Jobs", **job(f"x{i}", status="applied", company="Capped", applied_at="2026-06-05T00:00:00Z"))
    sh.add("Jobs", **job("n", company="Capped"))
    q.export_new(sh, 10, tmp_path / "o.jsonl", False, targets=TARGETS, guard=fake_guard)
    assert sh.jobs()["n"]["status"] == "skip" and "cap" in sh.jobs()["n"]["fit_notes"]


def test_writes_touch_only_named_cells(tmp_path):
    sh = FakeSheet()
    sh.add("Jobs", **job("a", my_notes="keep me"))
    q.export_new(sh, 5, tmp_path / "o.jsonl", False, targets=TARGETS, guard=fake_guard)
    ws = sh.ws("Jobs")
    cols = {item["range"].rstrip("0123456789") for batch in ws.batches for item in batch}
    assert len(cols) == 1  # only the guard column
    assert sh.jobs()["a"]["my_notes"] == "keep me"


# ── import-ratings ───────────────────────────────────────────────────────────

def test_import_ratings(tmp_path):
    sh = FakeSheet()
    sh.add("Jobs", **job("a", is_priority="TRUE", salary_min="155000", salary_max="155000"))
    sh.add("Jobs", **job("b"))
    sh.add("Jobs", **job("c", status="applied"))
    f = tmp_path / "r.jsonl"
    f.write_text("\n".join(json.dumps(x) for x in [
        {"job_key": "a", "fit_score": 8, "fit_notes": "good", "must_haves": ["python", "pytorch"],
         "tailor_decision": "as_is"},
        {"job_key": "b", "fit_score": 11},
        {"job_key": "zzz", "fit_score": 5},
        {"job_key": "c", "fit_score": 5},
    ]) + "\nnot json\n")
    res = q.import_ratings(sh, f, False, targets=TARGETS)
    assert res["rated"] == 1 and len(res["rejected"]) == 4
    a = sh.jobs()["a"]
    assert a["status"] == "rated" and a["fit_score"] == 8 and a["must_haves"] == "python; pytorch"
    assert a["pay_score"] == 0.5
    assert a["priority"] == pytest.approx(q.priority(8, {**job("a"), "is_priority": "TRUE", "salary_min": "155000",
                                                          "salary_max": "155000"}, TARGETS, NOW), abs=1e-3)
    assert sh.jobs()["b"]["status"] == "new"


def test_import_ratings_disqualified_zeroes_fit(tmp_path):
    sh = FakeSheet()
    sh.add("Jobs", **job("a"))
    f = tmp_path / "r.jsonl"
    f.write_text(json.dumps({"job_key": "a", "fit_score": 9, "disqualified": True}) + "\n")
    q.import_ratings(sh, f, False, targets=TARGETS)
    a = sh.jobs()["a"]
    assert a["fit_score"] == 0 and a["status"] == "skip"


# ── claim / finish / reclaim / reserve-manual ────────────────────────────────

def ready(sh, key, prio, ats="greenhouse", **kw):
    sh.add("Jobs", **job(key, status="ready", priority=prio, ats=ats, **kw))


def test_claim_prefers_big_three_and_never_manual():
    sh = FakeSheet()
    ready(sh, "w", 0.95, ats="workday")
    ready(sh, "g", 0.80)
    sh.add("Jobs", **job("m", status="manual", priority=0.99))
    got = q.claim(sh, None, False, targets=TARGETS)
    assert got["job_key"] == "g"
    row = sh.jobs()["g"]
    assert row["status"] == "applying" and row["apply_notes"].startswith("claimed:2026-06-10")
    assert q.claim(sh, "workday", False, targets=TARGETS)["job_key"] == "w"
    assert q.claim(sh, None, False, targets=TARGETS) is None
    assert sh.jobs()["m"]["status"] == "manual"


def test_claim_respects_company_cap_and_daily_cap_and_dry_run():
    sh = FakeSheet()
    sh.add("Jobs", **job("x1", status="applied", company="Z", applied_at="2026-06-05T00:00:00Z"))
    sh.add("Jobs", **job("x2", status="applied", company="Z", applied_at="2026-06-06T00:00:00Z"))
    ready(sh, "z", 0.9, company="Z")
    assert q.claim(sh, None, False, targets=TARGETS) is None
    sh2 = FakeSheet()
    ready(sh2, "a", 0.5)
    assert q.claim(sh2, None, True, targets=TARGETS)["job_key"] == "a"
    assert sh2.jobs()["a"]["status"] == "ready"
    assert q.claim(sh2, None, False, targets={**TARGETS, "apply_max_per_day": 0}) is None


def test_finish_and_notes_preserved():
    sh = FakeSheet()
    sh.add("Jobs", **job("a", status="applying", apply_notes="claimed:x"))
    q.finish(sh, "a", "applied", "", "conf-123", "applications/a.md", "ok", False)
    a = sh.jobs()["a"]
    assert a["status"] == "applied" and a["confirmation"] == "conf-123" and a["applied_at"].startswith("2026-06-10")
    assert a["apply_notes"] == "ok" and a["record_file"] == "applications/a.md"
    sh.add("Jobs", **job("n"))
    with pytest.raises(ValueError):
        q.finish(sh, "n", "applied", "", "", "", "", False)
    with pytest.raises(ValueError, match="already applied"):
        q.finish(sh, "a", "needs_human", "captcha", "", "", "", False)
    q.finish(sh, "a", "needs_human", "captcha", "", "", "", False, force=True)
    assert sh.jobs()["a"]["needs_human_reason"] == "captcha"
    sh.add("Jobs", **job("e", status="expired"))
    with pytest.raises(ValueError):
        q.finish(sh, "e", "applied", "", "", "", "", False)


def test_reclaim_only_stale(tmp_path):
    sh = FakeSheet()
    sh.add("Jobs", **job("old", status="applying", apply_notes="claimed:2026-06-09T09:00:00Z"))  # 27h
    sh.add("Jobs", **job("mid", status="applying", apply_notes="claimed:2026-06-10T03:00:00Z"))  # 9h: in flight
    sh.add("Jobs", **job("new", status="applying", apply_notes="claimed:2026-06-10T11:00:00Z"))
    assert q.reclaim(sh, False, work_dir=tmp_path) == ["old"]
    assert sh.jobs()["old"]["status"] == "ready"
    assert sh.jobs()["mid"]["status"] == "applying" and sh.jobs()["new"]["status"] == "applying"


def test_reclaim_missing_claim_stamp_is_needs_human(tmp_path):
    sh = FakeSheet()
    sh.add("Jobs", **job("nostamp", status="applying", apply_notes="founder note"))
    assert q.reclaim(sh, False, work_dir=tmp_path) == ["nostamp"]
    row = sh.jobs()["nostamp"]
    assert row["status"] == "needs_human" and "no claim stamp" in row["needs_human_reason"]


MANUAL = {**TARGETS, "manual_companies": [
    "IBM", {"name": "Bank of America", "aliases": ["BofA", "BoA"]}, "AT&T", "Intel", "Meta",
    {"name": "AWS", "aliases": ["Amazon Web Services"]}, {"name": "VAST Data"}]}


@pytest.mark.parametrize("company,title,expected", [
    ("IBM", "ML Engineer", True), ("Bank of America Corp", "x", True), ("BofA Securities", "x", True),
    ("AT&T Services", "x", True), ("Intel Corporation", "x", True), ("Intelligence Co", "x", False),
    ("Meta Platforms, Inc.", "x", True), ("Metabase", "x", False), ("Amazon Web Services", "x", True),
    ("Amazon", "AWS Solutions Engineer", True), ("Amazon", "SDE", False), ("VAST Data", "x", True),
    ("Vastly Data", "x", False), ("Ibm-Consulting Group", "x", True), ("Acme", "x", False),
])
def test_is_manual_company(company, title, expected):
    assert q.is_manual_company({"company": company, "title": title}, MANUAL) is expected


def test_reserve_manual_marks_referral_outside_top_n_and_claim_skips():
    sh = FakeSheet()
    ready(sh, "r0", 0.5)
    ready(sh, "ibm", 0.99, company="IBM")
    res = q.reserve_manual(sh, False, targets={**MANUAL, "manual_top_n": 1})
    assert [r["job_key"] for r in res["reserved"]] == ["r0"]  # referral does not use the top-1 slot
    assert [r["job_key"] for r in res["referral"]] == ["ibm"]
    j = sh.jobs()
    assert j["ibm"]["status"] == "manual" and j["ibm"]["apply_notes"] == "referral:2026-06-10"
    assert j["r0"]["apply_notes"].startswith("manual:")
    ready(sh, "ibm2", 0.9, company="IBM")
    assert q.claim(sh, None, False, targets=MANUAL) is None
    assert q.claim(sh, None, False, targets=MANUAL, job_key="ibm2") is None


def test_import_ratings_marks_referral_manual(tmp_path):
    sh = FakeSheet()
    sh.add("Jobs", **job("a", company="Microsoft"))
    sh.add("Jobs", **job("b"))
    f = tmp_path / "r.jsonl"
    rows = [{"job_key": k, "fit_score": 8, "status": "ready"} for k in ("a", "b")]
    f.write_text("".join(json.dumps(r) + chr(10) for r in rows), encoding="utf-8")
    q.import_ratings(sh, f, False, targets={**MANUAL, "manual_companies": ["Microsoft"]})
    j = sh.jobs()
    assert j["a"]["status"] == "manual" and j["a"]["apply_notes"] == "referral:2026-06-10"
    assert j["b"]["status"] == "ready"


def test_consulting_penalty():
    base = job("c", company="Acme Technologies LLC", match_type="unlisted")
    plain = q.priority(8, job("c"), TARGETS, NOW)
    assert q.priority(8, base, TARGETS, NOW) == pytest.approx(plain - 0.15)
    desc = job("c", description="Our client is hiring, C2C ok")
    assert q.priority(8, desc, TARGETS, NOW) == pytest.approx(plain - 0.15)
    listed = q.priority(8, job("c", match_type="list"), TARGETS, NOW)
    assert q.priority(8, {**base, "match_type": "list"}, TARGETS, NOW) == pytest.approx(listed)
    assert q.priority(8, {**base, "is_priority": "TRUE"}, TARGETS, NOW) == pytest.approx(
        q.priority(8, {**job("c"), "is_priority": "TRUE"}, TARGETS, NOW))
    assert q.priority(8, {**base, "company": "Initech Consulting"}, {**TARGETS, "consulting_penalty": 0}, NOW) == (
        pytest.approx(plain))


def test_reserve_manual_is_idempotent_per_day():
    sh = FakeSheet()
    for i, p in enumerate([0.9, 0.8, 0.7, 0.6]):
        ready(sh, f"r{i}", p)
    t = {**TARGETS, "manual_top_n": 2}
    res = q.reserve_manual(sh, True, targets=t)
    assert [r["job_key"] for r in res["reserved"]] == ["r0", "r1"]
    assert sh.jobs()["r0"]["status"] == "ready"  # dry run
    q.reserve_manual(sh, False, targets=t)
    again = q.reserve_manual(sh, False, targets=t)
    assert again["reserved"] == [] and again["already_today"] == 2
    st = {k: v["status"] for k, v in sh.jobs().items()}
    assert st == {"r0": "manual", "r1": "manual", "r2": "ready", "r3": "ready"}
    # The user marks one applied; the day's quota is still used up
    q.finish(sh, "r0", "applied", "", "", "", "", False)
    ready(sh, "r9", 0.99)
    assert q.reserve_manual(sh, False, targets=t)["reserved"] == []
    assert q.claim(sh, None, False, targets=t)["job_key"] == "r9"


# ── questions ────────────────────────────────────────────────────────────────

def test_questions_and_bank_sync(tmp_path):
    sh = FakeSheet()
    sh.add("Jobs", **job("a", company="Acme"))
    assert q.add_question(sh, "a", "Why us?", "text", "", False)
    assert not q.add_question(sh, "a", "Why us?", "text", "", False)
    assert sh.ws("Questions").rows[1][2] == "Acme"
    bank = tmp_path / "answer_bank.md"
    bank.write_text("# Bank\n")
    assert q.bank_sync(sh, bank, False) == []
    ws = sh.ws("Questions")
    ws.rows[1][ws.rows[0].index("answer")] = "Because."
    assert q.bank_sync(sh, bank, True) == ["Why us?"]
    assert "Because." not in bank.read_text()
    assert q.bank_sync(sh, bank, False) == ["Why us?"]
    assert "Because." in bank.read_text()
    assert ws.rows[1][ws.rows[0].index("copied_to_bank")] == "TRUE"
    assert q.bank_sync(sh, bank, False) == []


def cell(sh, key, col):
    ws = sh.ws("Jobs")
    header = ws.rows[0]
    row = next(r for r in ws.rows[1:] if r[header.index("job_key")] == key)
    return row[header.index(col)]


def test_requeue_answered_only_question_stops(tmp_path):
    from scripts.rating_tools import safe_key

    def result(key, **data):
        d = tmp_path / safe_key(key)
        d.mkdir(parents=True, exist_ok=True)
        (d / "result.json").write_text(json.dumps(data), encoding="utf-8")

    sh = FakeSheet()
    for k in ("qs", "half", "captcha", "noresult", "ready"):
        sh.add("Jobs", **job(k, status="ready" if k == "ready" else "needs_human", needs_human_reason="why"))
    for k, qs in (("qs", ["A?", "B?"]), ("half", ["A?", "C?"]), ("captcha", ["A?"]), ("noresult", ["A?"]),
                  ("ready", ["A?"])):
        for question in qs:
            q.add_question(sh, k, question, "text", "", False)
    result("qs", status="needs_human", questions_added=["A?", "B?"])
    result("half", status="needs_human", questions_added=["A?", "C?"])
    result("captcha", status="needs_human", questions_added=[], reason="CAPTCHA")
    result("ready", status="needs_human", questions_added=["A?"])
    ws = sh.ws("Questions")
    ai, qi = ws.rows[0].index("answer"), ws.rows[0].index("question")
    for row in ws.rows[1:]:
        if row[qi] != "C?":
            row[ai] = "yes"
    assert q.requeue_answered(sh, True, work_dir=tmp_path) == ["qs"]
    assert cell(sh, "qs", "status") == "needs_human"  # dry run writes nothing
    assert q.requeue_answered(sh, False, work_dir=tmp_path) == ["qs"]
    assert cell(sh, "qs", "status") == "ready" and cell(sh, "qs", "needs_human_reason") == ""
    assert "requeued:" in cell(sh, "qs", "apply_notes")
    for k in ("half", "captcha", "noresult"):
        assert cell(sh, k, "status") == "needs_human", k
    assert q.requeue_answered(sh, False, work_dir=tmp_path) == []


def test_requeue_by_hand_only_from_needs_human():
    sh = FakeSheet()
    sh.add("Jobs", **job("nh", status="needs_human", needs_human_reason="why"))
    sh.add("Jobs", **job("done", status="applied"))
    q.requeue(sh, "nh", "", True)
    assert cell(sh, "nh", "status") == "needs_human"  # dry run writes nothing
    q.requeue(sh, "nh", "questions answered", False)
    assert cell(sh, "nh", "status") == "ready" and cell(sh, "nh", "needs_human_reason") == ""
    assert "questions answered" in cell(sh, "nh", "apply_notes")
    with pytest.raises(ValueError):
        q.requeue(sh, "done", "", False)
    with pytest.raises(LookupError):
        q.requeue(sh, "missing", "", False)


# ── expire ───────────────────────────────────────────────────────────────────

def test_expire_by_api_and_text():
    sh = FakeSheet()
    sh.add("Jobs", **job("gone", status="ready"))
    sh.add("Jobs", **job("live", status="ready", url="https://boards.greenhouse.io/live/jobs/2"))
    sh.add("Jobs", **job("text", status="ready", ats="workday", url="https://x.com/jobs/1"))
    sh.add("Jobs", **job("redir", status="ready", ats="workday", url="https://y.com/careers/job/1"))
    sh.add("Jobs", **job("err", status="ready", ats="workday", url="https://z.com/job/1"))
    sh.add("Jobs", **job("newrow", status="new"))

    def fetch(url):
        if "boards-api" in url:
            return (404 if "/gone/" in url or "cogone" in url else 200), url, ""
        if "x.com" in url:
            return 200, url, "Sorry, this job is no longer accepting applications"
        if "y.com" in url:
            return 200, "https://y.com/careers", "list"
        raise OSError("boom")

    dead = q.expire(sh, False, fetch=fetch, workers=1)
    assert sorted(dead) == ["gone", "redir", "text"]
    jobs = sh.jobs()
    assert jobs["live"]["status"] == "ready" and jobs["err"]["status"] == "ready"
    assert jobs["newrow"]["status"] == "new"



WD = "https://nike.wd1.myworkdayjobs.com/en-US/nke/job/Beaverton-Oregon/SE-I_R-{}"


@pytest.mark.parametrize("status,body,closed", [
    (403, '{"errorCode":"S22","httpStatus":403}', True),
    (404, '{"errorCode":"S21"}', True),
    (403, '{"errorCode":"S99"}', False),
    (429, "<html>slow down</html>", False),
    (200, '{"jobPostingInfo":{}}', False),
])
def test_workday_expiry_via_job_api(status, body, closed):
    seen = []

    def fetch(url):
        seen.append(url)
        return status, url, body

    row = job("w", status="ready", ats="workday", url=WD.format(1))
    assert q.is_expired(row, fetch) is closed
    assert seen == ["https://nike.wd1.myworkdayjobs.com/wday/cxs/nike/nke/job/Beaverton-Oregon/SE-I_R-1"]


def test_alive_marks_closed_claimed_row_expired():
    sh = FakeSheet()
    sh.add("Jobs", **job("gone", status="applying", ats="workday", url=WD.format(2),
                         apply_notes="tag:x | claimed:2026-06-10T00:00:00Z"))
    sh.add("Jobs", **job("open", status="applying", ats="workday", url=WD.format(3)))

    def fetch(url):
        return (403, url, '{"errorCode":"S22"}') if url.endswith("R-2") else (200, url, "{}")

    assert q.check_alive(sh, "open", False, fetch)["alive"] is True
    res = q.check_alive(sh, "gone", False, fetch)
    assert res["alive"] is False
    row = sh.jobs()["gone"]
    assert row["status"] == "expired" and "claimed:" not in row["apply_notes"]
    assert row["apply_notes"].startswith("tag:x | closed:")
    assert sh.jobs()["open"]["status"] == "applying"

# ── archive ──────────────────────────────────────────────────────────────────

def test_archive_moves_old_rows():
    sh = FakeSheet()
    sh.add("Jobs", **job("a", status="skip", scraped_at="2026-04-01T00:00:00Z"))
    sh.add("Jobs", **job("b", status="ready", scraped_at="2026-04-01T00:00:00Z"))
    sh.add("Jobs", **job("c", status="expired", scraped_at="2026-04-02T00:00:00Z"))
    sh.add("Jobs", **job("d", status="skip", scraped_at=q.iso(NOW - timedelta(days=2))))
    sh.add("Jobs", **job("f", status="applied", applied_at=q.iso(NOW - timedelta(days=10))))
    sh.add("Jobs", **job("e", status="applied", scraped_at="2026-03-01T00:00:00Z", applied_at="2026-06-01T00:00:00Z"))
    assert q.archive(sh, True) == 2
    assert len(sh.ws("Archive").rows) == 1
    assert q.archive(sh, False) == 2
    assert set(sh.jobs()) == {"b", "d", "e", "f"}
    assert [r[0] for r in sh.ws("Archive").rows[1:]] == ["a", "c"]
    # the per-company cap still sees archived applied rows
    sh.add("Archive", **job("z", status="applied", company="Old", applied_at="2026-06-01T00:00:00Z"))
    assert q.applied_counts(sh, NOW)["old"] == 1


def test_delete_spans_batches_on_real_worksheets():
    class Book:
        def __init__(self):
            self.calls = []

        def batch_update(self, body):
            self.calls.append(body)

    class WS:
        id = 7
        spreadsheet = Book()

    spans = [(300 - 2 * i, 300 - 2 * i) for i in range(150)]
    q._delete_spans(WS, spans)
    calls = WS.spreadsheet.calls
    assert [len(c["requests"]) for c in calls] == [100, 50]
    first = calls[0]["requests"][0]["deleteDimension"]["range"]
    assert first == {"sheetId": 7, "dimension": "ROWS", "startIndex": 299, "endIndex": 300}


# ── outreach ─────────────────────────────────────────────────────────────────

def test_outreach_flow(tmp_path):
    sh = FakeSheet()
    sh.add("Jobs", **job("hi", status="ready", priority=0.8))
    sh.add("Jobs", **job("lo", status="ready", priority=0.3))
    sh.add("Jobs", **job("done", status="ready", priority=0.9))
    sh.add("Outreach", job_key="done", name="X", status="sent")
    out = tmp_path / "todo.jsonl"
    todo = q.outreach_export(sh, out, False, targets=TARGETS)
    assert [t["job_key"] for t in todo] == ["hi"]
    f = tmp_path / "c.jsonl"
    f.write_text("\n".join(json.dumps(x) for x in [
        {"job_key": "hi", "company": "Cohi", "name": "Pat", "channel": "linkedin", "profile_url": "u1",
         "status": "sent", "sent_on": "2026-06-01"},
        {"job_key": "hi", "company": "Cohi", "name": "Lee", "channel": "carrier-pigeon"},
        {"job_key": "hi", "name": "Sam", "profile_url": "u3", "status": "sent", "sent_on": "2026-06-09",
         "follow_up_on": "2026-06-16"},
    ]))
    res = q.outreach_import(sh, f, False)
    assert res["added"] == 2 and len(res["rejected"]) == 1
    assert q.outreach_import(sh, f, False)["added"] == 0
    due = q.followups(sh, NOW.date())
    assert [d["name"] for d in due] == ["Pat"]
    assert due[0]["follow_up_on"] == "2026-06-08"


# ── CLI ──────────────────────────────────────────────────────────────────────

def test_cli_dry_run_claim_and_followups(capsys):
    sh = FakeSheet()
    ready(sh, "a", 0.5)
    assert cli.main(["claim", "--dry-run"], sh=sh) == 0
    assert json.loads(capsys.readouterr().out)["job_key"] == "a"
    assert sh.jobs()["a"]["status"] == "ready"
    assert cli.main(["followups"], sh=sh) == 0


def test_log_run_appends_runs_row_and_dry_run_does_not():
    sh = FakeSheet()
    assert cli.main(["log-run", "--status", "ok", "--note", "rated 40", "--rows", "40", "--dry-run"], sh=sh) == 0
    assert len(sh.ws("Runs").rows) == 1
    assert cli.main(["log-run", "--mode", "rating", "--status", "ok", "--note", "rated 40", "--rows", "40",
                     "--duration", "900"], sh=sh) == 0
    assert cli.main(["log-run", "--status", "error", "--note", "usage limit"], sh=sh) == 0
    header, ok, err = sh.ws("Runs").rows
    rec = dict(zip(header, ok, strict=False))
    assert rec["mode"] == "rating" and rec["sources"] == "status=ok" and rec["filters"] == "rated 40"
    assert rec["rows_written"] == 40 and rec["duration_s"] == 900 and rec["errors"] == ""
    assert dict(zip(header, err, strict=False))["errors"] == "usage limit"
    with pytest.raises(ValueError):
        q.log_run(sh, "rating", "weird", "")


def test_import_ratings_accepts_gap_notes_and_contact_plan(tmp_path):
    sh = FakeSheet()
    sh.add("Jobs", **job("a", status="rated", fit_score="7"))
    f = tmp_path / "r.jsonl"
    f.write_text(json.dumps({"job_key": "a", "status": "ready", "tailor_decision": "gap", "apply_notes": "hi",
                             "contact_plan": "UNC alumni on ML team"}) + "\n")
    res = q.import_ratings(sh, f, False, targets=TARGETS)
    assert res["rated"] == 1 and not res["rejected"]
    row = sh.jobs()["a"]
    assert row["tailor_decision"] == "gap" and row["apply_notes"] == "hi" and row["status"] == "ready"


def test_cli_parser_has_dry_run_everywhere():
    p = cli.build_parser()
    for argv in (["export-new"], ["import-ratings", "f"], ["claim"], ["release", "k"],
                 ["finish", "k", "--status", "applied"],
                 ["add-question", "k", "--question", "q"], ["bank-sync"], ["expire"], ["reclaim"],
                 ["reserve-manual"], ["archive"], ["outreach-export"], ["outreach-import", "f"], ["followups"],
                 ["log-run", "--status", "ok"]):
        assert p.parse_args([*argv, "--dry-run"]).dry_run is True


def test_claim_job_key_live_needs_ready_and_returns_region():
    sh = FakeSheet()
    ready(sh, "a", 0.5, region="europe")
    ready(sh, "b", 0.9)
    sh.add("Jobs", **job("n", status="new"))
    assert q.claim(sh, None, False, targets=TARGETS, job_key="n") is None
    got = q.claim(sh, None, False, targets=TARGETS, job_key="a")
    assert got["job_key"] == "a" and got["region"] == "europe"
    assert sh.jobs()["a"]["status"] == "applying" and sh.jobs()["b"]["status"] == "ready"
    assert q.claim(sh, None, False, targets=TARGETS, job_key="a") is None  # already applying
    assert q.claim(sh, None, False, targets=TARGETS, job_key="missing") is None


def test_claim_job_key_dry_run_any_status_but_applied():
    sh = FakeSheet()
    sh.add("Jobs", **job("n", status="new"))
    sh.add("Jobs", **job("d", status="applied"))
    assert q.claim(sh, None, True, targets=TARGETS, job_key="n")["job_key"] == "n"
    assert sh.jobs()["n"]["status"] == "new"
    assert q.claim(sh, None, True, targets=TARGETS, job_key="d") is None


def test_picked_manual_row_is_claimed_by_key_only_and_goes_back_to_manual():
    sh = FakeSheet()
    sh.add("Jobs", **job("m", status="manual", priority="0.99", apply_notes="manual:user"))
    sh.add("Jobs", **job("ref", status="manual", company="Refco", apply_notes="referral:2026-06-10"))
    targets = {**TARGETS, "manual_companies": ["Refco"]}
    assert q.claim(sh, None, False, targets=targets) is None  # never picked on its own
    assert q.claim(sh, None, False, targets=targets, job_key="ref") is None  # referral company: by hand only
    assert q.claim(sh, None, False, targets=targets, job_key="m")["job_key"] == "m"
    assert sh.jobs()["m"]["status"] == "applying"
    assert q.release(sh, "m", "skipped", False)["status"] == "manual"
    assert sh.jobs()["m"]["status"] == "manual" and "manual:user" in sh.jobs()["m"]["apply_notes"]
    # a requeued picked manual row also goes back to manual
    sh.add("Jobs", **job("h", status="needs_human", apply_notes="manual:2026-06-09"))
    assert q.requeue(sh, "h", "fixed", False)["status"] == "manual" and sh.jobs()["h"]["status"] == "manual"
    assert q.back_status({"apply_notes": "claimed:x | released:y"}) == "ready"


def test_cli_claim_out_writes_json_and_exit_3_when_none(tmp_path, capsys):
    sh = FakeSheet()
    ready(sh, "a", 0.5)
    out = tmp_path / "deep" / "claim.json"
    assert cli.main(["claim", "--job-key", "a", "--out", str(out)], sh=sh) == 0
    assert json.loads(out.read_text(encoding="utf-8"))["job_key"] == "a"
    capsys.readouterr()
    assert cli.main(["claim", "--job-key", "nope", "--out", str(tmp_path / "x.json")], sh=sh) == 3
    assert not (tmp_path / "x.json").exists()


def test_release_applying_back_to_ready():
    sh = FakeSheet()
    sh.add("Jobs", **job("a", status="applying", apply_notes="claimed:x"))
    sh.add("Jobs", **job("r", status="ready"))
    res = q.release(sh, "a", "skipped by the user", False)
    a = sh.jobs()["a"]
    assert res["status"] == "ready" and a["status"] == "ready"
    assert a["apply_notes"] == "claimed:x | released:2026-06-10T12:00:00Z skipped by the user"
    with pytest.raises(ValueError):
        q.release(sh, "r", "", False)
    with pytest.raises(LookupError):
        q.release(sh, "zz", "", False)
    sh.add("Jobs", **job("b", status="applying"))
    q.release(sh, "b", "", True)
    assert sh.jobs()["b"]["status"] == "applying"


def test_finish_applied_from_manual():
    sh = FakeSheet()
    sh.add("Jobs", **job("m", status="manual"))
    q.finish(sh, "m", "applied", "", "mine", "", "", False)
    assert sh.jobs()["m"]["status"] == "applied"


# ── company tiers ────────────────────────────────────────────────────────────

@pytest.mark.parametrize("company,expected", [
    ("Google", 1.0), ("Google LLC", 1.0), ("Amazon.com Services LLC", 1.0), ("Amazon Web Services (AWS)", 1.0),
    ("Microsoft Corporation", 1.0), ("NVIDIA", 1.0), ("OpenAI", 1.0), ("Scale AI", 1.0), ("Character.AI", 1.0),
    ("xAI", 1.0), ("Hugging Face", 1.0), ("Meta", 1.0), ("Meta Platforms, Inc.", 1.0), ("Meta, Inc.", 1.0),
    ("Block, Inc.", 1.0), ("Block", 1.0), ("Snap Inc.", 1.0), ("Ramp", 1.0), ("Plaid Inc", 1.0),
    ("Notion Labs, Inc.", 1.0), ("Figma", 1.0), ("Apple Inc.", 1.0), ("Intel Corporation", 1.0),
    ("Accenture Federal Services", 0.3), ("PwC", 0.3), ("Ernst & Young LLP", 0.3), ("Tata Consultancy Services", 0.3),
    ("Booz Allen Hamilton", 0.3), ("Deloitte", 0.3), ("EY", 0.3), ("HCL Technologies", 0.3),
    # false positives that must not match
    ("Metabase", None), ("Meta Financial Group", None), ("Block Financial Group", None), ("Snapchat Dating", None),
    ("Ramp Business Systems", None), ("Notion Capital", None), ("Figma Consulting", None),
    ("Apple Hospitality REIT", None), ("Applebee's", None), ("Plaid Cymru", None), ("Cohere Health", None),
    ("Cruise Planners", None), ("Intelligence Co", None), ("Googleplex Dental", None), ("Acme", None), ("", None),
    ("X Corp", None),
])
def test_builtin_tier_matcher(company, expected):
    assert q.builtin_tier(company) == expected


def test_tier_order_override_then_builtin_then_flags():
    t = TARGETS
    assert q.tier_score({"company": "Google", "match_type": "unlisted"}, t) == 1.0
    assert q.tier_score({"company": "Accenture", "is_priority": "TRUE"}, t) == 0.3  # services beats is_priority
    assert q.tier_score({"company": "Google"}, {**t, "company_tiers": {"google": 0.2}}) == 0.2  # override first
    assert q.tier_score({"company": "Acme", "is_priority": "TRUE"}, t) == 0.8
    assert q.tier_score({"company": "Acme", "match_type": "yc"}, t) == 0.7


def test_new_default_weights_and_fit_floor_default():
    assert q.DEFAULTS["weights"] == {"fit": 0.50, "tier": 0.25, "pay": 0.15, "recency": 0.10}
    assert q.DEFAULTS["min_fit_ready"] == 6
    big, small = {**job("x"), "company": "Google"}, job("y")
    assert q.priority(6, big, TARGETS, NOW) > q.priority(7, small, TARGETS, NOW)  # tier can outweigh a fit point


# ── fit floor ────────────────────────────────────────────────────────────────

def _ratings(tmp_path, rows):
    f = tmp_path / "r.jsonl"
    f.write_text("".join(json.dumps(r) + "\n" for r in rows), encoding="utf-8")
    return f


def test_import_ratings_fit_below_floor_is_never_ready_or_referral(tmp_path):
    sh = FakeSheet()
    sh.add("Jobs", **job("lo", company="Microsoft"))
    sh.add("Jobs", **job("hi", company="Microsoft"))
    sh.add("Jobs", **job("keep"))
    t = {**TARGETS, "manual_companies": ["Microsoft"]}
    f = _ratings(tmp_path, [{"job_key": "lo", "fit_score": 5, "status": "ready"},
                            {"job_key": "hi", "fit_score": 6, "status": "ready"},
                            {"job_key": "keep", "status": "ready"}])  # no fit given and none stored: 0
    q.import_ratings(sh, f, False, targets=t)
    j = sh.jobs()
    assert j["lo"]["status"] == "rated" and not j["lo"]["apply_notes"]
    assert j["hi"]["status"] == "manual" and j["hi"]["apply_notes"] == "referral:2026-06-10"
    assert j["keep"]["status"] == "rated"
    q.import_ratings(sh, _ratings(tmp_path, [{"job_key": "lo", "fit_score": 5, "status": "ready"}]), False,
                     targets={**t, "min_fit_ready": 5})
    assert sh.jobs()["lo"]["status"] == "manual"  # the floor is configurable


def test_reserve_manual_ignores_rows_below_floor_and_demotes_them():
    sh = FakeSheet()
    sh.add("Jobs", **job("lo", status="ready", fit_score="4", priority="0.99", company="IBM"))
    sh.add("Jobs", **job("hi", status="ready", fit_score="7", priority="0.5"))
    sh.add("Jobs", **job("lo2", status="ready", fit_score="5", priority="0.9"))
    res = q.reserve_manual(sh, False, targets={**MANUAL, "manual_top_n": 5})
    assert [r["job_key"] for r in res["reserved"]] == ["hi"] and res["referral"] == []
    assert res["demoted_low_fit"] == 2
    j = sh.jobs()
    assert j["lo"]["status"] == "rated" and j["lo"]["apply_notes"] == "" and j["lo2"]["status"] == "rated"


# ── title filter on Sheet rows ───────────────────────────────────────────────

def test_export_new_applies_title_filter_to_new_and_rated_rows(tmp_path):
    sh = FakeSheet()
    sh.add("Jobs", **job("1", title="Counsel - Cyber, SCRM & AI"))
    sh.add("Jobs", **job("2", title="Software Engineering PMTS"))
    sh.add("Jobs", **job("3", title="Backend Engineer"))
    sh.add("Jobs", **job("4", title="Wireless Software Engineer", status="rated"))
    sh.add("Jobs", **job("5", title="Wireless Software Engineer", status="ready"))  # in flight: left alone
    res = q.export_new(sh, 10, tmp_path / "to_rate.jsonl", False, targets=TARGETS, guard=fake_guard)
    j = sh.jobs()
    assert [r["job_key"] for r in res["exported"]] == ["3"]
    assert j["1"]["status"] == "skip" and j["1"]["fit_notes"] == "skip: filter:no_role_noun"
    assert j["2"]["fit_notes"] == "skip: filter:excluded_title"
    assert j["4"]["status"] == "skip" and j["5"]["status"] == "ready" and j["3"]["status"] == "new"


def test_import_notes_only_keeps_manual_status_and_referral_tag(tmp_path):
    sh = FakeSheet()
    sh.add("Jobs", **job("m", status="manual", fit_score="8", priority="0.7", apply_notes="referral:2026-12-09"))
    sh.add("Jobs", **job("r", status="ready", fit_score="7"))
    sh.add("Jobs", **job("x", status="rated", fit_score="4"))
    f = tmp_path / "notes.jsonl"
    f.write_text("\n".join(json.dumps(x) for x in [
        {"job_key": "m", "status": "ready", "contact_plan": "UNC alumni"},
        {"job_key": "r", "status": "ready", "apply_notes": "founder note"},
        {"job_key": "x", "status": "ready", "contact_plan": "nope"},
    ]) + "\n")
    res = q.import_ratings(sh, f, False, targets=TARGETS)
    assert res["rated"] == 2 and len(res["rejected"]) == 1
    m = sh.jobs()["m"]
    assert m["status"] == "manual" and m["apply_notes"] == "referral:2026-12-09" and m["fit_score"] == "8"
    assert m["contact_plan"] == "UNC alumni"
    assert sh.jobs()["r"]["apply_notes"] == "founder note" and sh.jobs()["r"]["status"] == "ready"
    assert sh.jobs()["x"]["status"] == "rated"


def test_claim_skip_workday_without_account(tmp_path):
    ledger = tmp_path / "apply"
    ledger.mkdir()
    (ledger / "workday_accounts.jsonl").write_text('{"tenant": "have"}\n', encoding="utf-8")
    sh = FakeSheet()
    ready(sh, "noacct", 0.99, ats="workday", url="https://acme.wd5.myworkdayjobs.com/en-US/c/job/1")
    ready(sh, "acct", 0.90, ats="workday", url="https://have.wd5.myworkdayjobs.com/en-US/c/job/2")
    ready(sh, "g", 0.10)
    kw = {"targets": TARGETS, "work": tmp_path}
    assert q.claim(sh, "workday", True, skip_workday_without_account=True, **kw)["job_key"] == "acct"
    assert q.claim(sh, "workday", True, **kw)["job_key"] == "noacct"  # flag off: unchanged behaviour
    got = q.claim(sh, "workday", False, skip_workday_without_account=True, **kw)
    assert got["job_key"] == "acct"
    assert q.claim(sh, "workday", False, skip_workday_without_account=True, **kw) is None
    assert sh.jobs()["noacct"]["status"] == "ready"


def test_read_only_command_on_fresh_sheet_is_friendly(capsys):
    class Bare:
        def worksheets(self):
            return []

    assert cli.main(["hot"], sh=Bare()) == 2
    err = capsys.readouterr().err
    assert "Sheet not set up yet" in err and "run the scraper once" in err


def test_reprioritize_decays_recency_and_writes_only_changes():
    sh = FakeSheet()
    old = job("old", status="ready", fit_score="8", posted_at="2026-06-01")
    sh.add("Jobs", **old)
    fresh = job("fresh", status="rated", fit_score="6", posted_at="2026-06-10T06:00:00Z")
    sh.add("Jobs", **{**fresh, "priority": q.priority(6, fresh, TARGETS, NOW)})
    sh.add("Jobs", **job("done", status="applied", fit_score="9", priority="0.1"))
    sh.add("Jobs", **job("unrated", status="new"))
    res = q.reprioritize(sh, False, targets=TARGETS)
    assert res == {"checked": 2, "changed": 1}
    rows = sh.jobs()
    assert float(rows["old"]["priority"]) == q.priority(8, old, TARGETS, NOW)
    assert rows["done"]["priority"] == "0.1"
    later = q.reprioritize(sh, True, targets=TARGETS, at=NOW + timedelta(days=3))
    assert later["changed"] == 2  # both decay three days on


def test_claim_refusal_names_the_reason():
    sh = FakeSheet()
    sh.add("Jobs", **job("ind", status="manual", url="https://www.indeed.com/viewjob?jk=1"))
    sh.add("Jobs", **job("done", status="applied"))
    sh.add("Jobs", **job("new", status="new"))
    sh.add("Jobs", **job("ref", status="ready", company="Refco"))
    targets = {**TARGETS, "manual_companies": ["Refco"]}
    for key, words in (("ind", "Indeed listing"), ("done", "already applied"), ("new", "status is 'new'"),
                       ("ref", "referral company"), ("zz", "not in the Sheet")):
        assert q.claim(sh, None, False, targets=targets, job_key=key) is None
        assert words in q.claim_refusal(sh, key, False, targets), key
    assert "limit" in q.claim_refusal(sh, "new", False, {**targets, "apply_max_per_day": 0})


def test_back_to_ready_drops_manual_tag_and_reservation_skips_it():
    sh = FakeSheet()
    ready(sh, "r0", 0.9)
    ready(sh, "r1", 0.8)
    t = {**TARGETS, "manual_top_n": 1}
    q.reserve_manual(sh, False, targets=t)
    assert sh.jobs()["r0"]["status"] == "manual"
    q.mark_back_to_ready(sh, "r0", False)
    row = sh.jobs()["r0"]
    assert row["status"] == "ready" and "manual:" not in row["apply_notes"] and "ready:user" in row["apply_notes"]
    t2 = {**TARGETS, "manual_top_n": 2}  # room for one more today: it goes to r1, never back to r0
    res = q.reserve_manual(sh, False, targets=t2)
    assert [r["job_key"] for r in res["reserved"]] == ["r1"] and sh.jobs()["r0"]["status"] == "ready"
