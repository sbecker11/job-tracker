"""Find JD email: the parts tests/test_find_mail.py does not reach.

The leads database, the package folder and every searched file live under
tmp_path. The IMAP side runs against a fake connection; nothing here logs in
to a mailbox. All names and addresses are made up.
"""

from __future__ import annotations

import json
import sqlite3
import zipfile
from pathlib import Path

import pytest

from job_tracker.email.imap_reader import ImapAccount
from job_tracker.pipeline import find_mail
from job_tracker.pipeline.find_mail import (
    FIND_MAIL_FOLDERS,
    _attach_hit_folder_links,
    _collapse_db_hits_to_leads,
    _decode_imap_folder,
    _file_text,
    _hit,
    _imap_not_already_tracked,
    _list_imap_folders,
    _office_xml_text,
    _relative_package_path,
    _row_match_fields,
    _short_field,
    _table_columns,
    digits_only,
    hostinger_mailbox_url,
    imap_search_criteria,
    search,
    search_db,
    search_imap_folders,
)
from job_tracker.pipeline.models import JobContact, JobConversation, JobDocument, JobLead, UnmatchedMessage
from job_tracker.pipeline.store import (
    add_job_contact,
    add_job_conversation,
    add_job_document,
    connect,
    record_unmatched_message,
    resolve_unmatched_message,
    upsert_lead,
)

ACME = "Acme"
ROLE = "Senior Data Engineer"


@pytest.fixture
def root(tmp_path: Path, monkeypatch) -> Path:
    """Package root under tmp_path. Also the default root, so no test reads the real one."""
    import job_tracker.pipeline.llm_apply as llm_apply

    path = tmp_path / "Desktop" / "Resumes" / "2026"
    path.mkdir(parents=True)
    monkeypatch.setattr(llm_apply, "DEFAULT_OUTPUT_ROOT", path)
    return path


@pytest.fixture
def conn(tmp_path: Path, root: Path):
    connection = connect(tmp_path / "leads.db")
    yield connection
    connection.close()


def _lead(conn, company: str = ACME, title: str = ROLE, **fields) -> str:
    lead = JobLead(company=company, title=title, source_message_id=f"m-{company}", source_label="single-jd", **fields)
    upsert_lead(conn, lead)
    return lead.normalized_key


def _role_dir(root: Path, company: str = ACME, title: str = ROLE) -> Path:
    from job_tracker.pipeline.llm_apply import _safe_filename

    path = root / _safe_filename(company) / _safe_filename(title)
    path.mkdir(parents=True, exist_ok=True)
    return path


def _docx(path: Path, text: str, member: str = "word/document.xml") -> Path:
    with zipfile.ZipFile(path, "w") as zf:
        zf.writestr(member, f"<w:document><w:p><w:t>{text}</w:t></w:p></w:document>")
    return path


def _for_key(hits: list[dict], key: str) -> list[dict]:
    return [h for h in hits if h.get("job_key") == key]


# --- small helpers -----------------------------------------------------------


def test_digits_only_and_default_folder_url():
    assert digits_only("(801) 555-0100 x7") == "80155501007"
    assert digits_only(None) == ""
    assert hostinger_mailbox_url("").endswith("/INBOX")
    assert hostinger_mailbox_url("INBOX.Job Tracker").endswith("/INBOX.Job%20Tracker")


def test_imap_criteria_requires_every_token_and_strips_quoting():
    one = '(OR FROM "pat" (OR SUBJECT "pat" TEXT "pat"))'
    two = '(OR FROM "acme" (OR SUBJECT "acme" TEXT "acme"))'
    assert imap_search_criteria('pat "acme\\"') == f"({one} {two})"
    assert imap_search_criteria('  " \\ ') == "ALL"
    long_token = "x" * 200
    assert f'FROM "{"x" * 80}"' in imap_search_criteria(long_token)
    assert "x" * 81 not in imap_search_criteria(long_token)


def test_hit_trims_a_long_snippet_and_links_folder_and_lead():
    hit = _hit(
        source="imap",
        when="before_tick",
        folder="INBOX.Archive",
        snippet="word   " * 200,
        job_key="acme::senior data engineer",
        match_fields=["a.b"],
    )
    assert len(hit["snippet"]) == 400
    assert hit["snippet"].endswith("…")
    assert "  " not in hit["snippet"]
    assert hit["hostinger_url"].endswith("/INBOX.Archive")
    assert hit["lead_href"].endswith("#lead-acme--senior-data-engineer")
    plain = _hit(source="db", when="after_tick", snippet="short")
    assert (plain["snippet"], plain["hostinger_url"], plain["lead_href"], plain["match_fields"]) == ("short", "", "", [])


