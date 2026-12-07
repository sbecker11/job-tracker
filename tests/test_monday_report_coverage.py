"""monday_report: queue sorting into buckets, schedule health levels, and the command line.

The package root, the state folder and the database are always under tmp_path.
"""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

from job_tracker.cli.monday_report import (
    _age_days,
    _fmt_lead,
    _interview_likelihood_score,
    _next_commands,
    _schedule_health,
    build_monday_snapshot,
    main,
    render_text,
)
from job_tracker.pipeline.llm_apply import _job_folder
from job_tracker.pipeline.store import connect

NOW = datetime(2026, 11, 2, 12, 0, 0, tzinfo=timezone.utc)


def _insert(conn, company: str, title: str, *, status: str = "new", days_old: int = 1, **fields) -> None:
    seen = (NOW - timedelta(days=days_old)).isoformat()
    row = {
        "normalized_key": f"{company.lower()}::{title.lower()}",
        "company": company,
        "title": title,
        "status": status,
        "match_pct": 50.0,
        "verdict": "review",
        "first_seen": seen,
        "last_seen": seen,
        "jd_text": "JD text",
        **fields,
    }
    columns = ", ".join(row)
    marks = ", ".join("?" for _ in row)
    conn.execute(f"INSERT INTO job_leads ({columns}) VALUES ({marks})", tuple(row.values()))
    conn.commit()


@pytest.fixture()
def env(tmp_path: Path):
    state = tmp_path / "state"
    state.mkdir()
    output = tmp_path / "packages"
    output.mkdir()
    db = tmp_path / "leads.db"
    connect(db).close()
    return SimpleNamespace(db=db, state=state, output=output)


def _snapshot(env, **kwargs) -> dict:
    return build_monday_snapshot(db_path=env.db, output_root=env.output, state_dir=env.state, now=NOW, **kwargs)


def test_leads_land_in_the_right_queues(env):
    conn = connect(env.db)
    _insert(conn, "Acme", "Waiting Role", status="pursued", awaiting_response_since=NOW.isoformat())
    _insert(conn, "Globex", "Review Role", llm_verdict="review", llm_match_pct=60.0)
    _insert(conn, "Initech", "Pursue No Package", llm_verdict="pursue", llm_match_pct=90.0)
    _insert(conn, "Umbrella", "Gate Cleared", match_pct=95.0, verdict="pursue")
    _insert(conn, "Hooli", "Claimed Package", status="package_generated", llm_verdict="pursue")
    _insert(conn, "Vandelay", "Closed Role", status="skipped", awaiting_response_since=NOW.isoformat())
    conn.close()

    snap = _snapshot(env)

    assert snap["counts"] == {
        "unmatchedCommunications": 0,
        "awaitingLlmReview": 1,
        "packagesReady": 0,  # the database says generated, but no files are on disk
        "waitingOnThem": 1,
        "needsDecision": 2,
    }
    assert [d["company"] for d in snap["waitingOnThem"]] == ["Acme"]
    assert {d["company"] for d in snap["needsDecision"]} == {"Globex", "Initech"}
    assert [d["company"] for d in snap["awaitingLlmReview"]] == ["Umbrella"]
    assert snap["awaitingLlmReview"][0]["age_days"] == 1
    assert "Vandelay" not in {d["company"] for d in snap["topInterviewLikelihood"]}
    assert any("process_awaiting_llm_review.py" in c for c in snap["nextCommands"])


def test_pursue_lead_with_a_package_on_disk_needs_no_decision(env):
    conn = connect(env.db)
    _insert(conn, "Initech", "Engineer", llm_verdict="pursue", llm_match_pct=90.0)
    conn.close()
    folder = env.output / "Initech" / "Engineer"
    folder.mkdir(parents=True)
    (folder / "Resume_Initech.docx").write_bytes(b"PK")
    (folder / "Cover_Letter_Initech.docx").write_bytes(b"PK")

    assert _snapshot(env)["counts"]["needsDecision"] == 0


