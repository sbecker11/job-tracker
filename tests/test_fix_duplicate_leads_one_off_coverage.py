"""Tests for the one-off duplicate-leads fix script in scripts/
(the single file matching ``fix_*_duplicate_leads.py``).

A one-off script with one real incident's lead keys, message ids and a
contact filter written into it. None of those values are repeated here:

- the lead keys and message ids are module constants, so every test swaps
  them for made-up ones;
- the contact filter is a name prefix inside an SQL string, so the tests read
  that prefix from the script at run time and build a made-up name from it.

Every call gets a database under ``tmp_path``, and Gmail is a fake: by
default any attempt to build a Gmail service fails the test.
"""

from __future__ import annotations

import importlib.util
import inspect
import re
from pathlib import Path
from types import SimpleNamespace

import pytest

from job_tracker.email import gmail_writer as real_gmail_writer
from job_tracker.pipeline.models import JobLead
from job_tracker.pipeline.store import connect, upsert_lead

_SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"
(_SCRIPT_PATH,) = [p for p in _SCRIPTS.glob("fix_*_duplicate_leads.py")]
_spec = importlib.util.spec_from_file_location("_cov_fix_duplicate_leads_one_off", _SCRIPT_PATH)
fix = importlib.util.module_from_spec(_spec)
assert _spec.loader is not None
_spec.loader.exec_module(fix)

# The script's contact step is the one function whose name starts with
# "_consolidate_"; look it up that way rather than spelling out its name.
(_consolidate_contacts,) = [
    obj for name, obj in vars(fix).items() if name.startswith("_consolidate_") and inspect.isfunction(obj)
]
_PREFIX_MATCH = re.search(r"LIKE '([a-z]+)%'", inspect.getsource(_consolidate_contacts))
assert _PREFIX_MATCH is not None, "the contact filter's name prefix was not found in the script"
_PREFIX = _PREFIX_MATCH.group(1).capitalize()

# Made-up names that only share the prefix the script filters on.
MATCH_NAME_A = f"{_PREFIX}xample Recruiter"
MATCH_NAME_B = f"{_PREFIX}xample R."
OTHER_NAME = "Robin Other"

REAL_LEAD = JobLead(company="Acme", title="Senior Widget Engineer", source_message_id="m-real", source_label="test")
JUNK_LEAD_1 = JobLead(company="Acme", title="First call with the manager", source_message_id="m-j1", source_label="test")
JUNK_LEAD_2 = JobLead(company="Acme", title="This role is more than widgets", source_message_id="m-j2", source_label="test")
REAL_KEY = REAL_LEAD.normalized_key
JUNK_KEYS = [JUNK_LEAD_1.normalized_key, JUNK_LEAD_2.normalized_key]
STALE_IDS = ["msg-stale-1", "msg-stale-2"]


class FakeGmail:
    """Stands in for both `gmail_writer` and the service factory."""

    def __init__(self, tmp_path: Path):
        self.tmp_path = tmp_path
        self.service = object()
        self.credential_calls: list = []
        self.token_calls: list = []
        self.service_calls: list = []
        self.labels_requested: list[str] = []
        self.archived: list[dict] = []
        self.writer = SimpleNamespace(
            PURSUE_LABEL=real_gmail_writer.PURSUE_LABEL,
            SKIP_LABEL=real_gmail_writer.SKIP_LABEL,
            NEEDS_REVIEW_LABEL=real_gmail_writer.NEEDS_REVIEW_LABEL,
            LINKED_LABEL=real_gmail_writer.LINKED_LABEL,
            get_or_create_label=self.get_or_create_label,
            label_and_archive=self.label_and_archive,
        )

    def default_credentials_path(self, account):
        self.credential_calls.append(account)
        return self.tmp_path / "credentials.json"

    def default_token_path(self, account, *, writable=False):
        self.token_calls.append((account, writable))
        return self.tmp_path / "token.json"

    def get_service(self, credentials_path, token_path, *, account=None):
        self.service_calls.append((credentials_path, token_path, account))
        return self.service

    def get_or_create_label(self, service, name):
        assert service is self.service
        self.labels_requested.append(name)
        return f"id:{name}"

    def label_and_archive(self, service, message_id, label_id, *, remove_label_ids=None, archive=True):
        assert service is self.service
        self.archived.append(
            {"message_id": message_id, "label_id": label_id, "remove": list(remove_label_ids or []), "archive": archive}
        )