def test_short_field_names_read_like_the_page_labels():
    assert _short_field("package_file.Followup.txt") == "package file (Followup.txt)"
    assert _short_field("job_leads.jd_text") == "JD"
    assert _short_field("job_conversations.body_text") == "message body"
    assert _short_field("job_documents.path_or_url") == "document"
    assert _short_field("unmatched_messages.from_address") == "from"
    assert _short_field("job_leads.notes") == "notes"


def test_table_columns_is_empty_when_the_table_cannot_be_read():
    class _Locked:
        def execute(self, _sql):
            raise sqlite3.OperationalError("database is locked")

    assert _table_columns(_Locked(), "job_leads") == []


def test_row_match_fields_skips_columns_the_row_does_not_have():
    row = {"name": "Pat Example", "phone": "(801) 555-0100", "notes": None}
    fields, snippet = _row_match_fields(row, ["missing", "name", "phone", "notes"], "pat", "", table="job_contacts")
    assert fields == ["job_contacts.name"]
    assert snippet == "Pat Example"
    by_phone, phone_snippet = _row_match_fields(row, ["name", "phone"], "8015550100", "8015550100", table="job_contacts")
    assert by_phone == ["job_contacts.phone"]
    assert phone_snippet == "(801) 555-0100"


# --- search_db: tables -------------------------------------------------------


def test_search_db_ignores_a_one_character_query(conn):
    _lead(conn)
    assert search_db(conn, " a ") == []


def test_resolved_unmatched_mail_shows_once_under_its_lead(conn, root):
    key = _lead(conn, status="skipped")
    record_unmatched_message(
        conn,
        UnmatchedMessage(
            message_id="mid-1",
            from_address="pat@example.com",
            subject="Checking in",
            body_text="The zebracorn project starts in March.",
            direction="inbound",
        ),
    )
    resolve_unmatched_message(conn, "mid-1", key, contact_name="Pat Example")

    hits = search_db(conn, "zebracorn", output_root=root)

    assert len(hits) == 1
    hit = hits[0]
    assert hit["job_key"] == key
    assert (hit["company"], hit["title"], hit["status"]) == (ACME, ROLE, "skipped")
    assert hit["subject"] == f"{ACME} — {ROLE}"
    assert hit["contact_name"] == "Pat Example"
    assert "unmatched_messages.body_text" in hit["match_fields"]
    assert "job_conversations.body_text" in hit["match_fields"]
    assert hit["comm_count"] == 1
    assert "1 communication ·" in hit["snippet"]
    assert "matched in message body" in hit["snippet"]


def test_two_copies_of_the_same_unmatched_mail_are_one_row(conn, root):
    for mid in ("copy-a", "copy-b"):
        conn.execute(
            "INSERT INTO unmatched_messages (message_id, direction, from_address, subject, body_text, detected_at) "
            "VALUES (?, 'inbound', 'lee@example.org', 'Quokkaworks opening', ?, '2026-08-01T10:00:00+00:00')",
            (mid, "word " * 300),
        )
    conn.commit()

    hits = search_db(conn, "quokkaworks", output_root=root)

    assert len(hits) == 1
    assert hits[0]["job_key"] == ""
    assert hits[0]["from_address"] == "lee@example.org"
    assert hits[0]["match_fields"] == ["unmatched_messages.subject"]
    assert "folder_path" not in hits[0]


@pytest.mark.parametrize(
    ("query", "found"),
    [
        ("data_engineer", ["Opening: data_engineer"]),
        ("50%", ["Rate is 50% remote"]),
        ("a\\b", ["Path a\\b"]),
        ("__", []),
        ("%%", []),
    ],
)
def test_percent_and_underscore_in_a_search_are_plain_characters(conn, root, query, found):
    subjects = ["Opening: data_engineer", "Opening: data engineer", "Rate is 50% remote", "Rate is 500 a day", "Path a\\b"]
    for n, subject in enumerate(subjects):
        conn.execute(
            "INSERT INTO unmatched_messages (message_id, direction, from_address, subject, body_text, detected_at) "
            "VALUES (?, 'inbound', ?, ?, '', '2026-08-01T10:00:00+00:00')",
            (f"mid-{n}", f"sender{n}@example.org", subject),
        )
    conn.commit()

    hits = search_db(conn, query, output_root=root)

    assert sorted(h["subject"] for h in hits) == sorted(found)


