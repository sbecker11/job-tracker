"""pitch_match: name matching, thread links, dry-run pairing and parked-mail claims.

Thread files are always written under tmp_path (`output_root=`).
"""

from __future__ import annotations

from pathlib import Path

import pytest

from job_tracker.pipeline.models import JobContact, JobConversation, JobLead, UnmatchedMessage
from job_tracker.pipeline.pitch_match import (
    _copy_reply_to,
    absorb_linked_copy,
    archive_thread_histories,
    find_lead_for_same_pitch,
    link_historic_same_pitches,
    names_compatible,
    remember_thread_url,
)
from job_tracker.pipeline.store import (
    add_job_contact,
    add_job_conversation,
    connect,
    get_lead_status,
    record_unmatched_message,
    upsert_lead,
)

PITCH = (
    "Hello, hope your week is going well. I am looking for a Platform Engineer "
    "(Kubernetes and Terraform), Springfield, twelve month contract, hybrid. "
    "Please let me know if you are available and would like to apply"
)
THREAD = "https://www.linkedin.com/messaging/thread/2-zzz999==/"
PANE = f"Pat Example\n\n{PITCH}\n"
NOTICE = f"Pat Example sent you a message\n\n{PITCH}\n\n{THREAD}\n"


@pytest.fixture()
def conn(tmp_path: Path):
    c = connect(tmp_path / "leads.db")
    yield c
    c.close()


def _lead(
    conn,
    company: str,
    title: str,
    *,
    message_id: str,
    body: str,
    channel: str = "email",
    contact: str = "Pat Example",
    reply_to: str = "",
) -> str:
    lead = JobLead(company=company, title=title, source_message_id=message_id, source_label="linkedin_message")
    upsert_lead(conn, lead)
    if contact:
        add_job_contact(
            conn,
            JobContact(
                job_key=lead.normalized_key,
                name=contact,
                role="recruiter",
                source_message_id=message_id,
                linkedin_reply_to=reply_to,
            ),
        )
    add_job_conversation(
        conn,
        JobConversation(
            job_key=lead.normalized_key,
            message_id=message_id,
            channel=channel,
            direction="inbound",
            summary="A new role",
            body_text=body,
        ),
    )
    return lead.normalized_key


def _paste_lead(conn) -> str:
    return _lead(
        conn,
        "End-client TBD via Pat Example",
        "Platform Engineer (Kubernetes and Terraform)",
        message_id="paste:historic",
        channel="linkedin",
        body=PANE,
    )


@pytest.mark.parametrize(
    ("a", "b", "same"),
    [
        ("Pat", "Pat Example", True),
        ("Pat E", "Pat Example", True),
        ("Pat Example", "Pat Example Jr", True),
        ("Pat E", "Pat Other", False),
        ("Pat Example", "Pat Other", False),
        ("Pat Example", "Sam Example", False),
        ("P", "P Example", False),
        ("", "Pat", False),
    ],
)
def test_names_compatible(a: str, b: str, same: bool):
    assert names_compatible(a, b) is same
    # Which copy of the pitch arrived first must not change the answer.
    assert names_compatible(b, a) is same


def test_thread_link_is_added_once_to_the_pasted_conversation(conn):
    key = _paste_lead(conn)

    assert remember_thread_url(conn, key, f"Reply here: {THREAD}") is True

    body = conn.execute("SELECT body_text FROM job_conversations WHERE job_key = ?", (key,)).fetchone()["body_text"]
    assert body == PANE.rstrip() + "\n" + THREAD
    assert remember_thread_url(conn, key, f"Reply here: {THREAD}") is False
    assert remember_thread_url(conn, key, "no link in this text") is False


def test_thread_link_is_not_stored_for_a_lead_without_conversations(conn):
    lead = JobLead(company="Acme", title="Engineer", source_message_id="m-1", source_label="linkedin_message")
    upsert_lead(conn, lead)

    assert remember_thread_url(conn, lead.normalized_key, THREAD) is False


def test_absorbing_a_later_copy_keeps_it_on_the_lead_and_writes_both_threads(conn, tmp_path: Path):
    key = _paste_lead(conn)
    resumes = tmp_path / "resumes"

    wrote = absorb_linked_copy(
        conn,
        key,
        "gmail-new",
        NOTICE,
        subject="Pat Example sent you a message",
        from_address="hit-reply@linkedin.com",
        output_root=resumes,
    )

    assert wrote is True
    processed = conn.execute(
        "SELECT outcome, lead_keys FROM processed_messages WHERE message_id = 'gmail-new'"
    ).fetchone()
    assert processed["outcome"] == "LINKED"
    assert key in processed["lead_keys"]
    assert conn.execute("SELECT COUNT(*) FROM job_conversations WHERE job_key = ?", (key,)).fetchone()[0] == 2
    linkedin = list(resumes.rglob("communications/LinkedIn_thread.txt"))
    email = list(resumes.rglob("communications/Email_thread.txt"))
    assert len(linkedin) == 1 and len(email) == 1
    assert "Message-Id: gmail-new" in email[0].read_text(encoding="utf-8")
    assert THREAD in linkedin[0].read_text(encoding="utf-8")
    docs = {r["doc_type"] for r in conn.execute("SELECT doc_type FROM job_documents WHERE job_key = ?", (key,))}
    assert docs == {"linkedin_thread", "email_thread"}

    # The same copy again adds no conversation and no second document row.
    assert absorb_linked_copy(conn, key, "gmail-new", NOTICE, output_root=resumes) is False
    assert conn.execute("SELECT COUNT(*) FROM job_conversations WHERE job_key = ?", (key,)).fetchone()[0] == 2
    assert conn.execute("SELECT COUNT(*) FROM job_documents WHERE job_key = ?", (key,)).fetchone()[0] == 2


