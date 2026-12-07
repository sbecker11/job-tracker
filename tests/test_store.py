"""Tests for the SQLite-backed lead store, including schema migration."""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path

import pytest

from job_tracker.pipeline.models import (
    JobContact,
    JobConversation,
    JobDocument,
    JobLead,
    JobMeeting,
    JobOffer,
)
from job_tracker.pipeline.store import (
    _SCHEMA,
    add_job_contact,
    add_job_conversation,
    add_job_document,
    add_job_meeting,
    add_job_offer,
    advance_status,
    apply_url_identity,
    canonicalize_company_casing,
    connect,
    find_matching_job,
    find_similar_jobs,
    get_job,
    heal_applied_crm,
    heal_applied_status_lags,
    heal_same_apply_url_twins,
    list_duplicates_of,
    mark_duplicate,
    merge_leads,
    rename_company,
    is_message_processed,
    processed_at,
    latest_conversation_at,
    list_all_contacts,
    list_job_contacts,
    list_job_conversations,
    list_job_documents,
    list_job_meetings,
    list_job_offers,
    find_recent_rejection,
    list_undecided_direct_recruiter_outreach,
    record_message_processed,
    record_rejection,
    set_awaiting_response,
    set_direct_recruiter_outreach,
    update_llm_evaluation,
    upsert_lead,
)


def test_update_llm_evaluation_persists_full_review_data(tmp_path: Path):
    """Regression test for the 2026-07-07 data-loss bug: match_pct,
    dealbreaker_checks, skills_alignment, flags, and framing_guidance must
    all survive into the llm_* columns, not just verdict/rationale."""
    from job_tracker.pipeline.llm_apply import CallMetrics, EvaluationResult

    conn = connect(tmp_path / "leads.db")
    upsert_lead(
        conn,
        JobLead(company="Acme", title="Engineer", source_message_id="m1", source_label="single-jd"),
    )

    evaluation = EvaluationResult(
        verdict="pursue",
        match_pct=92.0,
        job_summary="A greenfield agentic-AI team.",
        dealbreaker_checks=[{"check": "Banned stack", "status": "clean", "notes": "Python only."}],
        skills_alignment=[{"requirement": "Python", "evidence": "10 years.", "strength": "very_strong"}],
        flags=["Seniority mismatch."],
        rationale="Cleanest fit in the pipeline.",
        framing_guidance=["Lead with the healthcare throughline."],
        metrics=CallMetrics(step="evaluate", model="claude-sonnet-5", input_tokens=100, output_tokens=50, cost_usd=0.001),
    )
    key = JobLead(company="Acme", title="Engineer", source_message_id="m1", source_label="single-jd").normalized_key
    update_llm_evaluation(conn, key, evaluation)

    row = conn.execute("SELECT * FROM job_leads WHERE normalized_key = ?", (key,)).fetchone()
    assert row["llm_verdict"] == "pursue"
    assert row["llm_match_pct"] == 92.0
    assert row["llm_job_summary"] == "A greenfield agentic-AI team."
    assert json.loads(row["llm_dealbreaker_notes"]) == [{"check": "Banned stack", "status": "clean", "notes": "Python only."}]
    assert json.loads(row["llm_skills_alignment"]) == [
        {"requirement": "Python", "evidence": "10 years.", "strength": "very_strong"}
    ]
    assert json.loads(row["llm_flags"]) == ["Seniority mismatch."]
    assert row["llm_rationale"] == "Cleanest fit in the pipeline."
    assert json.loads(row["llm_framing_guidance"]) == ["Lead with the healthcare throughline."]
    assert row["llm_eval_cost_usd"] == pytest.approx(0.001)
    conn.close()


def test_canonicalize_company_casing_reuses_existing_casing_exact_fold_only(tmp_path: Path):
    """2026-07-21: prevent the NICE/NiCE-style casing split from recurring
    — a brand-new lead reuses whatever casing is already on file, but only
    when the two strings fold to the exact same normalized_key-company
    prefix (case/punctuation-insensitive). No fuzzy or suffix-stripped
    matching here — that's out of scope for automatic action."""
    conn = connect(tmp_path / "leads.db")
    upsert_lead(
        conn,
        JobLead(company="NICE", title="Architect", source_message_id="m1", source_label="single-jd"),
    )

    # Exact fold match (just a casing difference) -> reuse existing casing.
    assert canonicalize_company_casing(conn, "NiCE") == "NICE"
    assert canonicalize_company_casing(conn, "nice") == "NICE"
    # A brand-new company with nothing on file yet -> passed through as-is.
    assert canonicalize_company_casing(conn, "Acme") == "Acme"
    # Punctuation/suffix differences do NOT fold to the same key -> left
    # alone (belongs to find_duplicate_companies.py + merge_leads.py instead).
    assert canonicalize_company_casing(conn, "NICE, Inc.") == "NICE, Inc."

    is_new = upsert_lead(
        conn,
        JobLead(company="NiCE", title="Principal Engineer", source_message_id="m2", source_label="single-jd"),
    )
    assert is_new is True
    row = conn.execute(
        "SELECT company FROM job_leads WHERE normalized_key = ?",
        (JobLead(company="NiCE", title="Principal Engineer", source_message_id="m2", source_label="single-jd").normalized_key,),
    ).fetchone()
    assert row["company"] == "NICE"
    conn.close()


def test_canonicalize_ignores_company_that_does_not_fold_to_key_prefix(tmp_path: Path):
    """2026-08-04: legacy row with company display spelling ≠ key prefix must
    not rewrite an incoming company onto a different fold (Diverselynx HALT)."""
    conn = connect(tmp_path / "leads.db")
    # Inconsistent legacy row: key prefix "diverselynx", company "Diverse Lynx".
    conn.execute(
        """
        INSERT INTO job_leads (normalized_key, company, title, status, first_seen, last_seen)
        VALUES ('diverselynx::other role', 'Diverse Lynx', 'Other Role', 'skipped', ?, ?)
        """,
        ("2026-07-01T00:00:00+00:00", "2026-07-01T00:00:00+00:00"),
    )
    conn.commit()

    assert canonicalize_company_casing(conn, "Diverselynx") == "Diverselynx"

    # Sibling lead under the spaced spelling — still a separate key family.
    upsert_lead(
        conn,
        JobLead(company="Diverse Lynx", title="ML Engineer", source_message_id="m1", source_label="single-jd"),
    )
    # Re-ingest the no-space spelling for the same title: must not UNIQUE-crash
    # by rewriting company → "Diverse Lynx" after the existence check.
    is_new = upsert_lead(
        conn,
        JobLead(company="Diverselynx", title="ML Engineer", source_message_id="m2", source_label="single-jd"),
    )
    assert is_new is True
    keys = {
        r["normalized_key"]
        for r in conn.execute(
            "SELECT normalized_key FROM job_leads WHERE title = 'ML Engineer'"
        )
    }
    assert keys == {"diverse lynx::ml engineer", "diverselynx::ml engineer"}
    conn.close()