def test_a_package_for_a_multi_word_company_and_title_is_found(env):
    # Packages are written by llm_apply with spaces turned into underscores and
    # other punctuation dropped: <Company>/<Title>/ = Vandelay_Industries/Senior_Data_Engineer_Remote.
    conn = connect(env.db)
    _insert(conn, "Vandelay Industries", "Senior Data Engineer (Remote)", status="package_generated", llm_verdict="pursue")
    _insert(conn, "Stark & Wayne", "Staff ML Engineer", llm_verdict="pursue", llm_match_pct=90.0)
    conn.close()
    for company, title in (("Vandelay Industries", "Senior Data Engineer (Remote)"), ("Stark & Wayne", "Staff ML Engineer")):
        folder = _job_folder(env.output, company=company, title=title)
        (folder / "Resume.docx").write_bytes(b"PK")
        (folder / "Cover_Letter.docx").write_bytes(b"PK")

    snap = _snapshot(env)

    assert snap["counts"]["packagesReady"] == 1
    assert snap["packagesReady"][0]["package_folder"] == str(
        env.output / "Vandelay_Industries" / "Senior_Data_Engineer_Remote"
    )
    assert snap["counts"]["needsDecision"] == 0


def test_top_list_is_ordered_by_likelihood_and_capped(env):
    conn = connect(env.db)
    _insert(conn, "Acme", "Direct", direct_recruiter_outreach=1, llm_match_pct=80.0)
    _insert(conn, "Globex", "Cold", direct_recruiter_outreach=0, llm_match_pct=80.0)
    _insert(conn, "Initech", "Old", direct_recruiter_outreach=0, llm_match_pct=80.0, days_old=30)
    conn.close()

    top = _snapshot(env, top_n=2)["topInterviewLikelihood"]

    assert [d["company"] for d in top] == ["Acme", "Globex"]
    assert top[0]["likelihood"] > top[1]["likelihood"]


def test_likelihood_counts_undecided_outreach_and_a_running_wait():
    base = {"direct_recruiter_outreach": False, "match_pct": 0, "age_days": 15}
    assert _interview_likelihood_score(base) == 0.0
    assert _interview_likelihood_score({**base, "direct_recruiter_outreach": None}) == 10.0
    assert _interview_likelihood_score({**base, "awaiting_response_since": "2026-11-01"}) == 5.0
    assert _interview_likelihood_score({**base, "direct_recruiter_outreach": 1, "llm_match_pct": 200}) == 85.0


def test_age_days_handles_missing_bad_and_naive_timestamps():
    assert _age_days(None, NOW) == 0
    assert _age_days("not-a-date", NOW) == 0
    assert _age_days("2026-10-30T12:00:00", NOW) == 3
    assert _age_days((NOW + timedelta(days=2)).isoformat(), NOW) == 0


def test_schedule_health_levels(tmp_path: Path):
    state = tmp_path / "state"
    state.mkdir()

    assert _schedule_health(state, now=NOW)["level"] == "info"

    (state / "last_ok_cycle").write_text("not-a-number", encoding="utf-8")
    unreadable = _schedule_health(state, now=NOW)
    assert (unreadable["level"], unreadable["hoursSinceOk"]) == ("info", None)

    (state / "last_ok_cycle").write_text(str(int((NOW - timedelta(hours=5)).timestamp())), encoding="utf-8")
    stale = _schedule_health(state, now=NOW)
    assert stale["level"] == "warning"
    assert stale["summary"] == "No OK cycle in 5h (pipeline may be behind)"
    assert stale["hoursSinceOk"] == 5.0

    (state / "last_ok_cycle").write_text(str(int((NOW - timedelta(minutes=30)).timestamp())), encoding="utf-8")
    assert _schedule_health(state, now=NOW)["summary"] == "Last OK cycle 0.5h ago"

    (state / "HALT").write_text("", encoding="utf-8")
    halted = _schedule_health(state, now=NOW)
    assert (halted["level"], halted["summary"], halted["halted"]) == ("danger", "HALTED — (no reason)", True)


