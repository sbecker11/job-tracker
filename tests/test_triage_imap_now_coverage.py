"""The "Check inbox now" helper (scripts/triage_imap_now.py).

It takes the shared lock, runs the full IMAP triage and then the page render
as subprocesses. Both subprocesses are fakes here; the database and the lock
file are under tmp_path.
"""

from __future__ import annotations

import importlib.util
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from job_tracker.pipeline import db_lock

_SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "triage_imap_now.py"
_MODULE_NAME = "triage_imap_now_coverage_under_test"


@pytest.fixture()
def now_script():
    spec = importlib.util.spec_from_file_location(_MODULE_NAME, _SCRIPT)
    module = importlib.util.module_from_spec(spec)
    sys.modules[_MODULE_NAME] = module
    spec.loader.exec_module(module)
    return module


class _Steps:
    """Stands in for subprocess.run. Exit codes are looked up by script name."""

    def __init__(self, lock: Path, exit_codes: dict[str, int] | None = None) -> None:
        self.lock = lock
        self.exit_codes = exit_codes or {}
        self.calls: list[tuple[list[str], dict]] = []
        self.lock_held: list[bool] = []

    def __call__(self, cmd, **kwargs):
        cmd = [str(c) for c in cmd]
        self.calls.append((cmd, kwargs))
        probe = db_lock.try_acquire(self.lock)
        self.lock_held.append(probe is None)
        if probe is not None:
            db_lock.release(probe)
        return SimpleNamespace(returncode=self.exit_codes.get(Path(cmd[1]).name, 0))

    @property
    def scripts(self) -> list[str]:
        return [Path(cmd[1]).name for cmd, _ in self.calls]


@pytest.fixture()
def paths(tmp_path: Path) -> SimpleNamespace:
    db = tmp_path / "leads.db"
    db.write_text("")
    return SimpleNamespace(db=db, lock=tmp_path / "var" / "now.lock")


def _lock_is_free(lock: Path) -> bool:
    probe = db_lock.try_acquire(lock)
    if probe is None:
        return False
    db_lock.release(probe)
    return True


def _main(now_script, paths, *extra: str) -> int:
    return now_script.main(["--db", str(paths.db), "--lock", str(paths.lock), "--wait-lock-seconds", "0", *extra])


def test_uses_the_repo_venv_python_when_it_exists(now_script, monkeypatch, tmp_path):
    monkeypatch.setattr(now_script, "REPO_ROOT", tmp_path)

    assert now_script._venv_python() == sys.executable

    python = tmp_path / ".venv" / "bin" / "python"
    python.parent.mkdir(parents=True)
    python.write_text("")
    assert now_script._venv_python() == str(python)


def test_run_passes_the_repo_folder_and_timeout(now_script, monkeypatch, tmp_path, capsys):
    steps = _Steps(tmp_path / "unused.lock", {"step.py": 7})
    monkeypatch.setattr(now_script.subprocess, "run", steps)

    rc = now_script._run(["python", "scripts/step.py"], timeout=90)

    assert rc == 7
    assert steps.calls == [
        (["python", "scripts/step.py"], {"cwd": str(now_script.REPO_ROOT), "timeout": 90, "check": False})
    ]
    assert capsys.readouterr().out == "+ python scripts/step.py\n"


def test_run_reports_a_timeout_as_124(now_script, monkeypatch, capsys):
    def timed_out(cmd, **kwargs):
        raise subprocess.TimeoutExpired(cmd=cmd, timeout=kwargs["timeout"])

    monkeypatch.setattr(now_script.subprocess, "run", timed_out)

    assert now_script._run(["python", "scripts/step.py"], timeout=600) == 124
    assert "! timed out after 600s: python scripts/step.py" in capsys.readouterr().err