def test_jd_text_persists_on_insert(tmp_path: Path):
    conn = connect(tmp_path / "leads.db")
    upsert_lead(
        conn,
        JobLead(
            company="Acme",
            title="Engineer",
            source_message_id="m1",
            source_label="single-jd",
            jd_resolved=True,
            jd_source="ats_api",
            jd_text="Full JD body text here.",
        ),
    )
    row = conn.execute("SELECT jd_text, jd_source FROM job_leads WHERE company='Acme'").fetchone()
    assert row["jd_text"] == "Full JD body text here."
    assert row["jd_source"] == "ats_api"
    conn.close()


def test_direct_recruiter_outreach_persists_true_on_insert(tmp_path: Path):
    conn = connect(tmp_path / "leads.db")
    upsert_lead(
        conn,
        JobLead(
            company="WaferWire",
            title="Data Engineer",
            source_message_id="m1",
            source_label="linkedin_message",
            direct_recruiter_outreach=True,
        ),
    )
    row = conn.execute("SELECT direct_recruiter_outreach FROM job_leads WHERE company='WaferWire'").fetchone()
    assert row["direct_recruiter_outreach"] == 1
    conn.close()


def test_direct_recruiter_outreach_defaults_undecided_null(tmp_path: Path):
    """2026-07-21 redesign: nothing sets this automatically anymore — every
    freshly-inserted lead must default to NULL ("not yet reviewed"), not
    False, so review_direct_recruiter_outreach.py's queue can tell "never
    asked" apart from "asked, human said no"."""
    conn = connect(tmp_path / "leads.db")
    upsert_lead(
        conn,
        JobLead(company="Acme", title="Engineer", source_message_id="m1", source_label="single-jd"),
    )
    row = conn.execute("SELECT direct_recruiter_outreach FROM job_leads WHERE company='Acme'").fetchone()
    assert row["direct_recruiter_outreach"] is None
    conn.close()


def test_direct_recruiter_outreach_is_never_touched_on_update(tmp_path: Path):
    """The whole point of the 2026-07-21 redesign: this flag is exclusively
    human-decided (via review_direct_recruiter_outreach.py's
    set_direct_recruiter_outreach()), so a re-upsert of the same lead (a
    digest re-sending the same posting, a follow-up JD-text merge, etc.)
    must leave whatever value is already stored — decided or still
    undecided — completely alone."""
    conn = connect(tmp_path / "leads.db")
    upsert_lead(
        conn,
        JobLead(company="Acme", title="Engineer", source_message_id="m1", source_label="multi-jd-in-body"),
    )
    key = JobLead(company="Acme", title="Engineer", source_message_id="m1", source_label="multi-jd-in-body").normalized_key
    set_direct_recruiter_outreach(conn, key, True)

    # Re-seen later (e.g. the same digest re-sending it) — a fresh JobLead()
    # always defaults direct_recruiter_outreach=None, which must NOT
    # clobber the human's earlier True.
    upsert_lead(
        conn,
        JobLead(company="Acme", title="Engineer", source_message_id="m2", source_label="multi-jd-in-body"),
    )
    row = conn.execute("SELECT direct_recruiter_outreach FROM job_leads WHERE company='Acme'").fetchone()
    assert row["direct_recruiter_outreach"] == 1
    conn.close()


def test_set_direct_recruiter_outreach_and_list_undecided(tmp_path: Path):
    conn = connect(tmp_path / "leads.db")
    a = JobLead(company="Acme", title="Engineer", source_message_id="m1", source_label="single-jd")
    b = JobLead(company="Beta Co", title="Engineer", source_message_id="m2", source_label="single-jd")
    upsert_lead(conn, a)
    upsert_lead(conn, b)

    undecided = list_undecided_direct_recruiter_outreach(conn)
    assert {r["company"] for r in undecided} == {"Acme", "Beta Co"}

    set_direct_recruiter_outreach(conn, a.normalized_key, True)
    undecided = list_undecided_direct_recruiter_outreach(conn)
    assert {r["company"] for r in undecided} == {"Beta Co"}

    row = conn.execute("SELECT direct_recruiter_outreach FROM job_leads WHERE company='Acme'").fetchone()
    assert row["direct_recruiter_outreach"] == 1
    conn.close()


def test_set_direct_recruiter_outreach_accepts_none_to_reset_to_undecided(tmp_path: Path):
    """2026-07-21: the dashboard's inline tri-state <select> needs a way to
    explicitly move a *decided* lead back to undecided (unlike the
    interactive review CLI, which only ever writes True/False)."""
    conn = connect(tmp_path / "leads.db")
    key = _seed_lead(conn)
    set_direct_recruiter_outreach(conn, key, True)
    assert conn.execute(
        "SELECT direct_recruiter_outreach FROM job_leads WHERE normalized_key = ?", (key,)
    ).fetchone()["direct_recruiter_outreach"] == 1

    set_direct_recruiter_outreach(conn, key, None)

    row = conn.execute("SELECT direct_recruiter_outreach FROM job_leads WHERE normalized_key = ?", (key,)).fetchone()
    assert row["direct_recruiter_outreach"] is None
    undecided = list_undecided_direct_recruiter_outreach(conn)
    assert key in {r["normalized_key"] for r in undecided}
    conn.close()


def test_jd_text_refreshes_while_status_is_new(tmp_path: Path):
    db_path = tmp_path / "leads.db"
    conn = connect(db_path)
    lead = JobLead(
        company="Acme",
        title="Engineer",
        source_message_id="m1",
        source_label="single-jd",
        jd_resolved=False,
        jd_source="email_body",
        jd_text="First pass — only the email body was available.",
    )
    upsert_lead(conn, lead)

    # Re-seen later, this time the ATS resolved successfully with the real JD.
    better_lead = JobLead(
        company="Acme",
        title="Engineer",
        source_message_id="m2",
        source_label="single-jd",
        jd_resolved=True,
        jd_source="ats_api",
        jd_text="Second pass — full ATS-resolved JD text.",
    )
    is_new = upsert_lead(conn, better_lead)
    assert is_new is False

    row = conn.execute("SELECT jd_text, jd_source, jd_resolved FROM job_leads WHERE company='Acme'").fetchone()
    assert row["jd_text"] == "Second pass — full ATS-resolved JD text."
    assert row["jd_source"] == "ats_api"
    assert row["jd_resolved"] == 1
    conn.close()


def test_jd_text_preserved_once_status_is_no_longer_new(tmp_path: Path):
    db_path = tmp_path / "leads.db"
    conn = connect(db_path)
    upsert_lead(
        conn,
        JobLead(
            company="Acme",
            title="Engineer",
            source_message_id="m1",
            source_label="single-jd",
            jd_text="Original JD text the user already reviewed.",
        ),
    )
    conn.execute("UPDATE job_leads SET status = 'pursued' WHERE company = 'Acme'")
    conn.commit()

    # A later re-send of the same digest must not silently overwrite the JD
    # text (or anything else) once a human has started acting on the lead.
    upsert_lead(
        conn,
        JobLead(
            company="Acme",
            title="Engineer",
            source_message_id="m2",
            source_label="single-jd",
            jd_text="A different digest re-send's JD text.",
        ),
    )
    row = conn.execute("SELECT jd_text, status FROM job_leads WHERE company='Acme'").fetchone()
    assert row["jd_text"] == "Original JD text the user already reviewed."
    assert row["status"] == "pursued"
    conn.close()