def test_thread_files_are_not_written_for_an_unknown_lead(conn, tmp_path: Path):
    resumes = tmp_path / "resumes"

    assert archive_thread_histories(conn, "no::such", output_root=resumes) == []
    assert not resumes.exists()


def test_dry_run_pairs_an_unnamed_copy_by_the_first_name_in_its_text(conn):
    paste_key = _paste_lead(conn)
    email_key = _lead(conn, "Globex", "Platform Engineer", message_id="gmail-old", body=NOTICE, contact="")

    actions = link_historic_same_pitches(conn, apply=False)

    assert actions == [{"kept": paste_key, "skipped": email_key}]
    assert get_lead_status(conn, email_key) == "new"
    assert conn.execute("SELECT COUNT(*) FROM job_conversations WHERE job_key = ?", (paste_key,)).fetchone()[0] == 1


def test_unnamed_copy_that_never_mentions_the_recruiter_stays_separate(conn):
    _paste_lead(conn)
    _lead(conn, "Globex", "Platform Engineer", message_id="gmail-old", body=f"{PITCH}\n\n{THREAD}\n", contact="")

    assert link_historic_same_pitches(conn, apply=False) == []


def test_two_unnamed_copies_are_never_paired(conn):
    _lead(conn, "Globex", "Platform Engineer", message_id="gmail-a", body=NOTICE, contact="")
    _lead(conn, "Initech", "Platform Engineer", message_id="gmail-b", body=NOTICE, contact="")

    assert link_historic_same_pitches(conn, apply=False) == []


def test_dry_run_reports_parked_mail_it_would_claim_without_resolving_it(conn):
    paste_key = _paste_lead(conn)
    record_unmatched_message(
        conn,
        UnmatchedMessage(
            message_id="gmail-parked",
            direction="inbound",
            from_address="hit-reply@linkedin.com",
            subject="Pat Example sent you a message",
            body_text=NOTICE,
        ),
    )

    actions = link_historic_same_pitches(conn, apply=False)

    assert actions == [{"kept": paste_key, "claimed_unmatched": True}]
    row = conn.execute("SELECT resolved_job_key, resolved_at FROM unmatched_messages").fetchone()
    assert (row["resolved_job_key"], row["resolved_at"]) == (None, None)


def test_apply_claims_only_the_parked_mail_that_is_the_same_pitch(conn, tmp_path: Path):
    paste_key = _paste_lead(conn)
    for mid, subject, body in (
        ("gmail-parked", "Pat Example sent you a message", NOTICE),
        ("gmail-other", "Sam Other sent you a message", "Sam Other sent you a message\n\nAre you free for coffee?"),
    ):
        record_unmatched_message(
            conn,
            UnmatchedMessage(
                message_id=mid, direction="inbound", from_address="hit-reply@linkedin.com", subject=subject, body_text=body
            ),
        )

    actions = link_historic_same_pitches(conn, output_root=tmp_path / "resumes")

    assert actions == [{"kept": paste_key, "claimed_unmatched": True}]
    resolved = {
        r["message_id"]: r["resolved_job_key"]
        for r in conn.execute("SELECT message_id, resolved_job_key FROM unmatched_messages")
    }
    assert resolved == {"gmail-parked": paste_key, "gmail-other": None}


def test_same_pitch_lookup_needs_a_name_a_real_pitch_and_exactly_one_lead(conn):
    key = _paste_lead(conn)

    assert find_lead_for_same_pitch(conn, name="Pat Example", text=NOTICE) == key
    assert find_lead_for_same_pitch(conn, name="", text=NOTICE) is None
    assert find_lead_for_same_pitch(conn, name="Pat Example", text="too short") is None
    assert find_lead_for_same_pitch(conn, name="Sam Other", text=NOTICE) is None

    _lead(conn, "Globex", "Platform Engineer", message_id="gmail-old", body=NOTICE)
    assert find_lead_for_same_pitch(conn, name="Pat Example", text=NOTICE) is None


def test_reply_address_is_copied_to_a_kept_lead_that_has_none(conn):
    keep = _paste_lead(conn)
    absorb = _lead(
        conn, "Globex", "Platform Engineer", message_id="gmail-old", body=NOTICE, reply_to="abc@reply.linkedin.com"
    )

    _copy_reply_to(conn, keep, absorb)

    kept = conn.execute("SELECT linkedin_reply_to FROM job_contacts WHERE job_key = ?", (keep,)).fetchone()
    assert kept["linkedin_reply_to"] == "abc@reply.linkedin.com"


def test_reply_address_already_on_the_kept_lead_is_not_replaced(conn):
    keep = _lead(
        conn, "Initech", "Platform Engineer", message_id="gmail-keep", body=NOTICE, reply_to="keep@reply.linkedin.com"
    )
    absorb = _lead(
        conn, "Globex", "Platform Engineer", message_id="gmail-old", body=NOTICE, reply_to="abc@reply.linkedin.com"
    )

    _copy_reply_to(conn, keep, absorb)

    kept = conn.execute("SELECT linkedin_reply_to FROM job_contacts WHERE job_key = ?", (keep,)).fetchone()
    assert kept["linkedin_reply_to"] == "keep@reply.linkedin.com"
