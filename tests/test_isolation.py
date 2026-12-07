"""The suite is cut off from the real home folder and from outside hosts.

Both guards live in tests/conftest.py. These tests fail if someone removes one.
"""

from __future__ import annotations

import os
import socket
import tempfile
from pathlib import Path

import pytest


def test_home_is_a_throwaway_folder():
    home = Path.home().resolve()
    assert home == Path(os.environ["HOME"]).resolve()
    assert home.name.startswith("job-tracker-test-home-")
    assert Path(tempfile.gettempdir()).resolve() in home.parents


def test_default_folders_worked_out_at_import_are_inside_the_throwaway_home():
    from job_tracker.pipeline import llm_apply

    assert Path.home() in llm_apply.DEFAULT_OUTPUT_ROOT.parents


def test_a_connection_to_an_outside_host_is_refused():
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        with pytest.raises(RuntimeError, match="use a fake"):
            sock.connect(("192.0.2.1", 443))  # TEST-NET-1: never a real host


def test_a_local_connection_still_works():
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as server:
        server.bind(("127.0.0.1", 0))
        server.listen(1)
        with socket.create_connection(("127.0.0.1", server.getsockname()[1]), timeout=2) as client:
            assert client.getpeername()[1] == server.getsockname()[1]
