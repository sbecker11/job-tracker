"""One-lead card refresh: where the card lands, how the page file is rewritten,
and what is kept from the cached copy.

The database, the page file and the package root are all under tmp_path.
LLM drafts are off (tests/conftest.py sets JOB_TRACKER_LLM_REPLY=0).
"""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from job_tracker.pipeline import lead_card_cache
from job_tracker.pipeline.lead_card_cache import (
    _age_days,
    build_one_lead_card,
    iter_active_cards,
    place_card_first,
    refresh_named_lead,
    refresh_one_lead,
)
from job_tracker.pipeline.models import JobContact, JobConversation, JobLead
from job_tracker.pipeline.pending_workflow import TIER_DECLINE, TIER_REPLY, TODAY_TIERS
from job_tracker.pipeline.store import add_job_contact, add_job_conversation, connect, upsert_lead

NOW = datetime(2026, 8, 7, 12, 0, 0, tzinfo=timezone.utc)


@pytest.fixture(autouse=True)
def _package_root_in_tmp(tmp_path: Path, monkeypatch):
    """The card builder looks for a package folder; keep that look inside tmp_path."""
    import job_tracker.pipeline.llm_apply as llm_apply

    root = tmp_path / "packages"
    root.mkdir()
    monkeypatch.setattr(llm_apply, "DEFAULT_OUTPUT_ROOT", root)
    return root


def _lead(conn, *, company: str = "Northwind", title: str = "Data Engineer") -> str:
    lead = JobLead(
        company=company,
        title=title,
        source_message_id=f"m-{company}",
        source_label="linkedin_message",
        jd_text="python aws",
        match_pct=10.0,
        verdict="review",
    )
    upsert_lead(conn, lead)
    add_job_contact(conn, JobContact(job_key=lead.normalized_key, name="Pat Example", email="pat@staffing.example"))
    add_job_conversation(
        conn,
        JobConversation(
            job_key=lead.normalized_key,
            message_id=f"inbound-{company}",
            channel="email",
            direction="inbound",
            summary="A role you may like",
            occurred_at=(NOW - timedelta(days=2)).isoformat(),
            body_text="Hello, I have a role for you. Can we talk this week?",
        ),
    )
    return lead.normalized_key


def _payload(*, clarify=(), send=(), wait=(), decide=None) -> dict:
    return {
        "generatedAt": "2026-08-01T00:00:00+00:00",
        "pipeline": [
            {"id": "clarify", "count": len(clarify)},
            {"id": "send_resume", "count": len(send)},
            {"id": "wait_schedule", "count": len(wait)},
            {"id": "decide_apply", "count": sum(len(v) for v in (decide or {}).values())},
            {"id": "archived", "count": 41},
        ],
        "stages": {
            "clarify": list(clarify),
            "sendResume": list(send),
            "waitSchedule": list(wait),
            "decideApply": decide if decide is not None else {},
        },
    }


# --- _age_days ---------------------------------------------------------------


def test_age_days_counts_whole_days_and_never_goes_negative():
    assert _age_days((NOW - timedelta(days=3, hours=5)).isoformat(), NOW) == 3
    assert _age_days((NOW + timedelta(days=2)).isoformat(), NOW) == 0


def test_age_days_is_zero_for_missing_or_unreadable_dates():
    assert _age_days(None, NOW) == 0
    assert _age_days("", NOW) == 0
    assert _age_days("last Tuesday", NOW) == 0


def test_age_days_reads_a_date_without_a_zone_in_the_zone_of_now():
    assert _age_days("2026-08-05T12:00:00", NOW) == 2


# --- iter_active_cards / place_card_first ------------------------------------


def test_iter_active_cards_walks_the_stage_lists_then_the_decide_buckets():
    payload = _payload(
        clarify=[{"normalizedKey": "a"}],
        send=[{"normalizedKey": "b"}],
        wait=[{"normalizedKey": "c"}],
        decide={"pursue": [{"normalizedKey": "d"}], "note": "not a list", "review": [{"normalizedKey": "e"}]},
    )
    assert [c["normalizedKey"] for c in iter_active_cards(payload)] == ["a", "b", "c", "d", "e"]
    assert list(iter_active_cards({})) == []
    assert list(iter_active_cards({"stages": {"decideApply": ["unexpected list"]}})) == []