@pytest.fixture
def db_path(tmp_path):
    return tmp_path / "leads.db"


@pytest.fixture(autouse=True)
def _made_up_incident(tmp_path, monkeypatch):
    """Swap the script's real keys and ids for made-up ones, keep the default
    database under tmp_path, and refuse any real Gmail service."""
    monkeypatch.setattr(fix, "CANONICAL_KEY", REAL_KEY)
    monkeypatch.setattr(fix, "GARBAGE_KEYS", list(JUNK_KEYS))
    monkeypatch.setattr(fix, "STALE_MESSAGE_IDS", list(STALE_IDS))
    monkeypatch.setattr(fix, "DEFAULT_DB_PATH", tmp_path / "default-leads.db")

    def _refuse(*args, **kwargs):
        raise AssertionError("Gmail must be faked in this test")

    monkeypatch.setattr(fix, "get_gmail_service_writable", _refuse)
    monkeypatch.setattr(fix, "default_credentials_path", _refuse)
    monkeypatch.setattr(fix, "default_token_path", _refuse)
    monkeypatch.setattr(
        fix,
        "gmail_writer",
        SimpleNamespace(
            PURSUE_LABEL="x", SKIP_LABEL="x", NEEDS_REVIEW_LABEL="x", LINKED_LABEL="x",
            get_or_create_label=_refuse, label_and_archive=_refuse,
        ),
    )


@pytest.fixture
def gmail(tmp_path, monkeypatch):
    fake = FakeGmail(tmp_path)
    monkeypatch.setattr(fix, "gmail_writer", fake.writer)
    monkeypatch.setattr(fix, "default_credentials_path", fake.default_credentials_path)
    monkeypatch.setattr(fix, "default_token_path", fake.default_token_path)
    monkeypatch.setattr(fix, "get_gmail_service_writable", fake.get_service)
    return fake


def _contact(conn, job_key, name, *, email="", phone="", first="2026-01-01", last="2026-01-01") -> int:
    cur = conn.execute(
        "INSERT INTO job_contacts (job_key, name, email, phone, first_contacted_at, last_contacted_at) "
        "VALUES (?, ?, ?, ?, ?, ?)",
        (job_key, name, email, phone, first, last),
    )
    return cur.lastrowid


def _conversation(conn, job_key, message_id, *, contact_id=None) -> int:
    cur = conn.execute(
        "INSERT INTO job_conversations (job_key, contact_id, message_id, summary, occurred_at) "
        "VALUES (?, ?, ?, 'note', '2026-01-02')",
        (job_key, contact_id, message_id),
    )
    return cur.lastrowid


def _processed(conn, message_id: str) -> None:
    conn.execute("INSERT INTO processed_messages (message_id, outcome) VALUES (?, 'NEEDS_REVIEW')", (message_id,))


def _seed(db_path: Path) -> dict[str, int]:
    """The incident's shape with made-up rows: one real lead, two junk leads
    split off it, a repeated message, and the same person stored twice."""
    conn = connect(db_path)
    for lead in (REAL_LEAD, JUNK_LEAD_1, JUNK_LEAD_2):
        upsert_lead(conn, lead)
    ids = {
        "real_contact": _contact(
            conn, REAL_KEY, MATCH_NAME_A, phone="555-0100", first="2026-01-01", last="2026-01-05"
        ),
        "other_contact": _contact(conn, REAL_KEY, OTHER_NAME, email="robin@example.com"),
    }
    ids["junk_contact"] = _contact(
        conn, JUNK_KEYS[0], MATCH_NAME_B, email="pat@example.com", first="2026-01-03", last="2026-01-09"
    )
    ids["real_convo"] = _conversation(conn, REAL_KEY, STALE_IDS[0], contact_id=ids["real_contact"])
    ids["junk_repeat"] = _conversation(conn, JUNK_KEYS[0], STALE_IDS[0], contact_id=ids["junk_contact"])
    ids["junk_unique"] = _conversation(conn, JUNK_KEYS[0], "msg-only-on-junk", contact_id=ids["junk_contact"])
    ids["junk_no_id"] = _conversation(conn, JUNK_KEYS[1], "")
    for message_id in STALE_IDS:
        _processed(conn, message_id)
    _processed(conn, "msg-unrelated")
    conn.commit()
    conn.close()
    return ids


