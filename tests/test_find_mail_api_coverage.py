"""The local HTTP API behind Pending Actions (scripts/find_mail_api.py).

Every test serves from 127.0.0.1 on a port the OS picks, with a database
under tmp_path. IMAP, Finder, `open` and the page render are fakes.
tests/test_conversations.py covers GET /api/conversations; this file covers
the other routes and `main`.
"""

from __future__ import annotations

import http.client
import importlib.util
import json
import sys
import threading
from http.server import ThreadingHTTPServer
from pathlib import Path
from urllib.parse import quote

import pytest

from job_tracker.pipeline.models import JobConversation, JobLead, normalize_key
from job_tracker.pipeline.store import add_job_conversation, connect, upsert_lead

_SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "find_mail_api.py"
_MODULE_NAME = "find_mail_api_coverage_under_test"

THREAD_URL = "https://www.linkedin.com/messaging/thread/2-fakeTHREADcoverage01/"
PASTE = f"""
      Pat Example
        Reply
        {THREAD_URL}

Hi,

Position: Data Engineer
Type: Contract (Long term)
Location: Remote

Required Skills
  - Python and PySpark pipelines
  - AWS Glue and S3

Best regards,
Pat Example
Sr. Technical Recruiter
Globex Staffing
"""


def _load_api():
    spec = importlib.util.spec_from_file_location(_MODULE_NAME, _SCRIPT)
    module = importlib.util.module_from_spec(spec)
    sys.modules[_MODULE_NAME] = module
    spec.loader.exec_module(module)
    return module


@pytest.fixture()
def db(tmp_path: Path) -> Path:
    path = tmp_path / "leads.db"
    connect(path).close()
    return path


class _Api:
    """The loaded module, a running test server, and what the fakes saw."""

    def __init__(self, module, port: int) -> None:
        self.module = module
        self.port = port
        self.opened: list[list[str]] = []
        self.revealed: list[list[Path]] = []
        self.renders: list[Path] = []
        self.render_result = True
        self.imap_queries: list[str] = []
        self.imap_hits: list[dict] = []

    def request(
        self, method: str, path: str, body: bytes | None = None, headers: dict[str, str] | None = None
    ) -> tuple[int, dict, dict[str, str]]:
        client = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        try:
            client.request(method, path, body=body, headers=headers or {})
            res = client.getresponse()
            return res.status, json.loads(res.read()), {k.lower(): v for k, v in res.getheaders()}
        finally:
            client.close()

    def post_json(self, path: str, payload) -> tuple[int, dict]:
        status, data, _ = self.request(
            "POST", path, json.dumps(payload).encode("utf-8"), {"Content-Type": "application/json"}
        )
        return status, data


@pytest.fixture()
def api(db: Path, tmp_path: Path, monkeypatch):
    module = _load_api()
    packages = tmp_path / "packages"
    packages.mkdir()
    real_search = module.search
    real_export = module.export_job_history
    real_reveal = module.reveal_package
    real_paste = module.post_pasted_thread

    handler = type("Handler", (module.FindMailHandler,), {"db_path": db, "log_message": lambda *a, **k: None})
    server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
    state = _Api(module, server.server_address[1])

    def fake_imap(query: str) -> list[dict]:
        state.imap_queries.append(query)
        return list(state.imap_hits)

    class FakePopen:
        def __init__(self, cmd, **_kwargs) -> None:
            state.opened.append([str(c) for c in cmd])

    def fake_render(db_path=None) -> bool:
        state.renders.append(db_path)
        return state.render_result

    monkeypatch.setattr(
        module, "search", lambda q, *, conn: real_search(q, conn=conn, imap_search=fake_imap, output_root=packages)
    )
    monkeypatch.setattr(module, "export_job_history", lambda **kw: real_export(**kw, output_root=packages))
    monkeypatch.setattr(
        module, "reveal_package", lambda folder: real_reveal(folder, root=packages, opener=state.revealed.append)
    )
    monkeypatch.setattr(
        module, "post_pasted_thread", lambda conn, text: real_paste(conn, text, use_llm=False, output_root=packages)
    )
    monkeypatch.setattr(module, "refresh_pending_actions", fake_render)
    monkeypatch.setattr(module.subprocess, "Popen", FakePopen)

    thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
    thread.start()
    try:
        yield state
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def _lead_with_message(db: Path, company: str = "Acme", title: str = "Data Engineer") -> str:
    conn = connect(db)
    try:
        upsert_lead(conn, JobLead(company=company, title=title, source_message_id=f"s-{company}", source_label="linkedin_message"))
        key = normalize_key(company, title)
        add_job_conversation(
            conn,
            JobConversation(
                job_key=key,
                message_id=f"in-{company}",
                channel="linkedin",
                direction="inbound",
                summary="Data Engineer role",
                occurred_at="2026-11-01T10:00:00+00:00",
                body_text="Hi, I have a Data Engineer role with a client of ours.",
            ),
        )
        return key
    finally:
        conn.close()


