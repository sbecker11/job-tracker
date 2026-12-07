"""cli/paste_linkedin_lead.py: send the copied LinkedIn thread to the local Pending Actions API.

No HTTP request, clipboard or real stdin is used: `urlopen`, `pbpaste` and
`sys.stdin` are fakes.
"""

from __future__ import annotations

import io
import json
import subprocess
import urllib.error

import pytest

from job_tracker.cli import paste_linkedin_lead as cli

URL = "http://127.0.0.1:3175/api/linkedin-lead"
THREAD = "Pat Example\nHi, I have a Data Engineer role at Acme."


class _FakeStdin:
    def __init__(self, text: str = "", *, tty: bool = False):
        self._text = text
        self._tty = tty
        self.reads = 0

    def isatty(self) -> bool:
        return self._tty

    def read(self) -> str:
        self.reads += 1
        return self._text


class _FakeHttpResponse(io.BytesIO):
    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


def _fake_api(monkeypatch, result=None, *, error: Exception | None = None) -> list[tuple[str, str]]:
    """Replace `post_paste`; returns the (text, url) pairs it was called with."""
    calls: list[tuple[str, str]] = []

    def fake_post_paste(text, url, **kwargs):
        calls.append((text, url))
        if error is not None:
            raise error
        return result

    monkeypatch.setattr(cli, "post_paste", fake_post_paste)
    return calls


def _no_clipboard(monkeypatch) -> None:
    def refuse(*args, **kwargs):
        raise AssertionError("the clipboard must not be read when text is piped in")

    monkeypatch.setattr(cli.subprocess, "check_output", refuse)


# --- post_paste ------------------------------------------------------------


def test_post_paste_sends_the_text_and_returns_the_reply(monkeypatch):
    seen = {}

    def fake_urlopen(request, timeout):
        seen["url"] = request.full_url
        seen["method"] = request.get_method()
        seen["data"] = request.data
        seen["content_type"] = request.get_header("Content-type")
        seen["timeout"] = timeout
        return _FakeHttpResponse(json.dumps({"ok": True, "created": True, "company": "Acme"}).encode())

    monkeypatch.setattr(cli.urllib.request, "urlopen", fake_urlopen)

    assert cli.post_paste("héllo thread", URL, timeout=5) == {"ok": True, "created": True, "company": "Acme"}
    assert seen == {
        "url": URL,
        "method": "POST",
        "data": "héllo thread".encode("utf-8"),
        "content_type": "text/plain; charset=utf-8",
        "timeout": 5,
    }


@pytest.mark.parametrize(
    ("body", "expected"),
    [
        (b'{"ok": true, "error": "No recruiter found in the paste."}', {"ok": False, "error": "No recruiter found in the paste."}),
        (b"Bad gateway", {"ok": False, "error": "Bad gateway"}),
        (b"", {"ok": False, "error": "HTTP 502"}),
    ],
    ids=["json-error", "text-error", "empty-body"],
)
def test_post_paste_turns_an_http_error_into_a_refusal(monkeypatch, body, expected):
    def fake_urlopen(request, timeout):
        raise urllib.error.HTTPError(request.full_url, 502, "Bad Gateway", None, io.BytesIO(body))

    monkeypatch.setattr(cli.urllib.request, "urlopen", fake_urlopen)

    assert cli.post_paste("thread", URL) == expected


# --- clipboard_text --------------------------------------------------------


def test_clipboard_text_returns_what_pbpaste_prints(monkeypatch):
    calls = []

    def fake_check_output(cmd, text):
        calls.append((cmd, text))
        return THREAD

    monkeypatch.setattr(cli.subprocess, "check_output", fake_check_output)

    assert cli.clipboard_text() == THREAD
    assert calls == [(["pbpaste"], True)]


@pytest.mark.parametrize(
    "error",
    [FileNotFoundError("pbpaste"), subprocess.CalledProcessError(1, ["pbpaste"])],
    ids=["no-pbpaste", "pbpaste-failed"],
)
def test_clipboard_text_exits_with_a_message_when_pbpaste_fails(monkeypatch, error):
    def fake_check_output(cmd, text):
        raise error

    monkeypatch.setattr(cli.subprocess, "check_output", fake_check_output)

    with pytest.raises(SystemExit) as exc:
        cli.clipboard_text()
    assert "Couldn't read the clipboard" in str(exc.value)


# --- main ------------------------------------------------------------------


