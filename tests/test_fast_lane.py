"""ALERT-1: the fast lane emails Shawn about a recruiter message that just arrived."""

from __future__ import annotations

import importlib.util
import json
import smtplib
import sys
from datetime import datetime, timezone
from pathlib import Path

import pytest

from job_tracker.email.imap_reader import ImapAccount
from job_tracker.pipeline import fast_lane
from job_tracker.pipeline.models import JobContact, JobConversation, JobLead, normalize_key
from job_tracker.pipeline.store import add_job_contact, add_job_conversation, connect, upsert_lead

# Tuesday 2026-11-10, 10:00 in Denver.
NOW = datetime(2026, 11, 10, 17, 0, tzinfo=timezone.utc)
ACCOUNT = ImapAccount(host="imap.example.test", port=993, user="me@example.test", password="x")  # pragma: allowlist secret
PITCH = "Hi, I have a Data Engineer role with a client of ours. Are you open to a quick chat?"


@pytest.fixture()
def db(tmp_path: Path) -> Path:
    return tmp_path / "leads.db"


@pytest.fixture()
def conn(db: Path):
    c = connect(db)
    yield c
    c.close()


def _lead(conn, company: str, *, recruiter: str = "Pat Example") -> str:
    upsert_lead(conn, JobLead(company=company, title="Data Engineer", source_message_id=f"s-{company}",
                              source_label="linkedin_message"))
    key = normalize_key(company, "Data Engineer")
    add_job_contact(conn, JobContact(job_key=key, name=recruiter))
    return key


def _msg(conn, key: str, mid: str, direction: str, at: str, *, channel: str = "linkedin", body: str = PITCH) -> None:
    add_job_conversation(conn, JobConversation(job_key=key, message_id=mid, direction=direction, channel=channel,
                                               summary=f"{direction} {mid}", body_text=body, occurred_at=at))


class _Sender:
    def __init__(self, fail: Exception | None = None):
        self.sent: list[tuple[fast_lane.Alert, str]] = []
        self.fail = fail

    def __call__(self, alert, *, to, account):
        if self.fail:
            raise self.fail
        self.sent.append((alert, to))


def test_business_hours_are_weekdays_eight_to_six_in_denver():
    assert fast_lane.in_business_hours(NOW)
    assert not fast_lane.in_business_hours(datetime(2026, 11, 10, 14, 59, tzinfo=timezone.utc))  # 07:59
    assert fast_lane.in_business_hours(datetime(2026, 11, 10, 15, 0, tzinfo=timezone.utc))  # 08:00
    assert not fast_lane.in_business_hours(datetime(2026, 11, 11, 1, 0, tzinfo=timezone.utc))  # 18:00
    assert not fast_lane.in_business_hours(datetime(2026, 11, 14, 17, 0, tzinfo=timezone.utc))  # Saturday


def test_alert_names_the_lead_the_fit_and_the_message(conn):
    key = _lead(conn, "Acme")
    _msg(conn, key, "in1", "inbound", "2026-11-10T16:00:00+00:00")
    alert = fast_lane.build_alert(conn, key)
    assert alert.subject == "Recruiter waiting: Acme — Data Engineer"
    assert "Pat Example wrote by linkedin about Data Engineer at Acme." in alert.body
    assert "Fit: not reviewed yet" in alert.body
    assert PITCH in alert.body
    assert "Reply on LinkedIn, then log it" in alert.body
    assert alert.message_at == "2026-11-10T16:00:00+00:00"


def test_alert_carries_the_full_review_and_trims_a_long_email(conn):
    key = _lead(conn, "Acme")
    _msg(conn, key, "in1", "inbound", "2026-11-10T16:00:00+00:00", channel="email", body="x" * 5000)
    conn.execute("UPDATE job_leads SET direct_recruiter_outreach = 1, jd_text = ?, llm_verdict = 'pursue', "
                 "llm_match_pct = 82, llm_job_summary = 'Remote data platform role', llm_dealbreaker_notes = ? "
                 "WHERE normalized_key = ?",
                 ("jd " * 200, json.dumps([{"check": "Remote not stated", "status": "warn"}]), key))
    alert = fast_lane.build_alert(conn, key)
    assert "Fit: pursue, 82% (full review)." in alert.body
    assert "Role: Remote data platform role" in alert.body
    assert "Reply from the page" in alert.body
    assert "x" * fast_lane.MAX_MESSAGE_CHARS not in alert.body and "…" in alert.body