# --- GET /api/find-mail -----------------------------------------------------


def test_find_mail_returns_database_and_imap_hits_to_any_origin(api, db):
    key = _lead_with_message(db)
    api.imap_hits = [{"source": "imap", "from_address": "pat@example.com", "subject": "Acme follow-up", "folder": "INBOX"}]

    status, result, headers = api.request("GET", "/api/find-mail?q=Acme")

    assert status == 200
    assert result["query"] == "Acme"
    assert key in {hit["job_key"] for hit in result["db"]}
    assert [hit["from_address"] for hit in result["imap"]] == ["pat@example.com"]
    assert result["imap_error"] == ""
    assert api.imap_queries == ["Acme"]
    assert headers["access-control-allow-origin"] == "*"
    assert headers["cache-control"] == "no-store"
    assert headers["content-type"] == "application/json; charset=utf-8"


def test_find_mail_short_path_and_too_short_query_skips_imap(api):
    status, result, _ = api.request("GET", "/find-mail/?q=a")

    assert status == 200
    assert result["db"] == [] and result["imap"] == []
    assert result["imap_error"] == "Type at least 2 characters."
    assert api.imap_queries == []


def test_find_lead_returns_matching_leads_with_a_history_to_this_page_only(api, db):
    key = _lead_with_message(db)

    status, result, headers = api.request("GET", "/api/find-lead?q=Acme")

    assert status == 200
    assert result["query"] == "Acme" and result["error"] == ""
    assert [lead["normalized_key"] for lead in result["leads"]] == [key]
    assert any(line.endswith(" Found") for line in result["leads"][0]["summary"])
    assert "access-control-allow-origin" not in headers
    assert api.imap_queries == []


def test_find_lead_short_path_and_too_short_query(api):
    status, result, _ = api.request("GET", "/find-lead/?q=a")

    assert status == 200
    assert result == {"query": "a", "leads": [], "error": "Type at least 2 characters."}


def test_unknown_get_path_is_404(api):
    status, result, _ = api.request("GET", "/api/nothing-here")

    assert (status, result) == (404, {"error": "not found"})


# --- GET /api/view-comms ----------------------------------------------------


def test_view_comms_writes_the_history_file_and_opens_it(api, db, tmp_path):
    _lead_with_message(db)

    status, result, _ = api.request("GET", f"/api/view-comms?company=Acme&title={quote('Data Engineer')}")

    assert status == 200 and result["ok"] is True
    out = Path(result["path"])
    assert (tmp_path / "packages") in out.parents
    assert "Data Engineer role" in out.read_text(encoding="utf-8")
    assert result["count"] == 1
    assert api.opened == [["open", str(out)]]


def test_view_comms_unknown_lead_is_404_and_opens_nothing(api):
    status, result, _ = api.request("GET", "/api/view-comms?company=Nobody&title=Nothing")

    assert status == 404
    assert result["ok"] is False and result["error"] == "not found"
    assert api.opened == []


def test_view_comms_finds_a_lead_still_stored_under_its_placeholder_key(api, db):
    # The lead came in as "CompanyTBD / Role TBD"; the names were filled in
    # later but the stored key stayed, so company and title alone miss it.
    key = _lead_with_message(db, company="CompanyTBD", title="Role TBD")
    conn = connect(db)
    conn.execute(
        "UPDATE job_leads SET company = 'Acme', title = 'Data Engineer' WHERE normalized_key = ?", (key,)
    )
    conn.commit()
    conn.close()

    missed, _, _ = api.request("GET", f"/api/view-comms?company=Acme&title={quote('Data Engineer')}")
    status, result, _ = api.request(
        "GET", f"/api/view-comms?company=Acme&title={quote('Data Engineer')}&key={quote(key)}"
    )

    assert missed == 404
    assert status == 200 and result["ok"] is True and result["count"] == 1
    assert Path(result["path"]).name == "Communications_Data_Engineer.txt"


def test_view_comms_without_a_title_is_400(api):
    status, result, _ = api.request("GET", "/view-comms?company=Acme")

    assert status == 400
    assert result == {"ok": False, "error": "company and title are required"}
    assert api.opened == []


