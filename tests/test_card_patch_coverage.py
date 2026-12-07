"""card_patch: writing the patched JSON, the one-call refresh, and the background spawn.

The real `var/` folder and the real leads database are never used: REPO_ROOT
and DEFAULT_DB_PATH are pointed at tmp_path, and `subprocess.Popen` is faked.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

from job_tracker.pipeline import card_patch, pending_workflow
from job_tracker.pipeline.card_patch import NeedsFullRender, patch_lead_card, refresh, spawn_card_refresh, write_payload
from job_tracker.pipeline.models import JobConversation, JobLead
from job_tracker.pipeline.store import add_job_conversation, connect, upsert_lead


@pytest.fixture(autouse=True)
def _no_gmail(monkeypatch):
    monkeypatch.setattr(pending_workflow, "enrich_item_reply_links", lambda item, conn=None, **_k: None)


def _lead(conn, company: str, *, with_pitch: bool = True) -> str:
    lead = JobLead(company=company, title="Engineer", source_message_id=f"m-{company}", source_label="linkedin")
    upsert_lead(conn, lead)
    if with_pitch:
        add_job_conversation(
            conn,
            JobConversation(
                job_key=lead.normalized_key,
                message_id=f"in-{company}",
                channel="linkedin",
                direction="inbound",
                summary=f"Pitch from {company}",
                occurred_at="2026-11-01T15:00:00+00:00",
                body_text="Hello,\n\nWould you be open to a quick call?\n\nPat Example",
            ),
        )
    return lead.normalized_key


def _payload(*clarify_keys: str) -> dict:
    return {
        "pipeline": [
            {"id": "clarify", "count": len(clarify_keys)},
            {"id": "send_resume", "count": 0},
            {"id": "wait_schedule", "count": 0},
            {"id": "decide_apply", "count": 0},
        ],
        "stages": {
            "clarify": [
                {"normalizedKey": k, "stage": "clarify", "replyDue": True, "unansweredDays": 5, "todayRank": i}
                for i, k in enumerate(clarify_keys)
            ],
            "sendResume": [],
            "waitSchedule": [],
            "decideApply": {},
        },
        "unmatchedCommunications": [],
    }


def test_write_payload_writes_both_copies_and_leaves_no_temp_file(tmp_path: Path):
    json_path = tmp_path / "var" / "pending-actions.json"
    ui_path = tmp_path / "ui" / "public" / "pending-actions.json"
    payload = {"stages": {"clarify": [{"company": "Café Acme"}]}}

    write_payload(payload, json_path=json_path, ui_path=ui_path)

    assert json.loads(json_path.read_text(encoding="utf-8")) == payload
    assert ui_path.read_text(encoding="utf-8") == json_path.read_text(encoding="utf-8")
    assert "Café Acme" in json_path.read_text(encoding="utf-8")
    assert json_path.read_text(encoding="utf-8").endswith("}\n")
    assert sorted(p.name for p in json_path.parent.iterdir()) == ["pending-actions.json"]


def test_write_payload_without_a_ui_copy_writes_one_file(tmp_path: Path):
    json_path = tmp_path / "pending-actions.json"

    write_payload({"stages": {}}, json_path=json_path, ui_path=None)

    assert [p.name for p in tmp_path.iterdir()] == ["pending-actions.json"]


def test_refresh_reads_patches_and_rewrites_the_json(tmp_path: Path):
    conn = connect(tmp_path / "leads.db")
    closed = _lead(conn, "Acme")
    other = _lead(conn, "Globex")
    conn.execute("UPDATE job_leads SET status = 'skipped' WHERE normalized_key = ?", (closed,))
    conn.commit()
    json_path = tmp_path / "var" / "pending-actions.json"
    ui_path = tmp_path / "ui" / "pending-actions.json"
    json_path.parent.mkdir()
    json_path.write_text(json.dumps(_payload(closed, other)), encoding="utf-8")

    result = refresh(conn, closed, json_path=json_path, ui_path=ui_path)

    assert result == "removed"
    for path in (json_path, ui_path):
        written = json.loads(path.read_text(encoding="utf-8"))
        assert [c["normalizedKey"] for c in written["stages"]["clarify"]] == [other]
        assert written["pipeline"][0]["count"] == 1
        assert written["generatedAt"]
    conn.close()


def test_open_lead_with_nothing_to_answer_and_no_wait_needs_a_full_render(tmp_path: Path):
    conn = connect(tmp_path / "leads.db")
    key = _lead(conn, "Acme", with_pitch=False)
    payload = _payload(key)

    with pytest.raises(NeedsFullRender, match="neither waiting nor owed a reply"):
        patch_lead_card(conn, key, payload=payload)
    conn.close()


class _FakePopen:
    calls: list[tuple[list, dict]] = []

    def __init__(self, args, **kwargs):
        type(self).calls.append((args, kwargs))


@pytest.fixture()
def fake_repo(tmp_path: Path, monkeypatch):
    """A stand-in repo root whose leads.db counts as "the real one"."""
    db = tmp_path / "var" / "leads.db"
    db.parent.mkdir()
    db.write_bytes(b"")
    monkeypatch.setattr(card_patch, "REPO_ROOT", tmp_path)
    monkeypatch.setattr(card_patch, "DEFAULT_DB_PATH", db)
    _FakePopen.calls = []
    monkeypatch.setattr(card_patch.subprocess, "Popen", _FakePopen)
    return db


def test_spawn_starts_the_refresh_script_detached_for_the_real_database(tmp_path: Path, fake_repo: Path):
    spawn_card_refresh(fake_repo, "acme::engineer", message_id="msg-1")

    assert len(_FakePopen.calls) == 1
    args, kwargs = _FakePopen.calls[0]
    assert args == [
        sys.executable,
        str(tmp_path / "scripts" / "refresh_lead_card.py"),
        "--key",
        "acme::engineer",
        "--message-id",
        "msg-1",
    ]
    assert kwargs["cwd"] == tmp_path
    assert kwargs["start_new_session"] is True
    assert kwargs["stdout"].name == str(tmp_path / "var" / "refresh_lead_card.log")
    assert (tmp_path / "var" / "refresh_lead_card.log").is_file()


def test_spawn_leaves_out_the_message_id_when_there_is_none(fake_repo: Path):
    spawn_card_refresh(fake_repo, "acme::engineer")

    args, _kwargs = _FakePopen.calls[0]
    assert args[-2:] == ["--key", "acme::engineer"]
    assert "--message-id" not in args


def test_spawn_gives_up_quietly_when_the_log_cannot_be_opened(tmp_path: Path, fake_repo: Path, monkeypatch):
    # No var/ folder under this repo root, so opening the log fails.
    monkeypatch.setattr(card_patch, "REPO_ROOT", tmp_path / "missing-root")

    spawn_card_refresh(fake_repo, "acme::engineer")

    assert _FakePopen.calls == []


def test_spawn_gives_up_quietly_when_the_process_cannot_start(fake_repo: Path, monkeypatch):
    def refuse(*_args, **_kwargs):
        raise OSError("cannot fork")

    monkeypatch.setattr(card_patch.subprocess, "Popen", refuse)

    spawn_card_refresh(fake_repo, "acme::engineer")

    # The log was opened before the start failed; the caller saw no error.
    assert (fake_repo.parent / "refresh_lead_card.log").is_file()