def test_card_moving_to_send_resume_leaves_its_old_stage_and_decide_bucket():
    payload = _payload(
        clarify=[{"normalizedKey": "acme::engineer", "todayRank": 0}, {"normalizedKey": "other::role", "todayRank": 1}],
        decide={
            "pursue": [{"normalizedKey": "acme::engineer"}, {"normalizedKey": "kept::role", "todayRank": 5}],
            "label": "Decide",
        },
    )
    card = {"normalizedKey": "acme::engineer", "stage": "send_resume"}

    place_card_first(payload, card)

    stages = payload["stages"]
    assert [c["normalizedKey"] for c in stages["clarify"]] == ["other::role"]
    assert stages["sendResume"] == [card]
    assert [c["normalizedKey"] for c in stages["decideApply"]["pursue"]] == ["kept::role"]
    assert stages["decideApply"]["label"] == "Decide"
    assert card["todayRank"] == 0
    assert (card["todayTier"], card["todayLabel"]) == (TIER_REPLY, TODAY_TIERS[TIER_REPLY])
    assert stages["clarify"][0]["todayRank"] == 1
    assert stages["decideApply"]["pursue"][0]["todayRank"] == 2
    counts = {row["id"]: row["count"] for row in payload["pipeline"]}
    assert counts == {"clarify": 1, "send_resume": 1, "wait_schedule": 0, "decide_apply": 1, "archived": 41}


def test_wait_card_goes_first_in_wait_and_a_dealbreaker_card_is_ranked_as_a_decline():
    payload = _payload(wait=[{"normalizedKey": "older::wait", "todayRank": 3}])
    card = {"normalizedKey": "acme::engineer", "stage": "wait_schedule", "dealbreaker": "C2C only"}

    place_card_first(payload, card)

    assert [c["normalizedKey"] for c in payload["stages"]["waitSchedule"]] == ["acme::engineer", "older::wait"]
    assert (card["todayTier"], card["todayLabel"]) == (TIER_DECLINE, TODAY_TIERS[TIER_DECLINE])
    assert payload["stages"]["waitSchedule"][1]["todayRank"] == 1


def test_place_card_first_builds_the_stages_of_an_empty_payload():
    payload: dict = {}
    card = {"normalizedKey": "acme::engineer"}
    place_card_first(payload, card)
    assert payload["stages"]["clarify"] == [card]
    assert payload["stages"]["sendResume"] == []
    assert payload["stages"]["waitSchedule"] == []


# --- build_one_lead_card -----------------------------------------------------


def test_build_one_lead_card_rejects_an_unknown_lead(tmp_path: Path):
    conn = connect(tmp_path / "leads.db")
    with pytest.raises(ValueError, match="no lead missing::role"):
        build_one_lead_card(conn, "missing::role", now=NOW)
    conn.close()


def test_build_one_lead_card_points_the_folder_at_the_package_root(tmp_path: Path, _package_root_in_tmp):
    conn = connect(tmp_path / "leads.db")
    key = _lead(conn)
    card = build_one_lead_card(conn, key, now=NOW)
    conn.close()
    assert card["normalizedKey"] == key
    assert card["stage"] == "clarify"
    assert card["recruiterName"] == "Pat Example"
    assert card["replyDue"] is True
    assert card["unansweredDays"] == 2
    assert card["folderPath"].startswith(str(_package_root_in_tmp))
    assert card["companyFolderPath"] == str(_package_root_in_tmp / "Northwind")


# --- refresh_one_lead --------------------------------------------------------


def test_refresh_one_lead_rewrites_the_page_with_the_card_first(tmp_path: Path):
    conn = connect(tmp_path / "leads.db")
    key = _lead(conn)
    other = {"normalizedKey": "other::role", "company": "Other", "todayRank": 0, "draftReply": "cached text"}
    page = tmp_path / "pending.json"
    ui = tmp_path / "ui" / "public" / "pending.json"
    page.write_text(json.dumps(_payload(clarify=[other])), encoding="utf-8")

    card = refresh_one_lead(conn, key, payload_path=page, ui_path=ui, now=NOW)
    conn.close()

    written = json.loads(page.read_text(encoding="utf-8"))
    clarify = written["stages"]["clarify"]
    assert [c["normalizedKey"] for c in clarify] == [key, "other::role"]
    assert clarify[0]["todayRank"] == 0
    assert clarify[0]["company"] == "Northwind"
    assert clarify[0]["draftReply"] == card["draftReply"]
    assert clarify[1]["draftReply"] == "cached text"
    assert clarify[1]["todayRank"] == 1
    assert written["generatedAt"] == NOW.isoformat()
    assert written["pipeline"][0] == {"id": "clarify", "count": 2}
    assert ui.read_text(encoding="utf-8") == page.read_text(encoding="utf-8")
    assert page.read_text(encoding="utf-8").endswith("}\n")


