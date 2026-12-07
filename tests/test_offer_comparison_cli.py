"""cli/offer_comparison.py: side-by-side list of offers on file."""

from __future__ import annotations

import json

import pytest

from job_tracker.cli import offer_comparison as cli
from job_tracker.pipeline.models import JobLead, JobOffer
from job_tracker.pipeline.store import add_job_offer, connect, upsert_lead


@pytest.fixture
def db(tmp_path, monkeypatch):
    monkeypatch.setattr(cli, "DEFAULT_DB_PATH", tmp_path / "default-must-not-be-used.db")
    return tmp_path / "leads.db"


def _lead(conn, company: str, title: str, *, llm_match_pct: float | None = None) -> str:
    lead = JobLead(
        company=company,
        title=title,
        source_message_id=f"m-{company}",
        source_label="recruiter_job",
        jd_text="python aws",
        status="offered",
    )
    upsert_lead(conn, lead)
    if llm_match_pct is not None:
        conn.execute(
            "UPDATE job_leads SET llm_match_pct = ? WHERE normalized_key = ?", (llm_match_pct, lead.normalized_key)
        )
        conn.commit()
    return lead.normalized_key


def _seed(db) -> None:
    conn = connect(db)
    acme = _lead(conn, "Acme", "Data Engineer", llm_match_pct=82.4)
    globex = _lead(conn, "Globex", "Platform Engineer")
    add_job_offer(
        conn,
        JobOffer(
            job_key=acme,
            base_salary=1000.0,
            bonus=50.0,
            equity="100 units",
            deadline="2026-09-30",
            received_at="2026-09-01T10:00:00+00:00",
        ),
    )
    add_job_offer(
        conn,
        JobOffer(
            job_key=globex,
            base_salary=1200.0,
            bonus=0.0,
            equity="",
            deadline="2026-10-05",
            decision="declined",
            received_at="2026-09-10T10:00:00+00:00",
        ),
    )
    # An offer whose lead is gone is left out: there is nothing to compare it with.
    add_job_offer(conn, JobOffer(job_key="nobody::nothing", base_salary=1.0, received_at="2026-09-20T10:00:00+00:00"))
    conn.close()


def test_no_offers_says_so(db, capsys):
    connect(db).close()

    assert cli.main(["--db", str(db)]) == 0

    lines = capsys.readouterr().out.splitlines()
    assert lines[0] == "=== Offer comparison (Phase 5) ==="
    assert lines[1].startswith("  (no job_offers rows")
    assert len(lines) == 2


def test_text_lists_each_offer_newest_first(db, capsys):
    _seed(db)

    assert cli.main(["--db", str(db)]) == 0

    out = capsys.readouterr().out
    assert "  • Globex — Platform Engineer  [match — · declined]" in out
    assert "      base=1200.0 bonus=0.0 equity=" in out
    assert "      deadline=2026-10-05 received=2026-09-10T10:00:00+00:00" in out
    assert "  • Acme — Data Engineer  [match 82% · pending]" in out
    assert "      base=1000.0 bonus=50.0 equity=100 units" in out
    assert "      deadline=2026-09-30 received=2026-09-01T10:00:00+00:00" in out
    assert out.index("Globex") < out.index("Acme")
    assert "nobody" not in out


def test_json_carries_the_lead_and_offer_fields(db, capsys):
    _seed(db)

    assert cli.main(["--db", str(db), "--json"]) == 0

    offers = json.loads(capsys.readouterr().out)["offers"]
    assert [o["company"] for o in offers] == ["Globex", "Acme"]
    assert offers[1] == {
        "company": "Acme",
        "title": "Data Engineer",
        "llm_match_pct": 82.4,
        "status": "offered",
        "base_salary": 1000.0,
        "bonus": 50.0,
        "equity": "100 units",
        "benefits_notes": "",
        "deadline": "2026-09-30",
        "received_at": "2026-09-01T10:00:00+00:00",
        "decision": "pending",
    }
    assert offers[0]["llm_match_pct"] is None
    assert offers[0]["decision"] == "declined"


def test_json_with_no_offers_is_an_empty_list(db, capsys):
    connect(db).close()

    assert cli.main(["--db", str(db), "--json"]) == 0

    assert json.loads(capsys.readouterr().out) == {"offers": []}