def test_next_commands_follow_what_is_queued():
    idle = _next_commands(unmatched=0, awaiting=0, packages=0, halted=False)
    busy = _next_commands(unmatched=2, awaiting=1, packages=3, halted=True)

    assert not any("install.sh" in c or "resolve_communication" in c for c in idle)
    assert busy[0].startswith("cd ../recruiting-automation && ./install.sh")
    assert any("resolve_communication.py --list" in c for c in busy)
    assert any("process_awaiting_llm_review.py" in c for c in busy)
    assert any(c.startswith("open http://127.0.0.1:3174/") for c in busy)
    assert busy[-len(idle):] == idle


def test_lead_line_shows_match_age_and_outreach():
    assert _fmt_lead({"company": "Acme", "title": "Engineer", "llm_match_pct": 82.4, "age_days": 3,
                      "direct_recruiter_outreach": 1, "likelihood": 77.1}) == "  • Acme — Engineer  [82% · 3d · ★direct L=77.1]"
    assert _fmt_lead({"age_days": 0, "direct_recruiter_outreach": 0}) == "  • ? — ?  [— · 0d · ·no]"
    assert _fmt_lead({"match_pct": 40, "age_days": 2}) == "  • ? — ?  [40% · 2d · ?dro]"


def test_cli_text_report_exits_zero(env, capsys):
    conn = connect(env.db)
    _insert(conn, "Acme", "Engineer", status="pursued", awaiting_response_since=NOW.isoformat())
    conn.execute(
        "INSERT INTO unmatched_messages (message_id, detected_at, subject, from_address) VALUES (?, ?, ?, ?)",
        ("mid-1", NOW.isoformat(), "Re: role", "pat@example.com"),
    )
    conn.commit()
    conn.close()

    rc = main(["--db", str(env.db), "--output-root", str(env.output), "--state-dir", str(env.state), "--top", "3"])

    assert rc == 0
    out = capsys.readouterr().out
    assert "=== MONDAY v1 — decide now ===" in out
    assert "  1. Unmatched / clarify     1" in out
    assert "  • pat@example.com | Re: role" in out
    assert "--- Waiting on them (1 shown) ---" in out
    assert "--- Packages ready (0 shown) ---\n  (none)" in out


def test_cli_exits_two_when_the_schedule_is_halted(env, capsys):
    (env.state / "HALT").write_text("lock timeout", encoding="utf-8")

    rc = main(["--db", str(env.db), "--output-root", str(env.output), "--state-dir", str(env.state), "--json"])

    assert rc == 2
    snap = json.loads(capsys.readouterr().out)
    assert snap["schedule"]["summary"] == "HALTED — lock timeout"
    assert snap["nextCommands"][0].startswith("cd ../recruiting-automation && ./install.sh")


def test_cli_finds_the_state_folder_from_the_workspace_variable(env, tmp_path: Path, monkeypatch, capsys):
    workspace = tmp_path / "workspace"
    state = workspace / "recruiting-automation" / "state"
    state.mkdir(parents=True)
    (state / "HALT").write_text("from the workspace", encoding="utf-8")
    monkeypatch.setenv("RECRUITING_AUTOMATION_WORKSPACE_ROOT", str(workspace))

    rc = main(["--db", str(env.db), "--output-root", str(env.output), "--json"])

    assert rc == 2
    schedule = json.loads(capsys.readouterr().out)["schedule"]
    assert schedule["stateDir"] == str(state)
    assert schedule["haltReason"] == "from the workspace"


def test_render_text_uses_the_snapshot_time(env):
    text = render_text(_snapshot(env))
    assert text.endswith(f"Generated: {NOW.isoformat()}")
