"""Tests for scripts/run_full_llm_review_for_pursue_leads.py.

The script's defaults point at the real leads database, the real résumé
folder and a paid LLM. Every test here passes `--db` and `--output-root`
under `tmp_path` and replaces `generate_two_tier_package` (the only call that
would spend money or write package files) with a fake.
"""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from job_tracker.pipeline.llm_apply import CallMetrics, EvaluationResult, TwoTierPackageResult
from job_tracker.pipeline.models import JobLead
from job_tracker.pipeline.store import connect, upsert_lead
from job_tracker.scoring.scorer import ScoreResult

_SCRIPT_PATH = Path(__file__).resolve().parents[1] / "scripts" / "run_full_llm_review_for_pursue_leads.py"
_MODULE_NAME = "scrllm_run_full_llm_review_for_pursue_leads"


def _load():
    saved_path = list(sys.path)
    spec = importlib.util.spec_from_file_location(_MODULE_NAME, _SCRIPT_PATH)
    module = importlib.util.module_from_spec(spec)
    sys.modules[_MODULE_NAME] = module
    assert spec.loader is not None
    try:
        spec.loader.exec_module(module)
    finally:
        sys.path[:] = saved_path
    return module


script = _load()

_JD = "Senior engineer building Python data pipelines on AWS for a regulated business. " * 4


class _Overloaded(Exception):
    status_code = 529


def _seed(db_path: Path, leads: list[tuple[str, str]], *, verdict: str = "pursue", jd_text: str = _JD) -> None:
    conn = connect(db_path)
    for company, title in leads:
        upsert_lead(
            conn,
            JobLead(
                company=company,
                title=title,
                source_message_id=f"m-{company}-{title}",
                source_label="single-jd",
                jd_text=jd_text,
                verdict=verdict,
            ),
        )
    conn.close()


def _result(verdict: str | None, *, match_pct: float = 80.0, cost: float | None = 0.25, resume: Path | None = None):
    evaluation = None
    if verdict is not None:
        evaluation = EvaluationResult(
            verdict=verdict,
            match_pct=match_pct,
            rationale="made-up rationale",
            metrics=CallMetrics(step="evaluate", model="fake-model", input_tokens=10, output_tokens=5, cost_usd=cost),
        )
    return TwoTierPackageResult(no_llm_score=ScoreResult(match_pct=40.0), evaluation=evaluation, resume_path=resume)


class _FakeGenerate:
    """Stands in for `generate_two_tier_package`; never calls an LLM."""

    def __init__(self, outcomes):
        # outcomes: list of results or exceptions, consumed one per call.
        self.outcomes = list(outcomes)
        self.calls: list[dict] = []

    def __call__(self, jd_text, **kwargs):
        self.calls.append({"jd_text": jd_text, **kwargs})
        outcome = self.outcomes.pop(0)
        if isinstance(outcome, BaseException):
            raise outcome
        return outcome


@pytest.fixture
def env(tmp_path, monkeypatch):
    """Temp database + output root, a recorded fake sleep, and a fake LLM
    step that fails the test if a call was not expected."""
    sleeps: list[float] = []
    monkeypatch.setattr(script, "time", SimpleNamespace(sleep=sleeps.append))
    fake = _FakeGenerate([])
    monkeypatch.setattr(script, "generate_two_tier_package", fake)
    db_path = tmp_path / "leads.db"
    out_root = tmp_path / "packages"
    base_args = ["--db", str(db_path), "--output-root", str(out_root), "--model", "fake-model"]
    return SimpleNamespace(db=db_path, out=out_root, args=base_args, fake=fake, sleeps=sleeps)


def _rows(db_path: Path) -> dict[str, dict]:
    conn = connect(db_path)
    rows = {
        r["company"]: dict(r)
        for r in conn.execute("SELECT company, title, verdict, llm_verdict, llm_match_pct, llm_eval_cost_usd FROM job_leads")
    }
    conn.close()
    return rows


# --- helpers ---------------------------------------------------------------


def test_is_overloaded_error_recognizes_status_code_and_message_text():
    assert script._is_overloaded_error(_Overloaded("capacity")) is True
    assert script._is_overloaded_error(RuntimeError("Error code: 529 from upstream")) is True
    assert script._is_overloaded_error(RuntimeError("overloaded_error: try later")) is True
    assert script._is_overloaded_error(RuntimeError("Service Overloaded")) is True
    assert script._is_overloaded_error(ValueError("bad JSON in reply")) is False


