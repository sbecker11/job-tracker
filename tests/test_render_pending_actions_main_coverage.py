"""scripts/render_pending_actions.py: `main()`, the rescore pass, package checks and
the schedule-health readers.

Every path `main()` touches is under tmp_path: the database, the HTML and both
JSON outputs, the package root, and the automation state folder (the module
default points under the home directory, so it is replaced before each call).
Gmail lookups for reply links are switched off.
"""

from __future__ import annotations

import importlib.util
import json
import sys
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest

from job_tracker.pipeline import reply_continuity
from job_tracker.pipeline.models import JobConversation, JobLead, UnmatchedMessage
from job_tracker.pipeline.store import (
    add_job_conversation,
    connect,
    record_message_processed,
    record_unmatched_message,
    upsert_lead,
)

_SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "render_pending_actions.py"
_spec = importlib.util.spec_from_file_location("render_pending_actions_cov_near", _SCRIPT)
rpa = importlib.util.module_from_spec(_spec)
sys.modules["render_pending_actions_cov_near"] = rpa
assert _spec.loader is not None
_spec.loader.exec_module(rpa)

# Local noon in mid-July: far from a month edge in any time zone.
NOW = datetime(2026, 7, 15, 12, 0, 0).astimezone()
JD = "Senior Python engineer. Python, AWS, Airflow, dbt, Snowflake and PySpark pipelines. Remote."


@pytest.fixture(autouse=True)
def _offline(monkeypatch, tmp_path: Path):
    monkeypatch.setattr(reply_continuity, "_live_gmail_helpers", lambda: None)
    monkeypatch.setattr(rpa, "_DEFAULT_AUTOMATION_STATE", tmp_path / "automation" / "state")


@pytest.fixture()
def paths(tmp_path: Path):
    p = SimpleNamespace(
        db=tmp_path / "leads.db",
        html=tmp_path / "out" / "pending-actions.html",
        json=tmp_path / "out" / "pending-actions.json",
        ui=tmp_path / "ui" / "public" / "pending-actions.json",
        root=tmp_path / "packages",
    )
    p.root.mkdir()
    p.argv = [
        "--db", str(p.db),
        "--output", str(p.html),
        "--output-json", str(p.json),
        "--ui-json", str(p.ui),
        "--output-root", str(p.root),
    ]
    return p


def _lead(conn, company: str, title: str, *, status: str = "new", **updates) -> str:
    lead = JobLead(
        company=company,
        title=title,
        source_message_id=f"m-{company}-{title}",
        source_label="single-jd",
        jd_text=JD,
        match_pct=1.0,
        verdict="review",
        status=status,
    )
    upsert_lead(conn, lead)
    for column, value in {"status": status, **updates}.items():
        conn.execute(f"UPDATE job_leads SET {column} = ? WHERE normalized_key = ?", (value, lead.normalized_key))
    conn.commit()
    return lead.normalized_key


def _package(root: Path, company: str, title: str) -> Path:
    # Same folder naming the pipeline uses (spaces become underscores).
    folder = root / rpa._safe_filename(company) / rpa._safe_filename(title)
    folder.mkdir(parents=True)
    (folder / f"Resume_{company}.docx").write_bytes(b"PK")
    (folder / f"Cover_Letter_{company}.docx").write_bytes(b"PK")
    return folder


def _seed(paths) -> SimpleNamespace:
    conn = connect(paths.db)
    keys = SimpleNamespace(
        fresh=_lead(conn, "Acme", "Data Engineer"),
        unresolved=_lead(conn, "Globex", "Mystery Role", verdict="REVIEW NEEDED"),
        ready=_lead(conn, "Initech", "Platform Engineer", status="package_generated", llm_verdict="pursue", llm_match_pct=88.0),
        forced=_lead(conn, "Umbrella", "Analyst", status="package_generated", llm_verdict="review", llm_match_pct=55.0),
        applied=_lead(conn, "Hooli", "Engineer", status="applied"),
    )
    conn.close()
    _package(paths.root, "Initech", "Platform Engineer")
    return keys


def _row(db: Path, key: str):
    conn = connect(db)
    row = conn.execute("SELECT match_pct, verdict, status FROM job_leads WHERE normalized_key = ?", (key,)).fetchone()
    conn.close()
    return row


def test_main_without_a_database_exits_one_and_writes_nothing(paths, capsys):
    assert rpa.main(paths.argv) == 1

    assert f"No leads DB found at {paths.db}" in capsys.readouterr().err
    assert not paths.db.exists()
    assert not paths.html.exists() and not paths.json.exists() and not paths.ui.exists()


