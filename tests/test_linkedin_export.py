"""LOG-3 / LOG-6 / MAT-7: importing LinkedIn's own data export.

Every person, link and message here is made up."""

from __future__ import annotations

import csv
import hashlib
import io
import zipfile
from pathlib import Path

import pytest

import importlib.util

from job_tracker.cli.import_linkedin_export import main
from job_tracker.pipeline import db_lock
from job_tracker.pipeline.conversations import fill_inferred_reply
from job_tracker.pipeline.linkedin_export import (
    EXPORT_ID_PREFIX,
    ExportFormatError,
    apply_plan,
    parse_export,
    plan_import,
    read_export,
)
from job_tracker.pipeline.models import JobContact, JobConversation, JobLead, normalize_key
from job_tracker.pipeline.store import (
    INFERRED_REPLY_PREFIX,
    add_job_contact,
    add_job_conversation,
    connect,
    save_lead_contact,
    upsert_lead,
)

HEADER = [
    "CONVERSATION ID",
    "CONVERSATION TITLE",
    "FROM",
    "SENDER PROFILE URL",
    "TO",
    "RECIPIENT PROFILE URLS",
    "DATE",
    "SUBJECT",
    "CONTENT",
    "FOLDER",
]
ME = ("Alex Owner", "https://www.linkedin.com/in/alex-owner")
PAT = ("Pat Example", "https://www.linkedin.com/in/pat-example")
SAM = ("Sam Sample", "https://www.linkedin.com/in/sam-sample")
THREAD_A = "2-RXhhbXBsZVRocmVhZEFBQUFBQUFBQUFBQUFBQUFBQUFBQUFBQUFBQUE=="
THREAD_B = "2-RXhhbXBsZVRocmVhZEJCQkJCQkJCQkJCQkJCQkJCQkJCQkJCQkJCQkI=="
THREAD_C = "2-RXhhbXBsZVRocmVhZENDQ0NDQ0NDQ0NDQ0NDQ0NDQ0NDQ0NDQ0NDQ0M=="
KEY = normalize_key("Acme", "Data Engineer")

PITCH = "Hi Alex, I have a remote Data Engineer role with a healthcare client. Are you open to a quick chat?"
REPLY = "Thanks Pat. Could you share the job description and whether it is W2?"
ANSWER = "It is W2 and fully remote. I will send the description today."


def msg(thread, sender, recipient, date, content, subject=""):
    return [thread, "", sender[0], sender[1], recipient[0], recipient[1], date, subject, content, "INBOX"]


def csv_text(rows, header=HEADER):
    out = io.StringIO()
    writer = csv.writer(out)
    writer.writerow(header)
    writer.writerows(rows)
    return out.getvalue()


def pat_thread(thread=THREAD_A):
    return [
        msg(thread, PAT, ME, "2026-11-02 15:00:00 UTC", PITCH, "Data Engineer role"),
        msg(thread, ME, PAT, "2026-11-02 16:05:00 UTC", REPLY),
        msg(thread, PAT, ME, "2026-11-02 17:10:00 UTC", ANSWER),
    ]


def sam_thread():
    """A second conversation, so the file shows who the account owner is."""
    return [msg(THREAD_C, SAM, ME, "2026-10-01 12:00:00 UTC", "Hello Alex, are you looking at new roles?")]


def notice_body(thread, text):
    return (
        "Pat Example\n        Reply\n"
        f"        https://www.linkedin.com/messaging/thread/{thread}/\n\n{text}\n\n"
        "----------------------------------------\nYou are receiving LinkedIn notification emails.\n"
    )


@pytest.fixture()
def conn(tmp_path: Path):
    c = connect(tmp_path / "leads.db")
    upsert_lead(c, JobLead(company="Acme", title="Data Engineer", source_message_id="s", source_label="linkedin_message"))
    yield c
    c.close()


def rows(conn, key=KEY):
    return conn.execute(
        "SELECT * FROM job_conversations WHERE job_key = ? ORDER BY occurred_at, id", (key,)
    ).fetchall()


def waiting(conn, key=KEY):
    return conn.execute(
        "SELECT awaiting_response_since FROM job_leads WHERE normalized_key = ?", (key,)
    ).fetchone()[0]


