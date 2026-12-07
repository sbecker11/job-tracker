"""Tests for scripts/rename_role_subfolders.py.

The script renames folders. Every call here gets a root under ``tmp_path``.
"""

from __future__ import annotations

import importlib.util
from pathlib import Path

import pytest

_SCRIPT_PATH = Path(__file__).resolve().parents[1] / "scripts" / "rename_role_subfolders.py"
_spec = importlib.util.spec_from_file_location("_cov_rename_role_subfolders", _SCRIPT_PATH)
rename = importlib.util.module_from_spec(_spec)
assert _spec.loader is not None
_spec.loader.exec_module(rename)


@pytest.fixture(autouse=True)
def _default_under_tmp(tmp_path, monkeypatch):
    """Belt and braces: even a call that forgot --root stays inside tmp_path."""
    monkeypatch.setattr(rename, "DEFAULT_ROOT", tmp_path / "default-root")


@pytest.fixture
def root(tmp_path):
    r = tmp_path / "packages"
    r.mkdir()
    return r


def _dirs(root: Path) -> list[str]:
    return sorted(str(p.relative_to(root)) for p in root.rglob("*") if p.is_dir())


def _build(root: Path) -> None:
    (root / "Acme" / "Acme_Data_Engineer").mkdir(parents=True)
    (root / "Acme" / "Acme_Data_Engineer" / "JobDescription.docx").write_bytes(b"jd")
    (root / "Acme" / "Acme_Analyst").mkdir()
    (root / "Acme" / "communications").mkdir()
    (root / "Acme" / "Acme_").mkdir()
    (root / "Acme" / "notes.txt").write_text("loose file")
    (root / "Globex").mkdir()  # no subfolders at all
    (root / "README.txt").write_text("loose file at the root")


def test_find_renames_strips_company_prefix_and_reports_the_rest(root):
    _build(root)

    renames, skipped = rename.find_renames(root)

    assert renames == [
        (root / "Acme" / "Acme_Analyst", root / "Acme" / "Analyst"),
        (root / "Acme" / "Acme_Data_Engineer", root / "Acme" / "Data_Engineer"),
    ]
    assert skipped == [root / "Acme" / "Acme_", root / "Acme" / "communications"]


def test_main_reports_a_missing_root(tmp_path, capsys):
    missing = tmp_path / "nope"
    assert rename.main(["--root", str(missing), "--yes"]) == 1
    assert capsys.readouterr().out.strip() == f"No such directory: {missing}"


def test_main_dry_run_renames_nothing(root, capsys):
    _build(root)
    (root / "Acme" / "Analyst").mkdir()  # collision for Acme_Analyst
    before = _dirs(root)

    assert rename.main(["--root", str(root), "--dry-run"]) == 0

    out = capsys.readouterr().out
    assert "2 subfolder(s) to rename, 3 left as-is." in out
    assert "COLLISIONS (target already exists" in out
    assert "  Acme/Acme_Analyst  ->  Acme/Analyst  [target exists]" in out
    assert "  Acme/Acme_Data_Engineer  ->  Acme/Data_Engineer\n" in out
    assert "Skipped (no company-name prefix found, left untouched):" in out
    assert "  Acme/communications" in out
    assert "Dry run — 1 rename(s) would be made, 1 collision(s) skipped." in out
    assert _dirs(root) == before


def test_main_with_nothing_to_rename(root, capsys):
    (root / "Acme" / "Data_Engineer").mkdir(parents=True)
    before = _dirs(root)

    assert rename.main(["--root", str(root)]) == 0

    out = capsys.readouterr().out
    assert "0 subfolder(s) to rename, 1 left as-is." in out
    assert out.rstrip().endswith("Nothing to rename.")
    assert _dirs(root) == before


def test_main_applies_with_yes_and_leaves_collisions(root, capsys):
    _build(root)
    (root / "Acme" / "Analyst").mkdir()

    assert rename.main(["--root", str(root), "--yes"]) == 0

    out = capsys.readouterr().out
    assert "Renamed 1 subfolder(s)." in out
    assert "1 collision(s) left untouched — resolve those by hand." in out
    assert _dirs(root) == [
        "Acme",
        "Acme/Acme_",
        "Acme/Acme_Analyst",
        "Acme/Analyst",
        "Acme/Data_Engineer",
        "Acme/communications",
        "Globex",
    ]
    # The folder's contents travel with it.
    assert (root / "Acme" / "Data_Engineer" / "JobDescription.docx").read_bytes() == b"jd"


@pytest.mark.parametrize("answer, renamed", [("n", False), ("", False), ("y", True), (" Yes ", True)])
def test_main_asks_before_renaming(root, capsys, monkeypatch, answer, renamed):
    (root / "Acme" / "Acme_Data_Engineer").mkdir(parents=True)
    prompts: list[str] = []

    def fake_input(prompt: str) -> str:
        prompts.append(prompt)
        return answer

    monkeypatch.setattr("builtins.input", fake_input)

    assert rename.main(["--root", str(root)]) == 0

    out = capsys.readouterr().out
    assert prompts == ["\nRename 1 subfolder(s)? [y/N] "]
    if renamed:
        assert "Renamed 1 subfolder(s)." in out
        assert "collision" not in out
        assert _dirs(root) == ["Acme", "Acme/Data_Engineer"]
    else:
        assert "Not renamed." in out
        assert _dirs(root) == ["Acme", "Acme/Acme_Data_Engineer"]