def test_fit_line_for_a_rule_score_and_concerns():
    assert "rule score only" in fast_lane._fit_line({"source": "rules", "verdict": "review", "matchPct": 71.5})
    line = fast_lane._fit_line({"source": "llm", "verdict": "review", "matchPct": 60,
                                "concerns": [{"check": "Contract length unclear"}]})
    assert line.endswith("To confirm: Contract length unclear")


def test_no_alert_when_answered_or_when_the_review_says_pass(conn):
    answered = _lead(conn, "Acme")
    _msg(conn, answered, "in1", "inbound", "2026-11-10T15:00:00+00:00")
    _msg(conn, answered, "out1", "outbound", "2026-11-10T16:00:00+00:00")
    passed = _lead(conn, "Globex")
    _msg(conn, passed, "in2", "inbound", "2026-11-10T16:00:00+00:00")
    conn.execute("UPDATE job_leads SET llm_verdict = 'pass', llm_match_pct = 20 WHERE normalized_key = ?", (passed,))
    assert fast_lane.build_alert(conn, answered) is None
    assert fast_lane.build_alert(conn, passed) is None


def _draft(conn, key: str, text: str, created_at: str) -> None:
    fast_lane.llm_reply.ensure_table(conn)
    conn.execute("INSERT OR REPLACE INTO llm_reply_drafts VALUES (?, 'h', ?, 'm', 0.01, ?)",
                 (f"key:{key}", text, created_at))


def test_alert_carries_the_reply_draft_written_after_the_message(conn):
    key = _lead(conn, "Acme")
    _msg(conn, key, "in1", "inbound", "2026-11-10T16:00:00+00:00")
    assert fast_lane.reply_draft(conn, key, "2026-11-10T16:00:00+00:00") == ""  # no drafts table yet
    _draft(conn, key, "Hi Pat,\n\nHappy to talk.\n\nBest, Shawn", "2026-11-10T15:00:00+00:00")
    stale = fast_lane.build_alert(conn, key)
    assert not stale.has_draft and "Draft reply" not in stale.body  # written for an earlier message
    _draft(conn, key, "Hi Pat,\n\nHappy to talk.\n\nBest, Shawn", "2026-11-10T16:02:00+00:00")
    alert = fast_lane.build_alert(conn, key)
    assert alert.has_draft
    assert "Draft reply (not sent; read it before you use it):\nHi Pat,\n\nHappy to talk." in alert.body
    assert alert.body.index("Draft reply") < alert.body.index("Reply on LinkedIn")


def test_run_holds_an_alert_for_its_draft_for_ten_minutes(conn, tmp_path):
    fresh = _lead(conn, "Acme")
    older = _lead(conn, "Globex")
    _msg(conn, fresh, "a1", "inbound", "2026-11-10T16:55:00+00:00")  # 5 minutes old
    _msg(conn, older, "g1", "inbound", "2026-11-10T16:45:00+00:00")  # 15 minutes old
    state, sender = tmp_path / "fast.json", _Sender()
    args = dict(now=NOW, to="me@example.test", account=ACCOUNT, send=sender, hold_for_draft=True)
    assert fast_lane.run(conn, state, **args) == [f"fast lane: alerted {older}"]
    _draft(conn, fresh, "Hi Pat,\n\nBest, Shawn", "2026-11-10T16:58:00+00:00")
    assert fast_lane.run(conn, state, **args) == [f"fast lane: alerted {fresh}"]
    assert sender.sent[-1][0].has_draft


def test_run_holds_by_default_only_when_drafts_are_being_written(conn, tmp_path, monkeypatch):
    key = _lead(conn, "Acme")
    _msg(conn, key, "a1", "inbound", "2026-11-10T16:55:00+00:00")
    sender = _Sender()
    args = dict(now=NOW, to="me@example.test", account=ACCOUNT, send=sender)
    monkeypatch.setattr(fast_lane.llm_reply, "enabled", lambda: True)
    assert fast_lane.run(conn, tmp_path / "fast.json", **args) == []
    monkeypatch.setattr(fast_lane.llm_reply, "enabled", lambda: False)
    assert fast_lane.run(conn, tmp_path / "fast.json", **args) == [f"fast lane: alerted {key}"]


def _awaiting(conn, key: str) -> None:
    conn.execute("UPDATE job_leads SET jd_text = 'A real job description.', match_pct = 85, verdict = 'pursue', "
                 "status = 'new' WHERE normalized_key = ?", (key,))