def run(conn, export_rows, **kw):
    plan = plan_import(conn, parse_export(csv_text(export_rows)), **kw)
    apply_plan(conn, plan)
    return plan


def add_notice(conn, mid, thread, text, at, summary="Data Engineer role"):
    return add_job_conversation(
        conn,
        JobConversation(
            job_key=KEY, message_id=mid, direction="inbound", channel="email",
            summary=summary, body_text=notice_body(thread, text), occurred_at=at,
        ),
    )


# --- matching (MAT-7) -------------------------------------------------------


def test_matches_by_thread_link_and_writes_both_sides(conn):
    # No contact is on file: only the thread link ties the conversation to the lead.
    add_notice(conn, "n0", THREAD_A, "An earlier note on this thread that the export does not hold.", "2026-10-20T09:00:00+00:00")
    plan = run(conn, pat_thread() + sam_thread())

    result = next(r for r in plan.results if r.conversation_id == THREAD_A)
    assert (result.match.outcome, result.match.how, result.match.job_key) == ("matched", "thread", KEY)
    imported = [r for r in rows(conn) if r["message_id"].startswith(EXPORT_ID_PREFIX)]
    assert [(r["direction"], r["channel"], r["body_text"], r["occurred_at"]) for r in imported] == [
        ("inbound", "linkedin", PITCH, "2026-11-02T15:00:00+00:00"),
        ("outbound", "linkedin", REPLY, "2026-11-02T16:05:00+00:00"),
        ("inbound", "linkedin", ANSWER, "2026-11-02T17:10:00+00:00"),
    ]
    assert imported[0]["summary"] == "Data Engineer role"
    assert all(len(r["message_id"]) == len(EXPORT_ID_PREFIX) + 64 for r in imported)
    counts = plan.counts()
    assert (counts["conversations"], counts["matched"], counts["unmatched"]) == (2, 1, 1)
    assert (counts["outbound_to_add"], counts["inbound_to_add"]) == (1, 2)


def test_matches_by_profile_link_on_a_contact(conn):
    contact_id = save_lead_contact(conn, KEY, name="P. Example", linkedin_url="linkedin.com/in/Pat-Example/")
    plan = run(conn, pat_thread() + sam_thread())
    result = next(r for r in plan.results if r.conversation_id == THREAD_A)
    assert (result.match.outcome, result.match.how) == ("matched", "profile")
    assert {r["contact_id"] for r in rows(conn)} == {contact_id}


def test_matches_by_name_when_only_one_lead_has_that_contact(conn):
    contact_id = add_job_contact(conn, JobContact(job_key=KEY, name="Pat Example, PhD", email="pat@agency.example"))
    plan = run(conn, pat_thread() + sam_thread())
    result = next(r for r in plan.results if r.conversation_id == THREAD_A)
    assert (result.match.outcome, result.match.how) == ("matched", "name")
    assert len(rows(conn)) == 3
    assert {r["contact_id"] for r in rows(conn)} == {contact_id}


def test_one_word_name_is_not_enough_to_match(conn):
    add_job_contact(conn, JobContact(job_key=KEY, name="Pat"))
    plan = run(conn, [msg(THREAD_A, ("Pat", ""), ME, "2026-11-02 15:00:00 UTC", PITCH)] + sam_thread())
    assert plan.counts()["matched"] == 0
    assert rows(conn) == []


def test_same_name_on_two_leads_is_ambiguous_and_skipped(conn):
    other = normalize_key("Globex", "Platform Engineer")
    upsert_lead(conn, JobLead(company="Globex", title="Platform Engineer", source_message_id="s2", source_label="linkedin_message"))
    add_job_contact(conn, JobContact(job_key=KEY, name="Pat Example"))
    add_job_contact(conn, JobContact(job_key=other, name="Pat Example"))
    plan = run(conn, pat_thread() + sam_thread())

    result = next(r for r in plan.results if r.conversation_id == THREAD_A)
    assert result.match.outcome == "ambiguous"
    assert set(result.match.candidates) == {KEY, other}
    assert result.new_rows == []
    assert rows(conn) == [] and rows(conn, other) == []
    assert plan.counts()["ambiguous"] == 1