def test_view_comms_result_without_a_path_opens_nothing(api, monkeypatch):
    monkeypatch.setattr(api.module, "export_job_history", lambda **kw: {"ok": True, "path": "", "count": 0})

    status, result, _ = api.request("GET", "/api/view-comms?company=Acme&title=Role")

    assert status == 200 and result["count"] == 0
    assert api.opened == []


# --- POST /api/reveal-package -----------------------------------------------


def test_reveal_package_selects_the_resume_and_cover_letter(api, tmp_path):
    folder = tmp_path / "packages" / "Acme" / "Data_Engineer"
    folder.mkdir(parents=True)
    (folder / "Pat_Example_Resume_Acme.docx").write_text("r")
    (folder / "Pat_Example_Cover_Letter_Acme.docx").write_text("c")
    (folder / "JobDescription.docx").write_text("jd")

    status, result = api.post_json("/api/reveal-package", {"folder": str(folder)})

    assert status == 200 and result["ok"] is True
    assert result["files"] == ["Pat_Example_Resume_Acme.docx", "Pat_Example_Cover_Letter_Acme.docx"]
    assert [[p.name for p in shown] for shown in api.revealed] == [result["files"]]


def test_reveal_package_refuses_a_folder_outside_the_package_root(api, tmp_path):
    outside = tmp_path / "elsewhere"
    outside.mkdir()

    status, result = api.post_json("/reveal-package", {"folder": str(outside)})

    assert (status, result) == (400, {"ok": False, "error": "not a package folder"})
    assert api.revealed == []


@pytest.mark.parametrize(
    ("body", "error"),
    [
        (b"", "Send the package folder."),
        (b"{not json", "Invalid JSON."),
        (b'{"folder": ""}', "Send the package folder."),
    ],
)
def test_reveal_package_rejects_a_bad_request(api, body, error):
    status, result, _ = api.request("POST", "/api/reveal-package", body, {"Content-Type": "application/json"})

    assert (status, result) == (400, {"ok": False, "error": error})
    assert api.revealed == []


# --- POST /api/message-sent -------------------------------------------------


def test_message_sent_logs_the_reply_in_this_database(api, db):
    key = _lead_with_message(db)

    status, result = api.post_json(
        "/api/message-sent",
        {
            "scheme": "leadstatus",
            "key": key,
            "status": "skipped",
            "sent_channel": "linkedin",
            "sent_message": "Hi Pat,\n\nThanks for the note.",
        },
    )

    assert status == 200 and result["ok"] is True
    assert isinstance(result["detail"], str)
    conn = connect(db)
    try:
        sent = conn.execute(
            "SELECT body_text FROM job_conversations WHERE job_key = ? AND direction = 'outbound'", (key,)
        ).fetchall()
        lead_status = conn.execute("SELECT status FROM job_leads WHERE normalized_key = ?", (key,)).fetchone()[0]
    finally:
        conn.close()
    assert [row["body_text"] for row in sent] == ["Hi Pat,\n\nThanks for the note."]
    assert lead_status == "skipped"


def test_message_sent_reports_why_a_click_could_not_be_logged(api):
    status, result = api.post_json("/message-sent", {"scheme": "carrier-pigeon"})

    assert (status, result) == (400, {"ok": False, "error": "That Message sent action has no API."})


@pytest.mark.parametrize(
    ("body", "error"),
    [
        (b"", "Send the message fields."),
        (b"{not json", "Invalid JSON."),
        (b'["scheme", "leadstatus"]', "Send the message fields."),
    ],
)
def test_message_sent_rejects_a_bad_request(api, db, body, error):
    status, result, _ = api.request("POST", "/api/message-sent", body, {"Content-Type": "application/json"})

    assert (status, result) == (400, {"ok": False, "error": error})


# --- POST /api/linkedin-lead ------------------------------------------------


def test_pasted_thread_becomes_a_lead_and_the_page_is_rendered(api, db):
    status, result, _ = api.request("POST", "/api/linkedin-lead", PASTE.encode("utf-8"), {"Content-Type": "text/plain"})

    assert status == 200
    assert result["ok"] is True and result["created"] is True and result["changed"] is True
    assert result["threadUrl"] == THREAD_URL
    assert result["recruiterName"] == "Pat Example"
    assert result["rendered"] is True
    assert api.renders == [db]
    conn = connect(db)
    try:
        lead = conn.execute(
            "SELECT company, title, source_label FROM job_leads WHERE normalized_key = ?", (result["jobKey"],)
        ).fetchone()
        row = conn.execute(
            "SELECT direction, channel, message_id FROM job_conversations WHERE job_key = ?", (result["jobKey"],)
        ).fetchone()
    finally:
        conn.close()
    assert (lead["company"], lead["title"]) == (result["company"], result["title"])
    assert lead["source_label"] == "linkedin_message"
    assert (row["direction"], row["channel"]) == ("inbound", "linkedin")
    assert row["message_id"] == result["messageId"]