def test_refresh_one_lead_replaces_the_stale_copy_and_keeps_its_links(tmp_path: Path):
    conn = connect(tmp_path / "leads.db")
    key = _lead(conn)
    fresh = build_one_lead_card(conn, key, now=NOW)
    assert not fresh.get("gmailUrl")
    assert not fresh.get("threadUrl")

    cached = {
        "normalizedKey": key,
        "company": "Northwind",
        "todayRank": 4,
        "draftReply": "stale draft",
        "gmailUrl": "https://mail.example.com/message/abc",
        "threadUrl": "https://www.linkedin.com/messaging/thread/abc/",
        "folderPath": "/cached/folder/never/used",
    }
    page = tmp_path / "pending.json"
    page.write_text(json.dumps(_payload(wait=[cached])), encoding="utf-8")

    card = refresh_one_lead(conn, key, payload_path=page, now=NOW)
    conn.close()

    assert card["gmailUrl"] == "https://mail.example.com/message/abc"
    assert card["threadUrl"] == "https://www.linkedin.com/messaging/thread/abc/"
    assert card["folderPath"] == fresh["folderPath"]
    assert card["draftReply"] != "stale draft"
    assert card["nextAction"]
    assert card["actionHint"] == card["nextAction"]
    assert card["replyPlan"] == lead_card_cache.reply_plan(card)

    written = json.loads(page.read_text(encoding="utf-8"))
    assert written["stages"]["waitSchedule"] == []
    assert [c["normalizedKey"] for c in written["stages"]["clarify"]] == [key]
    assert written["stages"]["clarify"][0]["gmailUrl"] == "https://mail.example.com/message/abc"
    counts = {row["id"]: row["count"] for row in written["pipeline"]}
    assert counts["clarify"] == 1 and counts["wait_schedule"] == 0


def test_refresh_one_lead_keeps_the_plan_when_the_cached_copy_adds_no_link(tmp_path: Path):
    conn = connect(tmp_path / "leads.db")
    key = _lead(conn)
    fresh = build_one_lead_card(conn, key, now=NOW)
    page = tmp_path / "pending.json"
    page.write_text(json.dumps(_payload(clarify=[{"normalizedKey": key, "todayRank": 0}])), encoding="utf-8")

    card = refresh_one_lead(conn, key, payload_path=page, now=NOW)
    conn.close()

    assert card["nextAction"] == fresh["nextAction"]
    assert card["replyPlan"] == fresh["replyPlan"]
    assert len(json.loads(page.read_text(encoding="utf-8"))["stages"]["clarify"]) == 1


def test_refresh_one_lead_leaves_the_page_alone_for_an_unknown_lead(tmp_path: Path):
    conn = connect(tmp_path / "leads.db")
    page = tmp_path / "pending.json"
    before = json.dumps(_payload())
    page.write_text(before, encoding="utf-8")
    with pytest.raises(ValueError, match="no lead"):
        refresh_one_lead(conn, "missing::role", payload_path=page, now=NOW)
    conn.close()
    assert page.read_text(encoding="utf-8") == before


# --- refresh_named_lead ------------------------------------------------------


def test_refresh_named_lead_finds_the_lead_by_company_and_title(tmp_path: Path):
    conn = connect(tmp_path / "leads.db")
    key = _lead(conn, company="Globex", title="Platform Engineer")
    page = tmp_path / "pending.json"
    page.write_text(json.dumps(_payload()), encoding="utf-8")

    card = refresh_named_lead(conn, company="Globex", title="Platform Engineer", payload_path=page)
    conn.close()

    assert card["normalizedKey"] == key
    written = json.loads(page.read_text(encoding="utf-8"))
    assert [c["normalizedKey"] for c in written["stages"]["clarify"]] == [key]
    assert written["generatedAt"] != "2026-08-01T00:00:00+00:00"


def test_refresh_named_lead_reports_a_lead_that_is_not_on_file(tmp_path: Path):
    conn = connect(tmp_path / "leads.db")
    page = tmp_path / "pending.json"
    before = json.dumps(_payload())
    page.write_text(before, encoding="utf-8")
    with pytest.raises(ValueError, match="no lead for 'Platform Engineer' @ 'Globex'"):
        refresh_named_lead(conn, company="Globex", title="Platform Engineer", payload_path=page)
    conn.close()
    assert page.read_text(encoding="utf-8") == before
