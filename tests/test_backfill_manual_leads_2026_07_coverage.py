"""Tests for scripts/backfill_manual_leads_2026_07.py.

A one-off script whose ``main()`` holds hard-coded rows and opens the default
database with ``store.connect()``. Here ``main()`` only ever sees a database
under ``tmp_path`` (the script's ``store`` name is swapped for a proxy whose
``connect`` ignores the default path) and a folder root under ``tmp_path``.
None of the script's own values are repeated in this file: the tests of
``main()`` assert on counts and on structure only, and the tests of
``_ingest()`` use made-up rows.
"""

from __future__ import annotations

import importlib.util
from pathlib import Path

import pytest

from job_tracker.pipeline import store as real_store
from job_tracker.pipeline.models import LEAD_STAGES, normalize_key

_SCRIPT_PATH = Path(__file__).resolve().parents[1] / "scripts" / "backfill_manual_leads_2026_07.py"
_spec = importlib.util.spec_from_file_location("_cov_backfill_manual_leads_2026_07", _SCRIPT_PATH)
backfill = importlib.util.module_from_spec(_spec)
assert _spec.loader is not None
_spec.loader.exec_module(backfill)


class StoreProxy:
    """The real store, except `connect()` always opens the test database."""

    def __init__(self, db_path: Path):
        self.db_path = db_path
        self.connect_calls = 0

    def connect(self, *args, **kwargs):
        self.connect_calls += 1
        return real_store.connect(self.db_path)

    def __getattr__(self, name):
        return getattr(real_store, name)


class EveryPathExists:
    """Stands in for the folder root: `ROOT / "a" / "b"` is always one real
    file under tmp_path, so the "document is on disk" branch runs without
    naming any of the script's files."""

    def __init__(self, target: Path):
        self._target = target

    def __truediv__(self, _name):
        return self

    def exists(self) -> bool:
        return True

    def __str__(self) -> str:
        return str(self._target)


@pytest.fixture
def db_path(tmp_path):
    return tmp_path / "leads.db"


@pytest.fixture(autouse=True)
def proxy(tmp_path, db_path, monkeypatch):
    """Every test: `store.connect()` in the script opens tmp_path's database,
    and the folder root is an empty folder under tmp_path."""
    p = StoreProxy(db_path)
    monkeypatch.setattr(backfill, "store", p)
    empty_root = tmp_path / "packages"
    empty_root.mkdir()
    monkeypatch.setattr(backfill, "DESKTOP", empty_root)
    return p


def _rows(db_path: Path, sql: str) -> list[dict]:
    conn = real_store.connect(db_path)
    try:
        return [dict(r) for r in conn.execute(sql)]
    finally:
        conn.close()


def _count(db_path: Path, table: str) -> int:
    return _rows(db_path, f"SELECT COUNT(*) AS n FROM {table}")[0]["n"]


# --- _ingest, with made-up rows --------------------------------------------


def test_status_map_only_names_real_lead_stages():
    assert set(backfill._STATUS_STAGE.values()) <= set(LEAD_STAGES)


def test_ingest_stores_lead_contact_conversation_and_existing_documents(db_path, tmp_path):
    on_disk = tmp_path / "resume.docx"
    on_disk.write_bytes(b"r")
    missing = tmp_path / "cover.docx"
    conn = real_store.connect(db_path)

    key = backfill._ingest(
        conn,
        company="Acme Corp",
        title="Widget Engineer",
        status="rejected",
        when="2026-03-04",
        contact_name="Pat Example",
        contact_email="pat@example.com",
        contact_role="hiring_manager",
        note="position filled",
        apply_url="https://jobs.example.com/acme/1",
        jd_text="build widgets",
        documents=[("resume", on_disk), ("cover_letter", missing)],
    )
    conn.close()

    assert key == normalize_key("Acme Corp", "Widget Engineer")
    (lead,) = _rows(db_path, "SELECT * FROM job_leads")
    assert lead["normalized_key"] == key
    assert lead["status"] == "skipped"
    assert lead["verdict"] == "pursue"
    assert lead["source_label"] == "manual"
    assert lead["source_message_id"] == "manual-backfill-acme-corp"
    assert lead["apply_url"] == "https://jobs.example.com/acme/1"
    assert lead["jd_source"] == "manual" and lead["jd_text"] == "build widgets"

    (contact,) = _rows(db_path, "SELECT * FROM job_contacts")
    assert (contact["job_key"], contact["name"], contact["email"], contact["role"]) == (
        key,
        "Pat Example",
        "pat@example.com",
        "hiring_manager",
    )
    (conversation,) = _rows(db_path, "SELECT * FROM job_conversations")
    assert conversation["job_key"] == key
    assert conversation["contact_id"] == contact["id"]
    assert conversation["direction"] == "inbound"
    assert conversation["summary"] == "status: rejected — position filled"
    assert conversation["occurred_at"] == "2026-03-04"

    (document,) = _rows(db_path, "SELECT * FROM job_documents")
    assert (document["job_key"], document["doc_type"], document["path_or_url"]) == (key, "resume", str(on_disk))


def test_ingest_without_contact_note_or_documents(db_path):
    conn = real_store.connect(db_path)

    key = backfill._ingest(conn, company="Globex", title="Analyst", status="still_waiting", when="2026-03-05")
    conn.close()

    (lead,) = _rows(db_path, "SELECT * FROM job_leads")
    assert lead["normalized_key"] == key
    assert lead["status"] == "applied"
    assert lead["jd_source"] == "" and lead["apply_url"] == ""
    assert _count(db_path, "job_contacts") == 0
    (conversation,) = _rows(db_path, "SELECT * FROM job_conversations")
    assert conversation["contact_id"] is None
    assert conversation["summary"] == "status: still_waiting"
    # "Still waiting" records an application that was sent: the candidate's own message.
    assert conversation["direction"] == "outbound"
    assert _count(db_path, "job_documents") == 0


