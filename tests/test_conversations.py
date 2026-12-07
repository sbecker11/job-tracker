"""CONV-1 to CONV-3: the Conversations view's threads, and the paste that
gives an inferred LinkedIn reply its text."""

from __future__ import annotations

import importlib.util
import json
import sys
import threading
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path
from urllib.parse import quote

import pytest

from job_tracker.pipeline.conversations import (
    FillReplyError,
    conversation_threads,
    fill_inferred_reply,
    thread_compose,
)
from job_tracker.pipeline.logged_send import LoggedSendError, apply_logged_send
from job_tracker.pipeline.models import JobContact, JobConversation, JobLead, normalize_key
from job_tracker.pipeline.pending_workflow import personal_recruiter_messages, unanswered_personal_message
from job_tracker.pipeline.store import (
    INFERRED_REPLY_PREFIX,
    add_job_contact,
    add_job_conversation,
    advance_status,
    connect,
    mark_lead_deleted,
    upsert_lead,
)

THREAD_URL = "https://www.linkedin.com/messaging/thread/2-abcDEF123/"
PITCH = "Hi Shawn, I have a Data Engineer role with a client of ours. Are you open to a quick chat?"
REPLY = "Thanks Shawn, the client is Acme and it is fully remote on W2."


@pytest.fixture()
def db(tmp_path: Path) -> Path:
    return tmp_path / "leads.db"


@pytest.fixture()
def conn(db: Path):
    c = connect(db)
    yield c
    c.close()


def _lead(conn, company: str, title: str = "Data Engineer", *, label: str = "linkedin_message", status: str = "new") -> str:
    upsert_lead(conn, JobLead(company=company, title=title, source_message_id=f"s-{company}", source_label=label))
    key = normalize_key(company, title)
    if status != "new":
        advance_status(conn, key, status, force=True)
    return key


def _contact(conn, key: str, name: str = "Pat Example", email: str = "", **extra) -> int:
    return add_job_contact(conn, JobContact(job_key=key, name=name, email=email, **extra))


def _msg(conn, key: str, mid: str, direction: str, at: str, *, body: str = "", summary: str = "",
         channel: str = "linkedin", contact_id: int | None = None) -> int:
    return add_job_conversation(
        conn,
        JobConversation(
            job_key=key, message_id=mid, direction=direction, channel=channel, contact_id=contact_id,
            summary=summary or f"{direction} {mid}", body_text=body or f"text of {mid}", occurred_at=at,
        ),
    )


def _keys(threads: list[dict]) -> list[str]:
    return [t["normalizedKey"] for t in threads]


def test_threads_are_listed_newest_message_first(conn):
    old = _lead(conn, "Acme")
    new = _lead(conn, "Globex")
    _msg(conn, old, "a1", "inbound", "2026-11-01T10:00:00+00:00", contact_id=_contact(conn, old))
    _msg(conn, new, "g1", "inbound", "2026-11-03T10:00:00+00:00", contact_id=_contact(conn, new, "Sam Example"))
    threads = conversation_threads(conn, with_messages=False)
    assert _keys(threads) == [new, old]
    assert "messages" not in threads[0]
    assert threads[0]["contactName"] == "Sam Example"
    assert threads[0]["company"] == "Globex" and threads[0]["status"] == "new"


def test_linkedin_footer_is_not_shown_in_a_thread_or_in_their_message(conn):
    """CARD-20: the thread and the reply form show the message without LinkedIn's footer."""
    key = _lead(conn, "Acme")
    footer = (
        "----------------------------------------\n"
        "This email was intended for Shawn Becker (Senior Software & Data Engineer)\n"
        "Learn why we included this: https://www.linkedin.com/help/linkedin/answer/4788?midToken=AAAA1111\n"
        "You are receiving LinkedIn notification emails.\n"
        "Unsubscribe: https://www.linkedin.com/comm/mypreferences/u/emailunsub?midToken=AAAA1111\n"
        "Help: https://www.linkedin.com/help/linkedin/answer/67?midToken=AAAA1111\n"
        "© 2026 LinkedIn Corporation, 1000 West Maude Avenue, Sunnyvale, CA 94085.\n"
        "LinkedIn and the LinkedIn logo are registered trademarks of LinkedIn."
    )
    _msg(conn, key, "a1", "inbound", "2026-11-01T10:00:00+00:00", body=f"{PITCH}\n\n{footer}",
         contact_id=_contact(conn, key))
    (thread,) = conversation_threads(conn, job_key=key)
    assert [m["body"] for m in thread["messages"]] == [PITCH]
    assert thread_compose(conn, key)["theirMessage"] == PITCH


