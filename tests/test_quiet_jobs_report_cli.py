"""cli/quiet_jobs_report.py: jobs still waiting on a reply after N days."""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone

import pytest

from job_tracker.cli import quiet_jobs_report as cli
from job_tracker.pipeline.models import JobLead
from job_tracker.pipeline.store import connect, set_awaiting_response, upsert_lead

NOW = datetime(2026, 9, 15, 12, 0, 0, tzinfo=timezone.utc)


class _FixedDatetime(datetime):
    @classmethod
    def now(cls, tz=None):
        return NOW if tz is not None else NOW.replace(tzinfo=None)


@pytest.fixture
def db(tmp_path, monkeypatch):
    monkeypatch.setattr(cli, "datetime", _FixedDatetime)
    monkeypatch.setattr(cli, "DEFAULT_DB_PATH", tmp_path / "default-must-not-be-used.db")
    return tmp_path / "leads.db"


def _lead(conn, company: str, title: str, *, status: str, since: str | None) -> str:
    lead = JobLead(
        company=company,
        title=title,
        source_message_id=f"m-{company}",
        source_label="recruiter_job",
        jd_text="python aws",
        status=status,
    )
    upsert_lead(conn, lead)
    if since is not None:
        set_awaiting_response(conn, lead.normalized_key, True, when=since)
    return lead.normalized_key


def _seed(db) -> dict[str, str]:
    conn = connect(db)
    keys = {
        # 12 days, written without a zone: read as UTC.
        "initech": _lead(
            conn,
            "Initech",
            "Platform Engineer",
            status="interviewing",
            since=(NOW - timedelta(days=12)).replace(tzinfo=None).isoformat(),
        ),
        # 20 days, written with a Z suffix.
        "acme": _lead(
            conn,
            "Acme",
            "Data Engineer",
            status="applied",
            since=(NOW - timedelta(days=20)).strftime("%Y-%m-%dT%H:%M:%SZ"),
        ),
        # 3 days: under the default threshold.
        "globex": _lead(
            conn, "Globex", "ML Engineer", status="package_generated", since=(NOW - timedelta(days=3)).isoformat()
        ),
        # Waiting a long time, but not in a status this report follows.
        "hooli": _lead(conn, "Hooli", "Backend Engineer", status="new", since=(NOW - timedelta(days=40)).isoformat()),
        # Followed status, never waiting on anyone.
        "umbrella": _lead(conn, "Umbrella", "Staff Engineer", status="following_up", since=None),
        # Followed status, unreadable timestamp.
        "vandelay": _lead(conn, "Vandelay", "Analytics Engineer", status="applied", since="last tuesday"),
    }
    conn.close()
    return keys


def test_text_report_lists_long_waits_longest_first(db, capsys):
    _seed(db)

    assert cli.main(["--db", str(db)]) == 0

    lines = capsys.readouterr().out.splitlines()
    assert lines[0] == "=== Quiet jobs (waiting ≥ 10 days) ==="
    assert lines[1] == "  • Acme — Data Engineer  [applied · 20d waiting]"
    assert lines[2] == "  • Initech — Platform Engineer  [interviewing · 12d waiting]"
    assert "Follow up: python scripts/generate_message.py --kind status_check_in" in lines[-1]
    listed = "\n".join(lines)
    for company in ("Globex", "Hooli", "Umbrella", "Vandelay"):
        assert company not in listed


def test_lower_threshold_includes_the_shorter_wait(db, capsys):
    _seed(db)

    assert cli.main(["--db", str(db), "--days", "3"]) == 0

    out = capsys.readouterr().out
    assert "waiting ≥ 3 days" in out
    assert "  • Globex — ML Engineer  [package_generated · 3d waiting]" in out
    assert out.index("Acme") < out.index("Initech") < out.index("Globex")


def test_json_report_carries_the_threshold_and_each_job(db, capsys):
    keys = _seed(db)

    assert cli.main(["--db", str(db), "--json", "--days", "15"]) == 0

    payload = json.loads(capsys.readouterr().out)
    assert payload["thresholdDays"] == 15
    assert payload["quiet"] == [
        {
            "company": "Acme",
            "title": "Data Engineer",
            "status": "applied",
            "waitingDays": 20,
            "since": (NOW - timedelta(days=20)).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "normalizedKey": keys["acme"],
        }
    ]


def test_nothing_quiet_says_none(db, capsys):
    conn = connect(db)
    _lead(conn, "Globex", "ML Engineer", status="applied", since=(NOW - timedelta(days=1)).isoformat())
    conn.close()

    assert cli.main(["--db", str(db)]) == 0

    out = capsys.readouterr().out
    assert out.splitlines() == ["=== Quiet jobs (waiting ≥ 10 days) ===", "  (none)"]


def test_the_report_does_not_change_the_database(db):
    keys = _seed(db)
    conn = connect(db)
    before = [tuple(r) for r in conn.execute("SELECT * FROM job_leads ORDER BY normalized_key")]
    conn.close()

    assert cli.main(["--db", str(db), "--json"]) == 0

    conn = connect(db)
    after = [tuple(r) for r in conn.execute("SELECT * FROM job_leads ORDER BY normalized_key")]
    conn.close()
    assert after == before
    assert len(after) == len(keys)
