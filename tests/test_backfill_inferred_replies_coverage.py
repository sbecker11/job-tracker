"""scripts/backfill_inferred_replies.py: TURN-6 for mail logged before the rule.

Rows are inserted with plain SQL, because `add_job_conversation` now adds the
inferred reply itself; the backfill only matters for rows stored without it.
"""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

import pytest

from job_tracker.pipeline.models import JobLead, normalize_key
from job_tracker.pipeline.store import INFERRED_REPLY_PREFIX, connect, upsert_lead

_SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "backfill_inferred_replies.py"
_spec = importlib.util.spec_from_file_location("backfill_inferred_replies_cov_near", _SCRIPT)
backfill = importlib.util.module_from_spec(_spec)
sys.modules["backfill_inferred_replies_cov_near"] = backfill
assert _spec.loader is not None
_spec.loader.exec_module(backfill)

KEY = normalize_key("Acme", "Data Engineer")


def _row(conn, mid: str, direction: str, summary: str, at: str, *, key: str = KEY) -> None:
    conn.execute(
        "INSERT INTO job_conversations (job_key, message_id, channel, direction, summary, occurred_at, body_text) "
        "VALUES (?, ?, 'linkedin', ?, ?, ?, ?)",
        (key, mid, direction, summary, at, summary),
    )
    conn.commit()


@pytest.fixture()
def db(tmp_path: Path) -> Path:
    path = tmp_path / "leads.db"
    conn = connect(path)
    upsert_lead(conn, JobLead(company="Acme", title="Data Engineer", source_message_id="s", source_label="linkedin_message"))
    conn.close()
    return path


def _outbound(db: Path) -> list[tuple[str, str]]:
    conn = connect(db)
    rows = [
        (r["message_id"], r["occurred_at"])
        for r in conn.execute(
            "SELECT message_id, occurred_at FROM job_conversations WHERE direction = 'outbound' ORDER BY occurred_at"
        )
    ]
    conn.close()
    return rows


def test_dry_run_reports_the_reply_and_writes_nothing(db: Path, capsys):
    conn = connect(db)
    _row(conn, "m1", "inbound", "Data Engineer role", "2026-10-16T19:41:00+00:00")
    _row(conn, "m2", "inbound", "Message replied: Data Engineer role", "2026-10-22T16:10:00+00:00")
    conn.close()

    assert backfill.main(["--db", str(db)]) == 0

    out = capsys.readouterr().out
    assert "2026-10-22T16:10  [new] Acme | Data Engineer  <- Message replied: Data Engineer role" in out
    assert "1 inferred reply would be added (dry run) of 1 'Message replied' notices." in out
    assert _outbound(db) == []


def test_apply_adds_the_reply_one_minute_before_the_notice(db: Path, capsys):
    conn = connect(db)
    _row(conn, "m1", "inbound", "Data Engineer role", "2026-10-16T19:41:00+00:00")
    _row(conn, "m2", "inbound", "Message replied: Data Engineer role", "2026-10-22T16:10:00+00:00")
    conn.close()

    assert backfill.main(["--db", str(db), "--apply"]) == 0

    assert "1 inferred reply added of 1 'Message replied' notices." in capsys.readouterr().out
    assert _outbound(db) == [(f"{INFERRED_REPLY_PREFIX}m2", "2026-10-22T16:09:00+00:00")]


def test_second_apply_adds_nothing_more(db: Path, capsys):
    conn = connect(db)
    _row(conn, "m2", "inbound", "Message replied: Data Engineer role", "2026-10-22T16:10:00+00:00")
    conn.close()
    assert backfill.main(["--db", str(db), "--apply"]) == 0
    capsys.readouterr()

    assert backfill.main(["--db", str(db), "--apply"]) == 0

    assert "0 inferred replies added of 1 'Message replied' notices." in capsys.readouterr().out
    assert len(_outbound(db)) == 1


def test_notice_after_a_logged_reply_or_another_notice_is_skipped(db: Path, capsys):
    conn = connect(db)
    _row(conn, "m1", "inbound", "Data Engineer role", "2026-10-16T19:41:00+00:00")
    _row(conn, "s1", "outbound", "clarifiers", "2026-10-22T16:06:00+00:00")
    _row(conn, "m2", "inbound", "Message replied: Data Engineer role", "2026-10-22T16:10:00+00:00")
    _row(conn, "m3", "inbound", "Message replied: Data Engineer role", "2026-10-22T16:20:00+00:00")
    conn.close()

    assert backfill.main(["--db", str(db), "--apply"]) == 0

    assert "0 inferred replies added of 2 'Message replied' notices." in capsys.readouterr().out
    assert _outbound(db) == [("s1", "2026-10-22T16:06:00+00:00")]


def test_notice_without_a_readable_time_is_counted_but_not_backfilled(db: Path, capsys):
    conn = connect(db)
    _row(conn, "m2", "inbound", "Message replied: Data Engineer role", "not-a-date")
    _row(conn, "m3", "inbound", "Message replied: Data Engineer role", "2026-10-22T16:20:00Z")
    conn.close()

    assert backfill.main(["--db", str(db), "--apply"]) == 0

    assert "1 inferred reply added of 2 'Message replied' notices." in capsys.readouterr().out
    assert [mid for mid, _ in _outbound(db)] == [f"{INFERRED_REPLY_PREFIX}m3"]