def test_times_are_compared_as_datetimes_not_strings(conn):
    """TURN-3: 09:30-06:00 is 15:30 UTC, after 14:00+00:00, though it sorts first as text."""
    key = _lead(conn, "Acme")
    cid = _contact(conn, key)
    _msg(conn, key, "late", "outbound", "2026-11-02T09:30:00-06:00")
    _msg(conn, key, "early", "inbound", "2026-11-02T14:00:00+00:00", contact_id=cid)
    other = _lead(conn, "Globex")
    _msg(conn, other, "g1", "inbound", "2026-11-02T15:00:00+00:00", contact_id=_contact(conn, other))
    threads = conversation_threads(conn)
    assert _keys(threads) == [key, other]
    thread = threads[0]
    assert [m["body"] for m in thread["messages"]] == ["text of early", "text of late"]
    assert thread["newestDirection"] == "outbound"
    assert thread["newestAt"] == "2026-11-02T09:30:00-06:00"


def test_a_thread_holds_both_sides_across_channels(conn):
    key = _lead(conn, "Acme")
    cid = _contact(conn, key, email="pat@agency.example")
    _msg(conn, key, "m1", "inbound", "2026-11-01T10:00:00+00:00", body=PITCH, contact_id=cid)
    _msg(conn, key, "m2", "outbound", "2026-11-01T11:00:00+00:00", body="Hi Pat, happy to talk.", channel="email")
    _msg(conn, key, "m3", "inbound", "2026-11-01T12:00:00+00:00", body=REPLY, channel="email", contact_id=cid)
    (thread,) = conversation_threads(conn)
    assert [(m["direction"], m["channel"], m["from"]) for m in thread["messages"]] == [
        ("inbound", "linkedin", "Pat Example"),
        ("outbound", "email", "You"),
        ("inbound", "email", "Pat Example"),
    ]
    assert thread["messageCount"] == 3
    assert thread["messages"][0]["body"] == PITCH


def test_digests_and_auto_acknowledgements_stay_out(conn):
    key = _lead(conn, "Acme")
    cid = _contact(conn, key)
    _msg(conn, key, "m1", "inbound", "2026-11-01T10:00:00+00:00", body=PITCH, contact_id=cid)
    _msg(conn, key, "d1", "inbound", "2026-11-02T10:00:00+00:00", summary="New jobs for you", body="Job alert: 12 roles")
    _msg(conn, key, "k1", "inbound", "2026-11-03T10:00:00+00:00", summary="Thank you for applying", body="We received your application.")
    digest_only = _lead(conn, "Initech", label="link-only-digest")
    _msg(conn, digest_only, "d2", "inbound", "2026-11-04T10:00:00+00:00", summary="Jobs you don't want to miss", body="Job alert")
    (thread,) = conversation_threads(conn)
    assert thread["normalizedKey"] == key
    assert [m["body"] for m in thread["messages"]] == [PITCH]
    assert thread["newestAt"] == "2026-11-01T10:00:00+00:00"


def test_job_alert_mail_on_a_job_board_lead_is_not_a_conversation(conn):
    """The looser "not a digest" test would list it; the personal rule (LIFE-8) does not."""
    key = _lead(conn, "Initech", label="single-jd")
    cid = _contact(conn, key, name="", email="jobs-noreply@linkedin.com")
    _msg(conn, key, "j1", "inbound", "2026-11-01T10:00:00+00:00", body="Senior Engineer at Initech", channel="email", contact_id=cid)
    assert conversation_threads(conn) == []
    assert personal_recruiter_messages(conn, key) == []