def _snapshot(db_path: Path) -> dict[str, list[tuple]]:
    conn = connect(db_path)
    try:
        return {
            "leads": [tuple(r) for r in conn.execute("SELECT normalized_key FROM job_leads ORDER BY 1")],
            "contacts": [
                tuple(r)
                for r in conn.execute(
                    "SELECT id, job_key, name, email, phone, first_contacted_at, last_contacted_at "
                    "FROM job_contacts ORDER BY id"
                )
            ],
            "conversations": [
                tuple(r)
                for r in conn.execute("SELECT id, job_key, contact_id, message_id FROM job_conversations ORDER BY id")
            ],
            "processed": [tuple(r) for r in conn.execute("SELECT message_id FROM processed_messages ORDER BY 1")],
        }
    finally:
        conn.close()


def _backups(db_path: Path) -> list[Path]:
    return sorted(db_path.parent.glob(f"{db_path.name}.bak-*"))


# --- the three steps, one at a time ----------------------------------------


def test_backup_copies_the_database_next_to_itself(db_path):
    db_path.write_bytes(b"database bytes")

    backup = fix._backup_db(db_path)

    assert backup.parent == db_path.parent
    assert backup.name.startswith("leads.db.bak-")
    assert backup.read_bytes() == b"database bytes"
    assert db_path.read_bytes() == b"database bytes"


def test_fold_dry_run_counts_and_changes_nothing(db_path, capsys):
    _seed(db_path)
    before = _snapshot(db_path)
    conn = connect(db_path)

    counts = fix._fold_garbage_leads(conn, dry_run=True)
    conn.close()

    assert counts == {"conversations_deduped": 1, "conversations_moved": 2, "contacts_moved": 1, "leads_deleted": 2}
    out = capsys.readouterr().out
    assert "already on the real lead — dropping duplicate" in out
    assert "moving to real lead" in out
    assert _snapshot(db_path) == before


def test_fold_moves_rows_drops_repeats_and_deletes_junk_leads(db_path, capsys):
    ids = _seed(db_path)
    conn = connect(db_path)

    counts = fix._fold_garbage_leads(conn, dry_run=False)
    conn.close()

    assert counts == {"conversations_deduped": 1, "conversations_moved": 2, "contacts_moved": 1, "leads_deleted": 2}
    after = _snapshot(db_path)
    assert after["leads"] == [(REAL_KEY,)]
    assert after["conversations"] == [
        (ids["real_convo"], REAL_KEY, ids["real_contact"], STALE_IDS[0]),
        (ids["junk_unique"], REAL_KEY, ids["junk_contact"], "msg-only-on-junk"),
        (ids["junk_no_id"], REAL_KEY, None, ""),
    ]
    assert {c[1] for c in after["contacts"]} == {REAL_KEY}
    assert len(after["contacts"]) == 3
    out = capsys.readouterr().out
    assert out.count("deleting garbage lead") == 2


def test_fold_reports_leads_that_are_already_gone(db_path, capsys):
    conn = connect(db_path)
    upsert_lead(conn, REAL_LEAD)
    conn.commit()

    counts = fix._fold_garbage_leads(conn, dry_run=False)
    conn.close()

    assert counts == {"conversations_deduped": 0, "conversations_moved": 0, "contacts_moved": 0, "leads_deleted": 0}
    assert capsys.readouterr().out.count("(already gone: ") == 2
    assert _snapshot(db_path)["leads"] == [(REAL_KEY,)]


def _seed_two_matching_contacts(db_path: Path) -> dict[str, int]:
    conn = connect(db_path)
    upsert_lead(conn, REAL_LEAD)
    ids = {
        "phone_only": _contact(conn, REAL_KEY, MATCH_NAME_A, phone="555-0100", first="2026-01-01", last="2026-01-05"),
        "with_email": _contact(
            conn, REAL_KEY, MATCH_NAME_B, email="pat@example.com", first="2026-01-03", last="2026-01-09"
        ),
        "other": _contact(conn, REAL_KEY, OTHER_NAME, email="robin@example.com"),
    }
    ids["convo_on_dupe"] = _conversation(conn, REAL_KEY, "msg-a", contact_id=ids["phone_only"])
    ids["convo_on_other"] = _conversation(conn, REAL_KEY, "msg-b", contact_id=ids["other"])
    conn.commit()
    conn.close()
    return ids