def test_fetch_pursue_leads_filters_orders_and_limits(tmp_path):
    db_path = tmp_path / "leads.db"
    _seed(db_path, [("Globex", "Data Engineer"), ("Acme", "Staff Engineer"), ("Acme", "Backend Engineer")])
    _seed(db_path, [("Initech", "Platform Engineer")], verdict="review")
    _seed(db_path, [("Umbrella", "ML Engineer")], jd_text="")
    conn = connect(db_path)

    leads = script._fetch_pursue_leads(conn, limit=None)
    limited = script._fetch_pursue_leads(conn, limit=2)
    conn.close()

    assert [(x["company"], x["title"]) for x in leads] == [
        ("Acme", "Backend Engineer"),
        ("Acme", "Staff Engineer"),
        ("Globex", "Data Engineer"),
    ]
    assert leads[0]["normalized_key"] == "acme::backend engineer"
    assert leads[0]["jd_text"] == _JD
    assert [(x["company"], x["title"]) for x in limited] == [("Acme", "Backend Engineer"), ("Acme", "Staff Engineer")]


# --- dry run ---------------------------------------------------------------


def test_dry_run_lists_leads_and_makes_no_llm_call(env, capsys):
    _seed(env.db, [("Globex", "Data Engineer"), ("Acme", "Staff Engineer")])

    rc = script.main(env.args + ["--dry-run"])

    out = capsys.readouterr().out
    assert rc == 0
    assert "2 pursue leads with stored JD text to process." in out
    assert "  - Acme / Staff Engineer" in out
    assert "  - Globex / Data Engineer" in out
    assert env.fake.calls == []
    assert not env.out.exists()
    assert _rows(env.db)["Acme"]["llm_verdict"] is None


def test_dry_run_loop_shows_batches_and_only_pauses_while_more_than_one_remains(env, capsys):
    _seed(env.db, [(f"Company{i}", "Data Engineer") for i in range(7)])

    rc = script.main(env.args + ["--dry-run", "--loop", "--pause-seconds", "5"])

    out = capsys.readouterr().out
    assert rc == 0
    assert "  batch 1:" in out and "  batch 2:" in out and "  batch 3:" in out
    assert "  batch 4:" not in out
    # 7 leads: 4 remain after batch 1 (pause), 1 remains after batch 2 (no pause).
    assert out.count("(would pause 5s before next batch)") == 1
    assert out.index("(would pause 5s before next batch)") < out.index("  batch 2:")
    assert "    - Company6 / Data Engineer" in out
    assert env.fake.calls == []
    assert env.sleeps == []


# --- nothing to do ---------------------------------------------------------


def test_no_pursue_leads_is_a_clean_no_op(env, capsys):
    _seed(env.db, [("Initech", "Platform Engineer")], verdict="review")

    rc = script.main(list(env.args))

    out = capsys.readouterr().out
    assert rc == 0
    assert "0 pursue leads with stored JD text to process." in out
    assert "Done. confirmed pursue: 0  downgraded: 0  errors: 0  total LLM cost: $0.00" in out
    assert env.fake.calls == []


def test_negative_retry_count_is_rejected_before_any_work(env, capsys):
    _seed(env.db, [("Acme", "Staff Engineer")])

    with pytest.raises(SystemExit) as exc:
        script.main(env.args + ["--retry-on-overloaded", "-1"])

    assert exc.value.code == 2
    assert "--retry-on-overloaded must be >= 0" in capsys.readouterr().err
    assert env.fake.calls == []


# --- apply -----------------------------------------------------------------


