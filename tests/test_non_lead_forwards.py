"""Forwards to the hub's non-lead tags never become leads or cards (2026-12-18)."""

from __future__ import annotations

import pytest

from job_tracker.cli import triage_recruiter_inbox as triage_cli
from job_tracker.pipeline.models import UnmatchedMessage
from job_tracker.pipeline.store import (
    connect,
    is_lead_pick,
    is_non_lead_forward,
    list_unmatched_messages,
    record_unmatched_message,
)

POLITICAL = "shawnbecker.recruiting+political@gmail.com"


@pytest.mark.parametrize(
    "to, expected",
    [
        (POLITICAL, True),
        ("Shawn <ShawnBecker.Recruiting+GitHub@gmail.com>", True),
        ("shawnbecker.recruiting+errormessages@gmail.com", True),
        ("shawnbecker.recruiting+leads@gmail.com", False),
        ("shawnbecker.recruiting@gmail.com", False),
        ("", False),
    ],
)
def test_non_lead_tags(to, expected):
    assert is_non_lead_forward(to) is expected


def test_a_political_forward_is_never_parked(tmp_path):
    conn = connect(tmp_path / "leads.db")
    record_unmatched_message(conn, UnmatchedMessage(message_id="p1", from_address="updates@x.net", to_address=POLITICAL))
    assert conn.execute("SELECT COUNT(*) FROM unmatched_messages").fetchone()[0] == 0


def test_rows_parked_before_the_rule_are_hidden(tmp_path):
    conn = connect(tmp_path / "leads.db")
    record_unmatched_message(conn, UnmatchedMessage(message_id="ok", from_address="r@agency.com", to_address="shawnbecker.recruiting@gmail.com"))
    conn.execute(
        "INSERT INTO unmatched_messages (message_id, from_address, to_address, direction, detected_at) "
        "VALUES ('old', 'updates@x.net', ?, 'inbound', '2026-12-17T03:44:06+00:00')",
        (POLITICAL,),
    )
    assert [r["message_id"] for r in list_unmatched_messages(conn)] == ["ok"]


def test_triage_query_skips_political_and_github_mail():
    assert "-label:Category/political" in triage_cli.DEFAULT_QUERY
    assert "-label:Category/github_error" in triage_cli.DEFAULT_QUERY


@pytest.mark.parametrize(
    "to, expected",
    [
        ("shawnbecker.recruiting+leads@gmail.com", True),
        ("Shawn <ShawnBecker.Recruiting+Leads@gmail.com>", True),
        (POLITICAL, False),
        ("shawnbecker.recruiting@gmail.com", False),
        ("", False),
    ],
)
def test_mail_to_the_leads_tag_is_a_pick(to, expected):
    assert is_lead_pick(to) is expected