def test_review_keys_are_waiting_leads_still_owed_a_full_review(conn):
    owed = _lead(conn, "Acme")
    later = _lead(conn, "Globex")
    low = _lead(conn, "Initech")
    told = _lead(conn, "Hooli")
    quiet = _lead(conn, "Umbrella")  # owed a review, but nobody is waiting
    for key, mid, at in ((owed, "a1", "16:00"), (later, "g1", "16:30"), (low, "i1", "15:00"), (told, "h1", "15:30")):
        _msg(conn, key, mid, "inbound", f"2026-11-10T{at}:00+00:00")
    for key in (owed, later, told, quiet):
        _awaiting(conn, key)
    announced = {told: "2026-11-10T15:30:00+00:00"}
    keys = lambda attempts: fast_lane.review_keys(conn, announced, attempts, now=NOW, gate_pct=70)  # noqa: E731
    assert keys({}) == [owed]  # one a tick, oldest message first
    assert keys({owed: 1}) == [owed]
    assert keys({owed: fast_lane.MAX_REVIEW_ATTEMPTS}) == [later]
    conn.execute("UPDATE job_leads SET llm_verdict = 'review' WHERE normalized_key IN (?, ?)", (owed, later))
    assert keys({}) == []


def test_run_sends_once_oldest_first_and_remembers(conn, tmp_path):
    late = _lead(conn, "Globex")
    early = _lead(conn, "Acme")
    stale = _lead(conn, "Initech")
    _msg(conn, late, "g1", "inbound", "2026-11-10T16:30:00+00:00")
    _msg(conn, early, "a1", "inbound", "2026-11-10T15:30:00+00:00")
    _msg(conn, stale, "i1", "inbound", "2026-11-01T15:30:00+00:00")
    state = tmp_path / "state" / "fast.json"
    sender = _Sender()
    lines = fast_lane.run(conn, state, now=NOW, to="me@example.test", account=ACCOUNT, send=sender)
    assert [a.job_key for a, _ in sender.sent] == [early, late]
    assert lines == [f"fast lane: alerted {early}", f"fast lane: alerted {late}"]
    assert json.loads(state.read_text()) == {early: "2026-11-10T15:30:00+00:00", late: "2026-11-10T16:30:00+00:00"}
    assert fast_lane.run(conn, state, now=NOW, to="me@example.test", account=ACCOUNT, send=sender) == []
    assert len(sender.sent) == 2
    _msg(conn, early, "a2", "inbound", "2026-11-10T16:45:00+00:00")
    # A second message from the same recruiter is news too.
    assert fast_lane.run(conn, state, now=NOW, to="me@example.test", account=ACCOUNT, send=sender) == [
        f"fast lane: alerted {early}"
    ]
    assert json.loads(state.read_text())[early] == "2026-11-10T16:45:00+00:00"


def test_run_waits_for_business_hours_and_then_announces(conn, tmp_path):
    key = _lead(conn, "Acme")
    _msg(conn, key, "a1", "inbound", "2026-11-10T05:00:00+00:00")
    state = tmp_path / "fast.json"
    sender = _Sender()
    night = datetime(2026, 11, 10, 6, 0, tzinfo=timezone.utc)
    assert fast_lane.run(conn, state, now=night, to="me@example.test", account=ACCOUNT, send=sender) == [
        "fast lane: outside business hours, nothing sent"
    ]
    assert not state.exists()
    fast_lane.run(conn, state, now=NOW, to="me@example.test", account=ACCOUNT, send=sender)
    assert [a.job_key for a, _ in sender.sent] == [key]


def test_run_without_an_address_or_with_a_failed_send(conn, tmp_path):
    key = _lead(conn, "Acme")
    _msg(conn, key, "a1", "inbound", "2026-11-10T16:00:00+00:00")
    state = tmp_path / "fast.json"
    assert fast_lane.run(conn, state, now=NOW) == ["fast lane: REMINDER_EMAIL is not set, nothing sent"]
    failing = _Sender(fail=smtplib.SMTPException("refused"))
    lines = fast_lane.run(conn, state, now=NOW, to="me@example.test", account=ACCOUNT, send=failing)
    assert lines == [f"fast lane: could not send for {key}: SMTPException"]
    assert json.loads(state.read_text()) == {}


def test_at_most_five_alerts_in_one_run(conn, tmp_path):
    for n in range(7):
        key = _lead(conn, f"Company{n}")
        _msg(conn, key, f"m{n}", "inbound", f"2026-11-10T16:0{n}:00+00:00")
    sender = _Sender()
    fast_lane.run(conn, tmp_path / "fast.json", now=NOW, to="me@example.test", account=ACCOUNT, send=sender)
    assert len(sender.sent) == fast_lane.MAX_ALERTS_PER_RUN


