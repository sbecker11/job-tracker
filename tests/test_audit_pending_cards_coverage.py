"""scripts/audit_pending_cards.py: report bad card states in a pending-actions JSON file."""

from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path

from job_tracker.pipeline.card_audit import CHECKS
from job_tracker.pipeline.models import JobConversation, JobLead
from job_tracker.pipeline.store import add_job_conversation, connect, upsert_lead

_SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "audit_pending_cards.py"
_spec = importlib.util.spec_from_file_location("audit_pending_cards_cov_near", _SCRIPT)
audit_script = importlib.util.module_from_spec(_spec)
sys.modules["audit_pending_cards_cov_near"] = audit_script
assert _spec.loader is not None
_spec.loader.exec_module(audit_script)

THREAD = "https://www.linkedin.com/messaging/thread/2-abc==/"
GOOD_CARD = {
    "id": "a",
    "channel": "linkedin",
    "threadUrl": THREAD,
    "recruiterName": "Pat Example",
    "draftReply": "Hi Pat,\n",
}
BAD_CARD = {"id": "b", "recruiterName": "pat@example.com", "recruiterEmail": "linkedin.com/in/someone"}


def _write_cards(tmp_path: Path, cards: list[dict]) -> Path:
    path = tmp_path / "pending-actions.json"
    path.write_text(json.dumps({"stages": {"clarify": cards}}), encoding="utf-8")
    return path


def test_clean_cards_exit_zero_without_a_database(tmp_path: Path, capsys):
    cards = _write_cards(tmp_path, [GOOD_CARD])
    missing_db = tmp_path / "no-such.db"

    rc = audit_script.main(["--json", str(cards), "--db", str(missing_db)])

    assert rc == 0
    assert capsys.readouterr().out.strip() == "Card check: no problems found."
    assert not missing_db.exists()


def test_bad_cards_exit_one_and_are_listed(tmp_path: Path, capsys):
    cards = _write_cards(tmp_path, [GOOD_CARD, BAD_CARD])

    rc = audit_script.main(["--json", str(cards), "--db", str(tmp_path / "no-such.db")])

    assert rc == 1
    out = capsys.readouterr().out
    assert "Card check: 2 problem(s)." in out
    assert CHECKS["email_as_name"] in out
    assert CHECKS["bad_email"] in out


def test_output_flag_writes_the_problems_as_json(tmp_path: Path, capsys):
    cards = _write_cards(tmp_path, [BAD_CARD])
    report = tmp_path / "card-audit.json"

    rc = audit_script.main(
        ["--json", str(cards), "--db", str(tmp_path / "no-such.db"), "--output", str(report)]
    )

    assert rc == 1
    written = json.loads(report.read_text(encoding="utf-8"))
    assert {"email_as_name", "bad_email"} <= {issue["check"] for issue in written}


def test_database_is_read_for_duplicate_messages_and_left_unchanged(tmp_path: Path, capsys):
    db = tmp_path / "leads.db"
    conn = connect(db)
    lead = JobLead(company="Acme", title="Engineer", source_message_id="m-1", source_label="linkedin")
    upsert_lead(conn, lead)
    key = lead.normalized_key
    body = "Pat here: the client would like to schedule a call with you on Friday afternoon."
    for mid in ("in-1", "in-2"):
        add_job_conversation(
            conn,
            JobConversation(
                job_key=key,
                message_id=mid,
                channel="linkedin",
                direction="inbound",
                summary="Engineer role",
                occurred_at="2026-10-20T16:52:26+00:00",
                body_text=body,
            ),
        )
    # Force a true duplicate row, as mail logged before the dedupe rule could be.
    conn.execute(
        "INSERT INTO job_conversations (job_key, message_id, channel, direction, summary, occurred_at, body_text) "
        "VALUES (?, 'in-3', 'linkedin', 'inbound', 'Engineer role', '2026-10-20T16:52:26+00:00', ?)",
        (key, body),
    )
    conn.commit()
    before = conn.execute("SELECT COUNT(*) FROM job_conversations").fetchone()[0]
    conn.close()
    cards = _write_cards(tmp_path, [{**GOOD_CARD, "normalizedKey": key}])

    rc = audit_script.main(["--json", str(cards), "--db", str(db)])

    assert rc == 1
    out = capsys.readouterr().out
    assert CHECKS["duplicate_inbound"] in out
    assert "two copies at 2026-10-20T16:52" in out
    conn = connect(db)
    assert conn.execute("SELECT COUNT(*) FROM job_conversations").fetchone()[0] == before
    conn.close()
