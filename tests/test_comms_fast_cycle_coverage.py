"""The 3-minute tick (scripts/comms_fast_cycle.py): snapshot, alerts, notify, state, main.

tests/test_schedule_rules.py covers which steps the tick runs and that it
skips when the lock is busy. Here every subprocess is a fake, and the
database, lock file and state file are under tmp_path.
"""

from __future__ import annotations

import importlib.util
import json
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from job_tracker.pipeline import db_lock
from job_tracker.pipeline.models import JobConversation, JobLead, UnmatchedMessage, normalize_key
from job_tracker.pipeline.store import add_job_conversation, connect, record_unmatched_message, upsert_lead

_SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "comms_fast_cycle.py"
_MODULE_NAME = "comms_fast_cycle_coverage_under_test"


@pytest.fixture()
def cycle():
    spec = importlib.util.spec_from_file_location(_MODULE_NAME, _SCRIPT)
    module = importlib.util.module_from_spec(spec)
    sys.modules[_MODULE_NAME] = module
    spec.loader.exec_module(module)
    return module


@pytest.fixture()
def db(tmp_path: Path) -> Path:
    path = tmp_path / "leads.db"
    connect(path).close()
    return path


def _lead(db: Path, company: str, title: str = "Data Engineer") -> str:
    conn = connect(db)
    try:
        upsert_lead(conn, JobLead(company=company, title=title, source_message_id=f"s-{company}", source_label="linkedin_message"))
        return normalize_key(company, title)
    finally:
        conn.close()


def _message(db: Path, key: str, message_id: str, direction: str = "inbound", summary: str = "Quick question") -> int:
    conn = connect(db)
    try:
        return add_job_conversation(
            conn,
            JobConversation(
                job_key=key,
                message_id=message_id,
                channel="email",
                direction=direction,
                summary=summary,
                occurred_at="2026-11-01T10:00:00+00:00",
                body_text="body",
            ),
        )
    finally:
        conn.close()


def _unmatched(db: Path, message_id: str, *, sender: str = "pat@example.com", subject: str = "A role for you") -> None:
    conn = connect(db)
    try:
        record_unmatched_message(
            conn,
            UnmatchedMessage(
                message_id=message_id,
                thread_id=f"thread-{message_id}",
                from_address=sender,
                subject=subject,
                body_text=f"Unique body for {message_id}",
            ),
        )
        conn.commit()
    finally:
        conn.close()


def _sql(db: Path, statement: str, params: tuple = ()) -> None:
    conn = connect(db)
    try:
        conn.execute(statement, params)
        conn.commit()
    finally:
        conn.close()


class _RunRecorder:
    """Stands in for subprocess.run: records each call, returns what the test queued."""

    def __init__(self, *results) -> None:
        self.calls: list[tuple[list[str], dict]] = []
        self._results = list(results)

    def __call__(self, cmd, **kwargs):
        self.calls.append(([str(c) for c in cmd], kwargs))
        result = self._results.pop(0) if self._results else SimpleNamespace(returncode=0, stdout="")
        if isinstance(result, BaseException):
            raise result
        return result

    @property
    def programs(self) -> list[str]:
        return [cmd[0] for cmd, _ in self.calls]


# --- snapshot ---------------------------------------------------------------


def test_snapshot_of_an_empty_database(cycle, db):
    assert cycle.take_snapshot(db) == cycle.Snapshot(0, frozenset(), frozenset())


def test_snapshot_holds_conversation_ids_and_unmatched_message_ids(cycle, db):
    key = _lead(db, "Acme")
    first = _message(db, key, "m1")
    second = _message(db, key, "m2", direction="outbound")
    _unmatched(db, "u1")

    snap = cycle.take_snapshot(db)

    assert snap.max_conversation_id == second
    assert snap.conversation_ids == frozenset({first, second})
    assert snap.unmatched_ids == frozenset({"u1"})


def test_venv_python_is_inside_the_given_repo(cycle, tmp_path):
    assert cycle._venv_python(tmp_path) == tmp_path / ".venv" / "bin" / "python"