def test_advance_status_stamps_matching_date_column(tmp_path: Path):
    conn = connect(tmp_path / "leads.db")
    lead = JobLead(company="Acme", title="Engineer", source_message_id="m1", source_label="single-jd")
    upsert_lead(conn, lead)

    advance_status(conn, lead.normalized_key, "pursued", when="2026-07-01T00:00:00+00:00")
    row = conn.execute(
        "SELECT status, pursued_at, package_generated_at FROM job_leads WHERE normalized_key = ?",
        (lead.normalized_key,),
    ).fetchone()
    assert row["status"] == "pursued"
    assert row["pursued_at"] == "2026-07-01T00:00:00+00:00"
    assert row["package_generated_at"] is None
    conn.close()


def test_advance_status_never_overwrites_an_already_stamped_stage(tmp_path: Path):
    conn = connect(tmp_path / "leads.db")
    lead = JobLead(company="Acme", title="Engineer", source_message_id="m1", source_label="single-jd")
    upsert_lead(conn, lead)

    advance_status(conn, lead.normalized_key, "applied", when="2026-07-01T00:00:00+00:00")
    advance_status(conn, lead.normalized_key, "applied", when="2026-07-15T00:00:00+00:00")
    row = conn.execute(
        "SELECT applied_at FROM job_leads WHERE normalized_key = ?", (lead.normalized_key,)
    ).fetchone()
    assert row["applied_at"] == "2026-07-01T00:00:00+00:00"
    conn.close()


def test_advance_status_rejects_unknown_stage(tmp_path: Path):
    conn = connect(tmp_path / "leads.db")
    lead = JobLead(company="Acme", title="Engineer", source_message_id="m1", source_label="single-jd")
    upsert_lead(conn, lead)
    with pytest.raises(ValueError):
        advance_status(conn, lead.normalized_key, "not-a-real-stage")
    conn.close()


def test_advance_status_does_not_regress_applied_to_package_generated(tmp_path: Path):
    """2026-08-04: triage re-scoring an ATS thank-you must not bounce applied → package_generated."""
    conn = connect(tmp_path / "leads.db")
    lead = JobLead(company="Acme", title="Engineer", source_message_id="m1", source_label="single-jd")
    upsert_lead(conn, lead)
    advance_status(conn, lead.normalized_key, "applied", when="2026-08-01T00:00:00+00:00")
    changed = advance_status(conn, lead.normalized_key, "package_generated")
    assert changed is False
    row = conn.execute(
        "SELECT status, applied_at, package_generated_at FROM job_leads WHERE normalized_key = ?",
        (lead.normalized_key,),
    ).fetchone()
    assert row["status"] == "applied"
    assert row["applied_at"] == "2026-08-01T00:00:00+00:00"
    assert row["package_generated_at"] is None
    # Human CLI can still force a regression when deliberate.
    assert advance_status(conn, lead.normalized_key, "package_generated", force=True) is True
    assert (
        conn.execute("SELECT status FROM job_leads WHERE normalized_key = ?", (lead.normalized_key,)).fetchone()[
            "status"
        ]
        == "package_generated"
    )
    conn.close()


def test_mark_duplicate_skips_and_links_to_survivor(tmp_path: Path):
    conn = connect(tmp_path / "leads.db")
    survivor = JobLead(company="Full Time", title="Data Engineer", source_message_id="m1", source_label="single-jd")
    dup = JobLead(company="VDARTInc", title="Data Engineer", source_message_id="m2", source_label="single-jd")
    upsert_lead(conn, survivor)
    upsert_lead(conn, dup)

    ok = mark_duplicate(conn, dup.normalized_key, duplicate_of_key=survivor.normalized_key, when="2026-08-17T00:00:00+00:00")
    assert ok is True

    row = conn.execute(
        "SELECT status, skipped_at, duplicate_of_key FROM job_leads WHERE normalized_key = ?", (dup.normalized_key,)
    ).fetchone()
    assert row["status"] == "skipped"
    assert row["skipped_at"] == "2026-08-17T00:00:00+00:00"
    assert row["duplicate_of_key"] == survivor.normalized_key

    # The survivor itself is untouched.
    survivor_row = conn.execute(
        "SELECT status, duplicate_of_key FROM job_leads WHERE normalized_key = ?", (survivor.normalized_key,)
    ).fetchone()
    assert survivor_row["status"] == "new"
    assert survivor_row["duplicate_of_key"] is None
    conn.close()


def test_mark_duplicate_rejects_self_reference(tmp_path: Path):
    conn = connect(tmp_path / "leads.db")
    lead = JobLead(company="Acme", title="Engineer", source_message_id="m1", source_label="single-jd")
    upsert_lead(conn, lead)
    with pytest.raises(ValueError):
        mark_duplicate(conn, lead.normalized_key, duplicate_of_key=lead.normalized_key)
    conn.close()


def test_mark_duplicate_rejects_unknown_survivor(tmp_path: Path):
    conn = connect(tmp_path / "leads.db")
    lead = JobLead(company="Acme", title="Engineer", source_message_id="m1", source_label="single-jd")
    upsert_lead(conn, lead)
    with pytest.raises(ValueError):
        mark_duplicate(conn, lead.normalized_key, duplicate_of_key="nonexistent::key")
    conn.close()


def test_list_duplicates_of_returns_only_linked_leads_most_recent_first(tmp_path: Path):
    conn = connect(tmp_path / "leads.db")
    survivor = JobLead(company="NeoTek", title="AWS AI Engineer", source_message_id="m1", source_label="single-jd")
    dup_a = JobLead(company="Department of Medicaid", title="AWS AI Engineer", source_message_id="m2", source_label="single-jd")
    dup_b = JobLead(company="Unrelated Co", title="Other Role", source_message_id="m3", source_label="single-jd")
    other_skip = JobLead(company="Some Other Co", title="Unrelated", source_message_id="m4", source_label="single-jd")
    for lead in (survivor, dup_a, dup_b, other_skip):
        upsert_lead(conn, lead)

    mark_duplicate(conn, dup_a.normalized_key, duplicate_of_key=survivor.normalized_key, when="2026-08-17T00:00:00+00:00")
    mark_duplicate(conn, dup_b.normalized_key, duplicate_of_key=survivor.normalized_key, when="2026-08-18T00:00:00+00:00")
    # Skipped for an unrelated reason — must not show up as a duplicate.
    advance_status(conn, other_skip.normalized_key, "skipped")

    dupes = list_duplicates_of(conn, survivor.normalized_key)
    assert [d["normalized_key"] for d in dupes] == [dup_b.normalized_key, dup_a.normalized_key]
    assert list_duplicates_of(conn, other_skip.normalized_key) == []
    conn.close()