def test_unanswered_flag_follows_the_personal_message_owner(conn):
    key = _lead(conn, "Acme")
    cid = _contact(conn, key)
    _msg(conn, key, "m1", "inbound", "2026-11-01T10:00:00+00:00", body=PITCH, contact_id=cid)
    (thread,) = conversation_threads(conn, with_messages=False)
    assert thread["unanswered"] is True
    assert unanswered_personal_message(conn, key) is not None
    _msg(conn, key, "m2", "outbound", "2026-11-01T11:00:00+00:00", body="Hi Pat, happy to talk.")
    (thread,) = conversation_threads(conn, with_messages=False)
    assert thread["unanswered"] is False
    _msg(conn, key, "m3", "inbound", "2026-11-01T12:00:00+00:00", body=REPLY, contact_id=cid)
    (thread,) = conversation_threads(conn, with_messages=False)
    assert thread["unanswered"] is True
    assert thread["newestDirection"] == "inbound"


def test_leads_with_no_card_are_listed(conn):
    """Skipped and applied leads have no Clarify, Send résumé or Wait card."""
    skipped = _lead(conn, "Acme", status="skipped")
    _msg(conn, skipped, "a1", "inbound", "2026-11-01T10:00:00+00:00", body=PITCH, contact_id=_contact(conn, skipped))
    _msg(conn, skipped, "a2", "outbound", "2026-11-01T11:00:00+00:00", body="Hi Pat, not a fit this time.")
    applied = _lead(conn, "Globex", label="single-jd", status="applied")
    _msg(conn, applied, "g1", "outbound", "2026-11-02T11:00:00+00:00", body="Hi Sam, I applied today.", channel="email")
    threads = conversation_threads(conn, with_messages=False)
    assert [(t["normalizedKey"], t["status"]) for t in threads] == [(applied, "applied"), (skipped, "skipped")]


def test_a_deleted_lead_is_not_listed(conn):
    key = _lead(conn, "Acme")
    _msg(conn, key, "m1", "inbound", "2026-11-01T10:00:00+00:00", body=PITCH, contact_id=_contact(conn, key))
    mark_lead_deleted(conn, key)
    assert conversation_threads(conn) == []
    assert conversation_threads(conn, job_key=key) == []


def test_one_lead_with_nothing_said_yet_can_still_be_opened(conn):
    key = _lead(conn, "Globex", label="single-jd", status="applied")
    _contact(conn, key, "Sam Example", "sam@globex.example")
    assert conversation_threads(conn) == []
    (thread,) = conversation_threads(conn, job_key=key)
    assert thread["hasConversation"] is False
    assert thread["messages"] == []
    assert thread["newestAt"] == ""
    compose = thread_compose(conn, key)
    assert compose["draft"].startswith("Hi Sam,")
    assert compose["draft"].endswith("Best, Shawn\nshawn.becker@spexture.com")
    assert compose["replyPlan"]["routes"][0] == {"kind": "compose", "channel": "email", "to": "sam@globex.example"}


def test_automated_mail_is_marked_and_is_not_the_newest_message(conn):
    key = _lead(conn, "Acme")
    cid = _contact(conn, key)
    bot = _contact(conn, key, name="", email="no-reply@ats.example", role="company")
    _msg(conn, key, "m1", "inbound", "2026-11-01T10:00:00+00:00", body=PITCH, contact_id=cid)
    _msg(conn, key, "m2", "outbound", "2026-11-01T11:00:00+00:00", body="Hi Pat, happy to talk.")
    _msg(conn, key, "n1", "inbound", "2026-11-05T10:00:00+00:00", body="Your interview is confirmed.", channel="email", contact_id=bot)
    (thread,) = conversation_threads(conn)
    assert [m["automated"] for m in thread["messages"]] == [False, False, True]
    assert thread["messages"][2]["from"] == ""
    assert thread["newestAt"] == "2026-11-01T11:00:00+00:00"
    assert thread["newestDirection"] == "outbound"
    assert thread["messageCount"] == 2