def test_unmatched_body_is_the_snippet_and_long_text_is_trimmed(conn, root):
    record_unmatched_message(
        conn,
        UnmatchedMessage(
            message_id="mid-long",
            from_address="lee@example.org",
            subject="Opening",
            body_text="narwhalsoft " + "filler " * 200,
            direction="inbound",
        ),
    )
    hits = search_db(conn, "narwhalsoft", output_root=root)
    assert len(hits) == 1
    assert hits[0]["snippet"].startswith("narwhalsoft filler")
    assert len(hits[0]["snippet"]) == 400


def test_processed_mail_points_at_its_leads_in_every_stored_form(conn, root):
    acme = _lead(conn)
    globex = _lead(conn, company="Globex", title="Platform Engineer")
    initech = _lead(conn, company="Initech", title="Data Architect")
    rows = [
        ("p-list", json.dumps([acme, "", "gone::role"])),
        ("p-scalar", json.dumps(globex)),
        ("p-raw", initech),
        ("p-none", None),
    ]
    for message_id, lead_keys in rows:
        conn.execute(
            "INSERT INTO processed_messages (message_id, outcome, subject, from_address, lead_keys) "
            "VALUES (?, 'lead', 'Wombatronics digest', 'jobs@example.net', ?)",
            (message_id, lead_keys),
        )
    conn.commit()

    hits = search_db(conn, "wombatronics", output_root=root)

    assert {h["job_key"] for h in hits} == {acme, globex, initech}
    for hit in hits:
        assert hit["match_fields"] == ["processed_messages.subject"]
        assert "matched in subject" in hit["snippet"]


def test_search_still_works_when_optional_tables_are_missing(conn, root):
    key = _lead(conn, jd_text="Team met at the pangolin meetup")
    conn.execute("DROP TABLE job_offers")
    conn.execute("DROP TABLE job_documents")
    conn.execute("DROP TABLE processed_messages")
    conn.execute("DROP TABLE unmatched_messages")
    conn.commit()

    hits = search_db(conn, "pangolin", output_root=root)

    assert [h["job_key"] for h in hits] == [key]
    assert hits[0]["match_fields"] == ["job_leads.jd_text"]


def test_contact_on_a_deleted_lead_is_not_reported(conn, root):
    add_job_contact(conn, JobContact(job_key="gone::role", name="Ocelotta Example", email="o@example.com"))
    assert search_db(conn, "ocelotta", output_root=root) == []


def test_lead_row_carries_folder_links_under_the_package_root(conn, root):
    key = _lead(conn)
    add_job_contact(conn, JobContact(job_key=key, name="Pat Example", email="pat@example.com", phone="801-555-0100"))
    for n in range(2):
        add_job_conversation(
            conn,
            JobConversation(
                job_key=key,
                message_id=f"c-{n}",
                summary=f"Note {n}",
                body_text=f"Message number {n} about the role.",
                direction="inbound",
                occurred_at=f"2026-08-0{n + 1}T10:00:00+00:00",
            ),
        )
    _role_dir(root)

    hits = search_db(conn, "(801) 555 0100", output_root=root)

    assert len(hits) == 1
    hit = hits[0]
    assert hit["from_address"] == "pat@example.com"
    assert hit["contact_name"] == "Pat Example"
    assert hit["comm_count"] == 2
    assert hit["snippet"].startswith("Pat Example · 2 communications")
    assert "job_contacts.phone" in hit["match_fields"]
    assert hit["folder_path"] == str(root / "Acme" / "Senior_Data_Engineer")
    assert hit["company_folder_path"] == str(root / "Acme")
    assert hit["folder_display"] == "~/Desktop/Resumes/2026/Acme/Senior_Data_Engineer"
    assert hit["reveal_url"].endswith("/Acme/Senior_Data_Engineer")


# --- search_db: package files ------------------------------------------------


def test_package_search_reads_word_files_and_matches_file_names(conn, root):
    key = _lead(conn)
    role = _role_dir(root)
    _docx(role / "JobDescription.docx", "Requires axolotl handling experience")
    (role / "capybara-notes.pdf").write_bytes(b"%PDF not read")

    by_content = search_db(conn, "axolotl", output_root=root)
    by_name = search_db(conn, "capybara", output_root=root)

    assert _for_key(by_content, key)[0]["match_fields"] == ["package_file.JobDescription.docx"]
    assert "matched in package file (JobDescription.docx)" in _for_key(by_content, key)[0]["snippet"]
    assert _for_key(by_name, key)[0]["match_fields"] == ["package_file.capybara-notes.pdf"]