def test_apply_url_identity_normalizes_gh_jid_and_trailing_dot():
    a = apply_url_identity("https://boards.greenhouse.io/acme/jobs/123?gh_jid=123")
    b = apply_url_identity("https://boards.greenhouse.io/acme/jobs/999?gh_jid=123&foo=1")
    c = apply_url_identity("https://jobs.ashbyhq.com/acme/uuid-here.")
    d = apply_url_identity("https://jobs.ashbyhq.com/acme/uuid-here")
    assert a == b == "boards.greenhouse.io|gh_jid=123"
    assert c == d
    assert apply_url_identity("") == ""
    assert apply_url_identity(None) == ""


def test_heal_applied_status_lags_promotes_package_generated(tmp_path: Path):
    conn = connect(tmp_path / "leads.db")
    lead = JobLead(company="Acme", title="Engineer", source_message_id="m1", source_label="single-jd")
    upsert_lead(conn, lead)
    advance_status(conn, lead.normalized_key, "package_generated", when="2026-07-01T00:00:00+00:00")
    # Simulate the lag: applied_at stamped without status advancing.
    conn.execute(
        "UPDATE job_leads SET applied_at = ? WHERE normalized_key = ?",
        ("2026-07-30T00:00:00+00:00", lead.normalized_key),
    )
    conn.commit()
    actions = heal_applied_status_lags(conn)
    assert len(actions) == 1
    row = conn.execute(
        "SELECT status, applied_at FROM job_leads WHERE normalized_key = ?", (lead.normalized_key,)
    ).fetchone()
    assert row["status"] == "applied"
    assert row["applied_at"] == "2026-07-30T00:00:00+00:00"
    assert heal_applied_status_lags(conn) == []
    conn.close()


def test_heal_same_apply_url_twins_marks_sibling_applied(tmp_path: Path):
    conn = connect(tmp_path / "leads.db")
    url = "https://job-boards.greenhouse.io/acme/jobs/8519753002?gh_jid=8519753002"
    a = JobLead(
        company="Acme",
        title="Senior Software Engineer",
        source_message_id="m1",
        source_label="single-jd",
        apply_url=url,
    )
    b = JobLead(
        company="Acme",
        title="Senior Software Engineer II",
        source_message_id="m2",
        source_label="single-jd",
        apply_url=url,
    )
    upsert_lead(conn, a)
    upsert_lead(conn, b)
    advance_status(conn, a.normalized_key, "applied", when="2026-08-02T00:00:00+00:00")
    advance_status(conn, b.normalized_key, "package_generated", when="2026-07-31T00:00:00+00:00")
    actions = heal_same_apply_url_twins(conn)
    assert len(actions) == 1
    assert actions[0]["normalized_key"] == b.normalized_key
    row = conn.execute(
        "SELECT status, applied_at FROM job_leads WHERE normalized_key = ?", (b.normalized_key,)
    ).fetchone()
    assert row["status"] == "applied"
    assert row["applied_at"] == "2026-08-02T00:00:00+00:00"
    assert heal_applied_crm(conn) == []
    conn.close()


def test_record_rejection_stamps_status_and_audit_columns(tmp_path: Path):
    conn = connect(tmp_path / "leads.db")
    lead = JobLead(company="Acme", title="Software Engineer", source_message_id="m1", source_label="single-jd")
    upsert_lead(conn, lead)

    record_rejection(
        conn,
        lead.normalized_key,
        source="gmail:recruiting_funnel",
        email_text="Unfortunately, we have decided to move forward with other candidates.",
        message_id="msg-rejection-1",
        when="2026-07-01T00:00:00+00:00",
    )
    row = conn.execute(
        "SELECT status, rejected_at, rejection_source, rejection_email_text, rejection_message_id "
        "FROM job_leads WHERE normalized_key = ?",
        (lead.normalized_key,),
    ).fetchone()
    assert row["status"] == "rejected"
    assert row["rejected_at"] == "2026-07-01T00:00:00+00:00"
    assert row["rejection_source"] == "gmail:recruiting_funnel"
    assert "move forward with other candidates" in row["rejection_email_text"]
    assert row["rejection_message_id"] == "msg-rejection-1"
    conn.close()


def test_find_recent_rejection_exact_match_within_window(tmp_path: Path):
    conn = connect(tmp_path / "leads.db")
    lead = JobLead(company="Acme", title="Software Engineer", source_message_id="m1", source_label="single-jd")
    upsert_lead(conn, lead)
    record_rejection(conn, lead.normalized_key, when="2026-07-01T00:00:00+00:00")

    match = find_recent_rejection(
        conn, "Acme", "Software Engineer", within_days=90, now="2026-07-10T00:00:00+00:00"
    )
    assert match is not None
    assert match["normalized_key"] == lead.normalized_key
    conn.close()


def test_find_recent_rejection_fuzzy_title_variant_still_matches(tmp_path: Path):
    """A re-posting with a slightly reworded title (e.g. a trailing
    location/level suffix) should still count as the same role."""
    conn = connect(tmp_path / "leads.db")
    lead = JobLead(company="Acme Corp", title="Senior Software Engineer", source_message_id="m1", source_label="single-jd")
    upsert_lead(conn, lead)
    record_rejection(conn, lead.normalized_key, when="2026-07-01T00:00:00+00:00")

    match = find_recent_rejection(
        conn, "Acme Corp", "Senior Software Engineer ", within_days=90, now="2026-07-10T00:00:00+00:00"
    )
    assert match is not None
    assert match["normalized_key"] == lead.normalized_key
    conn.close()


def test_find_recent_rejection_returns_none_outside_cooldown_window(tmp_path: Path):
    conn = connect(tmp_path / "leads.db")
    lead = JobLead(company="Acme", title="Software Engineer", source_message_id="m1", source_label="single-jd")
    upsert_lead(conn, lead)
    record_rejection(conn, lead.normalized_key, when="2026-01-01T00:00:00+00:00")

    match = find_recent_rejection(
        conn, "Acme", "Software Engineer", within_days=90, now="2026-07-10T00:00:00+00:00"
    )
    assert match is None
    conn.close()


def test_find_recent_rejection_returns_none_for_unrelated_role(tmp_path: Path):
    conn = connect(tmp_path / "leads.db")
    lead = JobLead(company="Acme", title="Software Engineer", source_message_id="m1", source_label="single-jd")
    upsert_lead(conn, lead)
    record_rejection(conn, lead.normalized_key, when="2026-07-01T00:00:00+00:00")

    # Different company entirely, and a different title at the same company —
    # neither should be disqualified by Acme's unrelated rejection.
    assert find_recent_rejection(conn, "Widgetco", "Software Engineer", now="2026-07-10T00:00:00+00:00") is None
    assert find_recent_rejection(conn, "Acme", "Data Engineer", now="2026-07-10T00:00:00+00:00") is None
    conn.close()


