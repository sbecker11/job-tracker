"""One-card page update after a status change (scripts/refresh_lead_card.py).

The full render it falls back to is a fake subprocess. The database, the two
page files and the lock file are under tmp_path.
"""

from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from job_tracker.pipeline import db_lock
from job_tracker.pipeline.models import JobConversation, JobLead
from job_tracker.pipeline.store import add_job_conversation, connect, upsert_lead

_SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "refresh_lead_card.py"
_MODULE_NAME = "refresh_lead_card_coverage_under_test"


class _Env:
    def __init__(self, module, monkeypatch, tmp_path: Path) -> None:
        self.module = module
        self.db = tmp_path / "leads.db"
        self.json = tmp_path / "var" / "pending-actions.json"
        self.ui_json = tmp_path / "ui" / "public" / "pending-actions.json"
        self.lock = tmp_path / "var" / "card.lock"
        self.render_rc = 0
        self.renders: list[tuple[list[str], dict]] = []
        self.lock_held_during_render: list[bool] = []
        connect(self.db).close()
        monkeypatch.setattr(module.subprocess, "run", self._render)

    def _render(self, cmd, **kwargs):
        self.renders.append(([str(c) for c in cmd], kwargs))
        self.lock_held_during_render.append(not self.lock_is_free())
        return SimpleNamespace(returncode=self.render_rc)

    def run(self, key: str, *extra: str) -> int:
        return self.module.main(
            [
                "--db",
                str(self.db),
                "--key",
                key,
                "--json",
                str(self.json),
                "--ui-json",
                str(self.ui_json),
                "--lock",
                str(self.lock),
                "--wait-lock-seconds",
                "0",
                *extra,
            ]
        )

    def lock_is_free(self) -> bool:
        probe = db_lock.try_acquire(self.lock)
        if probe is None:
            return False
        db_lock.release(probe)
        return True

    def lead(self, company: str, *, status: str = "new", title: str = "Engineer") -> str:
        conn = connect(self.db)
        try:
            lead = JobLead(company=company, title=title, source_message_id=f"m-{company}", source_label="linkedin")
            upsert_lead(conn, lead)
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
            if status != "new":
                conn.execute("UPDATE job_leads SET status = ? WHERE normalized_key = ?", (status, lead.normalized_key))
                conn.commit()
            return lead.normalized_key
        finally:
            conn.close()

    def write_page(self, *, clarify: list[dict] | None = None, send: list[dict] | None = None, unmatched: list[dict] | None = None) -> None:
        payload = {
            "pipeline": [
                {"id": "clarify", "count": len(clarify or [])},
                {"id": "send_resume", "count": len(send or [])},
                {"id": "wait_schedule", "count": 0},
                {"id": "decide_apply", "count": 0},
            ],
            "stages": {"clarify": clarify or [], "sendResume": send or [], "waitSchedule": [], "decideApply": {}},
            "unmatchedCommunications": unmatched or [],
        }
        self.json.parent.mkdir(parents=True, exist_ok=True)
        self.json.write_text(json.dumps(payload), encoding="utf-8")

    def page(self, path: Path | None = None) -> dict:
        return json.loads((path or self.json).read_text(encoding="utf-8"))


@pytest.fixture()
def env(monkeypatch, tmp_path: Path) -> _Env:
    spec = importlib.util.spec_from_file_location(_MODULE_NAME, _SCRIPT)
    module = importlib.util.module_from_spec(spec)
    sys.modules[_MODULE_NAME] = module
    spec.loader.exec_module(module)
    return _Env(module, monkeypatch, tmp_path)


def _card(key: str, rank: int, stage: str = "clarify") -> dict:
    return {"normalizedKey": key, "stage": stage, "replyDue": True, "unansweredDays": 9 - rank, "todayRank": rank}


