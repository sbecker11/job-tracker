"""reply_continuity: the live Gmail lookup behind a card's "open the thread" links.

The Gmail client is a fake throughout. tests/test_reply_continuity.py covers
the query builder and the matching rules with injected search functions; this
file covers the helper that builds those functions from a real client, and the
short-circuits around it.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from job_tracker.email import gmail_reader
from job_tracker.pipeline import reply_continuity as rc
from job_tracker.pipeline.models import JobConversation, JobLead
from job_tracker.pipeline.store import add_job_conversation, connect, upsert_lead

HEX_ID = "aabbccddeeff0011"
OTHER_HEX_ID = "1122334455667788"
THREAD_URL = "https://www.linkedin.com/messaging/thread/2-abcDEF123=="


class _FakeGmail:
    """Records what the helper asks Gmail for; answers from canned data."""

    def __init__(self, monkeypatch, tmp_path, *, with_files: bool = True):
        self.creds = tmp_path / "credentials.json"
        self.token = tmp_path / "token.json"
        if with_files:
            self.creds.write_text("{}")
            self.token.write_text("{}")
        self.service = _FakeService()
        self.searches: list[tuple[str, int]] = []
        self.fetched: list[str] = []
        self.search_results: list[str] = []
        self.full_text = "full message text"
        self.service_error: Exception | None = None
        monkeypatch.setattr(gmail_reader, "default_credentials_path", lambda account=None: self.creds)
        monkeypatch.setattr(gmail_reader, "default_token_path", lambda account=None, **kw: self.token)
        monkeypatch.setattr(gmail_reader, "get_gmail_service", self._get_service)
        monkeypatch.setattr(gmail_reader, "list_message_ids", self._list_ids)
        monkeypatch.setattr(gmail_reader, "execute_gmail", lambda request: request)
        monkeypatch.setattr(gmail_reader, "fetch_message", self._fetch)

    def _get_service(self, creds, token, account=None):
        if self.service_error is not None:
            raise self.service_error
        assert (creds, token) == (self.creds, self.token)
        return self.service

    def _list_ids(self, service, *, query, limit):
        assert service is self.service
        self.searches.append((query, limit))
        return list(self.search_results)

    def _fetch(self, service, message_id):
        self.fetched.append(message_id)
        return SimpleNamespace(combined_text=self.full_text)


class _FakeService:
    """service.users().messages().get(...) returns the canned metadata itself."""

    def __init__(self):
        self.metadata: dict = {}
        self.get_calls: list[dict] = []

    def users(self):
        return self

    def messages(self):
        return self

    def get(self, **kwargs):
        self.get_calls.append(kwargs)
        return self.metadata


def test_live_helpers_are_unavailable_without_credential_files(monkeypatch, tmp_path):
    fake = _FakeGmail(monkeypatch, tmp_path, with_files=False)
    fake.service_error = AssertionError("must not build a Gmail client without credentials")

    assert rc._live_gmail_helpers() is None


def test_live_helpers_are_unavailable_when_the_client_cannot_be_built(monkeypatch, tmp_path):
    fake = _FakeGmail(monkeypatch, tmp_path)
    fake.service_error = RuntimeError("token expired")

    assert rc._live_gmail_helpers() is None


def test_live_search_passes_the_query_and_limit_to_gmail(monkeypatch, tmp_path):
    fake = _FakeGmail(monkeypatch, tmp_path)
    fake.search_results = [HEX_ID]
    search, _ = rc._live_gmail_helpers()

    assert search('"Pat Example" newer_than:60d', 5) == [HEX_ID]
    assert fake.searches == [('"Pat Example" newer_than:60d', 5)]


def test_live_body_of_a_linkedin_notice_is_subject_plus_snippet_without_a_full_fetch(monkeypatch, tmp_path):
    fake = _FakeGmail(monkeypatch, tmp_path)
    fake.service.metadata = {
        "snippet": f"Pat sent you a message {THREAD_URL}",
        "payload": {"headers": [{"name": "Subject", "value": "Data Engineer at Acme"}, {"name": "From", "value": "x"}]},
    }
    _, body = rc._live_gmail_helpers()

    assert body(HEX_ID) == f"Subject: Data Engineer at Acme\nPat sent you a message {THREAD_URL}"
    assert fake.fetched == []
    assert fake.service.get_calls == [
        {"userId": "me", "id": HEX_ID, "format": "metadata", "metadataHeaders": ["Subject", "From"]}
    ]


def test_live_body_of_other_mail_is_subject_plus_the_full_text(monkeypatch, tmp_path):
    fake = _FakeGmail(monkeypatch, tmp_path)
    fake.service.metadata = {"snippet": "short preview", "payload": {"headers": [{"name": "subject", "value": "Hello"}]}}
    _, body = rc._live_gmail_helpers()

    assert body(HEX_ID) == "Subject: Hello\nfull message text"
    assert fake.fetched == [HEX_ID]

    fake.full_text = ""  # nothing readable in the message: fall back to the preview
    fake.service.metadata = {"snippet": "short preview"}
    assert body(HEX_ID) == "Subject: \nshort preview"


def test_resolve_uses_the_live_helpers_when_no_search_is_injected(monkeypatch, tmp_path):
    fake = _FakeGmail(monkeypatch, tmp_path)
    fake.search_results = [HEX_ID]
    fake.service.metadata = {
        "snippet": f"Pat sent you a message {THREAD_URL}",
        "payload": {"headers": [{"name": "Subject", "value": "Data Engineer at Acme"}]},
    }

    out = rc.resolve_reply_continuity(recruiter_name="Pat Example", company="Acme", subject="Data Engineer")

    assert out["messageId"] == HEX_ID
    assert out["gmailUrl"] == rc.recruiting_gmail_message_url(HEX_ID)
    assert out["threadUrl"].startswith("https://www.linkedin.com/messaging/thread/")
    assert out["source"].startswith("gmail_search:")
    assert fake.searches[0][1] == 5


def test_resolve_returns_what_it_has_when_gmail_is_unavailable(monkeypatch):
    monkeypatch.setattr(rc, "_live_gmail_helpers", lambda: None)

    out = rc.resolve_reply_continuity(recruiter_name="Pat Example", company="Acme", subject="Data Engineer")

    assert out == {"gmailUrl": "", "threadUrl": "", "messageId": "", "source": ""}


def _no_search(*args):
    pytest.fail("no Gmail search is needed here")


def test_resolve_with_both_links_already_known_searches_nothing():
    out = rc.resolve_reply_continuity(
        existing_gmail_url="https://mail.example/known",
        existing_thread_url=THREAD_URL,
        search_gmail=_no_search,
        fetch_body=_no_search,
    )

    assert out == {"gmailUrl": "https://mail.example/known", "threadUrl": THREAD_URL, "messageId": "", "source": ""}


def test_resolve_builds_the_gmail_link_from_a_known_message_id_without_searching():
    out = rc.resolve_reply_continuity(
        preferred_message_id=HEX_ID,
        existing_thread_url=THREAD_URL,
        search_gmail=_no_search,
        fetch_body=_no_search,
    )

    assert out == {
        "gmailUrl": rc.recruiting_gmail_message_url(HEX_ID),
        "threadUrl": THREAD_URL,
        "messageId": HEX_ID,
        "source": "preferred_message_id",
    }


def test_resolve_skips_a_failing_query_an_unreadable_message_and_repeats():
    queries: list[str] = []
    fetched: list[str] = []

    def search(query, limit):
        queries.append(query)
        if len(queries) == 1:
            raise RuntimeError("rate limited")
        return ["deadbeef00", HEX_ID]

    def body(message_id):
        fetched.append(message_id)
        if message_id == "deadbeef00":
            raise RuntimeError("message gone")
        return "Subject: something unrelated\nnothing about the role"

    out = rc.resolve_reply_continuity(
        recruiter_name="Pat Example",
        company="Acme",
        subject="Data Engineer",
        search_gmail=search,
        fetch_body=body,
    )

    assert out == {"gmailUrl": "", "threadUrl": "", "messageId": "", "source": ""}
    assert len(queries) > 2, "a failed query does not stop the later ones"
    # Each message is read once, however many queries return it.
    assert sorted(fetched) == sorted({"deadbeef00", HEX_ID})


def test_gmail_url_is_empty_for_anything_that_is_not_a_gmail_api_id():
    assert rc.recruiting_gmail_message_url(None) == ""
    assert rc.recruiting_gmail_message_url("<abc@mail.example>") == ""
    assert "%23all%2F" + HEX_ID in rc.recruiting_gmail_message_url(f" {HEX_ID} ")


def test_company_token_skips_filler_words_and_brackets():
    assert rc._company_token("The Acme Group (via Globex)") == "Acme"
    assert rc._company_token("(confidential)") == ""
    assert rc._company_token("AB & CD") == "AB"  # nothing long enough: first word as it is


def test_linkedin_footer_is_cut_only_when_it_follows_real_text():
    marker = rc._FOOTER_MARKERS[0]
    message = "x" * 100
    assert rc._strip_linkedin_footer(message + marker + " Data Engineer headline") == message
    assert rc._strip_linkedin_footer(marker + " short") == marker + " short"


def test_subject_match_needs_two_words_when_the_lead_subject_has_two():
    assert rc.body_matches_lead_subject("anything", "") is True  # nothing distinctive to look for
    assert rc.body_matches_lead_subject("Subject: Senior Data Engineer", "Data Engineer") is True
    assert rc.body_matches_lead_subject("Subject: Data Analyst", "Data Engineer") is False


@pytest.fixture
def lead_with_inbound(tmp_path):
    conn = connect(tmp_path / "leads.db")
    lead = JobLead(company="Acme", title="Data Engineer", source_message_id="m-1", source_label="linkedin_message")
    upsert_lead(conn, lead)

    def add(message_id: str, occurred_at: str) -> None:
        add_job_conversation(
            conn,
            JobConversation(
                job_key=lead.normalized_key,
                direction="inbound",
                summary=f"note {occurred_at}",
                occurred_at=occurred_at,
                message_id=message_id,
                body_text=f"hello {occurred_at}",
            ),
        )

    yield conn, lead.normalized_key, add
    conn.close()


def _message_ids(conn, key: str) -> list[str]:
    rows = conn.execute(
        "SELECT message_id FROM job_conversations WHERE job_key = ? ORDER BY occurred_at", (key,)
    ).fetchall()
    return [row["message_id"] or "" for row in rows]


def test_backfill_ignores_a_missing_key_or_a_non_gmail_id(lead_with_inbound):
    conn, key, add = lead_with_inbound
    add("", "2026-07-30T11:00:00+00:00")

    assert rc.backfill_inbound_gmail_message_id(conn, "", HEX_ID) is False
    assert rc.backfill_inbound_gmail_message_id(conn, key, "<abc@mail.example>") is False
    assert _message_ids(conn, key) == [""]


def test_backfill_does_nothing_when_the_id_is_already_recorded(lead_with_inbound):
    conn, key, add = lead_with_inbound
    add("", "2026-07-29T11:00:00+00:00")
    add(HEX_ID, "2026-07-30T11:00:00+00:00")  # newest inbound already carries it

    assert rc.backfill_inbound_gmail_message_id(conn, key, HEX_ID) is False
    assert _message_ids(conn, key) == ["", HEX_ID]


def test_backfill_fills_the_newest_inbound_that_has_no_id(lead_with_inbound):
    conn, key, add = lead_with_inbound
    add("", "2026-07-28T11:00:00+00:00")
    add("", "2026-07-29T11:00:00+00:00")
    add(OTHER_HEX_ID, "2026-07-30T11:00:00+00:00")

    assert rc.backfill_inbound_gmail_message_id(conn, key, HEX_ID) is True
    assert _message_ids(conn, key) == ["", HEX_ID, OTHER_HEX_ID]


def test_backfill_with_no_inbound_messages_changes_nothing(lead_with_inbound):
    conn, key, _ = lead_with_inbound

    assert rc.backfill_inbound_gmail_message_id(conn, key, HEX_ID) is False


def test_enrich_reuses_a_cached_answer_and_records_the_id_on_the_lead(lead_with_inbound):
    conn, key, add = lead_with_inbound
    add("", "2026-07-30T11:00:00+00:00")
    calls: list[str] = []
    cache: dict = {}
    first = _card(key)
    rc.enrich_item_reply_links(
        first, conn=conn, search_gmail=_counting_search(calls, [HEX_ID]), fetch_body=_thread_body, cache=cache
    )
    searches_after_first = len(calls)
    second = _card(key)
    rc.enrich_item_reply_links(second, conn=conn, search_gmail=_no_search, fetch_body=_no_search, cache=cache)

    assert searches_after_first >= 1 and len(calls) == searches_after_first
    assert first["gmailUrl"] == second["gmailUrl"] == rc.recruiting_gmail_message_url(HEX_ID)
    assert first["threadUrl"] == second["threadUrl"]
    assert second["messageId"] == HEX_ID
    assert _message_ids(conn, key) == [HEX_ID]


def test_enrich_leaves_a_complete_card_alone():
    item = {"gmailUrl": "https://mail.example/known", "threadUrl": THREAD_URL}

    assert rc.enrich_item_reply_links(dict(item), search_gmail=_no_search, fetch_body=_no_search) == item


def test_enrich_survives_a_database_error_while_recording_the_id(monkeypatch):
    monkeypatch.setattr(rc, "backfill_inbound_gmail_message_id", lambda *a: (_ for _ in ()).throw(RuntimeError("locked")))
    item = {"normalizedKey": "acme::data engineer", "messageId": HEX_ID, "threadUrl": THREAD_URL}

    rc.enrich_item_reply_links(item, conn=object(), search_gmail=_no_search, fetch_body=_no_search)

    assert item["gmailUrl"] == rc.recruiting_gmail_message_url(HEX_ID)


# --- Stored answers: a rebuild does not ask Gmail the same question twice ---

_CARD = {"recruiterName": "Pat Example", "company": "Acme", "title": "Data Engineer"}


def _card(key: str) -> dict:
    return {"normalizedKey": key, **_CARD}


def _counting_search(calls: list[str], ids: list[str]):
    def search(query, limit):
        calls.append(query)
        return ids

    return search


def _thread_body(message_id):
    return f"Subject: Data Engineer at Acme\nPat sent you a message {THREAD_URL}"


def _age_stored_answers(conn, hours: float) -> None:
    then = (datetime.now(timezone.utc) - timedelta(hours=hours)).isoformat()
    conn.execute("UPDATE reply_link_cache SET resolved_at = ?", (then,))
    conn.commit()


def test_a_later_rebuild_uses_the_stored_answer_without_searching(lead_with_inbound):
    conn, key, add = lead_with_inbound
    add("", "2026-07-30T11:00:00+00:00")
    calls: list[str] = []
    first = _card(key)
    rc.enrich_item_reply_links(first, conn=conn, search_gmail=_counting_search(calls, [HEX_ID]), fetch_body=_thread_body)
    assert calls

    # A new rebuild: no in-memory cache, and any search would fail the test.
    second = _card(key)
    rc.enrich_item_reply_links(second, conn=conn, search_gmail=_no_search, fetch_body=_no_search)

    assert second["gmailUrl"] == first["gmailUrl"] == rc.recruiting_gmail_message_url(HEX_ID)
    assert second["threadUrl"] == THREAD_URL


def test_an_answer_with_both_links_is_kept_however_old(lead_with_inbound):
    conn, key, add = lead_with_inbound
    add("", "2026-07-30T11:00:00+00:00")
    rc.enrich_item_reply_links(
        _card(key), conn=conn, search_gmail=_counting_search([], [HEX_ID]), fetch_body=_thread_body
    )
    _age_stored_answers(conn, hours=24 * 365)

    again = _card(key)
    rc.enrich_item_reply_links(again, conn=conn, search_gmail=_no_search, fetch_body=_no_search)

    assert again["threadUrl"] == THREAD_URL


def test_nothing_found_is_remembered_then_searched_again_after_the_retry_time(lead_with_inbound):
    conn, key, add = lead_with_inbound
    add("", "2026-07-30T11:00:00+00:00")
    calls: list[str] = []
    search = _counting_search(calls, [])
    rc.enrich_item_reply_links(_card(key), conn=conn, search_gmail=search, fetch_body=_thread_body)
    searched_once = len(calls)
    assert searched_once >= 1

    rc.enrich_item_reply_links(_card(key), conn=conn, search_gmail=search, fetch_body=_thread_body)
    assert len(calls) == searched_once  # still fresh: not asked again

    _age_stored_answers(conn, hours=rc.UNRESOLVED_RETRY_HOURS + rc.UNRESOLVED_RETRY_SPREAD_HOURS + 1)
    rc.enrich_item_reply_links(_card(key), conn=conn, search_gmail=search, fetch_body=_thread_body)
    assert len(calls) > searched_once


def test_a_new_inbound_message_makes_an_unresolved_card_search_again(lead_with_inbound):
    conn, key, add = lead_with_inbound
    add("", "2026-07-30T11:00:00+00:00")
    calls: list[str] = []
    search = _counting_search(calls, [])
    rc.enrich_item_reply_links(_card(key), conn=conn, search_gmail=search, fetch_body=_thread_body)
    searched_once = len(calls)

    add("", (datetime.now(timezone.utc) + timedelta(minutes=5)).isoformat())
    found = _card(key)
    rc.enrich_item_reply_links(found, conn=conn, search_gmail=_counting_search(calls, [HEX_ID]), fetch_body=_thread_body)

    assert len(calls) > searched_once
    assert found["threadUrl"] == THREAD_URL


def test_a_card_with_no_lead_key_uses_the_retry_time_alone(lead_with_inbound):
    conn, _, _ = lead_with_inbound
    calls: list[str] = []
    search = _counting_search(calls, [])
    rc.enrich_item_reply_links(dict(_CARD), conn=conn, search_gmail=search, fetch_body=_thread_body)
    searched_once = len(calls)

    rc.enrich_item_reply_links(dict(_CARD), conn=conn, search_gmail=search, fetch_body=_thread_body)

    assert searched_once >= 1 and len(calls) == searched_once


def test_retry_times_are_spread_so_cards_do_not_all_come_due_together():
    waits = {rc._retry_after(f"pat|acme|role {n}") for n in range(50)}
    low = timedelta(hours=rc.UNRESOLVED_RETRY_HOURS)
    high = low + timedelta(hours=rc.UNRESOLVED_RETRY_SPREAD_HOURS)

    assert len(waits) > 40
    assert all(low <= wait < high for wait in waits)
    assert rc._retry_after("pat|acme|role 1") == rc._retry_after("pat|acme|role 1")
