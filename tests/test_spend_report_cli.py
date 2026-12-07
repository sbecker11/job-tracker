"""cli/spend_report.py: `main()` output, on top of the summary tests in test_spend_report.py.

The call log is the temporary file `tests/conftest.py` points LLM_CALL_LOG at.
"""

from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

from job_tracker.cli import spend_report as cli
from job_tracker.pipeline.models import JobLead
from job_tracker.pipeline.store import connect, set_llm_cache, upsert_lead


@pytest.fixture
def db(tmp_path, monkeypatch):
    monkeypatch.setattr(cli, "DEFAULT_DB_PATH", tmp_path / "default-must-not-be-used.db")
    return tmp_path / "leads.db"


@pytest.fixture
def call_log(tmp_path) -> Path:
    path = Path(os.environ["LLM_CALL_LOG"])
    assert tmp_path in path.parents
    return path


def _lead(conn, company: str, *, status: str = "new", verdict: str = "review", llm_verdict=None, cost=None) -> None:
    lead = JobLead(
        company=company,
        title="Data Engineer",
        source_message_id=f"m-{company}",
        source_label="recruiter_job",
        jd_text="python aws",
        verdict=verdict,
        status=status,
    )
    upsert_lead(conn, lead)
    conn.execute(
        "UPDATE job_leads SET llm_verdict = ?, llm_eval_cost_usd = ? WHERE normalized_key = ?",
        (llm_verdict, cost, lead.normalized_key),
    )
    conn.commit()


def _seed(db) -> None:
    conn = connect(db)
    _lead(conn, "Acme", status="package_generated", llm_verdict="pursue", cost=0.06)
    # No LLM verdict yet: the keyword verdict counts.
    _lead(conn, "Globex", verdict="pursue")
    # The LLM said pass, so the keyword "pursue" no longer counts.
    _lead(conn, "Initech", status="rejected", verdict="pursue", llm_verdict="pass", cost=0.02)
    # Deleted leads are left out of every total.
    _lead(conn, "Umbrella", status="deleted", llm_verdict="pursue", cost=5.0)
    set_llm_cache(conn, "m-cached", "fake-model", [])
    conn.close()


def _write_log(path: Path) -> None:
    lines = [
        json.dumps({"ts": "2026-08-30T10:00:00+00:00", "source": "job-tracker", "cost_usd": 0.25}),
        json.dumps({"ts": "2026-09-02T10:00:00+00:00", "source": "job-tracker", "cost_usd": 0.5}),
        json.dumps({"ts": "2026-09-03T10:00:00+00:00", "source": "job-tracker", "cost_usd": 0.25}),
        json.dumps({"ts": "2026-09-04T10:00:00+00:00", "source": "comms-migration", "cost_usd": None}),
        "not json at all",
        json.dumps({"source": "job-tracker", "cost_usd": 9.0}),
        json.dumps({"ts": "2026-09-05T10:00:00+00:00", "cost_usd": 0.1}),
    ]
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")


def test_build_spend_summary_counts_and_cost_per_pursue(db):
    _seed(db)
    conn = connect(db)
    summary = cli.build_spend_summary(conn)
    conn.close()

    assert summary == {
        "totalEvalCostUsd": 0.08,
        "pursueLeads": 2,
        "packagesGenerated": 1,
        "rejectedLeads": 1,
        "llmExtractionCacheRows": 1,
        "costPerPursueUsd": 0.04,
    }


def test_monthly_call_spend_groups_by_month_and_source(call_log):
    _write_log(call_log)

    assert cli.monthly_call_spend() == {
        "2026-08": {"job-tracker": {"calls": 1, "costUsd": 0.25}},
        "2026-09": {
            "job-tracker": {"calls": 2, "costUsd": 0.75},
            "comms-migration": {"calls": 1, "costUsd": 0.0},
            "?": {"calls": 1, "costUsd": 0.1},
        },
    }
    assert list(cli.monthly_call_spend()) == ["2026-08", "2026-09"]


def test_monthly_call_spend_reads_a_given_path_and_tolerates_a_missing_one(tmp_path, call_log):
    other = tmp_path / "other.jsonl"
    other.write_text(json.dumps({"ts": "2026-07-01T00:00:00+00:00", "source": "x", "cost_usd": 1}) + "\n")

    assert cli.monthly_call_spend(other) == {"2026-07": {"x": {"calls": 1, "costUsd": 1.0}}}
    assert cli.monthly_call_spend(tmp_path / "missing.jsonl") == {}
    assert not call_log.exists()
    assert cli.monthly_call_spend() == {}


def test_text_report_shows_the_summary_and_each_month(db, call_log, capsys):
    _seed(db)
    _write_log(call_log)

    assert cli.main(["--db", str(db)]) == 0

    out = capsys.readouterr().out
    assert "=== Spend summary (Phase 4) ===" in out
    assert "  Total LLM eval cost (stored):  $0.0800" in out
    assert "  Pursue leads:                  2" in out
    assert "  Cost / pursue (approx):        $0.0400" in out
    assert "  Packages generated:            1" in out
    assert "  Rejected leads:                1" in out
    assert "  LLM extraction cache rows:     1 (short-circuit hits)" in out
    assert f"=== API spend by month (all calls, {call_log}) ===" in out
    assert "  2026-08: $0.25  (job-tracker 1 calls $0.25)" in out
    assert "  2026-09: $0.85  (? 1 calls $0.10, comms-migration 1 calls $0.00, job-tracker 2 calls $0.75)" in out
    assert "(no calls logged yet)" not in out
    assert out.rstrip().endswith(f"Billed totals: {cli.BILLING_URL}")


def test_text_report_with_an_empty_database_and_no_log(db, call_log, capsys):
    assert cli.main(["--db", str(db)]) == 0

    out = capsys.readouterr().out
    assert "  Total LLM eval cost (stored):  $0.0000" in out
    assert "  Pursue leads:                  0" in out
    assert "  Cost / pursue (approx):        $0.0000" in out
    assert "  (no calls logged yet)" in out
    assert f"  Billed totals: {cli.BILLING_URL}" in out
    assert not call_log.exists()


def test_json_report_is_the_summary_plus_monthly_spend(db, call_log, capsys):
    _seed(db)
    _write_log(call_log)

    assert cli.main(["--db", str(db), "--json"]) == 0

    payload = json.loads(capsys.readouterr().out)
    assert payload["totalEvalCostUsd"] == 0.08
    assert payload["pursueLeads"] == 2
    assert payload["costPerPursueUsd"] == 0.04
    assert payload["monthlyCallSpend"]["2026-08"] == {"job-tracker": {"calls": 1, "costUsd": 0.25}}
    assert payload["monthlyCallSpend"]["2026-09"]["job-tracker"] == {"calls": 2, "costUsd": 0.75}
