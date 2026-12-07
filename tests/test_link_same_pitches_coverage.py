"""scripts/link_same_pitches.py: pair a stored paste with its stored email copy.

The script does not take a package root, so `pitch_match.DEFAULT_OUTPUT_ROOT`
(under the home directory) is pointed at tmp_path before anything is applied.
"""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

import pytest

from job_tracker.pipeline import pitch_match
from job_tracker.pipeline.models import JobContact, JobConversation, JobLead
from job_tracker.pipeline.store import add_job_contact, add_job_conversation, connect, get_lead_status, upsert_lead

_SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "link_same_pitches.py"
_spec = importlib.util.spec_from_file_location("link_same_pitches_cov_near", _SCRIPT)
link_script = importlib.util.module_from_spec(_spec)
sys.modules["link_same_pitches_cov_near"] = link_script
assert _spec.loader is not None
_spec.loader.exec_module(link_script)

PITCH = (
    "Hello, hope your week is going well. I am looking for a Platform Engineer "
    "(Kubernetes and Terraform), Springfield, twelve month contract, hybrid. "
    "Please let me know if you are available and would like to apply"
)
THREAD = "https://www.linkedin.com/messaging/thread/2-zzz999==/"


@pytest.fixture()
def resumes(tmp_path: Path, monkeypatch) -> Path:
    root = tmp_path / "resumes"
    monkeypatch.setattr(pitch_match, "DEFAULT_OUTPUT_ROOT", root)
    return root


def _lead(conn, *, company: str, title: str, message_id: str, channel: str, body: str, first_seen: str) -> str:
    lead = JobLead(company=company, title=title, source_message_id=message_id, source_label="linkedin_message")
    upsert_lead(conn, lead)
    conn.execute("UPDATE job_leads SET first_seen = ? WHERE normalized_key = ?", (first_seen, lead.normalized_key))
    conn.commit()
    add_job_contact(
        conn, JobContact(job_key=lead.normalized_key, name="Pat Example", role="recruiter", source_message_id=message_id)
    )
    add_job_conversation(
        conn,
        JobConversation(
            job_key=lead.normalized_key,
            message_id=message_id,
            channel=channel,
            direction="inbound",
            summary="Pat Example sent you a message",
            body_text=body,
        ),
    )
    return lead.normalized_key


def _seed_pair(db: Path) -> tuple[str, str]:
    conn = connect(db)
    email_key = _lead(
        conn,
        company="Globex",
        title="Platform Engineer",
        message_id="gmail-old",
        channel="email",
        body=f"Pat Example sent you a message\n\n{PITCH}\n\n{THREAD}\n",
        first_seen="2026-10-01T00:00:00+00:00",
    )
    paste_key = _lead(
        conn,
        company="End-client TBD via Pat Example",
        title="Platform Engineer (Kubernetes and Terraform)",
        message_id="paste:historic",
        channel="linkedin",
        body=f"Pat Example\n\n{PITCH}\n",
        first_seen="2026-10-20T00:00:00+00:00",
    )
    conn.close()
    return email_key, paste_key


def test_nothing_to_link_says_so(tmp_path: Path, resumes: Path, capsys):
    db = tmp_path / "leads.db"
    connect(db).close()

    assert link_script.main(["--db", str(db)]) == 0

    assert capsys.readouterr().out.strip() == "No stored copies of the same pitch."
    assert not resumes.exists()


def test_dry_run_lists_the_pair_and_changes_nothing(tmp_path: Path, resumes: Path, capsys):
    db = tmp_path / "leads.db"
    email_key, paste_key = _seed_pair(db)

    assert link_script.main(["--db", str(db), "--dry-run"]) == 0

    out = capsys.readouterr().out
    assert str({"kept": paste_key, "skipped": email_key}) in out
    assert "1 link(s)." in out
    conn = connect(db)
    assert get_lead_status(conn, email_key) == "new"
    assert conn.execute("SELECT COUNT(*) FROM job_conversations WHERE job_key = ?", (paste_key,)).fetchone()[0] == 1
    conn.close()
    assert not resumes.exists()


def test_apply_keeps_the_paste_and_skips_the_email_copy(tmp_path: Path, resumes: Path, capsys):
    db = tmp_path / "leads.db"
    email_key, paste_key = _seed_pair(db)

    assert link_script.main(["--db", str(db)]) == 0

    assert "1 link(s)." in capsys.readouterr().out
    conn = connect(db)
    assert get_lead_status(conn, email_key) == "skipped"
    assert get_lead_status(conn, paste_key) == "new"
    assert conn.execute("SELECT COUNT(*) FROM job_conversations WHERE job_key = ?", (paste_key,)).fetchone()[0] == 2
    conn.close()
    linkedin = list(resumes.rglob("communications/LinkedIn_thread.txt"))
    email = list(resumes.rglob("communications/Email_thread.txt"))
    assert len(linkedin) == 1 and len(email) == 1
    assert PITCH in linkedin[0].read_text(encoding="utf-8")
    assert "gmail-old" in email[0].read_text(encoding="utf-8")