def test_apply_confirms_pursue_and_downgrades_a_disagreeing_review(env, capsys):
    _seed(env.db, [("Acme", "Staff Engineer"), ("Acme", "Backend Engineer"), ("Globex", "Data Engineer")])
    env.fake.outcomes = [
        _result("pursue", match_pct=88.0, cost=0.25, resume=env.out / "resume.docx"),
        _result("pursue", match_pct=71.0, cost=None),
        _result("pass", match_pct=31.0, cost=0.5),
    ]

    rc = script.main(list(env.args))

    out = capsys.readouterr().out
    assert rc == 0
    assert "[1/3] Acme / Backend Engineer ..." in out
    assert "[3/3] Globex / Data Engineer ..." in out
    assert "-> pursue confirmed (match 88%) ; résumé + cover letter generated  (lead ~$0.2500)" in out
    # No résumé path on the result: the suffix is left off, and a missing cost counts as zero.
    assert "-> pursue confirmed (match 71%)  (lead ~$0.0000)" in out
    assert "-> DOWNGRADED to 'pass' (match 31%); DB verdict updated  (lead ~$0.5000)" in out
    assert "Done. confirmed pursue: 2  downgraded: 1  errors: 0  total LLM cost: $0.75" in out

    rows = _rows(env.db)
    assert rows["Acme"]["verdict"] == "pursue"
    assert rows["Acme"]["llm_verdict"] == "pursue"
    assert rows["Globex"]["verdict"] == "pass"
    assert rows["Globex"]["llm_verdict"] == "pass"
    assert rows["Globex"]["llm_match_pct"] == 31.0
    assert rows["Globex"]["llm_eval_cost_usd"] == 0.5

    first, _, third = env.fake.calls
    assert first["jd_text"] == _JD
    assert first["company"] == "Acme" and first["title"] == "Backend Engineer"
    assert first["model"] == "fake-model"
    assert first["output_root"] == env.out
    assert first["force_llm_review"] is True
    # Acme has a second tracked title; Globex has none.
    assert first["multi_lead"] is True and first["sibling_titles"] == ("Staff Engineer",)
    assert third["multi_lead"] is False and third["sibling_titles"] == ()
    assert env.sleeps == []


def test_limit_processes_only_the_first_n_leads(env, capsys):
    _seed(env.db, [("Acme", "Staff Engineer"), ("Globex", "Data Engineer")])
    env.fake.outcomes = [_result("pursue")]

    rc = script.main(env.args + ["--limit", "1"])

    assert rc == 0
    assert "1 pursue leads with stored JD text to process." in capsys.readouterr().out
    assert [c["company"] for c in env.fake.calls] == ["Acme"]
    assert _rows(env.db)["Globex"]["llm_verdict"] is None


def test_result_without_an_evaluation_is_reported_and_leaves_the_lead_alone(env, capsys):
    _seed(env.db, [("Acme", "Staff Engineer"), ("Globex", "Data Engineer")])
    env.fake.outcomes = [_result(None), _result("pursue", cost=0.1)]

    rc = script.main(list(env.args))

    out = capsys.readouterr().out
    assert rc == 0
    assert "-> no evaluation produced (unexpected)" in out
    assert "Done. confirmed pursue: 1  downgraded: 0  errors: 0  total LLM cost: $0.10" in out
    rows = _rows(env.db)
    assert rows["Acme"]["llm_verdict"] is None and rows["Acme"]["verdict"] == "pursue"
    assert rows["Globex"]["llm_verdict"] == "pursue"


# --- errors and overloaded retries -----------------------------------------


def test_other_error_aborts_the_run_and_leaves_later_leads_unprocessed(env, capsys):
    _seed(env.db, [("Acme", "Staff Engineer"), ("Globex", "Data Engineer")])
    env.fake.outcomes = [ValueError("bad JSON in reply")]

    rc = script.main(list(env.args))

    out = capsys.readouterr().out
    assert rc == 1
    assert "    ERROR: bad JSON in reply" in out
    assert "Exhausted" not in out
    assert "Aborting on error — remaining leads left unprocessed." in out
    assert "Aborted. confirmed pursue: 0  downgraded: 0  errors: 1  total LLM cost: $0.00" in out
    assert len(env.fake.calls) == 1
    assert env.sleeps == []
    assert _rows(env.db)["Globex"]["llm_verdict"] is None


def test_overloaded_is_retried_with_exponential_backoff_then_succeeds(env, capsys):
    _seed(env.db, [("Acme", "Staff Engineer")])
    env.fake.outcomes = [_Overloaded("capacity"), _Overloaded("capacity"), _result("pursue", cost=0.2)]

    rc = script.main(env.args + ["--pause-seconds", "10", "--retry-on-overloaded", "2"])

    out = capsys.readouterr().out
    assert rc == 0
    assert env.sleeps == [10.0, 20.0]
    assert "OVERLOADED (attempt 1/2): capacity" in out
    assert "Sleeping 10s before next LLM call (exponential backoff from 10s)..." in out
    assert "Sleeping 20s before next LLM call" in out
    assert "[529 retry 1/2] backoff sleep was 10s; calling LLM now (next backoff if 529 again: 20s)..." in out
    # The last allowed retry has no further backoff to announce.
    assert "[529 retry 2/2] backoff sleep was 20s; calling LLM now..." in out
    assert "-> pursue confirmed" in out
    assert len(env.fake.calls) == 3
    assert _rows(env.db)["Acme"]["llm_verdict"] == "pursue"