def test_consolidate_dry_run_reports_and_changes_nothing(db_path, capsys):
    ids = _seed_two_matching_contacts(db_path)
    before = _snapshot(db_path)
    conn = connect(db_path)

    assert _consolidate_contacts(conn, dry_run=True) == 1
    conn.close()

    out = capsys.readouterr().out
    assert f"survivor id={ids['with_email']}" in out
    assert f"dropping [{ids['phone_only']}]" in out
    assert _snapshot(db_path) == before


def test_consolidate_keeps_the_fullest_row_and_repoints_conversations(db_path):
    ids = _seed_two_matching_contacts(db_path)
    conn = connect(db_path)

    assert _consolidate_contacts(conn, dry_run=False) == 1
    conn.close()

    after = _snapshot(db_path)
    assert after["contacts"] == [
        # Survivor: its own name and email, the other row's phone, the widest date range.
        (ids["with_email"], REAL_KEY, MATCH_NAME_B, "pat@example.com", "555-0100", "2026-01-01", "2026-01-09"),
        (ids["other"], REAL_KEY, OTHER_NAME, "robin@example.com", "", "2026-01-01", "2026-01-01"),
    ]
    assert after["conversations"] == [
        (ids["convo_on_dupe"], REAL_KEY, ids["with_email"], "msg-a"),
        (ids["convo_on_other"], REAL_KEY, ids["other"], "msg-b"),
    ]


def test_consolidate_with_a_single_matching_contact_does_nothing(db_path, capsys):
    conn = connect(db_path)
    upsert_lead(conn, REAL_LEAD)
    _contact(conn, REAL_KEY, MATCH_NAME_A, phone="555-0100")
    _contact(conn, REAL_KEY, OTHER_NAME)
    conn.commit()
    before = _snapshot(db_path)

    assert _consolidate_contacts(conn, dry_run=False) == 0
    conn.close()

    assert capsys.readouterr().out == ""
    assert _snapshot(db_path) == before


def test_relabel_with_no_stale_rows_does_not_touch_gmail(db_path, capsys):
    conn = connect(db_path)
    _processed(conn, "msg-unrelated")
    conn.commit()

    # No `gmail` fixture: the refusing fakes are in place, so any Gmail call fails.
    fix._relabel_gmail(conn, dry_run=False, account=None)
    conn.close()

    assert "nothing to relabel" in capsys.readouterr().out
    assert _snapshot(db_path)["processed"] == [("msg-unrelated",)]


def test_relabel_dry_run_lists_messages_and_does_not_touch_gmail(db_path, capsys):
    _seed(db_path)
    before = _snapshot(db_path)
    conn = connect(db_path)

    fix._relabel_gmail(conn, dry_run=True, account=None)
    conn.close()

    assert "2 message(s) to relabel JobTracker/Linked + archive" in capsys.readouterr().out
    assert _snapshot(db_path) == before


def test_relabel_live_archives_each_stale_message_and_forgets_it(db_path, gmail, capsys):
    conn = connect(db_path)
    _processed(conn, STALE_IDS[1])  # only one of the two is still on file
    _processed(conn, "msg-unrelated")
    conn.commit()

    fix._relabel_gmail(conn, dry_run=False, account="made-up-account")
    conn.close()

    assert gmail.credential_calls == ["made-up-account"]
    assert gmail.token_calls == [("made-up-account", True)]
    assert gmail.service_calls == [
        (gmail.tmp_path / "credentials.json", gmail.tmp_path / "token.json", "made-up-account")
    ]
    assert gmail.labels_requested == [
        real_gmail_writer.PURSUE_LABEL,
        real_gmail_writer.SKIP_LABEL,
        real_gmail_writer.NEEDS_REVIEW_LABEL,
        real_gmail_writer.LINKED_LABEL,
    ]
    assert gmail.archived == [
        {
            "message_id": STALE_IDS[1],
            "label_id": f"id:{real_gmail_writer.LINKED_LABEL}",
            "remove": [
                f"id:{real_gmail_writer.PURSUE_LABEL}",
                f"id:{real_gmail_writer.SKIP_LABEL}",
                f"id:{real_gmail_writer.NEEDS_REVIEW_LABEL}",
            ],
            "archive": True,
        }
    ]
    assert _snapshot(db_path)["processed"] == [("msg-unrelated",)]
    assert f"relabeled {STALE_IDS[1]} -> JobTracker/Linked (archived)" in capsys.readouterr().out