def test_a_lead_marked_duplicate_of_the_other_candidate_is_dropped(conn):
    twin = normalize_key("Acme", "Data Engineer (Remote)")
    upsert_lead(conn, JobLead(company="Acme", title="Data Engineer (Remote)", source_message_id="s2", source_label="linkedin_message"))
    conn.execute("UPDATE job_leads SET duplicate_of_key = ? WHERE normalized_key = ?", (KEY, twin))
    conn.commit()
    add_job_contact(conn, JobContact(job_key=KEY, name="Pat Example"))
    add_job_contact(conn, JobContact(job_key=twin, name="Pat Example"))
    plan = run(conn, pat_thread() + sam_thread())
    result = next(r for r in plan.results if r.conversation_id == THREAD_A)
    assert (result.match.outcome, result.match.job_key) == ("matched", KEY)


def test_thread_link_on_two_leads_is_ambiguous_even_with_a_unique_name(conn):
    other = normalize_key("Globex", "Platform Engineer")
    upsert_lead(conn, JobLead(company="Globex", title="Platform Engineer", source_message_id="s2", source_label="linkedin_message"))
    add_job_contact(conn, JobContact(job_key=KEY, name="Pat Example"))
    for key, mid in ((KEY, "n1"), (other, "n2")):
        add_job_conversation(
            conn,
            JobConversation(job_key=key, message_id=mid, direction="inbound", summary=f"role {mid}",
                            body_text=notice_body(THREAD_A, f"note {mid}"), occurred_at="2026-09-01T00:00:00+00:00"),
        )
    plan = run(conn, pat_thread() + sam_thread())
    result = next(r for r in plan.results if r.conversation_id == THREAD_A)
    assert (result.match.outcome, result.match.how) == ("ambiguous", "thread")


def test_no_match_writes_nothing_and_never_creates_a_lead(conn):
    leads_before = conn.execute("SELECT COUNT(*) FROM job_leads").fetchone()[0]
    plan = run(conn, pat_thread() + sam_thread())
    assert plan.counts()["unmatched"] == 2 and plan.counts()["matched"] == 0
    assert conn.execute("SELECT COUNT(*) FROM job_leads").fetchone()[0] == leads_before
    assert conn.execute("SELECT COUNT(*) FROM job_conversations").fetchone()[0] == 0
    assert conn.execute("SELECT COUNT(*) FROM job_contacts").fetchone()[0] == 0


def test_group_conversation_does_not_match_by_name(conn):
    add_job_contact(conn, JobContact(job_key=KEY, name="Pat Example"))
    group = [
        msg(THREAD_B, PAT, ("Alex Owner,Sam Sample", f"{ME[1]},{SAM[1]}"), "2026-11-02 15:00:00 UTC", PITCH),
        msg(THREAD_B, SAM, ("Alex Owner,Pat Example", f"{ME[1]},{PAT[1]}"), "2026-11-02 15:05:00 UTC", "Adding my thoughts here."),
    ]
    plan = run(conn, group + sam_thread(), me="Alex Owner")
    assert next(r for r in plan.results if r.conversation_id == THREAD_B).match.outcome == "unmatched"


# --- writing rows (LOG-6) ---------------------------------------------------


def test_reimport_and_a_later_overlapping_export_add_nothing_twice(conn):
    add_job_contact(conn, JobContact(job_key=KEY, name="Pat Example"))
    run(conn, pat_thread() + sam_thread())
    again = run(conn, pat_thread() + sam_thread())
    assert again.new_rows == [] and again.counts()["already_imported"] == 3
    assert len(rows(conn)) == 3

    later = pat_thread() + [msg(THREAD_A, ME, PAT, "2026-11-03 09:00:00 UTC", "Got it, thank you.")] + sam_thread()
    third = run(conn, later)
    assert [(r.direction, r.body_text) for r in third.new_rows] == [("outbound", "Got it, thank you.")]
    assert len(rows(conn)) == 4
    assert len({r["message_id"] for r in rows(conn)}) == 4