def test_closed_lead_leaves_both_page_files_without_a_full_render(env, capsys):
    closed = env.lead("Acme", status="skipped")
    kept = env.lead("Globex", status="skipped")
    env.write_page(clarify=[_card(closed, 0), _card(kept, 1)])

    rc = env.run(closed)

    assert rc == 0
    assert env.renders == []
    for path in (env.json, env.ui_json):
        page = env.page(path)
        assert [c["normalizedKey"] for c in page["stages"]["clarify"]] == [kept]
        assert page["stages"]["clarify"][0]["todayRank"] == 0
        assert page["pipeline"][0]["count"] == 1
        assert page["generatedAt"]
    assert env.json.read_text(encoding="utf-8") == env.ui_json.read_text(encoding="utf-8")
    out = capsys.readouterr().out
    assert out.startswith("[") and out.rstrip().endswith(f"{closed}: removed")
    assert env.lock_is_free()


def test_message_id_drops_the_unmatched_card_it_was_logged_from(env):
    key = env.lead("Acme", status="skipped")
    env.write_page(
        clarify=[{"kind": "unmatched", "messageId": "msg-1", "stage": "clarify"}],
        unmatched=[{"messageId": "msg-1"}, {"messageId": "msg-2"}],
    )

    assert env.run(key, "--message-id", "msg-1") == 0

    page = env.page()
    assert page["stages"]["clarify"] == []
    assert page["unmatchedCommunications"] == [{"messageId": "msg-2"}]


def test_no_cached_page_falls_back_to_a_full_render_under_the_lock(env, capsys):
    env.render_rc = 4

    rc = env.run("acme::engineer")

    assert rc == 4
    ((cmd, kwargs),) = env.renders
    assert cmd[0] == sys.executable
    assert Path(cmd[1]).name == "render_pending_actions.py"
    assert cmd[2:] == ["--db", str(env.db), "--no-rescore"]
    assert kwargs["check"] is False
    assert Path(kwargs["cwd"]) == _SCRIPT.parents[1]
    assert env.lock_held_during_render == [True]
    assert env.lock_is_free()
    assert not env.json.exists() and not env.ui_json.exists()
    assert "acme::engineer: no cached page, full render" in capsys.readouterr().out


def test_send_resume_card_needs_the_full_render_and_the_page_is_left_alone(env, capsys):
    key = env.lead("Acme")
    env.write_page(send=[_card(key, 0, stage="send_resume")])
    before = env.json.read_text(encoding="utf-8")

    rc = env.run(key)

    assert rc == 0
    assert len(env.renders) == 1
    assert env.json.read_text(encoding="utf-8") == before
    assert not env.ui_json.exists()
    assert f"{key} is in send_resume; full render" in capsys.readouterr().out
    assert env.lock_is_free()


def test_busy_lock_leaves_the_card_to_the_next_cycle(env, capsys):
    key = env.lead("Acme", status="skipped")
    env.write_page(clarify=[_card(key, 0)])
    before = env.json.read_text(encoding="utf-8")
    holder = db_lock.try_acquire(env.lock)
    assert holder is not None
    try:
        rc = env.run(key)
    finally:
        db_lock.release(holder)

    assert rc == db_lock.LOCK_BUSY_EXIT_CODE
    assert env.renders == []
    assert env.json.read_text(encoding="utf-8") == before
    assert f"{key}: lock busy, left to the next cycle" in capsys.readouterr().out


def test_refresh_is_called_with_the_given_files_and_message_id(env, monkeypatch, capsys):
    seen: dict = {}

    def fake_refresh(conn, key, *, message_id, json_path, ui_path):
        seen.update(key=key, message_id=message_id, json_path=json_path, ui_path=ui_path)
        seen["lock_held"] = not env.lock_is_free()
        return "wait"

    monkeypatch.setattr(env.module, "refresh", fake_refresh)
    env.write_page()

    assert env.run("acme::engineer", "--message-id", "msg-9") == 0

    assert seen == {
        "key": "acme::engineer",
        "message_id": "msg-9",
        "json_path": env.json,
        "ui_path": env.ui_json,
        "lock_held": True,
    }
    assert capsys.readouterr().out.rstrip().endswith("acme::engineer: wait")
    assert env.lock_is_free()