def test_find_recent_rejection_ignores_leads_that_arent_rejected(tmp_path: Path):
    conn = connect(tmp_path / "leads.db")
    lead = JobLead(company="Acme", title="Software Engineer", source_message_id="m1", source_label="single-jd")
    upsert_lead(conn, lead)
    advance_status(conn, lead.normalized_key, "skipped", when="2026-07-01T00:00:00+00:00")

    assert find_recent_rejection(conn, "Acme", "Software Engineer", now="2026-07-10T00:00:00+00:00") is None
    conn.close()


def test_processed_messages_round_trip(tmp_path: Path):
    conn = connect(tmp_path / "leads.db")
    assert is_message_processed(conn, "msg-1") is False

    record_message_processed(
        conn,
        "msg-1",
        outcome="PURSUE",
        subject="Software Engineer @ Acme",
        from_address="noreply@greenhouse.io",
        lead_keys=["acme::software engineer"],
        label_applied="JobTracker/PURSUE",
        archived=True,
    )
    assert is_message_processed(conn, "msg-1") is True
    row = conn.execute("SELECT outcome, archived FROM processed_messages WHERE message_id = 'msg-1'").fetchone()
    assert row["outcome"] == "PURSUE"
    assert row["archived"] == 1
    conn.close()


def test_processed_at_returns_none_for_unknown_message(tmp_path: Path):
    conn = connect(tmp_path / "leads.db")
    assert processed_at(conn, "never-seen") is None
    conn.close()


def test_processed_at_returns_stored_timestamp_for_resuming_a_forced_batch(tmp_path: Path):
    """Backs `--force-since` in triage_recruiter_inbox.py: resuming an
    interrupted --force batch needs to tell "already redone this session"
    apart from "stale row from before the batch started" by timestamp."""
    conn = connect(tmp_path / "leads.db")
    record_message_processed(
        conn,
        "msg-1",
        outcome="NEEDS_REVIEW",
        subject="Some digest",
        from_address="jobs@example.com",
        lead_keys=[],
        label_applied="JobTracker/NEEDS_REVIEW",
        archived=True,
    )
    ts = processed_at(conn, "msg-1")
    assert ts is not None
    assert ts >= "2020-01-01T00:00:00+00:00"  # sane ISO8601 UTC shape, not empty/garbage
    conn.close()


def test_connect_migrates_a_pre_existing_db_missing_jd_text_column(tmp_path: Path):
    """Regression: upgrading job-tracker must not require deleting var/leads.db."""
    db_path = tmp_path / "old_leads.db"

    # Simulate a database created before the jd_text column existed.
    legacy_schema = _SCHEMA.replace("    jd_text TEXT,\n", "")
    assert "jd_text" not in legacy_schema
    raw_conn = sqlite3.connect(str(db_path))
    raw_conn.executescript(legacy_schema)
    raw_conn.execute(
        """
        INSERT INTO job_leads (normalized_key, company, title, status, first_seen, last_seen)
        VALUES ('acme::engineer', 'Acme', 'Engineer', 'new', '2026-01-01T00:00:00', '2026-01-01T00:00:00')
        """
    )
    raw_conn.commit()
    raw_conn.close()

    conn = connect(db_path)  # should migrate in place, not raise
    row = conn.execute("SELECT jd_text FROM job_leads WHERE company='Acme'").fetchone()
    assert row["jd_text"] is None
    conn.close()


def test_connect_migrates_legacy_approved_passed_columns_and_status_values(tmp_path: Path):
    """Regression for the 2026-07-07 approved/passed -> pursued/skipped rename
    (to match gmail_writer.PURSUE_LABEL/SKIP_LABEL): a pre-existing DB with the
    old approved_at/passed_at columns and 'approved'/'passed' status values
    must come up under connect() with the data intact under the new names,
    not silently orphaned or dropped."""
    db_path = tmp_path / "old_leads.db"

    legacy_schema = _SCHEMA.replace(
        "    status TEXT DEFAULT 'new',\n",
        "    status TEXT DEFAULT 'new',\n    approved_at TEXT,\n    passed_at TEXT,\n",
    )
    raw_conn = sqlite3.connect(str(db_path))
    raw_conn.executescript(legacy_schema)
    raw_conn.execute(
        """
        INSERT INTO job_leads (normalized_key, company, title, status, approved_at, first_seen, last_seen)
        VALUES ('acme::engineer', 'Acme', 'Engineer', 'approved', '2026-07-01T00:00:00+00:00',
                '2026-01-01T00:00:00', '2026-01-01T00:00:00')
        """
    )
    raw_conn.execute(
        """
        INSERT INTO job_leads (normalized_key, company, title, status, passed_at, first_seen, last_seen)
        VALUES ('globex::engineer', 'Globex', 'Engineer', 'passed', '2026-07-02T00:00:00+00:00',
                '2026-01-01T00:00:00', '2026-01-01T00:00:00')
        """
    )
    raw_conn.commit()
    raw_conn.close()

    conn = connect(db_path)  # should migrate in place, not raise
    existing = {row["name"] for row in conn.execute("PRAGMA table_info(job_leads)")}
    assert "approved_at" not in existing
    assert "passed_at" not in existing

    pursued_row = conn.execute("SELECT status, pursued_at FROM job_leads WHERE company='Acme'").fetchone()
    assert pursued_row["status"] == "pursued"
    assert pursued_row["pursued_at"] == "2026-07-01T00:00:00+00:00"

    skipped_row = conn.execute("SELECT status, skipped_at FROM job_leads WHERE company='Globex'").fetchone()
    assert skipped_row["status"] == "skipped"
    assert skipped_row["skipped_at"] == "2026-07-02T00:00:00+00:00"
    conn.close()


# --- Job CRM entities (docs/JOB_CRM_VISION.md) ------------------------------


def _seed_lead(conn, *, company="Acme", title="Software Engineer") -> str:
    lead = JobLead(company=company, title=title, source_message_id="m1", source_label="single-jd")
    upsert_lead(conn, lead)
    return lead.normalized_key


# --- rename_company --------------------------------------------------------


def test_rename_company_relabels_every_matching_row_without_touching_keys(tmp_path: Path):
    conn = connect(tmp_path / "leads.db")
    key1 = _seed_lead(conn, company="Reddit, Inc.", title="ML Engineer")
    key2 = _seed_lead(conn, company="Reddit, Inc.", title="Compute Platform Engineer")
    other_key = _seed_lead(conn, company="Acme", title="Engineer")

    count = rename_company(conn, from_company="Reddit, Inc.", to_company="Reddit")

    assert count == 2
    row1 = conn.execute("SELECT company, normalized_key FROM job_leads WHERE normalized_key = ?", (key1,)).fetchone()
    row2 = conn.execute("SELECT company, normalized_key FROM job_leads WHERE normalized_key = ?", (key2,)).fetchone()
    other = conn.execute("SELECT company FROM job_leads WHERE normalized_key = ?", (other_key,)).fetchone()
    assert row1["company"] == "Reddit"
    assert row2["company"] == "Reddit"
    # normalized_key is untouched — each lead keeps its own identity/history.
    assert row1["normalized_key"] == key1
    assert row2["normalized_key"] == key2
    assert other["company"] == "Acme"
    conn.close()