def test_a_failed_render_is_reported_but_the_lead_is_kept(api):
    api.render_result = False

    status, result = api.post_json("/linkedin-lead", {"text": PASTE})

    assert status == 200 and result["ok"] is True
    assert result["rendered"] is False


def test_the_same_thread_pasted_again_changes_nothing_and_skips_the_render(api):
    first_status, first = api.post_json("/api/linkedin-lead", {"text": PASTE})
    api.renders.clear()

    status, result = api.post_json("/api/linkedin-lead", {"text": PASTE})

    assert first_status == 200
    assert status == 200
    assert result["created"] is False and result["changed"] is False
    assert result["jobKey"] == first["jobKey"]
    assert result["rendered"] is False
    assert api.renders == []


def test_a_bare_link_is_rejected_without_rendering(api):
    status, result, _ = api.request("POST", "/api/linkedin-lead", THREAD_URL.encode("utf-8"))

    assert status == 400 and result["ok"] is False
    assert "not a bare link" in result["error"]
    assert api.renders == []


def test_linkedin_lead_json_body_must_parse(api):
    status, result, _ = api.request("POST", "/api/linkedin-lead", b"{not json", {"Content-Type": "application/json"})

    assert (status, result) == (400, {"ok": False, "error": "Invalid JSON."})


@pytest.mark.parametrize("length", ["abc", "0", "400001"])
def test_linkedin_lead_needs_a_body_of_a_sane_size(api, length):
    client = http.client.HTTPConnection("127.0.0.1", api.port, timeout=10)
    try:
        client.putrequest("POST", "/api/linkedin-lead")
        client.putheader("Content-Length", length)
        client.endheaders()
        res = client.getresponse()
        status, result = res.status, json.loads(res.read())
    finally:
        client.close()

    assert status == 400
    assert result == {"ok": False, "error": "Paste the LinkedIn thread in the request body."}
    assert api.renders == []


def test_unknown_post_path_is_404(api):
    status, result = api.post_json("/api/nothing-here", {"text": PASTE})

    assert (status, result) == (404, {"error": "not found"})
    assert api.renders == []


# --- logging and main -------------------------------------------------------


def test_request_log_line_goes_to_stderr(capsys):
    module = _load_api()
    handler = module.FindMailHandler.__new__(module.FindMailHandler)
    handler.client_address = ("127.0.0.1", 50000)

    handler.log_message('"%s" %s', "GET /api/find-mail", "200")

    assert capsys.readouterr().err == '127.0.0.1 - "GET /api/find-mail" 200\n'


class _FakeServer:
    instances: list["_FakeServer"] = []
    interrupt = True

    def __init__(self, address, handler) -> None:
        self.address = address
        self.handler = handler
        self.closed = False
        _FakeServer.instances.append(self)

    def serve_forever(self) -> None:
        if self.interrupt:
            raise KeyboardInterrupt

    def server_close(self) -> None:
        self.closed = True


@pytest.fixture()
def fake_server(monkeypatch):
    module = _load_api()
    _FakeServer.instances = []
    monkeypatch.setattr(module, "ThreadingHTTPServer", _FakeServer)
    monkeypatch.setattr(module.FindMailHandler, "db_path", module.FindMailHandler.db_path)
    return module