# --- running one step -------------------------------------------------------


def test_run_returns_the_step_exit_code_and_prints_the_command(cycle, monkeypatch, tmp_path, capsys):
    run = _RunRecorder(SimpleNamespace(returncode=3))
    monkeypatch.setattr(cycle.subprocess, "run", run)

    rc = cycle._run(["python", "scripts/step.py", "--flag"], cwd=tmp_path, timeout=45)

    assert rc == 3
    assert run.calls == [(["python", "scripts/step.py", "--flag"], {"cwd": str(tmp_path), "timeout": 45, "check": False})]
    assert capsys.readouterr().out == "+ python scripts/step.py --flag\n"


def test_run_reports_a_timeout_as_124(cycle, monkeypatch, tmp_path, capsys):
    monkeypatch.setattr(cycle.subprocess, "run", _RunRecorder(subprocess.TimeoutExpired(cmd="step", timeout=45)))

    rc = cycle._run(["python", "scripts/step.py"], cwd=tmp_path, timeout=45)

    assert rc == 124
    assert "! timed out after 45s: python scripts/step.py" in capsys.readouterr().err


def test_failed_steps_are_named_and_the_rest_still_run(cycle, monkeypatch, tmp_path):
    scripts: list[str] = []

    def fake_run(cmd, *, cwd, timeout):
        script = next(Path(c).name for c in cmd if str(c).endswith(".py"))
        scripts.append(script)
        return {"scan_communications.py": 2, "render_pending_actions.py": 124}.get(script, 0)

    monkeypatch.setattr(cycle, "_run", fake_run)
    monkeypatch.setattr(cycle, "COMMS_REPO", tmp_path / "no-such-repo")

    errors = cycle.run_steps(db=tmp_path / "leads.db", skip_classify=False)

    assert errors == ["scan recruiting exited 2", "render pending-actions exited 124"]
    assert scripts == [
        "scan_communications.py",
        "scan_spexture_sent.py",
        "triage_recruiter_inbox.py",
        "triage_imap_inbox.py",
        "triage_imap_inbox.py",
        "render_pending_actions.py",
    ]


def test_skip_classify_leaves_the_classifier_out(cycle, monkeypatch, tmp_path):
    commands: list[list[str]] = []

    def fake_run(cmd, *, cwd, timeout):
        commands.append([str(c) for c in cmd])
        return 0

    monkeypatch.setattr(cycle, "_run", fake_run)
    monkeypatch.setattr(cycle, "COMMS_REPO", tmp_path)
    monkeypatch.setattr(cycle, "_venv_python", lambda repo: tmp_path / "python")
    (tmp_path / "python").write_text("")

    assert cycle.run_steps(db=tmp_path / "leads.db", skip_classify=True) == []

    assert not any("scripts/run_classifier.py" in cmd for cmd in commands)
    assert all(str(tmp_path / "leads.db") in cmd for cmd in commands)


# --- alerts -----------------------------------------------------------------


def test_new_inbound_message_on_a_lead_is_an_alert(cycle, db):
    key = _lead(db, "Acme")
    _message(db, key, "old-inbound", summary="Seen before the tick")
    before = cycle.take_snapshot(db)
    _message(db, key, "new-inbound", summary="  Can we talk Tuesday?  ")
    _message(db, key, "new-outbound", direction="outbound", summary="My reply")

    alerts = cycle.collect_alerts(db, before)

    assert alerts == [
        {
            "kind": "inbound",
            "title": "Lead reply: Acme",
            "body": "Data Engineer — Can we talk Tuesday?",
            "job_key": key,
        }
    ]


def test_inbound_alert_without_a_lead_row_or_summary_uses_the_key(cycle, db):
    before = cycle.take_snapshot(db)
    _sql(
        db,
        "INSERT INTO job_conversations (job_key, message_id, channel, direction, summary, occurred_at) "
        "VALUES (?, ?, 'email', 'Inbound', '', '2026-11-01T10:00:00+00:00')",
        ("orphan::role", "orphan-1"),
    )

    (alert,) = cycle.collect_alerts(db, before)

    assert alert["title"] == "Lead reply: orphan::role"
    assert alert["body"] == " — (no summary)"
    assert alert["job_key"] == "orphan::role"