def test_package_search_skips_hidden_misplaced_unknown_and_unreadable_files(conn, root):
    _lead(conn)
    role = _role_dir(root)
    (role / ".hidden.txt").write_text("ibexium", encoding="utf-8")
    (root / "top-level.txt").write_text("ibexium", encoding="utf-8")
    (root / "Acme" / "company-level.txt").write_text("ibexium", encoding="utf-8")
    stranger = root / "Nobody" / "Some_Role"
    stranger.mkdir(parents=True)
    (stranger / "notes.txt").write_text("ibexium", encoding="utf-8")
    (role / "broken.docx").write_bytes(b"ibexium but not a zip file")
    (role / "data.bin").write_bytes(b"ibexium")

    assert search_db(conn, "ibexium", output_root=root) == []


def test_package_search_skips_files_over_the_size_limit(conn, root, monkeypatch):
    key = _lead(conn)
    role = _role_dir(root)
    (role / "big.txt").write_text("okapimatic " * 50, encoding="utf-8")
    (role / "small.txt").write_text("okapimatic", encoding="utf-8")
    monkeypatch.setattr(find_mail, "_MAX_FILE_BYTES", 100)

    hits = search_db(conn, "okapimatic", output_root=root)

    assert _for_key(hits, key)[0]["match_fields"] == ["package_file.small.txt"]


def test_package_search_stops_reading_contents_at_the_scan_limit(conn, root, monkeypatch):
    key = _lead(conn)
    role = _role_dir(root)
    for name in ("a.txt", "b.txt", "c.txt"):
        (role / name).write_text("tapirtech", encoding="utf-8")
    (role / "tapirtech-by-name.txt").write_text("nothing", encoding="utf-8")
    monkeypatch.setattr(find_mail, "_MAX_FILE_CONTENT_SCANS", 1)

    fields = _for_key(search_db(conn, "tapirtech", output_root=root), key)[0]["match_fields"]

    content_hits = [f for f in fields if f in {"package_file.a.txt", "package_file.b.txt", "package_file.c.txt"}]
    assert len(content_hits) == 1
    assert "package_file.tapirtech-by-name.txt" in fields


def test_package_search_is_skipped_on_request_or_when_the_root_is_absent(conn, root, tmp_path):
    _lead(conn)
    (_role_dir(root) / "notes.txt").write_text("lemurlabs", encoding="utf-8")
    assert search_db(conn, "lemurlabs", output_root=root, skip_files=True) == []
    assert search_db(conn, "lemurlabs", output_root=tmp_path / "no-such-root") == []
    assert len(search_db(conn, "lemurlabs", output_root=root)) == 1


# --- search_db: files recorded on job_documents ------------------------------


def test_document_search_reads_recorded_files_wherever_they_are(conn, root, tmp_path):
    key = _lead(conn)
    outside = tmp_path / "elsewhere"
    outside.mkdir()
    _docx(outside / "review.docx", "Mentions the kinkajou platform")
    (outside / "manatee-brief.pdf").write_bytes(b"%PDF")
    (outside / "blob.bin").write_bytes(b"kinkajou")
    for path in ("review.docx", "manatee-brief.pdf", "blob.bin", "not-there.txt"):
        add_job_document(conn, JobDocument(job_key=key, doc_type="other", path_or_url=str(outside / path)))
    add_job_document(conn, JobDocument(job_key=key, doc_type="jd_snapshot", path_or_url="https://example.com/kinkajou"))
    add_job_document(conn, JobDocument(job_key=key, doc_type="other", path_or_url=""))

    by_content = _for_key(search_db(conn, "platform", output_root=root), key)
    by_name = _for_key(search_db(conn, "manatee", output_root=root), key)

    assert by_content and "job_documents.path_or_url" in by_content[0]["match_fields"]
    assert by_name and "job_documents.path_or_url" in by_name[0]["match_fields"]
    assert "matched in document" in by_name[0]["snippet"]