def test_missing_database_fails_without_running_anything(now_script, monkeypatch, tmp_path, capsys):
    steps = _Steps(tmp_path / "now.lock")
    monkeypatch.setattr(now_script.subprocess, "run", steps)

    rc = now_script.main(["--db", str(tmp_path / "missing.db"), "--lock", str(tmp_path / "now.lock")])

    assert rc == 1
    assert "DB not found" in capsys.readouterr().err
    assert steps.calls == []
    assert not (tmp_path / "now.lock").exists()


def test_full_triage_then_render_under_the_lock(now_script, monkeypatch, paths):
    steps = _Steps(paths.lock)
    monkeypatch.setattr(now_script.subprocess, "run", steps)
    monkeypatch.setattr(now_script, "_venv_python", lambda: "fake-python")

    rc = _main(now_script, paths)

    assert rc == 0
    (triage, triage_kwargs), (render, render_kwargs) = steps.calls
    assert triage == [
        "fake-python",
        "scripts/triage_imap_inbox.py",
        "--db",
        str(paths.db),
        "--imap-prefix",
        "SPEXTURE",
        "--llm-fallback",
    ]
    assert "--offline" not in triage and "--no-generate" not in triage
    assert triage_kwargs["timeout"] == 600
    assert render == ["fake-python", "scripts/render_pending_actions.py", "--db", str(paths.db), "--no-rescore"]
    assert render_kwargs["timeout"] == 90
    assert steps.lock_held == [True, True]
    assert _lock_is_free(paths.lock)


def test_imap_prefix_is_passed_through(now_script, monkeypatch, paths):
    steps = _Steps(paths.lock)
    monkeypatch.setattr(now_script.subprocess, "run", steps)

    assert _main(now_script, paths, "--imap-prefix", "OTHERBOX") == 0

    triage = steps.calls[0][0]
    assert triage[triage.index("--imap-prefix") + 1] == "OTHERBOX"


def test_triage_failure_still_renders_and_is_the_exit_code(now_script, monkeypatch, paths, capsys):
    steps = _Steps(paths.lock, {"triage_imap_inbox.py": 2})
    monkeypatch.setattr(now_script.subprocess, "run", steps)

    rc = _main(now_script, paths)

    assert rc == 2
    assert steps.scripts == ["triage_imap_inbox.py", "render_pending_actions.py"]
    assert "triage_imap_inbox.py exited 2" in capsys.readouterr().err
    assert _lock_is_free(paths.lock)


def test_render_failure_is_the_exit_code_even_after_a_clean_triage(now_script, monkeypatch, paths, capsys):
    steps = _Steps(paths.lock, {"render_pending_actions.py": 5})
    monkeypatch.setattr(now_script.subprocess, "run", steps)

    rc = _main(now_script, paths)

    assert rc == 5
    err = capsys.readouterr().err
    assert "render_pending_actions.py exited 5" in err
    assert "triage_imap_inbox.py exited" not in err
    assert _lock_is_free(paths.lock)


def test_busy_lock_returns_the_busy_code_and_runs_nothing(now_script, monkeypatch, paths, capsys):
    steps = _Steps(paths.lock)
    monkeypatch.setattr(now_script.subprocess, "run", steps)
    holder = db_lock.try_acquire(paths.lock)
    assert holder is not None
    try:
        rc = _main(now_script, paths)
    finally:
        db_lock.release(holder)

    assert rc == db_lock.LOCK_BUSY_EXIT_CODE
    assert steps.calls == []
    assert "comms_fast tick still running" in capsys.readouterr().out


def test_lock_is_released_when_a_step_raises(now_script, monkeypatch, paths):
    def boom(cmd, **kwargs):
        raise RuntimeError("could not start")

    monkeypatch.setattr(now_script.subprocess, "run", boom)

    with pytest.raises(RuntimeError, match="could not start"):
        _main(now_script, paths)

    assert _lock_is_free(paths.lock)


def test_shares_the_fast_cycle_lock_file(now_script):
    assert now_script.DEFAULT_LOCK == db_lock.DEFAULT_LOCK_PATH