def test_a_linkedin_thread_offers_only_linkedin_routes(conn):
    """ROUTE-3, through the same reply plan every card uses (ROUTE-1)."""
    key = _lead(conn, "Acme")
    cid = _contact(conn, key, linkedin_reply_to="abc123@reply.linkedin.com")
    _msg(conn, key, "m1", "inbound", "2026-11-01T10:00:00+00:00", body=f"{PITCH}\n{THREAD_URL}", contact_id=cid)
    (thread,) = conversation_threads(conn, with_messages=False)
    assert thread["channel"] == "linkedin"
    compose = thread_compose(conn, key)
    plan = compose["replyPlan"]
    assert plan["channel"] == "linkedin"
    assert plan["routes"] and all(r["channel"] == "linkedin" for r in plan["routes"])
    assert plan["routes"][0]["to"] == THREAD_URL
    assert compose["theirMessage"].startswith("Hi Shawn")
    assert thread_compose(conn, "missing::role") == {}


def _inferred_thread(conn) -> tuple[str, int]:
    key = _lead(conn, "Acme")
    cid = _contact(conn, key)
    _msg(conn, key, "m1", "inbound", "2026-10-16T19:41:00+00:00", summary="Data Engineer role", body=PITCH, contact_id=cid)
    _msg(conn, key, "m2", "inbound", "2026-10-22T16:10:00+00:00", summary="Message replied: Data Engineer role", body=REPLY, contact_id=cid)
    row = conn.execute(
        "SELECT id FROM job_conversations WHERE job_key = ? AND message_id = ?", (key, f"{INFERRED_REPLY_PREFIX}m2")
    ).fetchone()
    return key, row["id"]


def test_an_inferred_reply_with_no_text_is_marked_in_place(conn):
    key, row_id = _inferred_thread(conn)
    (thread,) = conversation_threads(conn)
    assert thread["textMissingCount"] == 1
    assert [(m["direction"], m["textMissing"]) for m in thread["messages"]] == [
        ("inbound", False),
        ("outbound", True),
        ("inbound", False),
    ]
    gap = thread["messages"][1]
    assert gap["id"] == row_id and gap["body"] == "" and gap["summary"] == ""


def test_pasting_the_text_fills_that_row_and_adds_no_second_one(db, conn):
    key, row_id = _inferred_thread(conn)
    before = conn.execute("SELECT awaiting_response_since FROM job_leads WHERE normalized_key = ?", (key,)).fetchone()[0]
    detail = apply_logged_send(
        db,
        {"scheme": "leadstatus", "key": key, "fill_reply": str(row_id), "sent_message": "Hi Pat,\n\nYes, happy to talk.\n"},
    )
    assert "reply text recorded" in detail
    outbound = conn.execute(
        "SELECT id, message_id, body_text, occurred_at FROM job_conversations WHERE job_key = ? AND direction = 'outbound'",
        (key,),
    ).fetchall()
    assert len(outbound) == 1
    assert outbound[0]["id"] == row_id
    assert outbound[0]["message_id"] == f"{INFERRED_REPLY_PREFIX}m2"
    assert outbound[0]["body_text"] == "Hi Pat,\n\nYes, happy to talk."
    assert outbound[0]["occurred_at"] == "2026-10-22T16:09:00+00:00"
    lead = conn.execute("SELECT status, awaiting_response_since FROM job_leads WHERE normalized_key = ?", (key,)).fetchone()
    assert lead["status"] == "new" and lead["awaiting_response_since"] == before
    (thread,) = conversation_threads(conn)
    assert thread["textMissingCount"] == 0
    assert thread["messages"][1]["body"] == "Hi Pat,\n\nYes, happy to talk."
    assert thread["messages"][1]["textMissing"] is False