def test_document_search_stops_reading_contents_at_the_scan_limit(conn, root, tmp_path, monkeypatch):
    key = _lead(conn)
    for name in ("one.txt", "two.txt"):
        path = tmp_path / name
        path.write_text("Recorded note about echidnaworks", encoding="utf-8")
        add_job_document(conn, JobDocument(job_key=key, doc_type="other", path_or_url=str(path)))
    monkeypatch.setattr(find_mail, "_MAX_FILE_CONTENT_SCANS", 0)
    assert search_db(conn, "echidnaworks", output_root=root) == []
    monkeypatch.setattr(find_mail, "_MAX_FILE_CONTENT_SCANS", 500)
    assert len(search_db(conn, "echidnaworks", output_root=root)) == 1


def test_file_text_reads_text_and_office_files_and_nothing_else(tmp_path: Path):
    note = tmp_path / "note.md"
    note.write_text("plain words", encoding="utf-8")
    odt = _docx(tmp_path / "letter.odt", "open document words", member="content.xml")
    folder_named_like_a_file = tmp_path / "folder.txt"
    folder_named_like_a_file.mkdir()

    assert _file_text(note) == "plain words"
    assert "open document words" in _file_text(odt)
    assert _file_text(tmp_path / "absent.txt") == ""
    assert _file_text(folder_named_like_a_file) == ""
    assert _file_text(tmp_path / "picture.png") == ""


def test_office_text_joins_known_members_and_ignores_bad_archives(tmp_path: Path):
    both = tmp_path / "both.docx"
    with zipfile.ZipFile(both, "w") as zf:
        zf.writestr("word/document.xml", "<w:t>first</w:t>")
        zf.writestr("content.xml", "<text:p>second</text:p>")
        zf.writestr("docProps/app.xml", "<x>ignored</x>")
    text = _office_xml_text(both)
    assert "first" in text and "second" in text
    assert "ignored" not in text and "<" not in text
    bad = tmp_path / "bad.docx"
    bad.write_bytes(b"not a zip")
    assert _office_xml_text(bad) == ""


# --- folder links ------------------------------------------------------------


def test_relative_package_path_for_inside_outside_and_unrelated_folders(root: Path):
    assert _relative_package_path("", root) == ""
    assert _relative_package_path(str(root / "Acme" / "Engineer"), root) == "~/Desktop/Resumes/2026/Acme/Engineer"
    assert (
        _relative_package_path("/Volumes/share/Resumes/2026/Globex/Analyst", root)
        == "~/Desktop/Resumes/2026/Globex/Analyst"
    )
    assert _relative_package_path("/somewhere/else/Globex", root) == "/somewhere/else/Globex"


def test_hit_folder_links_without_a_database(root: Path):
    untouched = {"company": "", "title": " "}
    _attach_hit_folder_links(untouched, conn=None, output_root=root)
    assert untouched == {"company": "", "title": " "}

    named = {"company": "Globex", "title": "Platform Engineer"}
    _attach_hit_folder_links(named, conn=None, output_root=root)
    assert named["folder_path"] == str(root / "Globex" / "Platform_Engineer")
    assert named["company_folder_path"] == str(root / "Globex")
    assert named["folder_display"] == "~/Desktop/Resumes/2026/Globex/Platform_Engineer"
    assert named["reveal_url"].endswith("/Globex/Platform_Engineer")

    title_only = {"company": "", "title": "Analyst"}
    _attach_hit_folder_links(title_only, conn=None, output_root=root)
    assert title_only["folder_path"] == str(root / "Unknown" / "Analyst")
    assert title_only["company_folder_path"] == str(root / "Unknown")


def test_collapse_merges_hits_for_one_lead_and_keeps_unkeyed_mail_last(conn, root):
    key = _lead(conn)
    add_job_conversation(
        conn, JobConversation(job_key=key, message_id="c-1", summary="Hello", body_text="Hi", direction="inbound")
    )
    base = {"source": "db", "when": "after_tick", "company": ACME, "title": ROLE, "job_key": key}
    hits = [
        {**base, "date": "2026-08-01", "from_address": "", "contact_name": "", "status": "", "match_fields": ["b.x"]},
        {
            **base,
            "date": "2026-08-05",
            "from_address": "pat@example.com",
            "contact_name": "Pat Example",
            "status": "applied",
            "match_fields": ["a.y", "b.x"],
        },
        {**base, "date": "2026-08-03", "from_address": "late@example.com", "contact_name": "Late", "status": "skipped"},
        {"source": "db", "job_key": "", "company": "Globex", "title": "Analyst", "date": "2026-09-09"},
        {"source": "db", "job_key": "", "company": "", "title": "", "date": "2026-09-10"},
    ]

    out = _collapse_db_hits_to_leads(conn, hits)

    assert len(out) == 3
    merged, with_company, bare = out
    assert merged["job_key"] == key
    assert merged["date"] == "2026-08-05"
    assert merged["from_address"] == "pat@example.com"
    assert merged["contact_name"] == "Pat Example"
    assert merged["status"] == "applied"
    assert merged["match_fields"] == ["a.y", "b.x"]
    assert merged["subject"] == f"{ACME} — {ROLE}"
    assert merged["snippet"] == "Pat Example · 1 communication · applied"
    assert merged["comm_count"] == 1
    assert merged["folder_path"].startswith(str(root))
    assert with_company["folder_path"] == str(root / "Globex" / "Analyst")
    assert "folder_path" not in bare
    assert hits[0]["date"] == "2026-08-01"


