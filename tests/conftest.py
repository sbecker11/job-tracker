import atexit
import os
import shutil
import tempfile

import pytest

# Tests never read or write the real home directory. Many modules and scripts
# work out their default folders from Path.home() when they are imported
# (~/Desktop/Resumes/2026, ~/Desktop/Unemployment_Claims, ~/CLAUDE.md, the Gmail
# token folder), and several of them move, rename or rewrite what they find
# there. Pointing HOME at an empty temporary folder here, before any test
# module imports job_tracker, means a test that forgets to pass its own
# tmp_path writes into that folder and not into real résumé packages. It also
# makes a local run see what CI sees: a home with none of those files.
_TEST_HOME = tempfile.mkdtemp(prefix="job-tracker-test-home-")
os.environ["HOME"] = _TEST_HOME
atexit.register(shutil.rmtree, _TEST_HOME, ignore_errors=True)


@pytest.fixture(autouse=True)
def _isolated_llm_call_log(tmp_path, monkeypatch):
    monkeypatch.setenv("LLM_CALL_LOG", str(tmp_path / "llm-calls.jsonl"))
    monkeypatch.setenv("JOB_TRACKER_LLM_REPLY", "0")


@pytest.fixture(autouse=True)
def _pinned_llm_provider(monkeypatch):
    """Tests do not depend on the developer's .env or on the default provider."""
    monkeypatch.setenv("RECRUITING_LLM_PROVIDER", "anthropic")
    monkeypatch.delenv("RECRUITING_LLM_DAILY_CALL_CAP", raising=False)


@pytest.fixture(autouse=True)
def _no_gmail_credentials(tmp_path, monkeypatch):
    """No test finds the developer's Gmail credential or token files.

    Without this, code that looks for them (reply_continuity's live search,
    for one) built a real Gmail client during the suite on a machine that has
    them, and ran different lines there than in CI. A test that needs a
    credential path sets its own.
    """
    for name in ("JOB_TRACKER_GMAIL_CREDENTIALS", "JOB_TRACKER_GMAIL_TOKEN", "JOB_TRACKER_GMAIL_TOKEN_MODIFY"):
        monkeypatch.setenv(name, str(tmp_path / "no-gmail" / f"{name.lower()}.json"))


_LOCAL_HOSTS = {"127.0.0.1", "localhost", "::1", "0.0.0.0", ""}


@pytest.fixture(autouse=True)
def _no_outside_network(monkeypatch):
    """A test never reaches Gmail, IMAP, an LLM or any other outside host.

    Code that talks to a service is tested with a fake. If a test forgets one,
    this turns the real connection into a failure instead of a real call.
    Local sockets (a test HTTP server on 127.0.0.1, unix sockets) still work.
    """
    import socket

    real_connect = socket.socket.connect

    def guarded_connect(self, address, *args, **kwargs):
        host = address[0] if isinstance(address, tuple) else None
        if host is not None and str(host) not in _LOCAL_HOSTS:
            raise RuntimeError(f"test tried to open a network connection to {host!r}; use a fake")
        return real_connect(self, address, *args, **kwargs)

    monkeypatch.setattr(socket.socket, "connect", guarded_connect)


@pytest.fixture(autouse=True)
def _no_libreoffice(monkeypatch):
    """No test starts LibreOffice to count a résumé's pages; a test of the
    page check supplies its own count."""
    from job_tracker.pipeline import llm_apply

    monkeypatch.setattr(llm_apply, "_soffice_path", lambda: None)


@pytest.fixture(autouse=True)
def _no_fast_lane_mail(tmp_path, monkeypatch):
    """No test emails Shawn: the fast lane (ALERT-1) finds no reminder address
    unless the test passes one, and no mailbox login."""
    from job_tracker.pipeline import fast_lane

    monkeypatch.delenv("REMINDER_EMAIL", raising=False)
    monkeypatch.setattr(fast_lane, "_REMINDER_ENV", tmp_path / "no-reminder.env")
    for name in ("HOST", "PORT", "USER", "PASSWORD"):
        monkeypatch.delenv(f"SPEXTURE_IMAP_{name}", raising=False)


@pytest.fixture(autouse=True)
def _isolated_sent_record(tmp_path, monkeypatch):
    """No test reads or writes the real record of sent mail (LOG-8)."""
    from job_tracker.pipeline import spexture_send

    monkeypatch.setattr(spexture_send, "SENT_RECORD_PATH", tmp_path / "sent-record.json")