def test_overloaded_retries_exhausted_aborts_with_non_zero_exit(env, capsys):
    _seed(env.db, [("Acme", "Staff Engineer"), ("Globex", "Data Engineer")])
    env.fake.outcomes = [_Overloaded("capacity"), _Overloaded("still overloaded")]

    rc = script.main(env.args + ["--pause-seconds", "3", "--retry-on-overloaded", "1"])

    out = capsys.readouterr().out
    assert rc == 1
    assert env.sleeps == [3.0]
    assert "    ERROR: still overloaded" in out
    assert "Exhausted 1 overloaded retry(ies); aborting." in out
    assert "Aborted. confirmed pursue: 0  downgraded: 0  errors: 1" in out
    assert len(env.fake.calls) == 2
    assert _rows(env.db)["Globex"]["llm_verdict"] is None


def test_zero_retries_means_the_first_overloaded_error_aborts(env, capsys):
    _seed(env.db, [("Acme", "Staff Engineer")])
    env.fake.outcomes = [_Overloaded("capacity")]

    rc = script.main(env.args + ["--retry-on-overloaded", "0"])

    out = capsys.readouterr().out
    assert rc == 1
    assert env.sleeps == []
    assert "Exhausted 0 overloaded retry(ies); aborting." in out
    assert len(env.fake.calls) == 1


# --- --loop ----------------------------------------------------------------


def test_loop_pauses_between_batches_only_while_more_than_one_remains(env, capsys):
    _seed(env.db, [(f"Company{i}", "Data Engineer") for i in range(5)])
    env.fake.outcomes = [_result("pursue", cost=0.1) for _ in range(5)]

    rc = script.main(env.args + ["--loop", "--pause-seconds", "7"])

    out = capsys.readouterr().out
    assert rc == 0
    assert "--- batch 1: 3 lead(s), 2 remaining after ---" in out
    assert "--- batch 2: 2 lead(s), 0 remaining after ---" in out
    assert "Pausing 7s before next batch..." in out
    assert "final lead" not in out
    assert env.sleeps == [7.0]
    assert len(env.fake.calls) == 5
    assert "[5/5] Company4 / Data Engineer ..." in out
    assert "Done. confirmed pursue: 5  downgraded: 0  errors: 0  total LLM cost: $0.50" in out


def test_loop_finishes_the_single_leftover_lead_without_a_pause(env, capsys):
    _seed(env.db, [(f"Company{i}", "Data Engineer") for i in range(4)])
    env.fake.outcomes = [_result("pursue", cost=0.1) for _ in range(3)] + [_result("review", cost=0.1)]

    rc = script.main(env.args + ["--loop"])

    out = capsys.readouterr().out
    assert rc == 0
    assert "--- batch 1: 3 lead(s), 1 remaining after ---" in out
    assert "--- final lead (1 remaining) ---" in out
    assert "Pausing" not in out
    assert env.sleeps == []
    assert "Done. confirmed pursue: 3  downgraded: 1  errors: 0" in out
    assert _rows(env.db)["Company3"]["verdict"] == "review"


def test_loop_aborts_mid_batch_on_error(env, capsys):
    _seed(env.db, [(f"Company{i}", "Data Engineer") for i in range(5)])
    env.fake.outcomes = [_result("pursue", cost=0.1), RuntimeError("disk full")]

    rc = script.main(env.args + ["--loop"])

    out = capsys.readouterr().out
    assert rc == 1
    assert "Aborting on error — remaining leads in this batch and later batches left unprocessed." in out
    assert "--- batch 2" not in out and "final lead" not in out
    assert env.sleeps == []
    assert len(env.fake.calls) == 2
    assert "Aborted. confirmed pursue: 1  downgraded: 0  errors: 1  total LLM cost: $0.10" in out
    rows = _rows(env.db)
    assert rows["Company0"]["llm_verdict"] == "pursue"
    assert rows["Company2"]["llm_verdict"] is None


def test_loop_reports_an_error_on_the_final_leftover_lead(env, capsys):
    _seed(env.db, [("Acme", "Staff Engineer")])
    env.fake.outcomes = [RuntimeError("disk full")]

    rc = script.main(env.args + ["--loop"])

    out = capsys.readouterr().out
    assert rc == 1
    assert "--- final lead (1 remaining) ---" in out
    assert "Aborting on error." in out
    assert "Aborted. confirmed pursue: 0  downgraded: 0  errors: 1" in out