# --- IMAP --------------------------------------------------------------------


def _raw(sender: str, subject: str, date: str, body: str = "Role details.", html: bool = False) -> bytes:
    kind = "html" if html else "plain"
    return (
        f"From: {sender}\r\nTo: me@example.com\r\nSubject: {subject}\r\nDate: {date}\r\n"
        f"Message-Id: <{subject.replace(' ', '-').lower()}@example.com>\r\n"
        f"Content-Type: text/{kind}; charset=utf-8\r\n\r\n{body}\r\n"
    ).encode()


class _Mailbox:
    """Fake IMAP connection: folder name -> {message number: raw bytes}."""

    def __init__(self, folders: dict, *, listing=None, logout_error=False):
        self.folders = folders
        self.listing = listing
        self.logout_error = logout_error
        self.selected = ""
        self.selects: list[tuple[str, bool]] = []
        self.criteria: list[str] = []
        self.fetched: list[tuple[str, str]] = []
        self.logged_out = False

    def list(self):
        if isinstance(self.listing, BaseException):
            raise self.listing
        if self.listing is not None:
            return self.listing
        return "OK", [f'(\\HasNoChildren) "." "{name}"'.encode() for name in self.folders]

    def select(self, folder, readonly=False):
        self.selects.append((folder, readonly))
        state = self.folders.get(folder)
        if isinstance(state, BaseException):
            raise state
        if state == "denied":
            return "NO", [b"denied"]
        self.selected = folder
        return "OK", [b"1"]

    def _ids(self, criteria):
        self.criteria.append(criteria)
        state = self.folders[self.selected]
        if state == "search-fails":
            return "NO", [b""]
        if state == "search-empty":
            return "OK", [None]
        return "OK", [" ".join(str(n) for n in state).encode()]

    def search(self, _charset, criteria):
        # Plain SEARCH answers with sequence numbers (positions 1..n), which
        # are not the UIDs that UID FETCH takes.
        status, data = self._ids(criteria)
        if status != "OK" or data[0] is None:
            return status, data
        return "OK", [" ".join(str(n) for n in range(1, len(data[0].split()) + 1)).encode()]

    def uid(self, command, *args):
        if command == "SEARCH":
            return self._ids(args[-1])
        assert command == "FETCH"
        number = args[0]
        self.fetched.append((self.selected, number))
        raw = self.folders[self.selected].get(int(number))
        if raw is None:
            return "OK", [None]
        return "OK", [(b"1 (RFC822 {n}", raw)]

    def logout(self):
        self.logged_out = True
        if self.logout_error:
            raise OSError("already closed")


ACCOUNT = ImapAccount(host="imap.example.com", port=993, user="me@example.com", password="not-a-real-one")  # pragma: allowlist secret


@pytest.fixture
def mailbox(monkeypatch):
    def install(box: _Mailbox) -> list:
        seen: list = []

        def fake_connect(account):
            seen.append(account)
            return box

        monkeypatch.setattr(find_mail, "imap_connect", fake_connect)
        return seen

    return install


def test_imap_folder_names_are_read_from_list_lines():
    assert _decode_imap_folder(b'(\\HasNoChildren) "." "INBOX.JobTracker.Linked"') == "INBOX.JobTracker.Linked"
    assert _decode_imap_folder(b'(\\HasNoChildren) "." INBOX') == "INBOX"
    assert _decode_imap_folder('(\\Noselect) "/" "Sent Items"') == "Sent Items"
    assert _decode_imap_folder("INBOX") == "INBOX"


