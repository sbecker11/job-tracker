"""Local HTTP API for Pending Actions.

    python scripts/find_mail_api.py --port 3175

`GET /api/find-mail` searches leads and mail. `GET /api/find-lead?q=` finds
leads by company, title or recruiter, each with a short history. `GET /api/conversations` lists
every recruiter thread; with `?key=<lead key>` it returns that thread's
messages and how to reply (REQUIREMENTS CONV-1). `POST /api/linkedin-lead`
turns a pasted LinkedIn thread into a lead and regenerates the page.
`POST /api/send-email` sends a reply from the Spexture mailbox and logs it
(REQUIREMENTS ROUTE-9). `POST /api/message-sent` logs a Message sent? click (the page posts the
helper URL's fields; the write stays on this machine).
Binds 127.0.0.1 only. Vite proxies /api → this port. Do not expose on LAN.
"""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

_REPO_ROOT = Path(__file__).resolve().parents[1]
_SRC = _REPO_ROOT / "src"
if str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))

from job_tracker.cli.export_communications import export_job_history  # noqa: E402
from job_tracker.pipeline.conversations import conversation_threads, thread_compose  # noqa: E402
from job_tracker.pipeline.find_lead import find_leads  # noqa: E402
from job_tracker.pipeline.find_mail import search  # noqa: E402
from job_tracker.pipeline.paste_linkedin import post_pasted_thread, refresh_pending_actions  # noqa: E402
from job_tracker.pipeline.logged_send import LoggedSendError, apply_logged_send  # noqa: E402
from job_tracker.pipeline.reveal_package import reveal_package  # noqa: E402
from job_tracker.pipeline.spexture_send import SendEmailError, apply_send_email, page_origin_allowed  # noqa: E402
from job_tracker.pipeline.store import DEFAULT_DB_PATH, connect  # noqa: E402

DEFAULT_PORT = 3175
DEFAULT_HOST = "127.0.0.1"


