"""Tests for scripts/nest_flat_company_packages.py.

The script moves files inside résumé-package folders. Every call here gets a
root and a database under ``tmp_path``; nothing reads the script's defaults.
"""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

import pytest
from docx import Document

from job_tracker.pipeline.models import JobLead
from job_tracker.pipeline.store import connect, upsert_lead

_SCRIPT_PATH = Path(__file__).resolve().parents[1] / "scripts" / "nest_flat_company_packages.py"


def _load():
    saved_path = list(sys.path)
    try:
        spec = importlib.util.spec_from_file_location("_cov_nest_flat_company_packages", _SCRIPT_PATH)
        module = importlib.util.module_from_spec(spec)
        assert spec.loader is not None
        spec.loader.exec_module(module)
    finally:
        sys.path[:] = saved_path
    return module


nest = _load()

RESUME = "Shawn_Becker_Resume_{company}_{title}.docx"


@pytest.fixture(autouse=True)
def _defaults_under_tmp(tmp_path, monkeypatch):
    """Belt and braces: even a call that forgot a flag stays inside tmp_path."""
    monkeypatch.setattr(nest, "DEFAULT_OUTPUT_ROOT", tmp_path / "default-root")
    monkeypatch.setattr(nest, "DEFAULT_DB_PATH", tmp_path / "default-leads.db")


@pytest.fixture
def root(tmp_path):
    r = tmp_path / "packages"
    r.mkdir()
    return r


@pytest.fixture
def db_path(tmp_path):
    return tmp_path / "leads.db"


def _add_lead(db_path: Path, company: str, title: str) -> str:
    conn = connect(db_path)
    lead = JobLead(company=company, title=title, source_message_id=f"m-{company}-{title}", source_label="test")
    upsert_lead(conn, lead)
    conn.commit()
    conn.close()
    return lead.normalized_key