def test_folder_listing_falls_back_to_the_known_folders():
    assert _list_imap_folders(_Mailbox({}, listing=RuntimeError("LIST failed"))) == list(FIND_MAIL_FOLDERS)
    assert _list_imap_folders(_Mailbox({}, listing=("NO", [b"x"]))) == list(FIND_MAIL_FOLDERS)
    assert _list_imap_folders(_Mailbox({}, listing=("OK", []))) == list(FIND_MAIL_FOLDERS)
    assert _list_imap_folders(_Mailbox({"INBOX": {}, "INBOX.Sent": {}})) == ["INBOX", "INBOX.Sent"]


def test_imap_search_walks_every_folder_readonly_and_reports_what_it_fetched(mailbox):
    box = _Mailbox(
        {
            "INBOX": {
                1: _raw("Pat Example <pat@example.com>", "Platform role", "2026-08-03 10:00", "Plain pitch text."),
                2: _raw("lee@example.org", "HTML role", "2026-08-05 09:00", "<p>HTML <b>pitch</b></p>", html=True),
            },
            "INBOX.Broken": RuntimeError("cannot select"),
            "INBOX.Denied": "denied",
            "INBOX.NoSearch": "search-fails",
            "INBOX.Empty": "search-empty",
            "INBOX.Big": {n: _raw("bulk@example.net", f"Bulk {n}", f"2026-07-{n:02d} 08:00") for n in range(1, 11)},
        },
        logout_error=True,
    )
    box.folders["INBOX.Big"][7] = None  # expunged between search and fetch
    seen = mailbox(box)

    hits = search_imap_folders("  pitch role ", account=ACCOUNT)

    assert seen == [ACCOUNT]
    assert box.selects == [(name, True) for name in box.folders]
    assert set(box.criteria) == {imap_search_criteria("pitch role")}
    assert box.logged_out is True

    inbox = [h for h in hits if h["folder"] == "INBOX"]
    assert [(h["from_address"], h["subject"]) for h in inbox] == [
        ("lee@example.org", "HTML role"),
        ("pat@example.com", "Platform role"),
    ]
    assert inbox[1]["snippet"] == "Plain pitch text."
    assert "HTML" in inbox[0]["snippet"] and "<" not in inbox[0]["snippet"]
    for hit in hits:
        assert (hit["source"], hit["when"], hit["job_key"], hit["lead_href"]) == ("imap", "before_tick", "", "")
        assert hit["hostinger_url"] == hostinger_mailbox_url(hit["folder"])

    big = [h["subject"] for h in hits if h["folder"] == "INBOX.Big"]
    assert sorted(big) == sorted(f"Bulk {n}" for n in (3, 4, 5, 6, 8, 9, 10))
    assert {h["folder"] for h in hits} == {"INBOX", "INBOX.Big"}
    assert [h["date"] for h in hits] == sorted((h["date"] for h in hits), reverse=True)


def test_imap_search_fetches_by_the_uids_the_search_returned(mailbox):
    # After mail has been moved out of a folder its UIDs no longer equal its
    # sequence numbers: two messages left, numbered 1 and 2, with UIDs 41 and 97.
    box = _Mailbox(
        {
            "INBOX": {
                41: _raw("pat@example.com", "First role", "2026-08-03 10:00"),
                97: _raw("lee@example.org", "Second role", "2026-08-05 09:00"),
            }
        }
    )
    mailbox(box)

    hits = search_imap_folders("role", account=ACCOUNT)

    assert box.fetched == [("INBOX", "41"), ("INBOX", "97")]
    assert [h["subject"] for h in hits] == ["Second role", "First role"]


def test_imap_search_ignores_a_short_query_without_connecting(mailbox):
    seen = mailbox(_Mailbox({"INBOX": {}}))
    assert search_imap_folders(" x ", account=ACCOUNT) == []
    assert seen == []


def test_imap_search_reads_the_account_from_the_environment(mailbox, monkeypatch):
    monkeypatch.setenv("SPEXTURE_IMAP_HOST", "imap.example.com")
    monkeypatch.setenv("SPEXTURE_IMAP_PORT", "1993")
    monkeypatch.setenv("SPEXTURE_IMAP_USER", "me@example.com")
    monkeypatch.setenv("SPEXTURE_IMAP_PASSWORD", "not-a-real-one")  # pragma: allowlist secret
    box = _Mailbox({"INBOX": {1: _raw("pat@example.com", "Role", "2026-08-03 10:00")}})
    seen = mailbox(box)

    hits = search_imap_folders("role")

    assert (seen[0].host, seen[0].port, seen[0].user) == ("imap.example.com", 1993, "me@example.com")
    assert [h["subject"] for h in hits] == ["Role"]
    assert box.logged_out is True


