"""ALERT-2: the daily report of hourly runs that were cut short."""

from __future__ import annotations

import importlib.util
import json
import smtplib
import sys
from datetime import date, datetime, timezone
from pathlib import Path

from job_tracker.email.imap_reader import ImapAccount
from job_tracker.pipeline import fault_report

DAY = date(2026, 12, 7)
# Tuesday 2026-12-08, 09:00 in Denver.
NOW = datetime(2026, 12, 8, 16, 0, tzinfo=timezone.utc)
ACCOUNT = ImapAccount(host="imap.example.test", port=993, user="me@example.test", password="x")  # pragma: allowlist secret
START = "[2026-12-07 10:54:03 -0700] === Cycle start ==="
DONE = "[2026-12-07 10:56:20 -0700] === Cycle complete ==="
CLASSIFY = "Gmail quota exhausted during classify after 89 message(s); deferring 31 to the next hour (exit 0, no HALT)."
SPAM = "Gmail quota exhausted during spam list after 0 message(s); deferring 1 to the next hour (exit 0, no HALT)."
LABELS = "Gmail quota exhausted during scan_communications labels; deferring remaining mail to the next hour (exit 0, no HALT)."
TIMEOUT = "Gmail transient error (TimeoutError: The read operation timed out) during classify after 3 message(s); deferring 9"


def _log(logs: Path, stamp: str, *lines: str) -> None:
    logs.mkdir(exist_ok=True)
    (logs / f"run-{stamp}.log").write_text("\n".join(lines) + "\n", encoding="utf-8")


def _sender(sent: list):
    def send(alert, *, to, account):
        sent.append((alert.subject, alert.body, to))

    return send


def test_counts_runs_deferrals_and_the_first_step_to_fail(tmp_path):
    logs = tmp_path / "logs"
    _log(logs, "20261207-105403", START, CLASSIFY, SPAM, LABELS, DONE)
    _log(logs, "20261207-115403", START, TIMEOUT, DONE)
    _log(logs, "20261207-125403", START, DONE)
    _log(logs, "20261207-135403", START, "[2026-12-07 13:55:00 -0700] FAILED: job-tracker: render_pending_actions (exit 1)",
         "[2026-12-07 13:55:00 -0700] HALT written: step failed")
    _log(logs, "20261207-140000", "[2026-12-07 14:00:00 -0700] HALT present — no-op")
    _log(logs, "20261208-090000", START, CLASSIFY, DONE)
    report = fault_report.day_report(logs, DAY)
    assert (report.runs, report.complete, report.cut_short, report.unfinished) == (4, 3, 2, 1)
    assert report.first_to_fail == {"classify": 2}
    assert report.deferrals == {
        ("rate limit", "classify"): 1,
        ("rate limit", "spam"): 1,
        ("rate limit", "scan_communications"): 1,
        ("connection", "classify"): 1,
    }
    assert report.failed_steps == {"job-tracker: render_pending_actions": 1}
    assert report.halts == 1
    assert fault_report.subject(report) == (
        "Pipeline Dec 07: 2 of 4 runs cut short by Gmail, 1 failed step(s), HALT, 1 unfinished"
    )
    text = fault_report.body(report)
    assert "Hourly runs on Monday 2026-12-07: 4 (3 completed)." in text
    assert "  classify: 2 run(s)" in text and "  connection, classify: 1" in text
    assert "  job-tracker: render_pending_actions: 1" in text
    assert "HALT was written 1 time(s)." in text and "1 run(s) have no completion line" in text


def test_a_clean_day_and_a_day_with_no_runs(tmp_path):
    logs = tmp_path / "logs"
    _log(logs, "20261207-105403", START, DONE)
    clean = fault_report.day_report(logs, DAY)
    assert clean.clean and fault_report.subject(clean) == "Pipeline Dec 07: 1 runs, no faults"
    assert "No Gmail deferrals, no failed steps, no HALT." in fault_report.body(clean)
    empty = fault_report.day_report(tmp_path / "missing", DAY)
    assert fault_report.subject(empty) == "Pipeline Dec 07: no hourly runs"
    assert "Nothing ran." in fault_report.body(empty)


def test_run_sends_yesterdays_report_once_after_eight(tmp_path):
    logs = tmp_path / "logs"
    _log(logs, "20261207-105403", START, CLASSIFY, DONE)
    state = tmp_path / "var" / "fault.json"
    sent: list = []
    early = datetime(2026, 12, 8, 14, 0, tzinfo=timezone.utc)  # 07:00 in Denver
    assert fault_report.run(logs, state, now=early, to="me@example.test", account=ACCOUNT, send=_sender(sent)) == []
    lines = fault_report.run(logs, state, now=NOW, to="me@example.test", account=ACCOUNT, send=_sender(sent))
    assert lines == ["fault report: sent for 2026-12-07 (Pipeline Dec 07: 1 of 1 runs cut short by Gmail)"]
    assert sent[0][2] == "me@example.test"
    assert json.loads(state.read_text()) == {"reported": "2026-12-07"}
    assert fault_report.run(logs, state, now=NOW, to="me@example.test", account=ACCOUNT, send=_sender(sent)) == []
    assert len(sent) == 1


def test_run_without_an_address_or_with_a_failed_send_tries_again(tmp_path):
    logs, state = tmp_path / "logs", tmp_path / "fault.json"
    assert fault_report.run(logs, state, now=NOW) == ["fault report: REMINDER_EMAIL is not set, nothing sent"]

    def refuse(alert, *, to, account):
        raise smtplib.SMTPException("refused")

    assert fault_report.run(logs, state, now=NOW, to="me@example.test", account=ACCOUNT, send=refuse) == [
        "fault report: could not send: SMTPException"
    ]
    assert not state.exists()


def test_the_tick_runs_the_report_and_survives_its_failure(tmp_path, monkeypatch, capsys):
    spec = importlib.util.spec_from_file_location(
        "comms_fast_cycle_fault_report", Path(__file__).resolve().parents[1] / "scripts" / "comms_fast_cycle.py"
    )
    cycle = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = cycle
    spec.loader.exec_module(cycle)
    monkeypatch.setattr(cycle.fault_report, "run", lambda logs, state: [f"fault report: {logs.name} {state.name}"])
    cycle.run_fault_report(tmp_path / "logs", tmp_path / "fault.json")
    assert "fault report: logs fault.json" in capsys.readouterr().out

    def boom(logs, state):
        raise RuntimeError("no logs")

    monkeypatch.setattr(cycle.fault_report, "run", boom)
    cycle.run_fault_report(tmp_path / "logs", tmp_path / "fault.json")
    assert "fault report failed: RuntimeError('no logs')" in capsys.readouterr().err