def test_alert_body_is_cut_to_180_characters(cycle, db):
    key = _lead(db, "Acme")
    before = cycle.take_snapshot(db)
    _message(db, key, "long", summary="x" * 400)

    (alert,) = cycle.collect_alerts(db, before)

    assert len(alert["body"]) == 180
    assert alert["body"].startswith("Data Engineer — xxx")


def test_only_unmatched_mail_parked_during_this_tick_alerts(cycle, db):
    _unmatched(db, "seen-before", sender="old@example.com", subject="Old pitch")
    before = cycle.take_snapshot(db)
    _unmatched(db, "new-one", sender="pat@example.com", subject="New pitch")

    alerts = cycle.collect_alerts(db, before)

    assert alerts == [
        {"kind": "unmatched", "title": "Unmatched recruiting mail", "body": "pat@example.com — New pitch", "job_key": None}
    ]


def test_unmatched_mail_without_sender_or_subject_still_alerts(cycle, db):
    before = cycle.take_snapshot(db)
    _sql(db, "INSERT INTO unmatched_messages (message_id, from_address, subject) VALUES ('bare', NULL, '  ')")

    (alert,) = cycle.collect_alerts(db, before)

    assert alert["body"] == "unknown — (no subject)"


def test_resolved_dismissed_and_superseded_unmatched_mail_does_not_alert(cycle, db):
    before = cycle.take_snapshot(db)
    for message_id in ("resolved", "dismissed", "superseded"):
        _unmatched(db, message_id, sender=f"{message_id}@example.com", subject=f"About {message_id}")
    _sql(db, "UPDATE unmatched_messages SET resolved_at = '2026-11-02T00:00:00+00:00' WHERE message_id = 'resolved'")
    _sql(db, "UPDATE unmatched_messages SET dismissed_at = '2026-11-02T00:00:00+00:00' WHERE message_id = 'dismissed'")
    _sql(db, "UPDATE unmatched_messages SET superseded_by = 'other' WHERE message_id = 'superseded'")

    assert cycle.collect_alerts(db, before) == []


def test_second_copy_of_an_already_alerted_email_does_not_alert_again(cycle, db):
    _sql(
        db,
        "INSERT INTO unmatched_messages (message_id, from_address, subject, superseded_by) VALUES (?, ?, ?, ?)",
        ("gmail-copy", "pat@example.com", "Same pitch", "imap-copy"),
    )
    before = cycle.take_snapshot(db)
    assert before.unmatched_ids == frozenset({"gmail-copy"})
    _sql(
        db,
        "INSERT INTO unmatched_messages (message_id, from_address, subject) VALUES (?, ?, ?)",
        ("imap-copy", "pat@example.com", "Same pitch"),
    )

    assert cycle.collect_alerts(db, before) == []


# --- notification and the page tab ------------------------------------------


def test_notification_escapes_quotes_and_plays_the_sound(cycle, monkeypatch):
    run = _RunRecorder()
    monkeypatch.setattr(cycle.subprocess, "run", run)
    monkeypatch.setattr(cycle.Path, "is_file", lambda self: True)

    cycle.notify_macos('Lead reply: "Acme"', "back\\slash")

    (osascript, osa_kwargs), (afplay, _) = run.calls
    assert osascript[:2] == ["osascript", "-e"]
    assert 'display notification "back\\\\slash" with title "Lead reply: \\"Acme\\""' in osascript[2]
    assert 'subtitle "job-tracker"' in osascript[2]
    assert osa_kwargs == {"check": False}
    assert afplay == ["afplay", "/System/Library/Sounds/Glass.aiff"]