def _docx(path: Path, *paragraphs: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    doc = Document()
    for text in paragraphs:
        doc.add_paragraph(text)
    doc.save(str(path))
    return path


def _touch(path: Path, data: bytes = b"x") -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    return path


def _tree(root: Path) -> list[str]:
    return sorted(str(p.relative_to(root)) for p in root.rglob("*") if p.is_file())


def _run(root: Path, db_path: Path, *flags: str) -> int:
    return nest.main(["--root", str(root), "--db", str(db_path), *flags])


# --- _heading_title ---------------------------------------------------------


class TestHeadingTitle:
    def test_reads_title_before_the_last_at_sign(self, tmp_path):
        path = _docx(tmp_path / "JobDescription.docx", "", "Engineer @ Night @ Acme", "body")
        assert nest._heading_title(path) == "Engineer @ Night"

    def test_first_paragraph_without_at_sign_gives_none(self, tmp_path):
        path = _docx(tmp_path / "JobDescription.docx", "Just a heading", "Data Engineer @ Acme")
        assert nest._heading_title(path) is None

    def test_empty_title_part_gives_none(self, tmp_path):
        path = _docx(tmp_path / "JobDescription.docx", "  @ Acme")
        assert nest._heading_title(path) is None

    def test_document_with_only_blank_paragraphs_gives_none(self, tmp_path):
        path = _docx(tmp_path / "JobDescription.docx", "", "   ")
        assert nest._heading_title(path) is None

    def test_not_a_docx_gives_none(self, tmp_path):
        path = _touch(tmp_path / "ApplyURL.webloc")
        assert nest._heading_title(path) is None

    def test_unreadable_docx_gives_none(self, tmp_path):
        path = _touch(tmp_path / "JobDescription.docx", b"not a zip file")
        assert nest._heading_title(path) is None


def test_titles_from_flat_docs_keeps_each_title_once(tmp_path):
    _docx(tmp_path / "JobDescription.docx", "Data Engineer @ Acme")
    _docx(tmp_path / "no-LLM-review.docx", "Data Engineer @ Acme")
    _docx(tmp_path / "full-LLM-review.docx", "Platform Engineer @ Acme")
    assert nest._titles_from_flat_docs(tmp_path) == ["Data Engineer", "Platform Engineer"]


# --- _title_from_resume_filename -------------------------------------------


class TestTitleFromResumeFilename:
    def test_strips_company_prefix(self):
        name = RESUME.format(company="Acme", title="Data_Engineer")
        assert nest._title_from_resume_filename(name, company_safe="Acme") == "Data Engineer"

    def test_keeps_everything_when_company_prefix_absent(self):
        name = "Shawn_Becker_Cover_Letter_Senior_SWE.docx"
        assert nest._title_from_resume_filename(name, company_safe="Acme") == "Senior SWE"

    def test_camel_case_cover_letter_name_matches(self):
        name = "Shawn_Becker_coverLetter_Acme_Analyst.docx"
        assert nest._title_from_resume_filename(name, company_safe="Acme") == "Analyst"

    def test_other_file_gives_none(self):
        assert nest._title_from_resume_filename("JobDescription.docx", company_safe="Acme") is None

    def test_only_underscores_after_prefix_gives_none(self):
        assert nest._title_from_resume_filename("Shawn_Becker_Resume_Acme__.docx", company_safe="Acme") is None


# --- _db_titles_by_company_safe --------------------------------------------


def test_db_titles_grouped_by_safe_company_name(db_path):
    _add_lead(db_path, "Acme Corp", "Data Engineer")
    _add_lead(db_path, "Acme Corp", "Platform Engineer")
    _add_lead(db_path, "Globex", "Analyst")
    deleted = _add_lead(db_path, "Globex", "Gone Role")
    conn = connect(db_path)
    conn.execute("UPDATE job_leads SET deleted_at = '2026-01-01T00:00:00Z' WHERE normalized_key = ?", (deleted,))
    # A blank title and a repeat of an existing (company, title) under another key.
    conn.execute("INSERT INTO job_leads (normalized_key, company, title) VALUES ('k-blank', 'Initech', '  ')")
    conn.execute("INSERT INTO job_leads (normalized_key, company, title) VALUES ('k-repeat', 'Globex', 'Analyst')")
    conn.commit()
    conn.close()

    assert nest._db_titles_by_company_safe(db_path) == {
        "Acme_Corp": ["Data Engineer", "Platform Engineer"],
        "Globex": ["Analyst"],
    }


# --- _resolve_title ---------------------------------------------------------


class TestResolveTitle:
    def test_single_docx_heading_wins_over_db(self, tmp_path):
        _docx(tmp_path / "JobDescription.docx", "Data Engineer @ Acme")
        assert nest._resolve_title(tmp_path, db_titles=["Other Role"]) == ("Data Engineer", "docx_heading")

    def test_two_headings_resolved_by_the_one_in_the_db(self, tmp_path):
        _docx(tmp_path / "JobDescription.docx", "Data Engineer @ Acme")
        _docx(tmp_path / "no-LLM-review.docx", "Platform Engineer @ Acme")
        assert nest._resolve_title(tmp_path, db_titles=["Platform Engineer"]) == (
            "Platform Engineer",
            "docx_heading+db",
        )

    def test_two_headings_and_no_db_help_is_ambiguous(self, tmp_path):
        _docx(tmp_path / "JobDescription.docx", "Data Engineer @ Acme")
        _docx(tmp_path / "no-LLM-review.docx", "Platform Engineer @ Acme")
        title, reason = nest._resolve_title(tmp_path, db_titles=[])
        assert title is None
        assert reason.startswith("ambiguous_docx_headings=")
        assert "Data Engineer" in reason and "Platform Engineer" in reason

    def test_single_db_title(self, tmp_path):
        _touch(tmp_path / "notes.txt")
        assert nest._resolve_title(tmp_path, db_titles=["Analyst"]) == ("Analyst", "db_single_title")

    def test_resume_filename(self, tmp_path):
        company_dir = tmp_path / "Acme"
        _touch(company_dir / RESUME.format(company="Acme", title="Data_Engineer"))
        _touch(company_dir / "Shawn_Becker_Cover_Letter_Acme_Data_Engineer.docx")
        _touch(company_dir / ".DS_Store")
        (company_dir / "keep").mkdir()
        assert nest._resolve_title(company_dir, db_titles=[]) == ("Data Engineer", "resume_filename")

    def test_two_resume_titles_are_ambiguous(self, tmp_path):
        company_dir = tmp_path / "Acme"
        _touch(company_dir / RESUME.format(company="Acme", title="Data_Engineer"))
        _touch(company_dir / RESUME.format(company="Acme", title="Analyst"))
        title, reason = nest._resolve_title(company_dir, db_titles=[])
        assert title is None
        assert reason.startswith("ambiguous_resume_filenames=")

    def test_sole_existing_role_dir(self, tmp_path):
        company_dir = tmp_path / "Acme"
        _touch(company_dir / "notes.txt")
        (company_dir / "Data_Engineer").mkdir()
        (company_dir / "communications").mkdir()
        (company_dir / ".hidden").mkdir()
        assert nest._resolve_title(company_dir, db_titles=[]) == ("Data Engineer", "sole_existing_role_dir")

    def test_empty_company_folder(self, tmp_path):
        assert nest._resolve_title(tmp_path, db_titles=[]) == (None, "empty")

    def test_loose_files_without_any_hint_go_to_catchall(self, tmp_path):
        _touch(tmp_path / "notes.txt")
        assert nest._resolve_title(tmp_path, db_titles=[]) == ("_Unassigned", "unassigned_catchall")

    def test_multi_title_company_with_loose_files_goes_to_catchall(self, tmp_path):
        _touch(tmp_path / "notes.txt")
        assert nest._resolve_title(tmp_path, db_titles=["A", "B"]) == (
            "_Unassigned",
            "unassigned_catchall_multi_title",
        )

    def test_multi_title_company_with_nothing_loose_is_ambiguous(self, tmp_path):
        assert nest._resolve_title(tmp_path, db_titles=["A", "B"]) == (None, "ambiguous_db_titles=['A', 'B']")


# --- _plan_moves ------------------------------------------------------------


def test_plan_moves_covers_flat_files_and_company_communications(root):
    _touch(root / "Acme" / "notes.txt")
    _touch(root / "Acme" / "communications" / "thread.txt")
    _touch(root / "Acme" / "communications" / "2026" / "older.txt")
    # Left alone: template folder, hidden folder, a loose file at the root,
    # a company that is already nested, and one whose title is ambiguous.
    _touch(root / "Templates" / "Template.dotx")
    _touch(root / ".cache" / "junk.txt")
    _touch(root / "README.txt")
    _touch(root / "Globex" / "Analyst" / "JobDescription.docx")
    _touch(root / "Initech" / RESUME.format(company="Initech", title="Analyst"))
    _touch(root / "Initech" / RESUME.format(company="Initech", title="Engineer"))

    moves, migrated, skipped = nest._plan_moves(root, db_by_safe={"Acme": ["Data Engineer"]})

    role = root / "Acme" / "Data_Engineer"
    assert moves == [
        (root / "Acme" / "notes.txt", role / "notes.txt"),
        (root / "Acme" / "communications" / "2026" / "older.txt", role / "communications" / "2026" / "older.txt"),
        (root / "Acme" / "communications" / "thread.txt", role / "communications" / "thread.txt"),
    ]
    assert migrated == ["Acme -> Data_Engineer/  (1 file(s), 2 comm file(s); via db_single_title)"]
    assert len(skipped) == 1 and skipped[0].startswith("Initech: ambiguous_resume_filenames=")


def test_plan_moves_reuses_the_sole_role_folder_name_as_is(root):
    _touch(root / "Acme" / "notes.txt")
    (root / "Acme" / "Sr._Data-Engineer").mkdir()

    moves, migrated, skipped = nest._plan_moves(root, db_by_safe={})

    assert moves == [(root / "Acme" / "notes.txt", root / "Acme" / "Sr._Data-Engineer" / "notes.txt")]
    assert "via sole_existing_role_dir" in migrated[0]
    assert skipped == []


# --- _apply_moves -----------------------------------------------------------


class TestApplyMoves:
    def test_moves_file_and_creates_destination_folder(self, tmp_path):
        src = _touch(tmp_path / "Acme" / "notes.txt", b"hello")
        dest = tmp_path / "Acme" / "Role" / "notes.txt"
        assert nest._apply_moves([(src, dest)]) == (1, [])
        assert not src.exists()
        assert dest.read_bytes() == b"hello"

    def test_missing_source_is_skipped(self, tmp_path):
        assert nest._apply_moves([(tmp_path / "gone.txt", tmp_path / "Role" / "gone.txt")]) == (0, [])
        assert not (tmp_path / "Role").exists()

    def test_identical_copy_at_destination_removes_the_flat_one(self, tmp_path):
        src = _touch(tmp_path / "Acme" / "notes.txt", b"same")
        dest = _touch(tmp_path / "Acme" / "Role" / "notes.txt", b"same")
        done, notes = nest._apply_moves([(src, dest)])
        assert done == 1
        assert notes == ["removed duplicate flat copy: notes.txt under Acme"]
        assert not src.exists()
        assert dest.read_bytes() == b"same"

    def test_differing_copy_is_kept_under_a_marked_name(self, tmp_path):
        src = _touch(tmp_path / "Acme" / "notes.txt", b"flat version")
        dest = _touch(tmp_path / "Acme" / "Role" / "notes.txt", b"nested")
        done, notes = nest._apply_moves([(src, dest)])
        alt = dest.with_name("_from_company_flat__notes.txt")
        assert done == 1
        assert notes == ["kept differing flat copy as _from_company_flat__notes.txt"]
        assert alt.read_bytes() == b"flat version"
        assert dest.read_bytes() == b"nested"
        assert not src.exists()

    def test_second_collision_leaves_the_source_in_place(self, tmp_path):
        src = _touch(tmp_path / "Acme" / "notes.txt", b"flat version")
        dest = _touch(tmp_path / "Acme" / "Role" / "notes.txt", b"nested")
        alt = _touch(dest.with_name("_from_company_flat__notes.txt"), b"earlier")
        done, notes = nest._apply_moves([(src, dest)])
        assert done == 0
        assert notes == [f"collision left: {src}"]
        assert src.read_bytes() == b"flat version"
        assert alt.read_bytes() == b"earlier"

    def test_emptied_company_communications_folder_is_removed(self, tmp_path):
        comms = tmp_path / "Acme" / "communications"
        src = _touch(comms / "thread.txt")
        other_comms = tmp_path / "Globex" / "communications"
        moved = _touch(other_comms / "a.txt")
        _touch(other_comms / "stays.txt")
        done, _ = nest._apply_moves(
            [
                (src, tmp_path / "Acme" / "Role" / "communications" / "thread.txt"),
                (moved, tmp_path / "Globex" / "Role" / "communications" / "a.txt"),
            ]
        )
        assert done == 2
        assert not comms.exists()
        assert (tmp_path / "Acme" / "Role" / "communications" / "thread.txt").is_file()
        # Not empty, so it stays.
        assert sorted(p.name for p in other_comms.iterdir()) == ["stays.txt"]


# --- main -------------------------------------------------------------------


def test_main_reports_a_missing_root(tmp_path, db_path, capsys):
    missing = tmp_path / "nope"
    assert _run(missing, db_path, "--yes") == 1
    assert capsys.readouterr().out.strip() == f"No such directory: {missing}"
    assert not db_path.exists()


def test_main_dry_run_plans_and_moves_nothing(root, db_path, capsys):
    _add_lead(db_path, "Acme", "Data Engineer")
    _touch(root / "Acme" / "notes.txt")
    _touch(root / "Acme" / "communications" / "thread.txt")
    _touch(root / "Initech" / RESUME.format(company="Initech", title="Analyst"))
    _touch(root / "Initech" / RESUME.format(company="Initech", title="Engineer"))
    before = _tree(root)

    assert _run(root, db_path, "--dry-run") == 0

    out = capsys.readouterr().out
    assert "Companies to nest: 1" in out
    assert "File moves planned: 2" in out
    assert "Skipped: 1" in out
    assert "Acme -> Data_Engineer/  (1 file(s), 1 comm file(s); via db_single_title)" in out
    assert "Skipped (1):" in out
    assert "Initech: ambiguous_resume_filenames=" in out
    assert "Dry run — would move 2 path(s) across 1 company folder(s)." in out
    assert _tree(root) == before


def test_main_with_nothing_to_move(root, db_path, capsys):
    _touch(root / "Acme" / "Data_Engineer" / "JobDescription.docx")
    before = _tree(root)

    assert _run(root, db_path) == 0

    out = capsys.readouterr().out
    assert "Companies to nest: 0" in out
    assert out.rstrip().endswith("Nothing to move.")
    assert _tree(root) == before


def test_main_applies_with_yes_flag(root, db_path, capsys):
    _add_lead(db_path, "Acme", "Data Engineer")
    _docx(root / "Globex" / "JobDescription.docx", "Senior Analyst @ Globex")
    _touch(root / "Globex" / "ApplyURL.webloc")
    _touch(root / "Acme" / "notes.txt", b"flat")
    _touch(root / "Acme" / "Data_Engineer" / "notes.txt", b"nested")
    _touch(root / "Acme" / "communications" / "thread.txt")

    assert _run(root, db_path, "--yes") == 0

    out = capsys.readouterr().out
    assert "Companies to nest: 2" in out
    assert "Moved/resolved 4 path(s)." in out
    assert "1 note(s):" in out
    assert "kept differing flat copy as _from_company_flat__notes.txt" in out
    assert _tree(root) == [
        "Acme/Data_Engineer/_from_company_flat__notes.txt",
        "Acme/Data_Engineer/communications/thread.txt",
        "Acme/Data_Engineer/notes.txt",
        "Globex/Senior_Analyst/ApplyURL.webloc",
        "Globex/Senior_Analyst/JobDescription.docx",
    ]
    assert not (root / "Acme" / "communications").exists()


@pytest.mark.parametrize("answer, applied", [("n", False), ("", False), ("YES", True), ("y", True)])
def test_main_asks_before_applying(root, db_path, capsys, monkeypatch, answer, applied):
    _add_lead(db_path, "Acme", "Data Engineer")
    _touch(root / "Acme" / "notes.txt")
    prompts: list[str] = []

    def fake_input(prompt: str) -> str:
        prompts.append(prompt)
        return answer

    monkeypatch.setattr("builtins.input", fake_input)

    assert _run(root, db_path) == 0

    out = capsys.readouterr().out
    assert prompts == ["\nApply 1 move(s) across 1 company folder(s)? [y/N] "]
    if applied:
        assert "Moved/resolved 1 path(s)." in out
        assert _tree(root) == ["Acme/Data_Engineer/notes.txt"]
    else:
        assert "Not applied." in out
        assert _tree(root) == ["Acme/notes.txt"]


def test_main_truncates_long_lists(root, db_path, capsys):
    """41 companies to nest (each a duplicate, so 41 notes) and 61 skipped."""
    for i in range(41):
        company = f"Co{i:02d}"
        name = RESUME.format(company=company, title="Data_Engineer")
        _touch(root / company / name, b"same")
        _touch(root / company / "Data_Engineer" / name, b"same")
    for i in range(61):
        company = f"Amb{i:02d}"
        _touch(root / company / RESUME.format(company=company, title="Analyst"))
        _touch(root / company / RESUME.format(company=company, title="Engineer"))

    assert _run(root, db_path, "--yes") == 0

    out = capsys.readouterr().out
    assert "Companies to nest: 41" in out
    assert "  ... +1 more companies" in out
    assert "Skipped (61):" in out
    assert "  ... +1 more\n" in out
    assert "Moved/resolved 41 path(s)." in out
    assert "41 note(s):" in out
    assert out.count("removed duplicate flat copy") == 40
    # Every flat duplicate is gone; the nested copy is what remains.
    for i in range(41):
        company = f"Co{i:02d}"
        assert [p.name for p in (root / company).iterdir()] == ["Data_Engineer"]
    # Skipped companies are untouched.
    assert len(list((root / "Amb00").iterdir())) == 2
