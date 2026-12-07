"""cli/market_withdrawal_draft.py: one draft file per job still open after an offer is accepted.

Every run passes --out-dir under tmp_path; HOME also points into tmp_path so
the default folder can never be the real one.
"""

from __future__ import annotations

import pytest

from job_tracker.cli import market_withdrawal_draft as cli
from job_tracker.pipeline.models import JobContact, JobLead
from job_tracker.pipeline.store import add_job_contact, connect, upsert_lead


@pytest.fixture
def db(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setattr(cli, "DEFAULT_DB_PATH", tmp_path / "default-must-not-be-used.db")
    return tmp_path / "leads.db"


def _lead(conn, company: str, title: str, *, status: str = "applied", match_pct: float = 50.0) -> str:
    lead = JobLead(
        company=company,
        title=title,
        source_message_id=f"m-{company}",
        source_label="recruiter_job",
        jd_text="python aws",
        match_pct=match_pct,
        status=status,
    )
    upsert_lead(conn, lead)
    return lead.normalized_key


def _run(db, out_dir, company="Acme", title="Senior Engineer") -> int:
    return cli.main(
        ["--db", str(db), "--accepted-company", company, "--accepted-title", title, "--out-dir", str(out_dir)]
    )


def test_drafts_one_note_per_open_job_and_skips_the_accepted_and_closed_ones(db, tmp_path, capsys):
    conn = connect(db)
    _lead(conn, "Acme", "Senior Engineer", status="offered", match_pct=95.0)
    globex = _lead(conn, "Globex", "Data Engineer", status="interviewing", match_pct=80.0)
    _lead(conn, "Initech", "Platform Engineer", status="applied", match_pct=60.0)
    _lead(conn, "Umbrella", "Backend Engineer", status="rejected", match_pct=90.0)
    _lead(conn, "Hooli", "ML Engineer", status="skipped", match_pct=85.0)
    add_job_contact(conn, JobContact(job_key=globex, name="Pat Example", email="pat@example.com"))
    conn.close()
    out_dir = tmp_path / "drafts"

    # The accepted job is matched whatever the capitals.
    assert _run(db, out_dir, company="ACME", title="senior engineer") == 0

    assert sorted(p.name for p in out_dir.iterdir()) == ["withdraw_01.txt", "withdraw_02.txt"]
    first = (out_dir / "withdraw_01.txt").read_text(encoding="utf-8")
    assert first.startswith("To: pat@example.com\nRe: Globex / Data Engineer\n\nHi Pat Example,\n")
    assert "the Data Engineer role at Globex" in first
    assert "I've accepted another offer" in first
    second = (out_dir / "withdraw_02.txt").read_text(encoding="utf-8")
    # No contact on file: a neutral greeting and no address to send to.
    assert second.startswith("To: ?\nRe: Initech / Platform Engineer\n\nHi there,\n")
    assert "the Platform Engineer role at Initech" in second

    out = capsys.readouterr().out
    assert "=== Market withdrawal drafts (2 active jobs) ===" in out
    assert "never auto-sends" in out
    assert f"--- Globex / Data Engineer → {out_dir / 'withdraw_01.txt'}" in out
    assert f"--- Initech / Platform Engineer → {out_dir / 'withdraw_02.txt'}" in out
    assert "Umbrella" not in out and "Hooli" not in out and "Acme" not in out


def test_same_company_other_title_still_gets_a_draft(db, tmp_path, capsys):
    conn = connect(db)
    _lead(conn, "Acme", "Senior Engineer", status="offered")
    _lead(conn, "Acme", "Staff Engineer", status="applied")
    conn.close()
    out_dir = tmp_path / "drafts"

    assert _run(db, out_dir) == 0

    assert [p.name for p in out_dir.iterdir()] == ["withdraw_01.txt"]
    assert "Re: Acme / Staff Engineer" in (out_dir / "withdraw_01.txt").read_text(encoding="utf-8")
    assert "(1 active jobs)" in capsys.readouterr().out


def test_nothing_open_writes_no_files_but_creates_the_folder(db, tmp_path, capsys):
    conn = connect(db)
    _lead(conn, "Acme", "Senior Engineer", status="accepted")
    conn.close()
    out_dir = tmp_path / "nested" / "drafts"

    assert _run(db, out_dir) == 0

    assert out_dir.is_dir()
    assert list(out_dir.iterdir()) == []
    assert "=== Market withdrawal drafts (0 active jobs) ===" in capsys.readouterr().out
    assert not (tmp_path / "home").exists()


def test_both_accepted_flags_are_required(db, tmp_path):
    with pytest.raises(SystemExit) as exc:
        cli.main(["--db", str(db), "--accepted-company", "Acme", "--out-dir", str(tmp_path / "drafts")])
    assert exc.value.code == 2
    assert not (tmp_path / "drafts").exists()