def test_reimport_survives_a_change_in_how_the_sender_is_written(conn):
    add_job_contact(conn, JobContact(job_key=KEY, name="Pat Example"))
    run(conn, pat_thread() + sam_thread())
    renamed = ("Pat Example", "https://www.linkedin.com/in/pat-example-2026")
    moved = [
        msg(THREAD_A, renamed, ME, "2026-11-02 15:00:00 UTC", PITCH, "Data Engineer role"),
        msg(THREAD_A, ME, renamed, "2026-11-02 16:05:00 UTC", REPLY),
        msg(THREAD_A, renamed, ME, "2026-11-02 17:10:00 UTC", ANSWER),
        # The same words again an hour later are a second message.
        msg(THREAD_A, renamed, ME, "2026-11-02 18:10:00 UTC", ANSWER),
    ]
    plan = run(conn, moved + sam_thread())
    assert [(r.direction, r.occurred_at) for r in plan.new_rows] == [("inbound", "2026-11-02T18:10:00+00:00")]
    assert len(rows(conn)) == 4


def test_message_already_logged_from_a_notification_is_not_added_again(conn):
    # Stamped at scan time, three hours after the message was really sent.
    add_notice(conn, "n1", THREAD_A, PITCH, "2026-11-02T18:00:00+00:00")
    plan = run(conn, pat_thread() + sam_thread())

    assert plan.counts()["already_present"] == 1
    assert [(r.direction, r.body_text) for r in plan.new_rows] == [("outbound", REPLY), ("inbound", ANSWER)]
    inbound = [r for r in rows(conn) if r["direction"] == "inbound"]
    assert sorted(r["message_id"].split(":")[0] for r in inbound) == ["linkedin-export", "n1"]


def test_text_already_logged_with_message_sent_is_not_added_again(conn):
    add_notice(conn, "n1", THREAD_A, PITCH, "2026-11-02T15:01:00+00:00")
    add_job_conversation(
        conn,
        JobConversation(job_key=KEY, message_id="status-sent:1", direction="outbound", channel="linkedin",
                        summary="Reply sent", body_text=f"  {REPLY.upper()}\n", occurred_at="2026-11-02T16:07:00+00:00"),
    )
    plan = run(conn, pat_thread() + sam_thread())
    assert [r.direction for r in plan.new_rows] == ["inbound"]
    assert [r["message_id"] for r in rows(conn) if r["direction"] == "outbound"] == ["status-sent:1"]


def test_same_text_stored_before_the_message_was_sent_is_a_different_message(conn):
    add_notice(conn, "n1", THREAD_A, PITCH, "2026-10-25T15:00:00+00:00")
    plan = run(conn, pat_thread() + sam_thread())
    assert plan.counts()["already_present"] == 0
    assert len([r for r in rows(conn) if r["direction"] == "inbound"]) == 3


def test_real_reply_replaces_the_inferred_reply(conn):
    add_notice(conn, "n1", THREAD_A, PITCH, "2026-11-02T15:02:00+00:00")
    add_notice(conn, "n2", THREAD_A, ANSWER, "2026-11-02T17:12:00+00:00", summary="Message replied: Data Engineer role")
    before = rows(conn)
    assert [r["message_id"] for r in before if r["direction"] == "outbound"] == [f"{INFERRED_REPLY_PREFIX}n2"]

    plan = run(conn, pat_thread() + sam_thread())

    assert plan.counts()["inferred_replies_replaced"] == 1
    outbound = [r for r in rows(conn) if r["direction"] == "outbound"]
    assert [(r["body_text"], r["occurred_at"]) for r in outbound] == [(REPLY, "2026-11-02T16:05:00+00:00")]
    assert outbound[0]["message_id"].startswith(EXPORT_ID_PREFIX)
    # Both notices were already on the lead, so no inbound row is added.
    assert [r["message_id"] for r in rows(conn) if r["direction"] == "inbound"] == ["n1", "n2"]
    assert waiting(conn) is None


