"""scripts/backfill_contact_names.py: name nameless contacts from their own sign-offs."""

from __future__ import annotations

import importlib.util
import runpy
import sqlite3
import sys
from pathlib import Path

import pytest

from job_tracker.pipeline.store import connect

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "backfill_contact_names.py"
_spec = importlib.util.spec_from_file_location("backfill_contact_names", SCRIPT)
script = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(script)

KEY = "globex::data engineer"
SIGNED = "Hi Shawn,\n\nAre you open to a contract role?\n\nThanks,\nAnika Kapoor"


def _contact(conn, email, name="", *bodies):
    cid = conn.execute("INSERT INTO job_contacts (job_key, name, email) VALUES (?, ?, ?)", (KEY, name, email)).lastrowid
    for i, body in enumerate(bodies):
        conn.execute(
            "INSERT INTO job_conversations (job_key, contact_id, message_id, direction, occurred_at, body_text) "
            "VALUES (?, ?, ?, 'inbound', ?, ?)",
            (KEY, cid, f"m-{cid}-{i}", f"2026-12-0{i + 1}T00:00:00+00:00", body),
        )
    return cid


@pytest.fixture
def db(tmp_path):
    path = tmp_path / "leads.db"
    conn = connect(path)
    ids = {
        "anika": _contact(conn, "anika.kapoor@globex.example", "", "No sign-off here.", SIGNED),
        "named": _contact(conn, "sam@globex.example", "Sam Lee", SIGNED),
        "relay": _contact(conn, "no-reply@globex.example", "", SIGNED),
        "other": _contact(conn, "pat.jones@globex.example", "", SIGNED),
        "silent": _contact(conn, "lee.wong@globex.example", ""),
    }
    conn.commit()
    conn.close()
    return path, ids


def _names(path):
    conn = sqlite3.connect(path)
    try:
        return dict(conn.execute("SELECT id, COALESCE(name, '') FROM job_contacts"))
    finally:
        conn.close()


def test_dry_run_reports_the_name_that_agrees_with_the_address_and_writes_nothing(db, capsys):
    path, ids = db

    assert script.main(["--db", str(path)]) == 0

    out = capsys.readouterr().out
    assert "would set: Anika Kapoor" in out and "anika.kapoor@globex.example" in out
    assert "1 contact(s) would be named." in out
    assert _names(path)[ids["anika"]] == ""


def test_apply_writes_only_the_confirmed_name(db, capsys):
    path, ids = db

    assert script.main(["--db", str(path), "--apply"]) == 0

    assert "1 contact(s) named." in capsys.readouterr().out
    names = _names(path)
    assert names[ids["anika"]] == "Anika Kapoor"
    # Someone else's sign-off, a relay address and a contact with no mail stay blank.
    assert names[ids["other"]] == names[ids["relay"]] == names[ids["silent"]] == ""
    assert names[ids["named"]] == "Sam Lee"


def test_runs_as_a_script(db, monkeypatch, capsys):
    path, _ = db
    monkeypatch.setattr(sys, "argv", [str(SCRIPT), "--db", str(path)])

    with pytest.raises(SystemExit) as done:
        runpy.run_path(str(SCRIPT), run_name="__main__")

    assert done.value.code == 0
    assert "would be named" in capsys.readouterr().out
