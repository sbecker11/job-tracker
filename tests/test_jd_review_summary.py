"""CARD-22: the JD-review summary above Manage lead's "Take action"."""

from __future__ import annotations

import json
from pathlib import Path

from job_tracker.pipeline.jd_review_summary import attach_jd_review, jd_review_summary
from job_tracker.pipeline.models import JobLead, normalize_key
from job_tracker.pipeline.store import connect, upsert_lead

KEY = normalize_key("Acme", "Data Engineer")
LONG_JD = "Build Python and dbt pipelines for healthcare data. " * 12


def _lead(conn, *, jd_text: str = LONG_JD, match_pct: float = 75.94, verdict: str = "pursue") -> None:
    upsert_lead(
        conn,
        JobLead(company="Acme", title="Data Engineer", source_message_id="s", source_label="manual",
                jd_text=jd_text, match_pct=match_pct, verdict=verdict),
    )


def _review(conn, **cols) -> None:
    sets = ", ".join(f"{c} = ?" for c in cols)
    conn.execute(f"UPDATE job_leads SET {sets} WHERE normalized_key = ?", (*cols.values(), KEY))
    conn.commit()


def test_unknown_or_blank_lead_has_no_summary(tmp_path: Path):
    conn = connect(tmp_path / "leads.db")
    assert jd_review_summary(conn, "") is None
    assert jd_review_summary(conn, "nobody::nothing") is None
    item = {"normalizedKey": "nobody::nothing"}
    attach_jd_review(item, conn)
    assert "jdReview" not in item
    conn.close()


def test_thin_jd_without_a_review_says_none(tmp_path: Path):
    conn = connect(tmp_path / "leads.db")
    _lead(conn, jd_text="Recruiter note only", match_pct=0.0, verdict="pass")
    assert jd_review_summary(conn, KEY) == {"source": "none"}
    conn.close()


def test_rule_based_score_is_used_until_the_full_review_runs(tmp_path: Path):
    conn = connect(tmp_path / "leads.db")
    _lead(conn)
    assert jd_review_summary(conn, KEY) == {"source": "rules", "verdict": "pursue", "matchPct": 75.9}
    conn.close()


def test_full_review_lists_concerns_fail_first_and_gaps(tmp_path: Path):
    conn = connect(tmp_path / "leads.db")
    _lead(conn)
    _review(
        conn,
        llm_verdict="Pursue",
        llm_match_pct=86.0,
        llm_job_summary="Healthcare   billing company hiring a senior\nPython and dbt engineer.",
        llm_evaluated_at="2026-12-22T19:00:00+00:00",
        llm_dealbreaker_notes=json.dumps([
            {"check": "Banned stack", "status": "clean", "notes": "none"},
            {"check": "Compensation floor", "status": "warning", "notes": "no range"},
            {"check": "Onsite in Salt Lake City", "status": "fail", "notes": "onsite"},
            {"check": "", "status": "warning", "notes": "nameless rows are dropped"},
            "not a row",
        ]),
        llm_skills_alignment=json.dumps([
            {"requirement": "Python pipelines (required)", "strength": "strong"},
            {"requirement": "FHIR and related healthcare data standards (preferred)", "strength": "gap"},
            {"requirement": "3+ years BigQuery / GCP", "strength": "minor_gap"},
        ]),
    )
    item = {"normalizedKey": KEY}
    attach_jd_review(item, conn)
    assert item["jdReview"] == {
        "source": "llm",
        "verdict": "pursue",
        "matchPct": 86.0,
        "ruleMatchPct": 75.9,
        "summary": "Healthcare billing company hiring a senior Python and dbt engineer.",
        "concerns": [
            {"check": "Onsite in Salt Lake City", "status": "fail"},
            {"check": "Compensation floor", "status": "warning"},
        ],
        "gaps": ["FHIR and related healthcare data standards", "3+ years BigQuery / GCP"],
        "moreGaps": 0,
        "reviewedAt": "2026-12-22T19:00:00+00:00",
    }
    conn.close()


def test_long_lists_and_text_are_cut_and_old_plain_text_rows_are_tolerated(tmp_path: Path):
    conn = connect(tmp_path / "leads.db")
    _lead(conn)
    _review(
        conn,
        llm_verdict="review",
        llm_match_pct=None,
        llm_job_summary="word " * 200,
        llm_dealbreaker_notes="Looks fine overall",  # rows stored before the JSON format
        llm_skills_alignment=json.dumps(
            [{"requirement": f"Skill number {i} " + "x" * 120, "strength": "gap"} for i in range(6)]
        ),
    )
    got = jd_review_summary(conn, KEY)
    assert got["concerns"] == []
    assert got["matchPct"] == 0.0
    assert len(got["summary"]) <= 280 and got["summary"].endswith("…")
    assert len(got["gaps"]) == 4 and got["moreGaps"] == 2
    assert all(len(g) <= 90 and g.endswith("…") for g in got["gaps"])
    _review(conn, llm_skills_alignment=json.dumps({"not": "a list"}), llm_dealbreaker_notes=None)
    assert jd_review_summary(conn, KEY)["gaps"] == []
    conn.close()
