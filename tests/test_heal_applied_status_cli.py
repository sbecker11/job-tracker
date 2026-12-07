"""cli/heal_applied_status.py: move leads that were applied to but never left Ready to apply."""

from __future__ import annotations

import json

import pytest

from job_tracker.cli import heal_applied_status as cli
from job_tracker.pipeline.models import JobLead
from job_tracker.pipeline.store import connect, get_lead_status, list_job_conversations, upsert_lead

APPLIED_AT = "2026-09-01T10:00:00+00:00"
POSTING = "https://boards.example.com/acme/jobs/123?gh_jid=123"


@pytest.fixture
def db(tmp_path, monkeypatch):
    monkeypatch.setattr(cli, "DEFAULT_DB_PATH", tmp_path / "default-must-not-be-used.db")
    return tmp_path / "leads.db"


def _lead(conn, company: str, title: str, *, status: str, applied_at: str | None = None, apply_url: str = "") -> str:
    lead = JobLead(
        company=company,
        title=title,
        source_message_id=f"m-{company}-{title}",
        source_label="recruiter_job",
        apply_url=apply_url,
        jd_text="python aws",
        status=status,
    )
    upsert_lead(conn, lead)
    if applied_at is not None:
        conn.execute(
            "UPDATE job_leads SET applied_at = ? WHERE normalized_key = ?", (applied_at, lead.normalized_key)
        )
        conn.commit()
    return lead.normalized_key


def _seed(db) -> dict[str, str]:
    conn = connect(db)
    keys = {
        # Has an applied date but the status never moved.
        "lagging": _lead(conn, "Acme", "Data Engineer", status="package_generated", applied_at=APPLIED_AT),
        # Already applied, and shares its posting with a twin that was not.
        "donor": _lead(conn, "Globex", "Platform Engineer", status="applied", applied_at=APPLIED_AT, apply_url=POSTING),
        "twin": _lead(conn, "Globex", "Platform Engineer II", status="new", apply_url=POSTING),
        # Nothing wrong with this one.
        "fine": _lead(conn, "Initech", "ML Engineer", status="new"),
    }
    conn.close()
    return keys


def _statuses(db, keys: dict[str, str]) -> dict[str, str | None]:
    conn = connect(db)
    try:
        return {name: get_lead_status(conn, key) for name, key in keys.items()}
    finally:
        conn.close()


def test_dry_run_lists_what_would_change_and_writes_nothing(db, capsys):
    keys = _seed(db)

    assert cli.main(["--db", str(db), "--dry-run"]) == 0

    out = capsys.readouterr().out
    assert out.splitlines()[0] == "would heal: 2 lead(s)"
    assert f"  - Acme / Data Engineer: applied_at set ({APPLIED_AT}) but status='package_generated'" in out
    assert f"  - Globex / Platform Engineer II: same apply URL as {keys['donor']}" in out
    assert "Initech" not in out
    assert _statuses(db, keys) == {
        "lagging": "package_generated",
        "donor": "applied",
        "twin": "new",
        "fine": "new",
    }


def test_apply_moves_the_lagging_lead_and_the_twin_to_applied(db, capsys):
    keys = _seed(db)

    assert cli.main(["--db", str(db)]) == 0

    out = capsys.readouterr().out
    assert out.splitlines()[0] == "healed: 2 lead(s)"
    assert "  - Acme / Data Engineer:" in out
    assert _statuses(db, keys) == {"lagging": "applied", "donor": "applied", "twin": "applied", "fine": "new"}
    conn = connect(db)
    twin = conn.execute("SELECT applied_at FROM job_leads WHERE normalized_key = ?", (keys["twin"],)).fetchone()
    assert twin["applied_at"] == APPLIED_AT
    notes = list_job_conversations(conn, keys["twin"])
    assert len(notes) == 1
    assert notes[0]["summary"].startswith("CRM hygiene: marked applied")
    conn.close()


def test_second_run_has_nothing_left_to_heal(db, capsys):
    _seed(db)
    assert cli.main(["--db", str(db)]) == 0
    capsys.readouterr()

    assert cli.main(["--db", str(db)]) == 0

    assert capsys.readouterr().out.splitlines() == ["healed: 0 lead(s)"]


def test_json_output_lists_each_action(db, capsys):
    keys = _seed(db)

    assert cli.main(["--db", str(db), "--dry-run", "--json"]) == 0

    payload = json.loads(capsys.readouterr().out)
    assert payload["count"] == 2
    assert [a["normalized_key"] for a in payload["actions"]] == [keys["lagging"], keys["twin"]]
    assert payload["actions"][0]["company"] == "Acme"
    assert payload["actions"][0]["applied_at"] == APPLIED_AT
    assert _statuses(db, keys)["lagging"] == "package_generated"


def test_empty_database_heals_nothing(db, capsys):
    assert cli.main(["--db", str(db), "--json"]) == 0

    assert json.loads(capsys.readouterr().out) == {"count": 0, "actions": []}