def test_notification_without_the_sound_file_only_notifies(cycle, monkeypatch):
    run = _RunRecorder()
    monkeypatch.setattr(cycle.subprocess, "run", run)
    monkeypatch.setattr(cycle.Path, "is_file", lambda self: False)

    cycle.notify_macos("Title", "Body")

    assert run.programs == ["osascript"]


def test_open_ui_reloads_an_existing_tab_instead_of_opening_another(cycle, monkeypatch):
    run = _RunRecorder(SimpleNamespace(returncode=0, stdout="reused\n"))
    monkeypatch.setattr(cycle.subprocess, "run", run)

    cycle.open_ui()

    ((cmd, kwargs),) = run.calls
    assert cmd[:2] == ["osascript", "-e"]
    assert cmd[3:] == ["http://127.0.0.1:3174", "http://localhost:3174"]
    assert kwargs["timeout"] == 15 and kwargs["check"] is False


@pytest.mark.parametrize(
    "first_result",
    [
        SimpleNamespace(returncode=0, stdout="none\n"),
        SimpleNamespace(returncode=1, stdout="reused\n"),
        OSError("no osascript"),
        subprocess.TimeoutExpired(cmd="osascript", timeout=15),
    ],
    ids=["no-tab", "script-failed", "os-error", "timed-out"],
)
def test_open_ui_opens_the_page_when_no_tab_was_reused(cycle, monkeypatch, first_result):
    run = _RunRecorder(first_result)
    monkeypatch.setattr(cycle.subprocess, "run", run)

    cycle.open_ui()

    assert run.programs == ["osascript", "open"]
    assert run.calls[1] == (["open", cycle.UI_URL], {"check": False})


# --- state file -------------------------------------------------------------


def test_state_round_trip_creates_the_folder(cycle, tmp_path):
    path = tmp_path / "nested" / "state.json"

    assert cycle.load_state(path) == {}
    cycle.save_state(path, {"last_alert_count": 2})

    assert path.read_text(encoding="utf-8").endswith("}\n")
    assert cycle.load_state(path) == {"last_alert_count": 2}


def test_unreadable_state_is_treated_as_empty(cycle, tmp_path):
    path = tmp_path / "state.json"
    path.write_text("{not json", encoding="utf-8")

    assert cycle.load_state(path) == {}


# --- main -------------------------------------------------------------------


class _Tick:
    """Fakes for one main() run: the steps, the notification and the page tab."""

    def __init__(self, cycle, monkeypatch, tmp_path: Path, db: Path) -> None:
        self.cycle = cycle
        self.db = db
        self.lock = tmp_path / "var" / "tick.lock"
        self.state = tmp_path / "var" / "state.json"
        self.notified: list[tuple[str, str]] = []
        self.opened = 0
        self.step_calls: list[dict] = []
        self.step_errors: list[str] = []
        self.during_steps = lambda: None
        self.lock_was_held: bool | None = None
        monkeypatch.setattr(cycle, "run_steps", self._run_steps)
        monkeypatch.setattr(cycle, "notify_macos", lambda title, body: self.notified.append((title, body)))
        monkeypatch.setattr(cycle, "open_ui", self._open_ui)

    def _run_steps(self, **kwargs) -> list[str]:
        self.step_calls.append(kwargs)
        probe = db_lock.try_acquire(self.lock)
        self.lock_was_held = probe is None
        if probe is not None:
            db_lock.release(probe)
        self.during_steps()
        return list(self.step_errors)

    def _open_ui(self) -> None:
        self.opened += 1

    def run(self, *extra: str) -> int:
        return self.cycle.main(["--db", str(self.db), "--state", str(self.state), "--lock", str(self.lock), *extra])

    def saved(self) -> dict:
        return json.loads(self.state.read_text(encoding="utf-8"))

    def lock_is_free(self) -> bool:
        probe = db_lock.try_acquire(self.lock)
        if probe is None:
            return False
        db_lock.release(probe)
        return True


@pytest.fixture()
def tick(cycle, monkeypatch, tmp_path, db):
    return _Tick(cycle, monkeypatch, tmp_path, db)