def test_main_rescoring_writes_the_page_both_json_copies_and_the_card_audit(paths, capsys):
    keys = _seed(paths)

    assert rpa.main(paths.argv) == 0

    out = capsys.readouterr().out
    assert "Rescored 1 status='new' lead(s) with the current rule-based scorer." in out
    assert f"Wrote {paths.html} (5 leads, 1 ready to apply, 0 needing a decision)." in out
    assert f"→ {paths.json}" in out
    assert "Wrote workflow JSON (clarify=" in out

    html = paths.html.read_text(encoding="utf-8")
    assert "Initech" in html and "${READY_TO_APPLY_JSON}" not in html

    workflow = json.loads(paths.json.read_text(encoding="utf-8"))
    assert paths.ui.read_text(encoding="utf-8") == paths.json.read_text(encoding="utf-8")
    assert workflow["totalLeads"] == 5
    assert workflow["folderRoot"] == str(paths.root)
    assert workflow["scheduleHealth"]["level"] == "info"
    assert workflow["manualHandled"] == [{"status": "applied", "count": 1, "companies": ["Hooli"]}]
    assert [s["id"] for s in workflow["pipeline"]] == ["clarify", "send_resume", "wait_schedule", "decide_apply"]
    carded = json.dumps(workflow["stages"])
    assert keys.ready in carded and keys.forced in carded

    audit = json.loads((paths.json.parent / "card-audit.json").read_text(encoding="utf-8"))
    assert isinstance(audit, list)

    # The new lead got today's rule-based score; the unresolved marker survived.
    assert _row(paths.db, keys.fresh)["match_pct"] != 1.0
    assert _row(paths.db, keys.unresolved)["verdict"] == "REVIEW NEEDED"
    assert _row(paths.db, keys.unresolved)["match_pct"] == 1.0
    assert _row(paths.db, keys.applied)["match_pct"] == 1.0


def test_main_html_only_without_rescore_leaves_scores_and_json_alone(paths, capsys):
    keys = _seed(paths)

    assert rpa.main([*paths.argv, "--no-rescore", "--html-only"]) == 0

    out = capsys.readouterr().out
    assert "Rescored" not in out
    assert "Wrote workflow JSON" not in out
    assert paths.html.is_file()
    assert not paths.json.exists() and not paths.ui.exists()
    assert not (paths.json.parent / "card-audit.json").exists()
    assert _row(paths.db, keys.fresh)["match_pct"] == 1.0


def test_rescore_touches_only_new_leads_with_a_jd(tmp_path: Path):
    conn = connect(tmp_path / "leads.db")
    fresh = _lead(conn, "Acme", "Data Engineer")
    no_jd = _lead(conn, "Globex", "No JD", jd_text="")
    acted = _lead(conn, "Initech", "Acted On", status="pursued")
    marked = _lead(conn, "Umbrella", "Unresolved", verdict="REVIEW NEEDED")

    assert rpa._rescore_new_leads(conn) == 1

    rows = {
        r["normalized_key"]: r
        for r in conn.execute("SELECT normalized_key, match_pct, verdict, matched_skills, rationale FROM job_leads")
    }
    assert rows[fresh]["match_pct"] > 1.0
    assert "python" in [s.lower() for s in json.loads(rows[fresh]["matched_skills"])]
    assert isinstance(json.loads(rows[fresh]["rationale"]), list)
    for key in (no_jd, acted, marked):
        assert rows[key]["match_pct"] == 1.0
    assert rows[marked]["verdict"] == "REVIEW NEEDED"
    conn.close()


def test_package_on_disk_decides_ready_versus_forced(tmp_path: Path):
    root = tmp_path / "packages"
    conn = connect(tmp_path / "leads.db")
    ready = _lead(conn, "Initech", "Platform Engineer", status="package_generated", llm_verdict="pursue", llm_match_pct=88.0)
    no_files = _lead(conn, "Acme", "Data Engineer", status="package_generated", llm_verdict="pursue", llm_match_pct=91.0,
                     package_generated_at="2026-07-10T00:00:00+00:00")
    not_pursue = _lead(conn, "Umbrella", "Analyst", status="package_generated", llm_verdict=None, llm_match_pct=40.0,
                       package_generated_at="2026-07-12T00:00:00+00:00")
    _package(root, "Initech", "Platform Engineer")
    _package(root, "Umbrella", "Analyst")

    data = rpa.render(conn, output_root=root, now=NOW, automation_state_dir=tmp_path / "state")
    conn.close()

    assert [(l["normalizedKey"], l["matchPct"], l["fileCount"]) for l in data["ready_to_apply"]] == [(ready, 88.0, 2)]
    # Newest forced package first; a missing LLM verdict is shown as "review".
    assert [(l["normalizedKey"], l["verdict"]) for l in data["needs_decision_forced"]] == [
        (not_pursue, "review"),
        (no_files, "pursue"),
    ]


