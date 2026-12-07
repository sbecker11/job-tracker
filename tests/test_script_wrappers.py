"""The thin files in scripts/ that only hand over to a `main` inside the package.

Most of scripts/ is `python scripts/<name>.py` spelled as a file: put src/ on
the import path, import one `main`, run it. Each of those must hand over to the
`main` it names and must do nothing else when it is merely imported (running
`main` on import would start a real triage or report from a test or a tool).
"""

from __future__ import annotations

import importlib
import importlib.util
import re
import sys
from pathlib import Path

import pytest

_REPO_ROOT = Path(__file__).resolve().parents[1]
_SCRIPTS = _REPO_ROOT / "scripts"
_HANDOVER = re.compile(r"^from (job_tracker(?:\.\w+)+) import main\b(?! as)", re.MULTILINE)


def _wrappers() -> list[tuple[str, str]]:
    found = []
    for path in sorted(_SCRIPTS.glob("*.py")):
        match = _HANDOVER.search(path.read_text(encoding="utf-8"))
        if match:
            found.append((path.name, match.group(1)))
    return found


WRAPPERS = _wrappers()


def _load(script: str):
    path = _SCRIPTS / script
    spec = importlib.util.spec_from_file_location(f"_script_wrapper_{path.stem}", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_the_wrapper_list_is_not_empty_by_accident():
    names = {script for script, _ in WRAPPERS}
    assert {"add_job.py", "list_leads.py", "resolve_jd.py", "triage_imap_inbox.py"} <= names
    assert len(WRAPPERS) >= 30


@pytest.mark.parametrize(("script", "target"), WRAPPERS, ids=[script for script, _ in WRAPPERS])
def test_wrapper_hands_over_to_the_package_main(script, target, monkeypatch):
    called = []
    owner = importlib.import_module(target)
    monkeypatch.setattr(owner, "main", lambda *args, **kwargs: called.append((args, kwargs)) or 0)

    module = _load(script)

    assert module.main is owner.main, f"{script} must run {target}.main"
    assert called == [], f"importing {script} must not run main()"
    assert str(_REPO_ROOT / "src") in sys.path


@pytest.mark.parametrize(("script", "target"), WRAPPERS, ids=[script for script, _ in WRAPPERS])
def test_wrapper_puts_src_on_the_import_path_when_it_is_missing(script, target, monkeypatch):
    src = str(_REPO_ROOT / "src")
    importlib.import_module(target)  # already imported, as it is once src has been found
    monkeypatch.setattr(sys, "path", [entry for entry in sys.path if entry != src])

    _load(script)

    assert src in sys.path


# Scripts a person starts with whatever `python3` is first on PATH. That one
# does not have the project's dependencies, so they restart under .venv.
REEXEC_SCRIPTS = sorted(
    path.name for path in _SCRIPTS.glob("*.py") if "os.execv(" in path.read_text(encoding="utf-8")
)


class _Reexec(Exception):
    pass


@pytest.mark.parametrize("script", REEXEC_SCRIPTS)
def test_script_started_outside_the_venv_restarts_inside_it(script, monkeypatch, tmp_path):
    import os
    import runpy

    venv_python = _REPO_ROOT / ".venv" / "bin" / "python"
    real_is_file = Path.is_file
    monkeypatch.setattr(Path, "is_file", lambda self: self == venv_python or real_is_file(self))
    monkeypatch.setattr(sys, "executable", str(tmp_path / "some-other-python"))
    monkeypatch.setattr(sys, "argv", [str(_SCRIPTS / script), "--flag", "value"])
    calls = []

    def fake_execv(path, argv):
        calls.append((path, argv))
        raise _Reexec  # the real call never returns

    monkeypatch.setattr(os, "execv", fake_execv)

    with pytest.raises(_Reexec):
        runpy.run_path(str(_SCRIPTS / script), run_name="__main__")

    assert calls == [(str(venv_python), [str(venv_python), str(_SCRIPTS / script), "--flag", "value"])]


def test_reexec_list_names_the_scripts_people_start_by_hand():
    assert "paste_linkedin_lead.py" in REEXEC_SCRIPTS
    assert "import_linkedin_export.py" in REEXEC_SCRIPTS
