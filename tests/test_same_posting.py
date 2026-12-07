"""MAT-8: one posting is one lead, however the company's name is written."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from job_tracker.cli.add_job import main as add_job_main
from job_tracker.cli.merge_leads import main as merge_leads_main
from job_tracker.pipeline.conversations import conversation_threads
from job_tracker.pipeline.models import JobContact, JobConversation, JobLead, company_identity, normalize_key
from job_tracker.pipeline.store import (
    add_job_contact,
    add_job_conversation,
    advance_status,
    connect,
    find_company_only_matches,
    find_matching_job,
    find_recent_rejection,
    find_same_posting_pairs,
    list_job_contacts,
    list_job_conversations,
    mark_duplicate,
    mark_lead_deleted,
    merge_leads,
    record_message_processed,
    record_rejection,
    same_posting_lead,
    upsert_lead,
)

TITLE = "Senior Full Stack Engineer"


@pytest.fixture()
def conn(tmp_path: Path):
    c = connect(tmp_path / "leads.db")
    yield c
    c.close()


def _lead(conn, company: str, title: str = TITLE, **fields) -> JobLead:
    lead = JobLead(company=company, title=title, source_message_id=f"m-{company}", source_label="single-jd", **fields)
    upsert_lead(conn, lead)
    return lead


def _stored_before_the_rule(conn, company: str, title: str = TITLE) -> str:
    """A second lead for the same posting, as the database held them before
    MAT-8: `upsert_lead` no longer creates one, so the row is renamed in place."""
    lead = _lead(conn, company, f"{title} placeholder")
    key = normalize_key(company, title)
    conn.execute(
        "UPDATE job_leads SET title = ?, normalized_key = ? WHERE normalized_key = ?",
        (title, key, lead.normalized_key),
    )
    conn.commit()
    return key


def _message(conn, key: str, mid: str, direction: str, at: str, *, channel: str = "email") -> None:
    add_job_conversation(
        conn,
        JobConversation(
            job_key=key, message_id=mid, direction=direction, channel=channel,
            summary=f"{direction} {mid}", body_text=f"Hi Shawn, text of {mid}", occurred_at=at,
        ),
    )


# --- company_identity --------------------------------------------------------


@pytest.mark.parametrize(
    "written",
    ["Acme", "ACME", "Acme Inc", "Acme, Inc.", "Acme,Inc", "Acme Group", "Acme Holdings LLC", "Acme Corporation"],
)
def test_suffix_and_punctuation_do_not_change_the_company(written):
    assert company_identity(written) == "acme"


def test_only_trailing_suffix_words_are_dropped():
    assert company_identity("Group Health") == "group health"
    assert company_identity("Corpstart") == "corpstart"
    assert company_identity("Acme Staffing Group") == "acme staffing"
    assert company_identity("Acme Staffing") != company_identity("Acme")


def test_a_name_made_only_of_suffix_words_is_kept():
    assert company_identity("The Company") == "the"
    assert company_identity("Group") == "group"
    assert company_identity("Holdings Inc") == "holdings"
    assert company_identity("") == "" and company_identity(None) == ""


# --- one lead per posting when mail arrives -----------------------------------


def test_the_same_posting_under_another_spelling_is_the_same_lead(conn):
    first = _lead(conn, "Acme Group")
    second = JobLead(company="Acme", title=TITLE, source_message_id="m2", source_label="single-jd")

    assert upsert_lead(conn, second) is False
    assert second.normalized_key == first.normalized_key
    assert (second.company, second.title) == ("Acme Group", TITLE)
    assert conn.execute("SELECT COUNT(*) FROM job_leads").fetchone()[0] == 1
    assert conn.execute("SELECT times_seen FROM job_leads").fetchone()[0] == 2


def test_title_case_and_punctuation_do_not_split_the_posting(conn):
    first = _lead(conn, "Acme, Inc.", "Senior Full-Stack Engineer")
    second = _lead(conn, "ACME", "senior full-stack engineer")
    assert second.normalized_key == first.normalized_key


def test_another_title_at_the_same_company_is_its_own_lead(conn):
    first = _lead(conn, "Acme Group")
    second = _lead(conn, "Acme", "Data Engineer")
    assert second.normalized_key != first.normalized_key
    assert second.company == "Acme"
    assert conn.execute("SELECT COUNT(*) FROM job_leads").fetchone()[0] == 2


def test_another_company_with_the_same_title_is_its_own_lead(conn):
    _lead(conn, "Acme Group")
    other = _lead(conn, "Acme Staffing")
    assert other.company == "Acme Staffing"
    assert conn.execute("SELECT COUNT(*) FROM job_leads").fetchone()[0] == 2


def test_same_posting_lead_is_none_when_the_exact_lead_exists(conn):
    _lead(conn, "Acme Group")
    _stored_before_the_rule(conn, "Acme")
    assert same_posting_lead(conn, "Acme", TITLE) is None
    assert same_posting_lead(conn, "Globex", TITLE) is None
    assert same_posting_lead(conn, "", TITLE) is None and same_posting_lead(conn, "Acme", "") is None


def test_with_two_stored_spellings_the_live_lead_with_more_messages_is_taken(conn):
    quiet = _lead(conn, "Acme Group").normalized_key
    busy = _stored_before_the_rule(conn, "Acme Inc")
    _message(conn, busy, "b1", "inbound", "2026-11-01T10:00:00+00:00")
    assert same_posting_lead(conn, "Acme LLC", TITLE)["normalized_key"] == busy

    mark_lead_deleted(conn, busy)
    assert same_posting_lead(conn, "Acme LLC", TITLE)["normalized_key"] == quiet


def test_a_legacy_row_whose_names_do_not_give_its_key_is_not_taken(conn):
    lead = _lead(conn, "Acme Group")
    conn.execute("UPDATE job_leads SET company = 'Acme Holdings' WHERE normalized_key = ?", (lead.normalized_key,))
    conn.commit()
    assert same_posting_lead(conn, "Acme", TITLE) is None


def test_a_message_is_matched_to_the_lead_under_the_other_spelling(conn):
    lead = _lead(conn, "Acme Group")
    match = find_matching_job(conn, "Acme", TITLE)
    assert match is not None and match.normalized_key == lead.normalized_key
    assert [m.normalized_key for m in find_company_only_matches(conn, "Acme, Inc.")] == [lead.normalized_key]
    assert find_matching_job(conn, "Acme Staffing", TITLE) is None


def test_a_rejection_is_remembered_under_the_other_spelling(conn):
    lead = _lead(conn, "Acme Group")
    record_rejection(conn, lead.normalized_key, when="2026-11-01T10:00:00+00:00")
    found = find_recent_rejection(conn, "Acme Inc.", TITLE, within_days=30, now="2026-11-10T10:00:00+00:00")
    assert found is not None and found["normalized_key"] == lead.normalized_key


def test_add_job_attaches_to_the_lead_already_on_file(tmp_path: Path):
    db = tmp_path / "leads.db"
    c = connect(db)
    first = _lead(c, "Acme Group")
    c.close()
    answers = iter(["Acme", TITLE, "", "", "", "Pat Example", "pat@example.com", "", ""])
    rc = add_job_main(["--db", str(db)], input_func=lambda _p="": next(answers, ""), print_func=lambda *a, **k: None)
    assert rc == 0
    c = connect(db)
    assert c.execute("SELECT COUNT(*) FROM job_leads").fetchone()[0] == 1
    assert [r["name"] for r in list_job_contacts(c, first.normalized_key)] == ["Pat Example"]
    c.close()


# --- merging the pairs already stored -----------------------------------------


def test_pairs_already_stored_are_found_and_the_live_lead_is_kept(conn):
    skipped = _lead(conn, "Acme").normalized_key
    live = _stored_before_the_rule(conn, "Acme Group")
    advance_status(conn, skipped, "skipped", force=True)
    for i in range(3):
        _message(conn, skipped, f"s{i}", "inbound", f"2026-11-0{i + 1}T10:00:00+00:00")
    _message(conn, live, "l1", "inbound", "2026-11-05T10:00:00+00:00")
    _lead(conn, "Acme", "Data Engineer")
    _lead(conn, "Globex")

    pairs = find_same_posting_pairs(conn)
    assert [(k["normalized_key"], a["normalized_key"]) for k, a in pairs] == [(live, skipped)]


def test_merge_puts_both_sets_of_messages_in_one_thread(conn):
    keep = _lead(conn, "Acme Group").normalized_key
    absorb = _stored_before_the_rule(conn, "Acme")
    contact = add_job_contact(conn, JobContact(job_key=keep, name="Pat Example"))
    add_job_conversation(
        conn,
        JobConversation(
            job_key=keep, contact_id=contact, message_id="k1", direction="inbound", channel="linkedin",
            summary="pitch", body_text="Hi Shawn, I have a role for you. Are you open to a chat?",
            occurred_at="2026-11-01T10:00:00+00:00",
        ),
    )
    _message(conn, keep, "k2", "outbound", "2026-11-01T12:00:00+00:00", channel="linkedin")
    _message(conn, absorb, "a1", "inbound", "2026-11-02T10:00:00+00:00")
    _message(conn, absorb, "a2", "outbound", "2026-11-02T12:00:00+00:00")
    assert len(conversation_threads(conn, with_messages=False)) == 2

    merge_leads(conn, keep_key=keep, absorb_key=absorb)

    (thread,) = conversation_threads(conn)
    assert thread["normalizedKey"] == keep and thread["company"] == "Acme Group"
    assert [m["at"][:10] for m in thread["messages"]] == ["2026-11-01", "2026-11-01", "2026-11-02", "2026-11-02"]
    assert len(list_job_conversations(conn, keep)) == 4


def test_merge_leaves_nothing_pointing_at_the_absorbed_lead(conn):
    keep = _lead(conn, "Acme Group").normalized_key
    absorb = _stored_before_the_rule(conn, "Acme")
    third = _lead(conn, "Acme", "Data Engineer").normalized_key
    mark_duplicate(conn, third, duplicate_of_key=absorb)
    conn.execute("INSERT INTO lead_skills (job_key, skill, canonical) VALUES (?, 'Python', 'python')", (absorb,))
    conn.execute("INSERT INTO lead_skill_extractions (job_key, input_hash) VALUES (?, 'h')", (absorb,))
    conn.execute("INSERT INTO lead_skills (job_key, skill, canonical) VALUES (?, 'Java', 'java')", (keep,))
    record_message_processed(conn, "mail-1", outcome="SKIP", lead_keys=[absorb, third])
    record_message_processed(conn, "mail-2", outcome="SKIP", lead_keys=[keep, absorb])
    record_message_processed(conn, "mail-3", outcome="SKIP", lead_keys=[third])
    conn.commit()

    counts = merge_leads(conn, keep_key=keep, absorb_key=absorb)

    assert (counts["skills"], counts["duplicate_pointers"], counts["processed_messages"]) == (1, 1, 2)
    assert [r["job_key"] for r in conn.execute("SELECT job_key FROM lead_skills")] == [keep]
    assert conn.execute("SELECT COUNT(*) FROM lead_skill_extractions").fetchone()[0] == 0
    assert conn.execute("SELECT duplicate_of_key FROM job_leads WHERE normalized_key = ?", (third,)).fetchone()[0] == keep
    keys = {r["message_id"]: json.loads(r["lead_keys"]) for r in conn.execute("SELECT * FROM processed_messages")}
    assert keys == {"mail-1": [keep, third], "mail-2": [keep], "mail-3": [third]}


def test_merge_clears_a_duplicate_mark_that_pointed_at_the_absorbed_lead(conn):
    keep = _lead(conn, "Acme Group").normalized_key
    absorb = _stored_before_the_rule(conn, "Acme")
    conn.execute("UPDATE job_leads SET duplicate_of_key = ? WHERE normalized_key = ?", (absorb, keep))
    conn.commit()
    merge_leads(conn, keep_key=keep, absorb_key=absorb)
    assert conn.execute("SELECT duplicate_of_key FROM job_leads").fetchone()[0] is None


def test_same_postings_lists_the_pairs_and_changes_nothing(tmp_path: Path, capsys):
    db = tmp_path / "leads.db"
    c = connect(db)
    keep = _lead(c, "Acme Group").normalized_key
    absorb = _stored_before_the_rule(c, "Acme")
    _message(c, keep, "k1", "inbound", "2026-11-01T10:00:00+00:00")
    c.close()

    assert merge_leads_main(["--db", str(db), "--same-postings"]) == 0
    out = capsys.readouterr().out
    assert f"merge-leads --keep {keep!r} --absorb {absorb!r}" in out
    assert "Nothing was changed" in out
    c = connect(db)
    assert c.execute("SELECT COUNT(*) FROM job_leads").fetchone()[0] == 2
    c.close()

    assert merge_leads_main(["--db", str(db), "--same-postings", "--keep", keep, "--absorb", absorb]) == 1


def test_same_postings_says_so_when_there_are_none(tmp_path: Path, capsys):
    db = tmp_path / "leads.db"
    c = connect(db)
    _lead(c, "Acme")
    c.close()
    assert merge_leads_main(["--db", str(db), "--same-postings"]) == 0
    assert "No posting is stored under two spellings" in capsys.readouterr().out