def test_inferred_reply_with_pasted_text_is_still_replaced_not_doubled(conn):
    # CONV-4 lets the page paste text onto the inferred row; that row keeps its
    # guessed time, so the real message must replace it, not sit beside it.
    add_notice(conn, "n1", THREAD_A, PITCH, "2026-11-02T15:02:00+00:00")
    add_notice(conn, "n2", THREAD_A, ANSWER, "2026-11-02T17:12:00+00:00", summary="Message replied: Data Engineer role")
    inferred = next(r for r in rows(conn) if r["direction"] == "outbound")
    fill_inferred_reply(conn, KEY, inferred["id"], "Thanks Pat, can you send the description?")

    plan = run(conn, pat_thread() + sam_thread())

    assert plan.counts()["inferred_replies_replaced"] == 1
    outbound = [r for r in rows(conn) if r["direction"] == "outbound"]
    assert [(r["body_text"], r["occurred_at"]) for r in outbound] == [(REPLY, "2026-11-02T16:05:00+00:00")]


def test_inferred_reply_found_by_thread_link_when_the_notice_text_differs(conn):
    add_notice(conn, "n1", THREAD_A, PITCH, "2026-11-02T15:02:00+00:00")
    add_notice(conn, "n2", THREAD_A, "A preview that LinkedIn cut short...", "2026-11-02T17:12:00+00:00",
               summary="Message replied: Data Engineer role")
    plan = run(conn, pat_thread() + sam_thread())
    assert plan.counts()["inferred_replies_replaced"] == 1
    assert [r["body_text"] for r in rows(conn) if r["direction"] == "outbound"] == [REPLY]


def test_inferred_reply_stays_when_the_export_ends_before_that_turn(conn):
    add_notice(conn, "n1", THREAD_A, PITCH, "2026-11-02T15:02:00+00:00")
    add_notice(conn, "n2", THREAD_A, ANSWER, "2026-11-02T17:12:00+00:00", summary="Message replied: Data Engineer role")
    # This export was requested before Alex replied: it holds the pitch only.
    plan = run(conn, pat_thread()[:1] + sam_thread())
    assert plan.counts()["inferred_replies_replaced"] == 0
    assert [r["message_id"] for r in rows(conn) if r["direction"] == "outbound"] == [f"{INFERRED_REPLY_PREFIX}n2"]


# --- whose turn (TURN-1, TURN-3) --------------------------------------------


def test_newest_imported_outbound_starts_the_wait_clock(conn):
    add_job_contact(conn, JobContact(job_key=KEY, name="Pat Example"))
    thread = pat_thread() + [msg(THREAD_A, ME, PAT, "2026-11-03 09:00:00 UTC", "Got it, thank you.")]
    plan = run(conn, thread + sam_thread())
    assert plan.turns == {KEY: "2026-11-03T09:00:00+00:00"}
    assert waiting(conn) == "2026-11-03T09:00:00+00:00"


def test_newest_imported_inbound_clears_the_wait_clock(conn):
    add_job_contact(conn, JobContact(job_key=KEY, name="Pat Example"))
    conn.execute("UPDATE job_leads SET awaiting_response_since = '2026-11-01T00:00:00+00:00' WHERE normalized_key = ?", (KEY,))
    conn.commit()
    run(conn, pat_thread() + sam_thread())
    assert waiting(conn) is None


def test_older_imported_messages_leave_the_wait_clock_alone(conn):
    add_job_contact(conn, JobContact(job_key=KEY, name="Pat Example"))
    # 12:00 at -06:00 is 18:00 UTC: newer than every exported message, though
    # as a string it sorts before "2026-11-02T15:00:00+00:00".
    add_job_conversation(
        conn,
        JobConversation(job_key=KEY, message_id="sent-1", direction="outbound", channel="email",
                        summary="Follow-up", body_text="Checking in on the role.", occurred_at="2026-11-02T12:00:00-06:00"),
    )
    assert waiting(conn) == "2026-11-02T12:00:00-06:00"
    plan = run(conn, pat_thread() + sam_thread())
    assert plan.turns == {}
    assert waiting(conn) == "2026-11-02T12:00:00-06:00"
    assert len(plan.new_rows) == 3


# --- reading the file -------------------------------------------------------


def test_missing_column_fails_with_a_clear_message():
    header = [h for h in HEADER if h != "CONTENT"]
    with pytest.raises(ExportFormatError) as err:
        parse_export(csv_text([["x"] * len(header)], header=header))
    assert "Missing column(s): CONTENT" in str(err.value)
    assert "CONVERSATION ID" in str(err.value)


