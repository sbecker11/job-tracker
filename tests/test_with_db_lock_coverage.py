"""The lock wrapper run_cycle.sh uses (scripts/with_db_lock.py), tested in-process.

The wrapped command is a fake Popen and signal.signal is a recorder, so no
process starts and the test runner's own signal handlers are left alone.
The lock file is under tmp_path.
"""

from __future__ import annotations

import importlib.util
import signal
import sys
from pathlib import Path

import pytest

from job_tracker.pipeline import db_lock

_SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "with_db_lock.py"
_MODULE_NAME = "with_db_lock_coverage_under_test"


class _FakeProc:
    def __init__(self, cmd, lock: Path, exit_code: int, signal_error: Exception | None) -> None:
        self.cmd = list(cmd)
        self._lock = lock
        self._exit_code = exit_code
        self._signal_error = signal_error
        self.signals: list[int] = []
        self.lock_held_while_running: bool | None = None

    def wait(self) -> int:
        probe = db_lock.try_acquire(self._lock)
        self.lock_held_while_running = probe is None
        if probe is not None:
            db_lock.release(probe)
        return self._exit_code

    def send_signal(self, signum: int) -> None:
        if self._signal_error is not None:
            raise self._signal_error
        self.signals.append(signum)


class _Wrapper:
    def __init__(self, module, monkeypatch, lock: Path) -> None:
        self.module = module
        self.lock = lock
        self.exit_code = 0
        self.launch_error: Exception | None = None
        self.signal_error: Exception | None = None
        self.procs: list[_FakeProc] = []
        self.handlers: dict[int, object] = {}
        monkeypatch.setattr(module.subprocess, "Popen", self._popen)
        monkeypatch.setattr(module.signal, "signal", self.handlers.__setitem__)

    def _popen(self, cmd):
        if self.launch_error is not None:
            raise self.launch_error
        proc = _FakeProc(cmd, self.lock, self.exit_code, self.signal_error)
        self.procs.append(proc)
        return proc

    def run(self, *argv: str) -> int:
        return self.module.main(["--lock", str(self.lock), "--wait-seconds", "0", *argv])

    def lock_is_free(self) -> bool:
        probe = db_lock.try_acquire(self.lock)
        if probe is None:
            return False
        db_lock.release(probe)
        return True


@pytest.fixture()
def wrapper(monkeypatch, tmp_path: Path) -> _Wrapper:
    spec = importlib.util.spec_from_file_location(_MODULE_NAME, _SCRIPT)
    module = importlib.util.module_from_spec(spec)
    sys.modules[_MODULE_NAME] = module
    spec.loader.exec_module(module)
    return _Wrapper(module, monkeypatch, tmp_path / "var" / "wrapper.lock")


def test_runs_the_command_under_the_lock_and_returns_its_exit_code(wrapper):
    wrapper.exit_code = 7

    rc = wrapper.run("--", "fake-step", "--db", "leads.db")

    (proc,) = wrapper.procs
    assert rc == 7
    assert proc.cmd == ["fake-step", "--db", "leads.db"]
    assert proc.lock_held_while_running is True
    assert wrapper.lock_is_free()


def test_command_given_without_the_separator_still_runs(wrapper):
    rc = wrapper.run("fake-step", "--flag")

    assert rc == 0
    assert wrapper.procs[0].cmd == ["fake-step", "--flag"]


@pytest.mark.parametrize("argv", [(), ("--",)], ids=["nothing", "separator-only"])
def test_no_command_is_a_usage_error_and_takes_no_lock(wrapper, capsys, argv):
    rc = wrapper.run(*argv)

    assert rc == 2
    assert "no command given after --" in capsys.readouterr().err
    assert wrapper.procs == []
    assert not wrapper.lock.exists()


def test_busy_lock_returns_the_busy_code_without_starting_the_command(wrapper, capsys):
    holder = db_lock.try_acquire(wrapper.lock)
    assert holder is not None
    try:
        rc = wrapper.run("--", "fake-step")
    finally:
        db_lock.release(holder)

    assert rc == db_lock.LOCK_BUSY_EXIT_CODE
    assert wrapper.procs == []
    err = capsys.readouterr().err
    assert f"could not acquire {wrapper.lock} within 0.0s" in err


def test_command_that_cannot_start_returns_1_and_frees_the_lock(wrapper, capsys):
    wrapper.launch_error = FileNotFoundError("no such program")

    rc = wrapper.run("--", "fake-step")

    assert rc == 1
    assert "failed to launch ['fake-step']: no such program" in capsys.readouterr().err
    assert wrapper.handlers == {}
    assert wrapper.lock_is_free()


def test_term_and_interrupt_are_forwarded_to_the_command(wrapper):
    wrapper.run("--", "fake-step")

    (proc,) = wrapper.procs
    assert set(wrapper.handlers) == {signal.SIGTERM, signal.SIGINT}
    wrapper.handlers[signal.SIGTERM](signal.SIGTERM, None)
    wrapper.handlers[signal.SIGINT](signal.SIGINT, None)
    assert proc.signals == [signal.SIGTERM, signal.SIGINT]


def test_forwarding_to_a_command_that_already_exited_is_ignored(wrapper):
    wrapper.signal_error = ProcessLookupError("already gone")

    wrapper.run("--", "fake-step")

    wrapper.handlers[signal.SIGTERM](signal.SIGTERM, None)
    assert wrapper.procs[0].signals == []


def test_default_wait_covers_one_fast_tick(wrapper, monkeypatch):
    seen: dict[str, float] = {}

    def fake_acquire(path, *, wait_seconds):
        seen["wait"] = wait_seconds
        return None

    monkeypatch.setattr(wrapper.module.db_lock, "acquire", fake_acquire)

    rc = wrapper.module.main(["--lock", str(wrapper.lock), "--", "fake-step"])

    assert rc == db_lock.LOCK_BUSY_EXIT_CODE
    assert seen == {"wait": 180.0}