def test_main_without_a_database_fails_before_taking_the_lock(cycle, tmp_path, capsys):
    lock = tmp_path / "tick.lock"

    rc = cycle.main(["--db", str(tmp_path / "missing.db"), "--state", str(tmp_path / "s.json"), "--lock", str(lock)])

    assert rc == 1
    assert "DB not found" in capsys.readouterr().err
    assert not lock.exists()
    assert not (tmp_path / "s.json").exists()


def test_quiet_tick_holds_the_lock_records_state_and_alerts_nobody(tick, capsys):
    tick.state.parent.mkdir(parents=True)
    tick.state.write_text(json.dumps({"kept": "yes", "last_alert_count": 9}), encoding="utf-8")

    rc = tick.run("--skip-classify")

    assert rc == 0
    assert tick.step_calls == [{"db": tick.db, "skip_classify": True, "state_dir": tick.state.parent}]
    assert tick.lock_was_held is True
    assert tick.lock_is_free()
    assert tick.saved() == {"kept": "yes", "last_alert_count": 0, "last_max_conversation_id": 0, "last_errors": []}
    assert tick.notified == [] and tick.opened == 0
    assert "No new inbound lead communications." in capsys.readouterr().out


def test_new_inbound_message_notifies_and_opens_the_page(tick, capsys):
    key = _lead(tick.db, "Acme")
    new_id: list[int] = []
    tick.during_steps = lambda: new_id.append(_message(tick.db, key, "arrived", summary="Are you free Friday?"))

    rc = tick.run()

    assert rc == 0
    assert tick.step_calls == [{"db": tick.db, "skip_classify": False, "state_dir": tick.state.parent}]
    assert tick.notified == [("Lead reply: Acme", "Data Engineer — Are you free Friday?")]
    assert tick.opened == 1
    assert tick.saved()["last_alert_count"] == 1
    assert tick.saved()["last_max_conversation_id"] == new_id[0]
    out = capsys.readouterr().out
    assert "Alerts: 1" in out
    assert "[inbound] Lead reply: Acme: Data Engineer — Are you free Friday?" in out


def test_no_open_notifies_without_touching_the_browser(tick):
    tick.during_steps = lambda: _unmatched(tick.db, "parked", subject="New pitch")

    assert tick.run("--no-open") == 0

    assert tick.notified == [("Unmatched recruiting mail", "pat@example.com — New pitch")]
    assert tick.opened == 0


def test_dry_run_notify_prints_alerts_only(tick, capsys):
    tick.during_steps = lambda: _unmatched(tick.db, "parked", subject="New pitch")

    assert tick.run("--dry-run-notify") == 0

    assert tick.notified == [] and tick.opened == 0
    assert "[unmatched] Unmatched recruiting mail: pat@example.com — New pitch" in capsys.readouterr().out
    assert tick.saved()["last_alert_count"] == 1


def test_step_errors_are_logged_and_saved_but_the_tick_still_exits_zero(tick, capsys):
    tick.step_errors = ["scan recruiting exited 2", "triage icloud imap exited 124"]

    rc = tick.run()

    assert rc == 0
    assert tick.saved()["last_errors"] == tick.step_errors
    assert "Step errors: scan recruiting exited 2; triage icloud imap exited 124" in capsys.readouterr().err
    assert tick.lock_is_free()


def test_lock_is_released_when_a_step_raises(tick):
    def boom() -> None:
        raise RuntimeError("step blew up")

    tick.during_steps = boom

    with pytest.raises(RuntimeError, match="step blew up"):
        tick.run()

    assert tick.lock_was_held is True
    assert tick.lock_is_free()
    assert not tick.state.exists()


def test_busy_lock_skips_the_tick_with_the_busy_exit_code(tick, capsys):
    holder = db_lock.try_acquire(tick.lock)
    assert holder is not None
    try:
        rc = tick.run()
    finally:
        db_lock.release(holder)

    assert rc == db_lock.LOCK_BUSY_EXIT_CODE
    assert tick.step_calls == []
    assert not tick.state.exists()
    assert "previous tick still running" in capsys.readouterr().out