def test_a_file_that_is_not_the_messages_export_fails_clearly():
    with pytest.raises(ExportFormatError) as err:
        parse_export("First Name,Last Name,Company\nPat,Example,Agency\n")
    assert "CONVERSATION ID" in str(err.value) and "FIRST NAME" in str(err.value)


def test_columns_are_read_by_name_in_any_order_and_case(conn):
    add_job_contact(conn, JobContact(job_key=KEY, name="Pat Example"))
    order = [9, 8, 7, 6, 5, 4, 3, 2, 1, 0]
    header = ["﻿" + HEADER[9].lower()] + [HEADER[i].title() for i in order[1:]]
    data = [[row[i] for i in order] for row in pat_thread() + sam_thread()]
    plan = plan_import(conn, parse_export(csv_text(data, header=header)))
    assert plan.counts()["matched"] == 1 and len(plan.new_rows) == 3


def test_optional_columns_may_be_absent(conn):
    add_job_contact(conn, JobContact(job_key=KEY, name="Pat Example"))
    keep = [HEADER.index(c) for c in ("CONVERSATION ID", "FROM", "TO", "DATE", "CONTENT")]
    data = [[row[i] for i in keep] for row in pat_thread() + sam_thread()]
    export = parse_export(csv_text(data, header=[HEADER[i] for i in keep]))
    assert "SENDER PROFILE URL" in export.missing_optional
    plan = plan_import(conn, export)
    assert [r.direction for r in plan.new_rows] == ["inbound", "outbound", "inbound"]
    assert plan.new_rows[0].summary == PITCH[:80]


def test_drafts_bad_rows_and_html_content(conn):
    add_job_contact(conn, JobContact(job_key=KEY, name="Pat Example"))
    header = HEADER + ["IS MESSAGE DRAFT"]
    data = [
        msg(THREAD_A, PAT, ME, "2026-11-02 15:00:00 UTC", "<p>Hi Alex,</p><p>Remote <b>Data Engineer</b> role.</p>") + ["No"],
        msg(THREAD_A, ME, PAT, "2026-11-02 16:00:00 UTC", "an unsent draft") + ["Yes"],
        msg(THREAD_A, ME, PAT, "not a date", "a row with no usable date") + ["No"],
        msg(THREAD_C, SAM, ME, "2026-10-01T12:00:00Z", "Hello Alex.") + ["No"],
    ]
    export = parse_export(csv_text(data, header=header))
    assert (len(export.messages), export.drafts, export.unreadable_rows) == (2, 1, 1)
    plan = plan_import(conn, export)
    assert [r.body_text for r in plan.new_rows] == ["Hi Alex,\n\nRemote Data Engineer role."]


def test_single_conversation_needs_me(conn):
    add_job_contact(conn, JobContact(job_key=KEY, name="Pat Example"))
    export = parse_export(csv_text(pat_thread()))
    with pytest.raises(ExportFormatError, match="--me"):
        plan_import(conn, export)
    by_name = plan_import(conn, export, me="alex owner")
    by_link = plan_import(conn, export, me="https://www.linkedin.com/in/alex-owner/")
    for plan in (by_name, by_link):
        assert [r.direction for r in plan.new_rows] == ["inbound", "outbound", "inbound"]


def test_reads_the_export_zip_and_the_unzipped_folder(tmp_path):
    text = csv_text(pat_thread() + sam_thread())
    archive = tmp_path / "export.zip"
    with zipfile.ZipFile(archive, "w") as zf:
        zf.writestr("Connections.csv", "First Name,Last Name\n")
        zf.writestr("messages.csv", "﻿" + text)
    assert len(read_export(archive).messages) == 4

    (tmp_path / "messages.csv").write_text(text, encoding="utf-8")
    assert len(read_export(tmp_path).messages) == 4

    empty = tmp_path / "other.zip"
    with zipfile.ZipFile(empty, "w") as zf:
        zf.writestr("Connections.csv", "First Name,Last Name\n")
    with pytest.raises(ExportFormatError, match="no messages.csv"):
        read_export(empty)
    with pytest.raises(ExportFormatError, match="No such file"):
        read_export(tmp_path / "missing.csv")


# --- the command ------------------------------------------------------------