def test_rename_company_matches_exact_string_only(tmp_path: Path):
    conn = connect(tmp_path / "leads.db")
    _seed_lead(conn, company="Reddit Inc", title="Engineer")  # no comma — not an exact match below

    count = rename_company(conn, from_company="Reddit, Inc.", to_company="Reddit")

    assert count == 0
    conn.close()


def test_rename_company_no_matches_returns_zero(tmp_path: Path):
    conn = connect(tmp_path / "leads.db")
    _seed_lead(conn, company="Acme", title="Engineer")

    count = rename_company(conn, from_company="Nonexistent Co", to_company="Something Else")

    assert count == 0
    conn.close()


# --- merge_leads ---------------------------------------------------------


def test_merge_leads_rekeys_all_crm_children_and_deletes_absorbed_row(tmp_path: Path):
    conn = connect(tmp_path / "leads.db")
    keep_key = _seed_lead(conn, company="Scribd", title="Software Engineer")
    absorb_key = _seed_lead(conn, company="Scribd, Inc.", title="Data Engineer")

    add_job_contact(conn, JobContact(job_key=absorb_key, email="r@agency.com"))
    add_job_conversation(conn, JobConversation(job_key=absorb_key, summary="Applied"))
    add_job_document(conn, JobDocument(job_key=absorb_key, doc_type="resume", path_or_url="/tmp/resume.docx"))
    add_job_meeting(conn, JobMeeting(job_key=absorb_key, kind="phone_screen"))
    add_job_offer(conn, JobOffer(job_key=absorb_key, base_salary=150000))
    conn.execute(
        "INSERT INTO unmatched_messages (message_id, resolved_job_key) VALUES (?, ?)",
        ("msg-1", absorb_key),
    )
    conn.commit()

    counts = merge_leads(conn, keep_key=keep_key, absorb_key=absorb_key)

    assert counts == {
        "contacts": 1,
        "conversations": 1,
        "documents": 1,
        "meetings": 1,
        "offers": 1,
        "unmatched_messages": 1,
        "skills": 0,
        "duplicate_pointers": 0,
        "processed_messages": 0,
        "absorbed_lead": 1,
    }
    assert list_job_contacts(conn, keep_key)[0]["job_key"] == keep_key
    assert list_job_conversations(conn, keep_key)[0]["job_key"] == keep_key
    assert list_job_documents(conn, keep_key)[0]["job_key"] == keep_key
    assert list_job_meetings(conn, keep_key)[0]["job_key"] == keep_key
    assert list_job_offers(conn, keep_key)[0]["job_key"] == keep_key
    resolved = conn.execute(
        "SELECT resolved_job_key FROM unmatched_messages WHERE message_id = ?", ("msg-1",)
    ).fetchone()
    assert resolved["resolved_job_key"] == keep_key
    assert conn.execute("SELECT 1 FROM job_leads WHERE normalized_key = ?", (absorb_key,)).fetchone() is None
    conn.close()


def test_merge_leads_enriches_survivor_without_clobbering_existing_fields(tmp_path: Path):
    conn = connect(tmp_path / "leads.db")
    keep_key = _seed_lead(conn, company="Scribd", title="Software Engineer")
    absorb_key = _seed_lead(conn, company="Scribd, Inc.", title="Data Engineer")
    conn.execute(
        "UPDATE job_leads SET first_seen = ?, last_seen = ?, times_seen = ?, jd_text = ? WHERE normalized_key = ?",
        ("2026-07-01T00:00:00+00:00", "2026-07-01T00:00:00+00:00", 2, "", keep_key),
    )
    conn.execute(
        "UPDATE job_leads SET first_seen = ?, last_seen = ?, times_seen = ?, jd_text = ?, "
        "direct_recruiter_outreach = 1 WHERE normalized_key = ?",
        ("2026-06-15T00:00:00+00:00", "2026-07-10T00:00:00+00:00", 3, "Full JD text here.", absorb_key),
    )
    conn.commit()

    merge_leads(conn, keep_key=keep_key, absorb_key=absorb_key)

    row = conn.execute("SELECT * FROM job_leads WHERE normalized_key = ?", (keep_key,)).fetchone()
    assert row["first_seen"] == "2026-06-15T00:00:00+00:00"  # earliest of the two
    assert row["last_seen"] == "2026-07-10T00:00:00+00:00"  # latest of the two
    assert row["times_seen"] == 5  # summed
    assert row["jd_text"] == "Full JD text here."  # survivor's was empty, so absorbed's wins
    assert row["direct_recruiter_outreach"] == 1  # survivor was undecided, absorbed's decision wins
    conn.close()


def test_merge_leads_rejects_same_key_for_keep_and_absorb(tmp_path: Path):
    conn = connect(tmp_path / "leads.db")
    key = _seed_lead(conn)
    with pytest.raises(ValueError):
        merge_leads(conn, keep_key=key, absorb_key=key)
    conn.close()


def test_merge_leads_rejects_unknown_keys(tmp_path: Path):
    conn = connect(tmp_path / "leads.db")
    key = _seed_lead(conn)
    with pytest.raises(ValueError):
        merge_leads(conn, keep_key=key, absorb_key="nonexistent::key")
    with pytest.raises(ValueError):
        merge_leads(conn, keep_key="nonexistent::key", absorb_key=key)
    conn.close()


def test_add_job_contact_dedupes_on_email_within_a_job(tmp_path: Path):
    conn = connect(tmp_path / "leads.db")
    key = _seed_lead(conn)

    id1 = add_job_contact(conn, JobContact(job_key=key, email="Recruiter@Agency.com", role="recruiter"))
    id2 = add_job_contact(conn, JobContact(job_key=key, email="recruiter@agency.com", role="recruiter"))

    assert id1 == id2
    contacts = list_job_contacts(conn, key)
    assert len(contacts) == 1
    conn.close()


def test_add_job_contact_allows_multiple_distinct_contacts_per_job(tmp_path: Path):
    conn = connect(tmp_path / "leads.db")
    key = _seed_lead(conn)

    add_job_contact(conn, JobContact(job_key=key, email="agency1@example.com"))
    add_job_contact(conn, JobContact(job_key=key, email="agency2@example.com"))

    assert len(list_job_contacts(conn, key)) == 2
    conn.close()


def test_job_conversation_round_trip_and_latest_conversation_at(tmp_path: Path):
    conn = connect(tmp_path / "leads.db")
    key = _seed_lead(conn)
    contact_id = add_job_contact(conn, JobContact(job_key=key, email="r@agency.com"))

    add_job_conversation(
        conn,
        JobConversation(job_key=key, contact_id=contact_id, message_id="m1", occurred_at="2026-01-01T00:00:00+00:00"),
    )
    add_job_conversation(
        conn,
        JobConversation(job_key=key, contact_id=contact_id, message_id="m2", occurred_at="2026-02-01T00:00:00+00:00"),
    )

    conversations = list_job_conversations(conn, key)
    assert len(conversations) == 2
    assert latest_conversation_at(conn, key) == "2026-02-01T00:00:00+00:00"
    conn.close()