def test_imap_search_without_credentials_fails_before_connecting(mailbox, monkeypatch):
    for name in ("HOST", "USER", "PASSWORD"):
        monkeypatch.delenv(f"SPEXTURE_IMAP_{name}", raising=False)
    seen = mailbox(_Mailbox({"INBOX": {}}))
    with pytest.raises(RuntimeError, match="SPEXTURE_IMAP_HOST"):
        search_imap_folders("role")
    assert seen == []


# --- search(): database and IMAP together ------------------------------------


def test_search_with_a_short_query_asks_for_more_letters(conn):
    _lead(conn)
    called = []
    result = search(" a", conn=conn, imap_search=lambda q: called.append(q) or [], skip_files=True)
    assert result == {"query": "a", "imap": [], "db": [], "imap_error": "Type at least 2 characters."}
    assert called == []
    assert search("a", conn=conn, skip_imap=True, skip_files=True)["imap_error"] == ""
    assert search(None, conn=conn, skip_imap=True, skip_files=True)["query"] == ""


def test_search_reports_an_imap_failure_and_still_returns_database_hits(conn, root):
    key = _lead(conn)

    def broken(_query):
        raise RuntimeError("Missing SPEXTURE_IMAP_HOST in the environment.")

    result = search("acme", conn=conn, imap_search=broken, output_root=root)

    assert result["imap_error"] == "Missing SPEXTURE_IMAP_HOST in the environment."
    assert result["imap"] == []
    assert [h["job_key"] for h in result["db"]] == [key]


def test_search_reads_package_files_under_the_default_root(conn, root):
    key = _lead(conn)
    (_role_dir(root) / "Followup.txt").write_text("Ask about the marmotware contract.", encoding="utf-8")

    result = search("marmotware", conn=conn, skip_imap=True)

    assert [h["job_key"] for h in result["db"]] == [key]
    assert result["db"][0]["match_fields"] == ["package_file.Followup.txt"]
    assert result["db"][0]["folder_path"] == str(root / "Acme" / "Senior_Data_Engineer")


def test_search_uses_the_live_imap_search_when_none_is_given(conn, root, mailbox, monkeypatch):
    monkeypatch.setenv("SPEXTURE_IMAP_HOST", "imap.example.com")
    monkeypatch.setenv("SPEXTURE_IMAP_USER", "me@example.com")
    monkeypatch.setenv("SPEXTURE_IMAP_PASSWORD", "not-a-real-one")  # pragma: allowlist secret
    box = _Mailbox({"INBOX": {1: _raw("New Person <new@example.net>", "Fresh role", "2026-08-03 10:00")}})
    mailbox(box)

    result = search("fresh role", conn=conn, output_root=root)

    assert result["imap_error"] == ""
    assert [(h["from_address"], h["folder"]) for h in result["imap"]] == [("new@example.net", "INBOX")]
    assert result["db"] == []


def test_imap_rows_are_dropped_for_tracked_senders_and_deduped_per_sender(conn, root):
    key = _lead(conn)
    add_job_contact(conn, JobContact(job_key=key, name="Pat Example", email="Pat@Example.com"))
    db_hits = [
        {"job_key": key, "from_address": ""},
        {"job_key": "", "from_address": "Lee Example <lee@example.org>"},
        {"job_key": "", "from_address": ""},
    ]
    imap_hits = [
        {"from_address": "pat@example.com", "subject": "From the lead's contact"},
        {"from_address": "LEE@example.org", "subject": "From the unmatched sender"},
        {"from_address": "new@example.net", "subject": "First"},
        {"from_address": "New Person <new@example.net>", "subject": "Second from the same sender"},
        {"from_address": "", "subject": "No sender"},
        {"from_address": "", "subject": "No sender"},
        {"from_address": "", "subject": ""},
        {"from_address": "", "subject": ""},
    ]

    kept = _imap_not_already_tracked(conn, imap_hits, db_hits)

    assert [(h["from_address"], h["subject"]) for h in kept] == [
        ("new@example.net", "First"),
        ("", "No sender"),
        ("", ""),
        ("", ""),
    ]
