"""How long recruiters wait for a reply (the multi-agent plan's baseline)."""

from __future__ import annotations

import importlib.util
import json
from datetime import datetime, timezone
from pathlib import Path

import pytest

from job_tracker.pipeline.models import JobContact, JobConversation, JobLead, normalize_key
from job_tracker.pipeline.response_times import all_waits, format_summary, lead_waits, summarize
from job_tracker.pipeline.store import add_job_contact, add_job_conversation, connect, upsert_lead

NOW = datetime(2026, 11, 10, 12, 0, tzinfo=timezone.utc)

_SPEC = importlib.util.spec_from_file_location(
    "response_times_script", Path(__file__).resolve().parents[1] / "scripts" / "response_times.py"
)
script = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(script)


@pytest.fixture()
def db(tmp_path: Path) -> Path:
    return tmp_path / "leads.db"


@pytest.fixture()
def conn(db: Path):
    c = connect(db)
    yield c
    c.close()


def _lead(conn, company: str, *, label: str = "linkedin_message") -> str:
    upsert_lead(conn, JobLead(company=company, title="Data Engineer", source_message_id=f"s-{company}", source_label=label))
    key = normalize_key(company, "Data Engineer")
    add_job_contact(conn, JobContact(job_key=key, name="Pat Example"))
    return key


def _msg(conn, key: str, mid: str, direction: str, at: str, *, channel: str = "linkedin") -> None:
    add_job_conversation(
        conn,
        JobConversation(
            job_key=key, message_id=mid, direction=direction, channel=channel,
            summary=f"{direction} {mid}", body_text=f"text of {mid}", occurred_at=at,
        ),
    )


def _at(day: int, hour: int) -> str:
    return f"2026-11-{day:02d}T{hour:02d}:00:00+00:00"


def test_a_wait_runs_from_the_recruiters_message_to_the_next_reply(conn):
    key = _lead(conn, "Acme")
    _msg(conn, key, "in1", "inbound", _at(1, 10))
    _msg(conn, key, "out1", "outbound", _at(1, 13))
    (wait,) = lead_waits(conn, key)
    assert wait.hours(NOW) == 3.0
    assert wait.channel == "linkedin"


def test_messages_in_a_row_are_one_wait_counted_from_the_oldest(conn):
    key = _lead(conn, "Acme")
    _msg(conn, key, "in1", "inbound", _at(1, 10))
    _msg(conn, key, "in2", "inbound", _at(1, 20))
    _msg(conn, key, "out1", "outbound", _at(2, 10))
    (wait,) = lead_waits(conn, key)
    assert wait.hours(NOW) == 24.0


def test_each_exchange_is_its_own_wait_and_the_last_can_be_open(conn):
    key = _lead(conn, "Acme")
    _msg(conn, key, "in1", "inbound", _at(1, 10))
    _msg(conn, key, "out1", "outbound", _at(1, 11))
    _msg(conn, key, "in2", "inbound", _at(3, 10))
    _msg(conn, key, "in3", "inbound", _at(4, 10))
    first, second = lead_waits(conn, key)
    assert first.hours(NOW) == 1.0
    assert second.replied_at is None
    assert second.started_at.day == 3


def test_a_message_shawn_sent_first_is_not_a_reply(conn):
    key = _lead(conn, "Acme")
    _msg(conn, key, "out0", "outbound", _at(1, 9))
    _msg(conn, key, "in1", "inbound", _at(1, 10))
    (wait,) = lead_waits(conn, key)
    assert wait.replied_at is None


def test_a_lead_with_no_personal_message_has_no_wait(conn):
    key = _lead(conn, "Acme", label="job_alert")
    _msg(conn, key, "in1", "inbound", _at(1, 10), channel="email")
    assert lead_waits(conn, key) == []


def test_all_waits_keeps_those_that_started_since_the_date(conn):
    old = _lead(conn, "Acme")
    new = _lead(conn, "Globex")
    _msg(conn, old, "a1", "inbound", "2026-10-01T10:00:00+00:00")
    _msg(conn, new, "g1", "inbound", _at(5, 10))
    assert [w.job_key for w in all_waits(conn)] == [old, new]
    since = datetime(2026, 11, 1, tzinfo=timezone.utc)
    assert [w.job_key for w in all_waits(conn, since=since)] == [new]


def test_summary_reports_median_shares_and_open_waits(conn):
    for company, hours in (("Acme", 1), ("Globex", 3), ("Initech", 30), ("Umbrella", 100)):
        key = _lead(conn, company)
        _msg(conn, key, f"{company}-in", "inbound", _at(1, 0))
        day, hour = divmod(hours, 24)
        _msg(conn, key, f"{company}-out", "outbound", _at(1 + day, hour))
    waiting = _lead(conn, "Hooli")
    _msg(conn, waiting, "h-in", "inbound", _at(10, 0), channel="email")
    conn.execute("UPDATE job_leads SET direct_recruiter_outreach = 1 WHERE normalized_key = ?", (waiting,))
    summary = summarize(all_waits(conn), now=NOW)
    assert (summary["waits"], summary["answered"], summary["open"]) == (5, 4, 1)
    assert summary["medianHours"] == 16.5
    assert summary["p75Hours"] == 30.0
    assert summary["within"] == {"1": 25.0, "4": 50.0, "24": 50.0, "72": 75.0}
    assert summary["overHours"] == {"72": 25.0}
    assert summary["oldestOpenHours"] == 12.0
    assert summary["byChannel"]["linkedin"] == {"answered": 4, "open": 0, "medianHours": 16.5}
    assert summary["byChannel"]["email"] == {"answered": 0, "open": 1, "medianHours": None}
    text = format_summary(summary, since=datetime(2026, 11, 1, tzinfo=timezone.utc))
    assert "since 2026-11-01: 5 (4 answered, 1 still open)" in text
    assert "median time to reply: 16.5 h" in text
    assert "1 h: 25.0%" in text and "over 72 h: 25.0%" in text
    assert "oldest open wait: 12.0 h" in text
    assert "email: 0 answered (median n/a), 1 open" in text


def test_summary_with_nothing_to_report(conn):
    summary = summarize([])
    assert summary["waits"] == 0 and summary["medianHours"] is None
    assert format_summary(summary) == "Recruiter messages needing a reply: 0 (0 answered, 0 still open)"


def test_script_prints_text_and_json_and_cannot_write(conn, db, capsys):
    key = _lead(conn, "Acme")
    _msg(conn, key, "in1", "inbound", "2020-01-01T10:00:00+00:00")
    _msg(conn, key, "out1", "outbound", "2020-01-01T12:00:00+00:00")
    conn.commit()
    assert script.main(["--db", str(db)]) == 0
    assert ": 0 (0 answered" in capsys.readouterr().out
    assert script.main(["--db", str(db), "--days", "0", "--json"]) == 0
    data = json.loads(capsys.readouterr().out)
    assert data["since"] is None and data["medianHours"] == 2.0
    ro = script.open_read_only(db)
    with pytest.raises(Exception):
        ro.execute("DELETE FROM job_leads")
    ro.close()
