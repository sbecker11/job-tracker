"""Tests for scripts/move_packages_without_full_llm_review.py.

The script moves résumé and cover-letter files. Every call here gets both the
source root and the destination under ``tmp_path``.
"""

from __future__ import annotations

import importlib.util
from pathlib import Path

import pytest

_SCRIPT_PATH = Path(__file__).resolve().parents[1] / "scripts" / "move_packages_without_full_llm_review.py"
_spec = importlib.util.spec_from_file_location("_cov_move_packages_without_full_llm_review", _SCRIPT_PATH)
mover = importlib.util.module_from_spec(_spec)
assert _spec.loader is not None
_spec.loader.exec_module(mover)

RESUME = "Shawn_Becker_Resume_Acme_Engineer.docx"
COVER = "Shawn_Becker_Cover_Letter_Acme_Engineer.docx"


@pytest.fixture(autouse=True)
def _defaults_under_tmp(tmp_path, monkeypatch):
    """Belt and braces: even a call that forgot a flag stays inside tmp_path."""
    monkeypatch.setattr(mover, "DEFAULT_OUTPUT_ROOT", tmp_path / "default-root")
    monkeypatch.setattr(mover, "DEFAULT_DEST", tmp_path / "default-dest")


@pytest.fixture
def root(tmp_path):
    r = tmp_path / "packages"
    r.mkdir()
    return r


@pytest.fixture
def dest(tmp_path):
    return tmp_path / "moved"


def _touch(path: Path, data: bytes = b"x") -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    return path


def _tree(base: Path) -> list[str]:
    return sorted(str(p.relative_to(base)) for p in base.rglob("*") if p.is_file())


def _build(root: Path) -> None:
    # No full review: résumé and cover letter move, everything else stays.
    unreviewed = root / "Acme" / "Engineer"
    _touch(unreviewed / RESUME, b"resume")
    _touch(unreviewed / COVER, b"cover")
    _touch(unreviewed / "JobDescription.docx")
    _touch(unreviewed / "no-LLM-review.docx")
    _touch(unreviewed / "signed-nda.pdf")
    (unreviewed / "resume-drafts").mkdir()  # a folder, not a file: left alone
    # Has a full review: nothing moves.
    reviewed = root / "Globex" / "Analyst"
    _touch(reviewed / "Shawn_Becker_Resume_Globex_Analyst.docx")
    _touch(reviewed / "full-LLM-review.docx")
    # No package files at all: not even counted.
    _touch(root / "Initech" / "Tester" / "JobDescription.docx")


@pytest.mark.parametrize(
    "name, expected",
    [
        (RESUME, True),
        (COVER, True),
        ("my-COVER-letter.pdf", True),
        ("JobDescription.docx", False),
        ("no-LLM-review.docx", False),
        ("full-LLM-review.docx", False),
        ("signed-nda.pdf", False),
    ],
)
def test_is_package_file(name, expected):
    assert mover._is_package_file(name) is expected


def test_dry_run_reports_and_moves_nothing(root, dest, capsys):
    _build(root)
    before = _tree(root)

    assert mover.main(["--output-root", str(root), "--dest", str(dest), "--dry-run"]) == 0

    out = capsys.readouterr().out
    assert f"[dry-run] would move: Acme/Engineer/{RESUME} -> {dest / 'Acme' / 'Engineer' / RESUME}" in out
    assert f"[dry-run] would move: Acme/Engineer/{COVER} -> {dest / 'Acme' / 'Engineer' / COVER}" in out
    assert "lead folders with package files: 2" in out
    assert "skipped (already has full-LLM-review.docx): 1" in out
    assert "files that would be moved: 2" in out
    assert f"destination: {dest}" in out
    assert _tree(root) == before
    assert not dest.exists()


def test_apply_moves_only_package_files_from_unreviewed_folders(root, dest, capsys):
    _build(root)

    assert mover.main(["--output-root", str(root), "--dest", str(dest)]) == 0

    out = capsys.readouterr().out
    assert f"moving: Acme/Engineer/{RESUME} -> {dest / 'Acme' / 'Engineer' / RESUME}" in out
    assert "files  moved: 2" in out
    assert "[dry-run]" not in out
    assert _tree(dest) == [f"Acme/Engineer/{COVER}", f"Acme/Engineer/{RESUME}"]
    assert (dest / "Acme" / "Engineer" / RESUME).read_bytes() == b"resume"
    assert _tree(root) == [
        "Acme/Engineer/JobDescription.docx",
        "Acme/Engineer/no-LLM-review.docx",
        "Acme/Engineer/signed-nda.pdf",
        "Globex/Analyst/Shawn_Becker_Resume_Globex_Analyst.docx",
        "Globex/Analyst/full-LLM-review.docx",
        "Initech/Tester/JobDescription.docx",
    ]


def test_second_run_has_nothing_left_to_move(root, dest, capsys):
    _build(root)
    mover.main(["--output-root", str(root), "--dest", str(dest)])
    capsys.readouterr()
    moved_before = _tree(dest)

    assert mover.main(["--output-root", str(root), "--dest", str(dest)]) == 0

    out = capsys.readouterr().out
    assert "moving:" not in out
    assert "lead folders with package files: 1" in out
    assert "skipped (already has full-LLM-review.docx): 1" in out
    assert "files  moved: 0" in out
    assert _tree(dest) == moved_before


def test_empty_root_reports_zero(root, dest, capsys):
    assert mover.main(["--output-root", str(root), "--dest", str(dest)]) == 0

    out = capsys.readouterr().out
    assert "lead folders with package files: 0" in out
    assert "files  moved: 0" in out
    assert not dest.exists()