def test_package_for_a_posting_already_applied_to_is_not_ready(tmp_path: Path):
    root = tmp_path / "packages"
    url = "https://jobs.example.com/acme/postings/12345"
    conn = connect(tmp_path / "leads.db")
    _lead(conn, "Acme", "Data Engineer", status="applied", apply_url=url)
    _lead(conn, "Acme Corp", "Data Engineer II", status="package_generated", llm_verdict="pursue", apply_url=url)
    _package(root, "Acme Corp", "Data Engineer II")

    data = rpa.render(conn, output_root=root, now=NOW, automation_state_dir=tmp_path / "state")
    conn.close()

    assert data["ready_to_apply"] == [] and data["needs_decision_forced"] == []
    assert data["manual_handled"] == [{"status": "applied", "count": 2, "companies": ["Acme", "Acme Corp"]}]


def test_has_resume_and_cover_needs_both_documents(tmp_path: Path):
    folder = tmp_path / "Acme"
    assert rpa._has_resume_and_cover(folder) is False
    folder.mkdir()
    (folder / "My_RESUME.docx").write_bytes(b"PK")
    assert rpa._has_resume_and_cover(folder) is False
    (folder / "coverLetter.docx").write_bytes(b"PK")
    assert rpa._has_resume_and_cover(folder) is True


def test_poisoned_linkedin_list_leaves_out_mail_that_was_since_stored(tmp_path: Path):
    conn = connect(tmp_path / "leads.db")
    key = _lead(conn, "Acme", "Data Engineer")
    for mid in ("li-open", "li-linked", "li-parked"):
        record_message_processed(
            conn, mid, outcome="NEEDS_REVIEW", subject=f"InMail {mid}", from_address="hit-reply@linkedin.com", lead_keys=[]
        )
    add_job_conversation(conn, JobConversation(job_key=key, message_id="li-linked", direction="inbound", summary="pitch"))
    record_unmatched_message(
        conn,
        UnmatchedMessage(message_id="li-parked", direction="inbound", from_address="hit-reply@linkedin.com", subject="x"),
    )

    poisoned = rpa._list_poisoned_linkedin_messages(conn, now=NOW)
    conn.close()

    assert [p["messageId"] for p in poisoned] == ["li-open"]
    assert poisoned[0]["subject"] == "InMail li-open"


def _log(logs: Path, started: datetime, text: str = "=== Cycle complete ===\n") -> None:
    (logs / f"run-{started.strftime('%Y%m%d-%H%M%S')}.log").write_text(text, encoding="utf-8")


def test_month_uptime_ignores_logs_that_do_not_prove_a_finished_cycle(tmp_path: Path):
    logs = tmp_path / "logs"
    logs.mkdir()
    _log(logs, NOW.replace(day=2, hour=9, minute=5))
    _log(logs, NOW.replace(day=3, hour=9, minute=5), "started, then killed\n")  # no completion marker
    _log(logs, NOW + timedelta(days=1))  # after "now"
    (logs / "run-20260799-090000.log").write_text("=== Cycle complete ===\n", encoding="utf-8")  # not a date
    (logs / "run-202607-notes.log").write_text("=== Cycle complete ===\n", encoding="utf-8")  # not a run log name

    result = rpa._calendar_month_uptime(logs, now=NOW)

    assert (result["coveredHours"], result["okCycles"]) == (1, 1)
    assert result["expectedHours"] == 14 * 24 + 13
    assert result["monthLabel"] == "Jul 2026"


def test_month_uptime_without_a_logs_folder_is_zero(tmp_path: Path):
    result = rpa._calendar_month_uptime(tmp_path / "no-logs", now=NOW)

    assert (result["coveredHours"], result["uptimePct"], result["uptimeDisplay"]) == (0, 0.0, "0%")