# --- main -------------------------------------------------------------------


def test_main_defaults_to_a_dry_run(db_path, capsys):
    _seed(db_path)
    before = _snapshot(db_path)

    # No `gmail` fixture: a dry run must not build a Gmail service.
    assert fix.main(["--db", str(db_path)]) == 0

    captured = capsys.readouterr()
    assert "DRY RUN — no writes will happen" in captured.err
    assert "Step 1: fold garbage" in captured.out
    assert "'leads_deleted': 2" in captured.out
    # Nothing was folded in a dry run, so the real lead still has one matching contact.
    assert "merged away 0 duplicate contact row(s)" in captured.out
    assert "2 message(s) to relabel" in captured.out
    assert captured.out.rstrip().endswith("Dry run complete — re-run with --live to apply.")
    assert _snapshot(db_path) == before
    assert _backups(db_path) == []


def test_main_live_without_gmail_fixes_the_database_after_a_backup(db_path, capsys):
    ids = _seed(db_path)

    assert fix.main(["--db", str(db_path), "--live", "--skip-gmail"]) == 0

    captured = capsys.readouterr()
    assert "DRY RUN" not in captured.err
    (backup,) = _backups(db_path)
    assert f"Backed up {db_path} -> {backup}" in captured.out
    assert "merged away 1 duplicate contact row(s)" in captured.out
    assert "Step 3: skipped (--skip-gmail)" in captured.out
    assert captured.out.rstrip().endswith("Done.")

    after = _snapshot(db_path)
    assert after["leads"] == [(REAL_KEY,)]
    assert after["contacts"] == [
        (ids["other_contact"], REAL_KEY, OTHER_NAME, "robin@example.com", "", "2026-01-01", "2026-01-01"),
        (ids["junk_contact"], REAL_KEY, MATCH_NAME_B, "pat@example.com", "555-0100", "2026-01-01", "2026-01-09"),
    ]
    assert after["conversations"] == [
        (ids["real_convo"], REAL_KEY, ids["junk_contact"], STALE_IDS[0]),
        (ids["junk_unique"], REAL_KEY, ids["junk_contact"], "msg-only-on-junk"),
        (ids["junk_no_id"], REAL_KEY, None, ""),
    ]
    # --skip-gmail leaves the processed-message rows alone.
    assert after["processed"] == [("msg-stale-1",), ("msg-stale-2",), ("msg-unrelated",)]


def test_main_live_relabels_through_the_given_account(db_path, gmail, capsys):
    _seed(db_path)

    assert fix.main(["--db", str(db_path), "--live", "--account", "made-up-account"]) == 0

    out = capsys.readouterr().out
    assert "Step 3: relabel stale messages" in out
    assert [a["message_id"] for a in gmail.archived] == STALE_IDS
    assert all(a["archive"] is True for a in gmail.archived)
    assert gmail.credential_calls == ["made-up-account"]
    assert _snapshot(db_path)["processed"] == [("msg-unrelated",)]
    assert len(_backups(db_path)) == 1


@pytest.mark.parametrize("flags", [[], ["--live"]])
def test_main_with_nothing_to_fix(db_path, capsys, flags):
    conn = connect(db_path)
    upsert_lead(conn, REAL_LEAD)
    _contact(conn, REAL_KEY, OTHER_NAME, email="robin@example.com")
    conn.commit()
    conn.close()
    before = _snapshot(db_path)

    # No `gmail` fixture: with no stale rows even a live run must not reach Gmail.
    assert fix.main(["--db", str(db_path), *flags]) == 0

    out = capsys.readouterr().out
    assert out.count("(already gone: ") == 2
    assert "'conversations_deduped': 0, 'conversations_moved': 0, 'contacts_moved': 0, 'leads_deleted': 0" in out
    assert "merged away 0 duplicate contact row(s)" in out
    assert "nothing to relabel" in out
    assert _snapshot(db_path) == before