def test_piped_text_creates_a_lead(monkeypatch, capsys):
    stdin = _FakeStdin(THREAD)
    monkeypatch.setattr(cli.sys, "stdin", stdin)
    _no_clipboard(monkeypatch)
    calls = _fake_api(
        monkeypatch,
        {
            "ok": True,
            "created": True,
            "company": "Acme",
            "title": "Data Engineer",
            "threadUrl": "https://www.linkedin.com/messaging/thread/EXAMPLE/",
        },
    )

    assert cli.main([]) == 0

    assert calls == [(THREAD, cli.DEFAULT_URL)]
    assert cli.DEFAULT_URL == URL
    lines = capsys.readouterr().out.splitlines()
    assert lines == [
        "Added Data Engineer @ Acme.",
        "https://www.linkedin.com/messaging/thread/EXAMPLE/",
        "It will show on Pending Actions (http://127.0.0.1:3174/) within a minute.",
    ]


def test_terminal_run_reads_the_clipboard_and_honours_url(monkeypatch, capsys):
    stdin = _FakeStdin("typed text that must be ignored", tty=True)
    monkeypatch.setattr(cli.sys, "stdin", stdin)
    monkeypatch.setattr(cli.subprocess, "check_output", lambda cmd, text: THREAD)
    calls = _fake_api(monkeypatch, {"ok": True, "changed": True, "company": "Acme", "title": "Data Engineer"})

    assert cli.main(["--url", "http://127.0.0.1:9/api/linkedin-lead"]) == 0

    assert calls == [(THREAD, "http://127.0.0.1:9/api/linkedin-lead")]
    assert stdin.reads == 0
    lines = capsys.readouterr().out.splitlines()
    assert lines[0] == "Attached this message to Data Engineer @ Acme."
    assert len(lines) == 2


@pytest.mark.parametrize(
    ("reply", "expected"),
    [
        ({"ok": True, "company": "Acme", "title": "Data Engineer", "status": "applied"}, "(status applied)"),
        ({"ok": True, "company": "Acme", "title": "Data Engineer"}, "(status unknown)"),
    ],
    ids=["status-known", "status-missing"],
)
def test_thread_already_on_file_reports_its_status(monkeypatch, capsys, reply, expected):
    monkeypatch.setattr(cli.sys, "stdin", _FakeStdin(THREAD))
    _no_clipboard(monkeypatch)
    _fake_api(monkeypatch, reply)

    assert cli.main([]) == 0

    assert capsys.readouterr().out.splitlines()[0] == f"Already on file: Data Engineer @ Acme {expected}."


@pytest.mark.parametrize("text", ["", "  \n\t\n"], ids=["empty", "whitespace"])
def test_empty_paste_is_refused_without_calling_the_api(monkeypatch, capsys, text):
    monkeypatch.setattr(cli.sys, "stdin", _FakeStdin(text))
    _no_clipboard(monkeypatch)
    calls = _fake_api(monkeypatch, {"ok": True})

    assert cli.main([]) == 1

    captured = capsys.readouterr()
    assert "The clipboard is empty." in captured.err
    assert captured.out == ""
    assert calls == []


def test_api_not_running_explains_how_to_start_it(monkeypatch, capsys):
    monkeypatch.setattr(cli.sys, "stdin", _FakeStdin(THREAD))
    _no_clipboard(monkeypatch)
    _fake_api(monkeypatch, error=urllib.error.URLError("connection refused"))

    assert cli.main([]) == 1

    captured = capsys.readouterr()
    assert "Pending Actions API is not running on 127.0.0.1:3175." in captured.err
    assert "Start it with: python scripts/find_mail_api.py" in captured.err
    assert captured.out == ""


@pytest.mark.parametrize(
    ("reply", "expected"),
    [
        ({"ok": False, "error": "No recruiter found in the paste."}, "No recruiter found in the paste."),
        ({"ok": False}, "The paste was refused."),
    ],
    ids=["with-reason", "without-reason"],
)
def test_refused_paste_prints_the_reason(monkeypatch, capsys, reply, expected):
    monkeypatch.setattr(cli.sys, "stdin", _FakeStdin(THREAD))
    _no_clipboard(monkeypatch)
    _fake_api(monkeypatch, reply)

    assert cli.main([]) == 1

    captured = capsys.readouterr()
    assert captured.err.strip() == expected
    assert captured.out == ""


def test_main_posts_through_urlopen_end_to_end(monkeypatch, capsys):
    """`main` with the real `post_paste`, down to a fake `urlopen`."""
    monkeypatch.setattr(cli.sys, "stdin", _FakeStdin(THREAD))
    _no_clipboard(monkeypatch)
    requests = []

    def fake_urlopen(request, timeout):
        requests.append((request.full_url, request.data.decode("utf-8")))
        return _FakeHttpResponse(json.dumps({"ok": True, "created": True, "company": "Acme", "title": "Data Engineer"}).encode())

    monkeypatch.setattr(cli.urllib.request, "urlopen", fake_urlopen)

    assert cli.main([]) == 0

    assert requests == [(URL, THREAD)]
    assert "Added Data Engineer @ Acme." in capsys.readouterr().out
