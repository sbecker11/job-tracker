"""Put one lead first on the cached page (scripts/refresh_one_lead.py).

The database and both page files are under tmp_path, and the package root
the card builder looks in is pointed at tmp_path too.
"""

from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path

import pytest

from job_tracker.pipeline import llm_apply, pending_workflow
from job_tracker.pipeline.models import JobConversation, JobLead
from job_tracker.pipeline.store import add_job_conversation, connect, upsert_lead

_SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "refresh_one_lead.py"
_MODULE_NAME = "refresh_one_lead_coverage_under_test"


@pytest.fixture()
def script():
    spec = importlib.util.spec_from_file_location(_MODULE_NAME, _SCRIPT)
    module = importlib.util.module_from_spec(spec)
    sys.modules[_MODULE_NAME] = module
    spec.loader.exec_module(module)
    return module


@pytest.fixture()
def files(tmp_path: Path, monkeypatch):
    monkeypatch.setattr(llm_apply, "DEFAULT_OUTPUT_ROOT", tmp_path / "packages")
    monkeypatch.setattr(pending_workflow, "enrich_item_reply_links", lambda item, conn=None: None)
    monkeypatch.setenv("JOB_TRACKER_LLM_REPLY", "0")
    db = tmp_path / "leads.db"
    connect(db).close()
    return {"db": db, "json": tmp_path / "var" / "pending-actions.json", "ui": tmp_path / "ui" / "pending-actions.json"}


def _argv(files: dict, company: str, title: str) -> list[str]:
    return [
        "--db",
        str(files["db"]),
        "--company",
        company,
        "--title",
        title,
        "--json",
        str(files["json"]),
        "--ui-json",
        str(files["ui"]),
    ]


def _lead(db: Path, company: str, title: str) -> str:
    conn = connect(db)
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
        return lead.normalized_key
    finally:
        conn.close()


def _write_page(path: Path, *cached: dict) -> None:
    payload = {
        "pipeline": [
            {"id": "clarify", "count": len(cached)},
            {"id": "send_resume", "count": 0},
            {"id": "wait_schedule", "count": 0},
            {"id": "decide_apply", "count": 0},
        ],
        "stages": {"clarify": list(cached), "sendResume": [], "waitSchedule": [], "decideApply": {}},
    }
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload), encoding="utf-8")


def test_without_a_cached_page_it_asks_for_a_full_render_first(script, files, capsys):
    _lead(files["db"], "Acme", "AI Engineer")

    rc = script.main(_argv(files, "Acme", "AI Engineer"))

    assert rc == 1
    assert f"No cached page at {files['json']}. Run a full render once first." in capsys.readouterr().err
    assert not files["json"].exists() and not files["ui"].exists()


def test_unknown_lead_is_an_error_and_the_page_is_left_alone(script, files, capsys):
    _write_page(files["json"], {"normalizedKey": "old::role", "company": "Old", "todayRank": 0})
    before = files["json"].read_text(encoding="utf-8")

    rc = script.main(_argv(files, "Nobody", "Nothing"))

    assert rc == 1
    assert "no lead for 'Nothing' @ 'Nobody'" in capsys.readouterr().err
    assert files["json"].read_text(encoding="utf-8") == before
    assert not files["ui"].exists()


def test_the_named_lead_becomes_card_one_and_cached_cards_are_kept(script, files, capsys):
    key = _lead(files["db"], "Acme", "AI Engineer")
    _write_page(files["json"], {"normalizedKey": "old::role", "company": "Old", "todayRank": 0, "draftReply": "cached"})

    rc = script.main(_argv(files, "Acme", "AI Engineer"))

    assert rc == 0
    page = json.loads(files["json"].read_text(encoding="utf-8"))
    clarify = page["stages"]["clarify"]
    assert [c["normalizedKey"] for c in clarify] == [key, "old::role"]
    assert clarify[0]["todayRank"] == 0
    assert clarify[0]["company"] == "Acme" and clarify[0]["title"] == "AI Engineer"
    assert clarify[1]["draftReply"] == "cached"
    assert page["pipeline"][0]["count"] == 2
    assert files["ui"].read_text(encoding="utf-8") == files["json"].read_text(encoding="utf-8")
    out = capsys.readouterr().out
    assert out.startswith("Card 1: AI Engineer @ Acme (")
    assert out.rstrip().endswith("other cards left cached.")


def test_the_lookup_gets_the_given_names_and_files(script, files, monkeypatch, capsys):
    seen: dict = {}

    def fake_refresh(conn, *, company, title, payload_path, ui_path):
        seen.update(company=company, title=title, payload_path=payload_path, ui_path=ui_path)
        return {"title": "AI Engineer", "company": "Acme", "recruiterName": "Pat Example"}

    monkeypatch.setattr(script, "refresh_named_lead", fake_refresh)
    _write_page(files["json"])

    assert script.main(_argv(files, "Acme", "AI Engineer")) == 0

    assert seen == {"company": "Acme", "title": "AI Engineer", "payload_path": files["json"], "ui_path": files["ui"]}
    assert capsys.readouterr().out == "Card 1: AI Engineer @ Acme (Pat Example) — other cards left cached.\n"


def test_default_page_files_are_the_repo_ones(script):
    repo = _SCRIPT.parents[1]

    assert script.DEFAULT_JSON == repo / "var" / "pending-actions.json"
    assert script.DEFAULT_UI_JSON == repo / "pending-actions-ui" / "public" / "pending-actions.json"