def _db_with_contact(tmp_path):
    db = tmp_path / "leads.db"
    c = connect(db)
    upsert_lead(c, JobLead(company="Acme", title="Data Engineer", source_message_id="s", source_label="linkedin_message"))
    add_job_contact(c, JobContact(job_key=KEY, name="Pat Example"))
    c.close()
    export = tmp_path / "messages.csv"
    export.write_text(csv_text(pat_thread() + sam_thread()), encoding="utf-8")
    return db, export


def _digest(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def test_dry_run_is_the_default_and_writes_nothing(tmp_path, capsys):
    db, export = _db_with_contact(tmp_path)
    before = _digest(db)
    assert main([str(export), "--db", str(db), "--details"]) == 0
    out = capsys.readouterr().out
    assert "outbound rows would be added: 1" in out and "inbound rows would be added: 2" in out
    assert "Dry run: nothing was written" in out
    assert f"matched by name: Pat Example -> {KEY}" in out and "no lead: Sam Sample" in out
    assert _digest(db) == before
    c = connect(db)
    assert c.execute("SELECT COUNT(*) FROM job_conversations").fetchone()[0] == 0
    c.close()


def test_write_flag_imports_and_a_second_run_adds_nothing(tmp_path, capsys):
    db, export = _db_with_contact(tmp_path)
    assert main([str(export), "--db", str(db), "--write"]) == 0
    assert "outbound rows added: 1" in capsys.readouterr().out
    assert main([str(export), "--db", str(db), "--write"]) == 0
    assert "already imported from an earlier export: 3" in capsys.readouterr().out
    c = connect(db)
    assert c.execute("SELECT COUNT(*) FROM job_conversations").fetchone()[0] == 3
    c.close()


def _script():
    path = Path(__file__).resolve().parents[1] / "scripts" / "import_linkedin_export.py"
    spec = importlib.util.spec_from_file_location("import_linkedin_export_script", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _count(db):
    c = connect(db)
    try:
        return c.execute("SELECT COUNT(*) FROM job_conversations").fetchone()[0]
    finally:
        c.close()


def test_script_write_takes_the_shared_lock_and_a_dry_run_does_not(tmp_path, capsys):
    db, export = _db_with_contact(tmp_path)
    lock = tmp_path / "db.lock"
    script = _script()
    held = db_lock.acquire(lock)
    try:
        busy = script.main([str(export), "--db", str(db), "--write", "--lock", str(lock), "--wait-lock-seconds", "0"])
        assert busy == db_lock.LOCK_BUSY_EXIT_CODE
        assert "busy" in capsys.readouterr().err
        assert _count(db) == 0
        # A dry run never needs the lock.
        assert script.main([str(export), "--db", str(db), "--lock", str(lock)]) == 0
        assert "Dry run" in capsys.readouterr().out
    finally:
        db_lock.release(held)
    assert script.main([str(export), "--db", str(db), "--write", "--lock", str(lock)]) == 0
    assert _count(db) == 3
    # Released afterwards: the next writer gets it at once.
    again = db_lock.acquire(lock)
    assert again is not None
    db_lock.release(again)


def test_a_failed_write_changes_nothing(tmp_path, capsys):
    db, _ = _db_with_contact(tmp_path)
    single = tmp_path / "single.csv"
    single.write_text(csv_text(pat_thread()), encoding="utf-8")
    assert main([str(single), "--db", str(db), "--write"]) == 2
    assert "--me" in capsys.readouterr().err
    assert _count(db) == 0
    assert main([str(single), "--db", str(db), "--write", "--me", "Alex Owner"]) == 0
    assert _count(db) == 3


def test_command_reports_a_malformed_file_and_a_missing_db(tmp_path, capsys):
    db, _ = _db_with_contact(tmp_path)
    bad = tmp_path / "bad.csv"
    bad.write_text("CONVERSATION ID,FROM,TO,DATE\nx,a,b,c\n", encoding="utf-8")
    assert main([str(bad), "--db", str(db)]) == 2
    assert "Missing column(s): CONTENT" in capsys.readouterr().err
    assert main([str(bad), "--db", str(tmp_path / "none.db")]) == 1
    assert "No leads DB" in capsys.readouterr().err