def test_the_paste_is_refused_when_it_cannot_be_stored(db, conn):
    key, row_id = _inferred_thread(conn)
    sent = _msg(conn, key, "s9", "outbound", "2026-10-23T10:00:00+00:00", body="Hi Pat, following up.")
    with pytest.raises(LoggedSendError, match="Paste the text"):
        apply_logged_send(db, {"scheme": "leadstatus", "key": key, "fill_reply": str(row_id), "sent_message": "  "})
    with pytest.raises(LoggedSendError, match="not an inferred LinkedIn reply"):
        apply_logged_send(db, {"scheme": "leadstatus", "key": key, "fill_reply": str(sent), "sent_message": "text"})
    other = _lead(conn, "Globex")
    with pytest.raises(FillReplyError, match="not an inferred LinkedIn reply"):
        fill_inferred_reply(conn, other, row_id, "text")
    fill_inferred_reply(conn, key, row_id, "Hi Pat, yes.")
    with pytest.raises(FillReplyError, match="already has its text"):
        fill_inferred_reply(conn, key, row_id, "Hi Pat, a different text.")
    assert conn.execute("SELECT COUNT(*) FROM job_conversations WHERE job_key = ? AND direction = 'outbound'", (key,)).fetchone()[0] == 2


def test_message_sent_from_a_thread_logs_on_a_skipped_lead_without_reopening_it(db, conn):
    """The view's Message sent? is the LOG-1 path with the lead's own status."""
    key = _lead(conn, "Acme", status="skipped")
    _msg(conn, key, "m1", "inbound", "2026-11-01T10:00:00+00:00", body=PITCH, contact_id=_contact(conn, key))
    skipped_at = conn.execute("SELECT skipped_at FROM job_leads WHERE normalized_key = ?", (key,)).fetchone()[0]
    apply_logged_send(
        db,
        {"scheme": "leadstatus", "key": key, "status": "skipped", "sent_channel": "linkedin", "sent_message": "Hi Pat,\n\nThanks for the note.\n\nBest, Shawn"},
    )
    lead = conn.execute("SELECT status, skipped_at FROM job_leads WHERE normalized_key = ?", (key,)).fetchone()
    assert (lead["status"], lead["skipped_at"]) == ("skipped", skipped_at)
    (thread,) = conversation_threads(conn)
    assert thread["unanswered"] is False
    assert thread["messages"][-1]["direction"] == "outbound"
    assert thread["messages"][-1]["body"].startswith("Hi Pat,")


def _load_api():
    name = "find_mail_api_under_test"
    path = Path(__file__).resolve().parents[1] / "scripts" / "find_mail_api.py"
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


def _get(port: int, path: str) -> tuple[int, dict]:
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}{path}", timeout=10) as res:
            assert res.headers.get("Access-Control-Allow-Origin") is None
            return res.status, json.loads(res.read())
    except urllib.error.HTTPError as exc:
        return exc.code, json.loads(exc.read())


def test_the_local_api_serves_the_list_and_one_thread(db, conn):
    key = _lead(conn, "Acme")
    _msg(conn, key, "m1", "inbound", "2026-11-01T10:00:00+00:00", body=PITCH, contact_id=_contact(conn, key))
    api = _load_api()
    handler = type("Handler", (api.FindMailHandler,), {"db_path": db, "log_message": lambda *a, **k: None})
    server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
    port = server.server_address[1]
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        status, listing = _get(port, "/api/conversations")
        assert status == 200 and listing["ok"] is True
        assert _keys(listing["threads"]) == [key]
        assert "messages" not in listing["threads"][0]
        status, one = _get(port, f"/api/conversations?key={quote(key)}")
        assert status == 200
        assert [m["body"] for m in one["thread"]["messages"]] == [PITCH]
        assert one["compose"]["draft"].startswith("Hi Pat,")
        assert "routes" in one["compose"]["replyPlan"]
        status, missing = _get(port, f"/api/conversations?key={quote('missing::role')}")
        assert status == 404 and missing["ok"] is False
    finally:
        server.shutdown()
        server.server_close()