@pytest.mark.parametrize("status", sorted(backfill._STATUS_STAGE))
def test_ingest_maps_each_status_to_its_stage(db_path, status):
    conn = real_store.connect(db_path)
    key = backfill._ingest(conn, company="Initech", title="Tester", status=status, when="2026-03-06")
    conn.close()

    (lead,) = _rows(db_path, "SELECT normalized_key, status FROM job_leads")
    assert lead == {"normalized_key": key, "status": backfill._STATUS_STAGE[status]}
    # An application sent is outbound; what came back from the company
    # (a rejection, an interview, a closed req) is inbound.
    (conversation,) = _rows(db_path, "SELECT direction FROM job_conversations")
    expected = "outbound" if backfill._STATUS_STAGE[status] == "applied" else "inbound"
    assert conversation["direction"] == expected


def test_ingest_rejects_an_unknown_status_before_writing(db_path):
    conn = real_store.connect(db_path)
    with pytest.raises(KeyError):
        backfill._ingest(conn, company="Globex", title="Analyst", status="no-such-status", when="2026-03-05")
    conn.close()

    assert _count(db_path, "job_leads") == 0


# --- main(): counts and structure only -------------------------------------

EXPECTED_LEADS = 20
EXPECTED_WITH_CONTACT = 17
EXPECTED_DOCUMENT_SLOTS = 13
STAGES_USED = {"skipped", "applied", "interviewing", "package_generated"}


def test_main_writes_the_backlog_into_the_test_database_only(db_path, proxy, capsys):
    assert backfill.main() is None

    assert capsys.readouterr().out == "Backfill complete.\n"
    assert proxy.connect_calls == 1

    leads = _rows(db_path, "SELECT * FROM job_leads")
    assert len(leads) == EXPECTED_LEADS
    keys = {lead["normalized_key"] for lead in leads}
    for lead in leads:
        assert lead["normalized_key"] == normalize_key(lead["company"], lead["title"])
        assert lead["source_label"] == "manual"
        assert lead["source_message_id"].startswith("manual-backfill-")
        assert lead["status"] in STAGES_USED
    by_stage: dict[str, int] = {}
    for lead in leads:
        by_stage[lead["status"]] = by_stage.get(lead["status"], 0) + 1
    assert set(by_stage) == STAGES_USED
    assert by_stage["package_generated"] == 1
    assert sum(by_stage.values()) == EXPECTED_LEADS

    contacts = _rows(db_path, "SELECT * FROM job_contacts")
    assert len(contacts) == EXPECTED_WITH_CONTACT
    assert {c["job_key"] for c in contacts} <= keys
    assert len({c["job_key"] for c in contacts}) == EXPECTED_WITH_CONTACT
    assert {c["role"] for c in contacts} == {"recruiter", "hiring_manager"}

    conversations = _rows(db_path, "SELECT * FROM job_conversations")
    assert {c["job_key"] for c in conversations} <= keys
    contact_ids = {c["id"] for c in contacts}
    assert {c["contact_id"] for c in conversations if c["contact_id"] is not None} == contact_ids
    # Every lead the script ingests through `_ingest` gets one "status: ..."
    # entry; the single drafted-only lead gets none.
    status_entries = [c for c in conversations if c["summary"].startswith("status: ")]
    assert len(status_entries) == EXPECTED_LEADS - 1
    assert len({c["job_key"] for c in status_entries}) == EXPECTED_LEADS - 1
    drafted = next(lead for lead in leads if lead["status"] == "package_generated")
    assert drafted["normalized_key"] not in {c["job_key"] for c in conversations}
    applied_keys = {lead["normalized_key"] for lead in leads if lead["status"] == "applied"}
    assert applied_keys
    for c in status_entries:
        assert c["direction"] == ("outbound" if c["job_key"] in applied_keys else "inbound")
    assert all(c["direction"] == "inbound" for c in conversations if c not in status_entries)

    # The folder root is empty, so no document is recorded.
    assert _count(db_path, "job_documents") == 0


def test_main_records_documents_that_exist_on_disk(db_path, tmp_path, monkeypatch):
    target = tmp_path / "any-document.bin"
    target.write_bytes(b"d")
    monkeypatch.setattr(backfill, "DESKTOP", EveryPathExists(target))

    backfill.main()

    documents = _rows(db_path, "SELECT * FROM job_documents")
    assert len(documents) == EXPECTED_DOCUMENT_SLOTS
    assert {d["path_or_url"] for d in documents} == {str(target)}
    assert {d["doc_type"] for d in documents} == {"resume", "cover_letter", "jd_snapshot", "nda"}
    lead_keys = {r["normalized_key"] for r in _rows(db_path, "SELECT normalized_key FROM job_leads")}
    assert {d["job_key"] for d in documents} <= lead_keys


def test_running_main_twice_adds_no_leads_or_contacts(db_path, proxy):
    backfill.main()
    first = {r["normalized_key"]: r["status"] for r in _rows(db_path, "SELECT normalized_key, status FROM job_leads")}
    contacts_first = _count(db_path, "job_contacts")

    backfill.main()

    second = {r["normalized_key"]: r["status"] for r in _rows(db_path, "SELECT normalized_key, status FROM job_leads")}
    assert second == first
    assert _count(db_path, "job_contacts") == contacts_first
    assert proxy.connect_calls == 2