def test_job_document_auto_increments_version_per_doc_type(tmp_path: Path):
    conn = connect(tmp_path / "leads.db")
    key = _seed_lead(conn)

    add_job_document(conn, JobDocument(job_key=key, doc_type="resume", path_or_url="/tmp/resume_v1.docx"))
    add_job_document(conn, JobDocument(job_key=key, doc_type="resume", path_or_url="/tmp/resume_v2.docx"))
    add_job_document(conn, JobDocument(job_key=key, doc_type="jd_snapshot", path_or_url="/tmp/jd.txt"))

    docs = {(d["doc_type"], d["version"]): d["path_or_url"] for d in list_job_documents(conn, key)}
    assert docs[("resume", 1)] == "/tmp/resume_v1.docx"
    assert docs[("resume", 2)] == "/tmp/resume_v2.docx"
    assert docs[("jd_snapshot", 1)] == "/tmp/jd.txt"
    conn.close()


def test_job_meeting_round_trip(tmp_path: Path):
    conn = connect(tmp_path / "leads.db")
    key = _seed_lead(conn)
    contact_id = add_job_contact(conn, JobContact(job_key=key, email="r@agency.com"))

    add_job_meeting(
        conn,
        JobMeeting(job_key=key, contact_id=contact_id, kind="phone_screen", status="confirmed", scheduled_at="2026-03-01T15:00:00+00:00"),
    )

    meetings = list_job_meetings(conn, key)
    assert len(meetings) == 1
    assert meetings[0]["kind"] == "phone_screen"
    assert meetings[0]["status"] == "confirmed"
    conn.close()


def test_job_offer_round_trip_and_listing_across_jobs(tmp_path: Path):
    conn = connect(tmp_path / "leads.db")
    key_a = _seed_lead(conn, company="Acme", title="Engineer")
    key_b = _seed_lead(conn, company="Globex", title="Engineer II")

    add_job_offer(conn, JobOffer(job_key=key_a, base_salary=150000, bonus=10000))
    add_job_offer(conn, JobOffer(job_key=key_b, base_salary=160000, bonus=5000))

    assert len(list_job_offers(conn)) == 2
    assert len(list_job_offers(conn, key_a)) == 1
    assert list_job_offers(conn, key_a)[0]["base_salary"] == 150000
    conn.close()


def test_find_matching_job_exact_normalized_key(tmp_path: Path):
    conn = connect(tmp_path / "leads.db")
    _seed_lead(conn, company="Acme Inc.", title="Software Engineer")

    match = find_matching_job(conn, "Acme Inc", "Software Engineer")
    assert match is not None
    assert match.company == "Acme Inc."


def test_find_matching_job_fuzzy_title_variant_clears_auto_merge_threshold(tmp_path: Path):
    conn = connect(tmp_path / "leads.db")
    _seed_lead(conn, company="Acme Corporation", title="Senior Software Engineer")

    # Close enough title phrasing from a second recruiter pitching the same role.
    match = find_matching_job(conn, "Acme Corporation", "Senior Software Engineer II")
    assert match is not None
    conn.close()


def test_find_matching_job_returns_none_for_unrelated_role(tmp_path: Path):
    conn = connect(tmp_path / "leads.db")
    _seed_lead(conn, company="Acme Corporation", title="Senior Software Engineer")

    match = find_matching_job(conn, "Totally Different Co", "Marketing Manager")
    assert match is None
    conn.close()


def test_find_similar_jobs_surfaces_ambiguous_candidates_without_auto_merging(tmp_path: Path):
    conn = connect(tmp_path / "leads.db")
    _seed_lead(conn, company="Acme Corporation", title="Senior Software Engineer")

    # "Sr" vs "Senior" phrasing is close enough to surface as a candidate,
    # but not confident enough to auto-merge without confirmation.
    candidates = find_similar_jobs(conn, "Acme Corporation", "Sr Software Engineer")
    assert len(candidates) == 1
    assert candidates[0].combined_score < 0.92
    assert find_matching_job(conn, "Acme Corporation", "Sr Software Engineer") is None
    conn.close()


# --- get_job ----------------------------------------------------------------


def test_get_job_exact_match_and_none_for_unknown(tmp_path: Path):
    conn = connect(tmp_path / "leads.db")
    _seed_lead(conn, company="Acme", title="Software Engineer")

    row = get_job(conn, "Acme", "Software Engineer")
    assert row is not None
    assert row["company"] == "Acme"

    assert get_job(conn, "Acme", "Totally Different Title") is None
    conn.close()


# --- JobContact.phone ---------------------------------------------------------


def test_add_job_contact_stores_phone(tmp_path: Path):
    conn = connect(tmp_path / "leads.db")
    key = _seed_lead(conn)

    add_job_contact(conn, JobContact(job_key=key, email="r@agency.com", phone="555-1234"))
    contacts = list_job_contacts(conn, key)

    assert contacts[0]["phone"] == "555-1234"
    conn.close()


def test_add_job_contact_dedupe_backfills_phone_and_name_when_missing(tmp_path: Path):
    conn = connect(tmp_path / "leads.db")
    key = _seed_lead(conn)

    id1 = add_job_contact(conn, JobContact(job_key=key, email="Recruiter@Agency.com"))
    id2 = add_job_contact(
        conn, JobContact(job_key=key, email="recruiter@agency.com", name="Jane Doe", phone="555-1234")
    )

    assert id1 == id2
    contacts = list_job_contacts(conn, key)
    assert len(contacts) == 1
    assert contacts[0]["name"] == "Jane Doe"
    assert contacts[0]["phone"] == "555-1234"
    conn.close()


def test_add_job_contact_dedupe_does_not_clobber_existing_phone_with_blank(tmp_path: Path):
    conn = connect(tmp_path / "leads.db")
    key = _seed_lead(conn)

    add_job_contact(conn, JobContact(job_key=key, email="r@agency.com", phone="555-1234"))
    add_job_contact(conn, JobContact(job_key=key, email="r@agency.com"))

    contacts = list_job_contacts(conn, key)
    assert contacts[0]["phone"] == "555-1234"
    conn.close()


def test_list_all_contacts_joins_company_and_title_and_filters_by_company(tmp_path: Path):
    conn = connect(tmp_path / "leads.db")
    key1 = _seed_lead(conn, company="Acme", title="Software Engineer")
    key2 = _seed_lead(conn, company="Globex", title="Data Engineer")
    add_job_contact(conn, JobContact(job_key=key1, name="Jane Doe", email="jane@acme.com", phone="555-1"))
    add_job_contact(conn, JobContact(job_key=key2, name="John Roe", email="john@globex.com", phone="555-2"))

    all_contacts = list_all_contacts(conn)
    assert {c["job_company"] for c in all_contacts} == {"Acme", "Globex"}

    acme_only = list_all_contacts(conn, company="acme")
    assert len(acme_only) == 1
    assert acme_only[0]["name"] == "Jane Doe"
    assert acme_only[0]["job_title"] == "Software Engineer"
    conn.close()