def test_reminder_address_comes_from_the_environment_or_the_env_file(tmp_path, monkeypatch):
    assert fast_lane.reminder_address() == ""
    env = tmp_path / ".env"
    env.write_text("REMINDER_EMAIL=file@example.test\n")
    assert fast_lane.reminder_address(env) == "file@example.test"
    monkeypatch.setenv("REMINDER_EMAIL", "env@example.test")
    assert fast_lane.reminder_address(env) == "env@example.test"


def test_state_file_that_is_missing_or_broken_reads_as_empty(tmp_path):
    assert fast_lane.load_state(tmp_path / "none.json") == {}
    bad = tmp_path / "bad.json"
    bad.write_text("[1, 2")
    assert fast_lane.load_state(bad) == {}
    bad.write_text("[1, 2]")
    assert fast_lane.load_state(bad) == {}


def test_send_alert_logs_in_and_sends_to_shawn_only():
    calls = []

    class FakeSmtp:
        def __init__(self, host, port, timeout):
            calls.append(("connect", host, port))

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def login(self, user, password):
            calls.append(("login", user))

        def send_message(self, msg):
            calls.append(("send", msg["To"], msg["Bcc"], msg["Subject"], msg["From"]))

    alert = fast_lane.Alert("k", "2026-11-10T16:00:00+00:00", "Recruiter waiting: Acme", "body")
    fast_lane.send_alert(alert, to="me@example.test", account=ACCOUNT, smtp=FakeSmtp)
    assert calls == [
        ("connect", "smtp.example.test", 465),
        ("login", "me@example.test"),
        ("send", "me@example.test", None, "Recruiter waiting: Acme", "Shawn Becker <me@example.test>"),
    ]


def test_the_tick_runs_the_fast_lane_and_survives_its_failure(db, conn, tmp_path, monkeypatch, capsys):
    spec = importlib.util.spec_from_file_location(
        "comms_fast_cycle_fast_lane", Path(__file__).resolve().parents[1] / "scripts" / "comms_fast_cycle.py"
    )
    cycle = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = cycle
    spec.loader.exec_module(cycle)
    conn.commit()
    monkeypatch.setattr(cycle.fast_lane, "run", lambda c, path: [f"fast lane: state at {path.name}"])
    cycle.run_fast_lane(db, tmp_path / "fast.json")
    assert "fast lane: state at fast.json" in capsys.readouterr().out

    def boom(c, path):
        raise RuntimeError("no mailbox")

    monkeypatch.setattr(cycle.fast_lane, "run", boom)
    cycle.run_fast_lane(db, tmp_path / "fast.json")
    assert "fast lane failed: RuntimeError('no mailbox')" in capsys.readouterr().err


def test_the_tick_reviews_a_waiting_lead_at_once_and_counts_the_attempt(db, conn, tmp_path, monkeypatch, capsys):
    spec = importlib.util.spec_from_file_location(
        "comms_fast_cycle_fast_review", Path(__file__).resolve().parents[1] / "scripts" / "comms_fast_cycle.py"
    )
    cycle = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = cycle
    spec.loader.exec_module(cycle)
    conn.commit()
    ran: list[list[str]] = []
    monkeypatch.setattr(cycle.fast_lane, "review_keys", lambda c, state, attempts, **kw: ["acme::data engineer"])
    monkeypatch.setattr(cycle, "_run", lambda cmd, *, cwd, timeout: ran.append(cmd) or 0)
    attempts = tmp_path / "reviews.json"
    cycle.run_fast_lane_review(db, tmp_path / "fast.json", attempts)
    assert ran[0][1:] == ["scripts/process_awaiting_llm_review.py", "--db", str(db), "--key", "acme::data engineer"]
    assert json.loads(attempts.read_text()) == {"acme::data engineer": 1}
    assert "fast lane: full review now for acme::data engineer" in capsys.readouterr().out

    monkeypatch.setattr(cycle, "_run", lambda cmd, *, cwd, timeout: 1)
    cycle.run_fast_lane_review(db, tmp_path / "fast.json", attempts)
    assert json.loads(attempts.read_text()) == {"acme::data engineer": 2}
    assert "fast lane: review of acme::data engineer exited 1" in capsys.readouterr().err

    def boom(*a, **kw):
        raise RuntimeError("no db")

    monkeypatch.setattr(cycle.fast_lane, "review_keys", boom)
    cycle.run_fast_lane_review(db, tmp_path / "fast.json", attempts)
    assert "fast lane review failed: RuntimeError('no db')" in capsys.readouterr().err