def test_main_serves_the_given_database_until_interrupted(fake_server, tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(_FakeServer, "interrupt", True)
    db = tmp_path / "leads.db"

    rc = fake_server.main(["--host", "127.0.0.1", "--port", "0", "--db", str(db)])

    (server,) = _FakeServer.instances
    assert rc == 0
    assert server.address == ("127.0.0.1", 0)
    assert server.handler is fake_server.FindMailHandler
    assert fake_server.FindMailHandler.db_path == db
    assert server.closed is True
    out = capsys.readouterr().out
    assert "find-mail API http://127.0.0.1:0/api/find-mail?q=" in out
    assert "linkedin paste http://127.0.0.1:0/api/linkedin-lead" in out
    assert out.rstrip().endswith("stopped")


def test_main_closes_the_server_when_serving_ends_on_its_own(fake_server, tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(_FakeServer, "interrupt", False)

    rc = fake_server.main(["--port", "0", "--db", str(tmp_path / "leads.db")])

    (server,) = _FakeServer.instances
    assert rc == 0
    assert server.address == (fake_server.DEFAULT_HOST, 0)
    assert server.closed is True
    assert "stopped" not in capsys.readouterr().out


def test_api_defaults_to_loopback_only():
    module = _load_api()

    assert module.DEFAULT_HOST == "127.0.0.1"
    assert module.DEFAULT_PORT == 3175


# --- POST /api/send-email ---------------------------------------------------

# As the page's own server passes it on: Host is the page's address, equal to Origin.
_PAGE = {"Content-Type": "application/json", "Origin": "http://127.0.0.1:3174", "Host": "127.0.0.1:3174"}
_MAIL = {"to": "pat@globex.example", "subject": "Re: Data Engineer", "body": "Hi Pat"}


def _post_send(api, payload, headers=None):
    body = payload if isinstance(payload, bytes) else json.dumps(payload).encode("utf-8")
    status, data, sent_headers = api.request("POST", "/api/send-email", body, _PAGE if headers is None else headers)
    return status, data, sent_headers


def test_send_email_sends_through_the_spexture_mailbox_and_reports_the_result(api, db, monkeypatch):
    seen = []

    def fake_apply(db_path, fields):
        seen.append((db_path, fields))
        return {"from": "shawn.becker@spexture.com", "to": fields["to"], "attached": [], "filed": True, "logged": True}

    monkeypatch.setattr(api.module, "apply_send_email", fake_apply)

    status, result, headers = _post_send(api, _MAIL)

    assert status == 200 and result["ok"] is True and result["logged"] is True
    assert seen == [(db, _MAIL)]
    assert "access-control-allow-origin" not in headers  # no other site may read the answer


@pytest.mark.parametrize(
    "headers",
    [
        {**_PAGE, "Origin": "https://evil.example"},
        {**_PAGE, "Origin": "http://127.0.0.1:8080"},  # another page on this machine
        {"Content-Type": "application/json", "Origin": "http://127.0.0.1:3174"},  # posted straight to the API
        {"Content-Type": "application/json", "Host": "127.0.0.1:3174"},
        {**_PAGE, "Content-Type": "text/plain"},
        # A type another site can send without the browser asking first.
        {**_PAGE, "Content-Type": "text/plain; x=application/json"},
    ],
)
def test_send_email_refuses_anything_but_the_page_itself(api, monkeypatch, headers):
    monkeypatch.setattr(api.module, "apply_send_email", lambda *a: pytest.fail("must not send"))

    status, result, _ = _post_send(api, _MAIL, headers)

    assert status == 403 and "only allowed from the Pending Actions page" in result["error"]


@pytest.mark.parametrize("body", [b"", b"{not json", b'["to"]', b"{}"])
def test_send_email_rejects_a_bad_request(api, monkeypatch, body):
    monkeypatch.setattr(api.module, "apply_send_email", lambda *a: pytest.fail("must not send"))

    status, result, _ = _post_send(api, body)

    assert (status, result) == (400, {"ok": False, "error": "Send the message fields."})


def test_send_email_accepts_json_with_a_charset(api, monkeypatch):
    monkeypatch.setattr(api.module, "apply_send_email", lambda db_path, fields: {"to": fields["to"], "logged": True})

    status, result, _ = _post_send(api, _MAIL, {**_PAGE, "Content-Type": "Application/JSON; charset=utf-8"})

    assert status == 200 and result["ok"] is True


def test_send_email_answers_even_when_something_unexpected_breaks(api, monkeypatch):
    def crash(db_path, fields):
        raise RuntimeError("boom")

    monkeypatch.setattr(api.module, "apply_send_email", crash)

    status, result, _ = _post_send(api, _MAIL)

    assert status == 500 and result["ok"] is False
    assert result["error"] == "Something failed while sending (RuntimeError). Check the Spexture Sent folder before sending again."


def test_send_email_reports_why_a_message_did_not_go(api, monkeypatch):
    def refuse(db_path, fields):
        raise api.module.SendEmailError("That is not one email address.")

    monkeypatch.setattr(api.module, "apply_send_email", refuse)

    status, result, _ = _post_send(api, _MAIL)

    assert (status, result) == (400, {"ok": False, "error": "That is not one email address."})