def test_step_timings_come_from_the_latest_cycle_log(tmp_path: Path):
    logs = tmp_path / "logs"
    assert rpa._parse_latest_cycle_step_timings(logs) == []
    logs.mkdir()
    assert rpa._parse_latest_cycle_step_timings(logs) == []
    (logs / "run-20260714-090000.log").write_text("[2026-07-14 09:00:00 -0600] --- old step ---\n", encoding="utf-8")
    (logs / "run-20260715-090000.log").write_text(
        "\n".join(
            [
                "noise before any step",
                "[2026-07-15 09:00:00 -0600] --- triage inbox ---",
                "[2026-07-15 09:00:42 -0600] OK: triage inbox",
                "[2026-07-15 09:00:42 -0600] --- scan communications ---",
                "[2026-07-15 09:01:00 -0600] OK: some other step",
                "[2026-07-15 09:01:12 -0600] FAILED: scan communications (exit 3)",
                "[2026-07-15 09:01:12 -0600] --- interrupted step ---",
                "[2026-07-15 09:01:20 -0600] --- slow step ---",
                "[2026-07-15 09:06:20 -0600] TIMED OUT: slow step (>300s, killed)",
                "[not a timestamp] --- odd clock ---",
                "[2026-07-15 09:07:00 -0600] OK: odd clock",
                "[2026-07-15 09:07:00 -0600] --- still running ---",
            ]
        )
        + "\n",
        encoding="utf-8",
    )

    assert rpa._parse_latest_cycle_step_timings(logs) == [
        {"title": "triage inbox", "seconds": 42.0, "status": "ok"},
        {"title": "scan communications", "seconds": 30.0, "status": "failed"},
        {"title": "interrupted step", "seconds": None, "status": "incomplete"},
        {"title": "slow step", "seconds": 300.0, "status": "timed_out"},
        {"title": "odd clock", "seconds": None, "status": "ok"},
        {"title": "still running", "seconds": None, "status": "incomplete"},
    ]


def test_schedule_health_levels(tmp_path: Path):
    state = tmp_path / "automation" / "state"
    state.mkdir(parents=True)

    first_install = rpa._read_automation_schedule_health(state, now=NOW)
    assert first_install["level"] == "info"
    assert first_install["summary"].startswith("No last_ok_cycle yet")
    assert first_install["hoursSinceOk"] is None and first_install["cycleSteps"] == []

    (state / "last_ok_cycle").write_text("garbage", encoding="utf-8")
    (state / "expiry_epoch").write_text("garbage", encoding="utf-8")
    unreadable = rpa._read_automation_schedule_health(state, now=NOW)
    assert (unreadable["level"], unreadable["lastOkIso"], unreadable["expiryIso"]) == ("info", "", "")

    (state / "last_ok_cycle").write_text(str(int((NOW - timedelta(minutes=30)).timestamp())), encoding="utf-8")
    recent = rpa._read_automation_schedule_health(state, now=NOW)
    assert (recent["level"], recent["summary"], recent["stale"]) == ("ok", "Last successful cycle 0.5h ago.", False)

    stale = rpa._read_automation_schedule_health(state, now=NOW + timedelta(hours=9), stale_hours=6)
    assert stale["level"] == "warning"
    assert stale["summary"].startswith("No successful cycle in 10h (threshold 6h).")

    (state / "HALT").write_text("lock timeout\n", encoding="utf-8")
    halted = rpa._read_automation_schedule_health(state, now=NOW)
    assert (halted["level"], halted["summary"], halted["haltReason"]) == ("danger", "HALTED — lock timeout", "lock timeout")
    (state / "HALT").write_text("", encoding="utf-8")
    assert rpa._read_automation_schedule_health(state, now=NOW)["summary"] == "HALTED — (no reason recorded)"


def test_first_touch_subjects_and_reply_ids():
    assert rpa._is_first_touch_linkedin_subject("A new role for you") is True
    assert rpa._is_first_touch_linkedin_subject("") is False
    assert rpa._is_first_touch_linkedin_subject("  Message replied: A new role") is False

    assert rpa._stable_linkedin_reply_id({"normalizedKey": "acme::engineer", "messageId": "m-1"}) == "key:acme::engineer"
    assert rpa._stable_linkedin_reply_id({"messageId": "m-1"}) == "mid:m-1"
    assert rpa._stable_linkedin_reply_id({"recruiterName": " Pat Example ", "subject": "A Role"}) == "fallback:pat example|a role"

    assert rpa._prefer_gmail_linkedin_copy("gmail-1", "imap:<a@example>") is True
    assert rpa._prefer_gmail_linkedin_copy("imap:<b@example>", "imap:<a@example>") is False
    assert rpa._prefer_gmail_linkedin_copy("gmail-2", "gmail-1") is False