# --- awaiting_response_since --------------------------------------------------


def test_add_job_conversation_outbound_sets_awaiting_response_since(tmp_path: Path):
    conn = connect(tmp_path / "leads.db")
    key = _seed_lead(conn)

    add_job_conversation(
        conn,
        JobConversation(job_key=key, direction="outbound", summary="Sent a follow-up", occurred_at="2026-06-01T00:00:00+00:00"),
    )

    row = conn.execute("SELECT awaiting_response_since FROM job_leads WHERE normalized_key = ?", (key,)).fetchone()
    assert row["awaiting_response_since"] == "2026-06-01T00:00:00+00:00"
    conn.close()


def test_add_job_conversation_inbound_clears_awaiting_response_since(tmp_path: Path):
    conn = connect(tmp_path / "leads.db")
    key = _seed_lead(conn)
    add_job_conversation(conn, JobConversation(job_key=key, direction="outbound", summary="Applied"))

    add_job_conversation(conn, JobConversation(job_key=key, direction="inbound", summary="They replied"))

    row = conn.execute("SELECT awaiting_response_since FROM job_leads WHERE normalized_key = ?", (key,)).fetchone()
    assert row["awaiting_response_since"] is None
    conn.close()


def test_add_job_conversation_direction_other_leaves_awaiting_response_since_untouched(tmp_path: Path):
    conn = connect(tmp_path / "leads.db")
    key = _seed_lead(conn)
    add_job_conversation(
        conn, JobConversation(job_key=key, direction="outbound", summary="Applied", occurred_at="2026-06-01T00:00:00+00:00")
    )

    add_job_conversation(conn, JobConversation(job_key=key, direction="other", summary="Just a note"))

    row = conn.execute("SELECT awaiting_response_since FROM job_leads WHERE normalized_key = ?", (key,)).fetchone()
    assert row["awaiting_response_since"] == "2026-06-01T00:00:00+00:00"
    conn.close()


def test_add_job_conversation_awaiting_response_override_wins_over_direction(tmp_path: Path):
    conn = connect(tmp_path / "leads.db")
    key = _seed_lead(conn)

    add_job_conversation(
        conn, JobConversation(job_key=key, direction="inbound", summary="Left a voicemail"), awaiting_response=True
    )

    row = conn.execute("SELECT awaiting_response_since FROM job_leads WHERE normalized_key = ?", (key,)).fetchone()
    assert row["awaiting_response_since"] is not None
    conn.close()


def test_set_awaiting_response_sets_and_clears_directly(tmp_path: Path):
    conn = connect(tmp_path / "leads.db")
    key = _seed_lead(conn)

    set_awaiting_response(conn, key, True, when="2026-07-01T00:00:00+00:00")
    row = conn.execute("SELECT awaiting_response_since FROM job_leads WHERE normalized_key = ?", (key,)).fetchone()
    assert row["awaiting_response_since"] == "2026-07-01T00:00:00+00:00"

    set_awaiting_response(conn, key, False)
    row = conn.execute("SELECT awaiting_response_since FROM job_leads WHERE normalized_key = ?", (key,)).fetchone()
    assert row["awaiting_response_since"] is None
    conn.close()


def test_mark_package_sent_sets_awaiting_response(tmp_path: Path):
    from job_tracker.pipeline.store import mark_package_sent

    conn = connect(tmp_path / "leads.db")
    key = _seed_lead(conn)
    result = mark_package_sent(conn, key, when="2026-08-09T18:00:00+00:00", channel="email")
    assert result == f"package-sent:{key}"
    row = conn.execute(
        "SELECT awaiting_response_since FROM job_leads WHERE normalized_key = ?", (key,)
    ).fetchone()
    assert row["awaiting_response_since"] == "2026-08-09T18:00:00+00:00"
    # Idempotent
    mark_package_sent(conn, key, when="2026-08-09T19:00:00+00:00")
    n = conn.execute(
        "SELECT COUNT(*) AS n FROM job_conversations WHERE message_id = ?",
        (f"package-sent:{key}",),
    ).fetchone()["n"]
    assert n == 1
    conn.close()


def test_connect_migrates_a_pre_existing_db_missing_awaiting_response_since_and_phone_columns(tmp_path: Path):
    """Regression test mirroring the existing jd_text migration test: a
    pre-2026-07-14 DB (schema minus awaiting_response_since/job_contacts.phone)
    must gain both columns on connect() without losing existing rows."""
    db_path = tmp_path / "leads.db"
    old_schema = _SCHEMA.replace(",\n    awaiting_response_since TEXT", "").replace(
        ",\n    phone TEXT", ""
    )
    raw_conn = sqlite3.connect(str(db_path))
    raw_conn.executescript(old_schema)
    raw_conn.execute(
        "INSERT INTO job_leads (normalized_key, company, title) VALUES ('k1', 'Acme', 'Engineer')"
    )
    raw_conn.execute("INSERT INTO job_contacts (job_key, name, email) VALUES ('k1', 'Jane', 'jane@acme.com')")
    raw_conn.commit()
    raw_conn.close()

    conn = connect(db_path)
    leads_cols = {row["name"] for row in conn.execute("PRAGMA table_info(job_leads)")}
    contacts_cols = {row["name"] for row in conn.execute("PRAGMA table_info(job_contacts)")}
    assert "awaiting_response_since" in leads_cols
    assert "phone" in contacts_cols
    assert conn.execute("SELECT company FROM job_leads WHERE normalized_key = 'k1'").fetchone()["company"] == "Acme"
    conn.close()


def test_connect_migrates_a_pre_existing_db_missing_direct_recruiter_outreach_column(tmp_path: Path):
    """Regression test mirroring the jd_text/awaiting_response_since
    migrations above: a pre-2026-07-21 DB (schema minus
    direct_recruiter_outreach) must gain the column on connect(), defaulted
    to NULL ("not yet reviewed" — see models.JobLead's docstring), without
    losing existing rows."""
    import re

    db_path = tmp_path / "leads.db"
    old_schema = re.sub(
        r",\n(?:\s*--[^\n]*\n)*\s*direct_recruiter_outreach INTEGER", "", _SCHEMA
    )
    assert "direct_recruiter_outreach" not in old_schema  # guard against the regex silently no-op'ing
    raw_conn = sqlite3.connect(str(db_path))
    raw_conn.executescript(old_schema)
    raw_conn.execute(
        "INSERT INTO job_leads (normalized_key, company, title) VALUES ('k1', 'Acme', 'Engineer')"
    )
    raw_conn.commit()
    raw_conn.close()

    conn = connect(db_path)
    leads_cols = {row["name"] for row in conn.execute("PRAGMA table_info(job_leads)")}
    assert "direct_recruiter_outreach" in leads_cols
    row = conn.execute("SELECT company, direct_recruiter_outreach FROM job_leads WHERE normalized_key = 'k1'").fetchone()
    assert row["company"] == "Acme"
    assert row["direct_recruiter_outreach"] is None
    conn.close()