class FindMailHandler(BaseHTTPRequestHandler):
    db_path: Path = DEFAULT_DB_PATH

    def log_message(self, fmt: str, *args) -> None:
        sys.stderr.write("%s - %s\n" % (self.address_string(), fmt % args))

    def _send(self, code: int, payload: dict, *, cross_origin: bool = True) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        if cross_origin:
            self.send_header("Access-Control-Allow-Origin", "*")
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self) -> None:  # noqa: N802
        parsed = urlparse(self.path)
        path = parsed.path.rstrip("/")
        qs = parse_qs(parsed.query)
        if path in {"/api/find-mail", "/find-mail"}:
            query = (qs.get("q") or [""])[0]
            conn = connect(self.db_path)
            try:
                result = search(query, conn=conn)
            finally:
                conn.close()
            self._send(200, result)
            return
        if path in {"/api/find-lead", "/find-lead"}:
            query = (qs.get("q") or [""])[0]
            conn = connect(self.db_path)
            try:
                result = find_leads(conn, query)
            finally:
                conn.close()
            # Lead history stays same-origin, like conversations.
            self._send(200, result, cross_origin=False)
            return
        if path in {"/api/conversations", "/conversations"}:
            # Whole message threads: the page reads them through the Vite proxy
            # (same origin), so no other site's script is allowed to read them.
            key = (qs.get("key") or [""])[0]
            conn = connect(self.db_path)
            try:
                if not key:
                    threads = conversation_threads(conn, with_messages=False)
                    self._send(200, {"ok": True, "threads": threads}, cross_origin=False)
                    return
                threads = conversation_threads(conn, job_key=key)
                if not threads:
                    self._send(404, {"ok": False, "error": "That lead is not in the database."}, cross_origin=False)
                    return
                self._send(
                    200,
                    {"ok": True, "thread": threads[0], "compose": thread_compose(conn, key)},
                    cross_origin=False,
                )
            finally:
                conn.close()
            return
        if path in {"/api/view-comms", "/view-comms"}:
            company = (qs.get("company") or [""])[0]
            title = (qs.get("title") or [""])[0]
            job_key = (qs.get("key") or [""])[0]
            result = export_job_history(
                company=company, title=title, job_key=job_key, db_path=self.db_path
            )
            if not result.get("ok"):
                self._send(400 if result.get("error") != "not found" else 404, result)
                return
            out_path = result.get("path") or ""
            if out_path:
                subprocess.Popen(["open", out_path], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            self._send(200, result)
            return
        self._send(404, {"error": "not found"})

    def _read_body(self) -> tuple[bytes, str | None]:
        try:
            length = int(self.headers.get("Content-Length") or "0")
        except ValueError:
            length = 0
        if length <= 0 or length > 400_000:
            return b"", "empty"
        return self.rfile.read(length), None

    def do_POST(self) -> None:  # noqa: N802
        parsed = urlparse(self.path)
        path = parsed.path.rstrip("/")
        if path in {"/api/reveal-package", "/reveal-package"}:
            raw, err = self._read_body()
            if err:
                self._send(400, {"ok": False, "error": "Send the package folder."})
                return
            try:
                folder = str(json.loads(raw.decode("utf-8")).get("folder") or "")
            except json.JSONDecodeError:
                self._send(400, {"ok": False, "error": "Invalid JSON."})
                return
            if not folder:
                self._send(400, {"ok": False, "error": "Send the package folder."})
                return
            try:
                result = reveal_package(Path(folder))
            except ValueError as exc:
                self._send(400, {"ok": False, "error": str(exc)})
                return
            self._send(200, result)
            return
        if path in {"/api/message-sent", "/message-sent"}:
            raw, err = self._read_body()
            if err:
                self._send(400, {"ok": False, "error": "Send the message fields."})
                return
            try:
                fields = json.loads(raw.decode("utf-8"))
            except json.JSONDecodeError:
                self._send(400, {"ok": False, "error": "Invalid JSON."})
                return
            if not isinstance(fields, dict):
                self._send(400, {"ok": False, "error": "Send the message fields."})
                return
            try:
                detail = apply_logged_send(self.db_path, fields)
            except LoggedSendError as exc:
                self._send(400, {"ok": False, "error": str(exc)})
                return
            self._send(200, {"ok": True, "detail": detail})
            return
        if path in {"/api/send-email", "/send-email"}:
            # Sends real mail: only the page itself may ask, and only as JSON.
            # The media type must be exactly JSON: another site can post
            # "text/plain; x=application/json" without the browser asking first.
            is_json = (self.headers.get("Content-Type") or "").split(";")[0].strip().lower() == "application/json"
            if not is_json or not page_origin_allowed(self.headers.get("Origin"), self.headers.get("Host")):
                self._send(403, {"ok": False, "error": "Sending is only allowed from the Pending Actions page."}, cross_origin=False)
                return
            raw, err = self._read_body()
            try:
                fields = {} if err else json.loads(raw.decode("utf-8"))
            except json.JSONDecodeError:
                fields = None
            if not isinstance(fields, dict) or not fields:
                self._send(400, {"ok": False, "error": "Send the message fields."}, cross_origin=False)
                return
            try:
                result = apply_send_email(self.db_path, fields)
            except SendEmailError as exc:
                self._send(400, {"ok": False, "error": str(exc)}, cross_origin=False)
                return
            except Exception as exc:
                # Unknown whether it went: say so, so the page does not claim either way.
                error = f"Something failed while sending ({type(exc).__name__}). Check the Spexture Sent folder before sending again."
                self._send(500, {"ok": False, "error": error}, cross_origin=False)
                return
            self._send(200, {"ok": True, **result}, cross_origin=False)
            return
        if path not in {"/api/linkedin-lead", "/linkedin-lead"}:
            self._send(404, {"error": "not found"})
            return
        raw, err = self._read_body()
        if err:
            self._send(400, {"ok": False, "error": "Paste the LinkedIn thread in the request body."})
            return
        text = raw.decode("utf-8", errors="replace")
        if "application/json" in (self.headers.get("Content-Type") or "").lower():
            try:
                text = str(json.loads(text).get("text") or "")
            except json.JSONDecodeError:
                self._send(400, {"ok": False, "error": "Invalid JSON."})
                return
        conn = connect(self.db_path)
        try:
            result = post_pasted_thread(conn, text)
        finally:
            conn.close()
        if not result.get("ok"):
            self._send(400, result)
            return
        result["rendered"] = refresh_pending_actions(self.db_path) if result.get("changed") else False
        self._send(200, result)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--host", default=DEFAULT_HOST)
    ap.add_argument("--port", type=int, default=DEFAULT_PORT)
    ap.add_argument("--db", type=Path, default=DEFAULT_DB_PATH)
    args = ap.parse_args(argv)
    FindMailHandler.db_path = args.db
    server = ThreadingHTTPServer((args.host, args.port), FindMailHandler)
    print(f"find-mail API http://{args.host}:{args.port}/api/find-mail?q=", flush=True)
    print(f"linkedin paste http://{args.host}:{args.port}/api/linkedin-lead", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nstopped", flush=True)
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
