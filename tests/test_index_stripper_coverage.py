"""index_stripper command line: input checks, dry run, and writing the stripped file."""

from __future__ import annotations

from pathlib import Path

from docx import Document

from job_tracker.scripts.index_stripper import main

_LINE = "[1.2] Acme — [skill:Java] and [skill:Spring Boot]"


def _docx(path: Path, *lines: str) -> Path:
    doc = Document()
    for line in lines or (_LINE,):
        doc.add_paragraph(line)
    doc.save(path)
    return path


def _text(path: Path) -> list[str]:
    return [p.text for p in Document(path).paragraphs]


def test_missing_input_exits_one(tmp_path: Path, capsys):
    missing = tmp_path / "nope.docx"

    assert main([str(missing)]) == 1

    assert capsys.readouterr().err.strip() == f"not found: {missing}"


def test_input_that_is_not_a_docx_exits_one(tmp_path: Path, capsys):
    other = tmp_path / "notes.txt"
    other.write_text(_LINE, encoding="utf-8")

    assert main([str(other)]) == 1

    assert capsys.readouterr().err.strip() == f"expected a .docx: {other}"
    assert other.read_text(encoding="utf-8") == _LINE


def test_dry_run_counts_both_kinds_and_leaves_the_file_alone(tmp_path: Path, capsys):
    src = _docx(tmp_path / "in.docx", _LINE, "[2] Globex — [skill:Python]")

    assert main([str(src), "--dry-run"]) == 0

    assert capsys.readouterr().out.strip() == f"3 [skill:…] tag(s), 2 index tag(s) in {src}"
    assert _text(src)[0] == _LINE


def test_dry_run_with_one_flag_counts_only_that_kind(tmp_path: Path, capsys):
    src = _docx(tmp_path / "in.docx")

    assert main([str(src), "--dry-run", "--no-index-tags"]) == 0
    assert capsys.readouterr().out.strip() == f"1 index tag(s) in {src}"

    assert main([str(src), "--dry-run", "--no-skill-tags"]) == 0
    assert capsys.readouterr().out.strip() == f"2 [skill:…] tag(s) in {src}"


def test_output_flag_writes_a_stripped_copy_and_keeps_the_input(tmp_path: Path, capsys):
    src = _docx(tmp_path / "in.docx")
    dest = tmp_path / "clean.docx"

    assert main([str(src), "-o", str(dest)]) == 0

    assert capsys.readouterr().out.strip() == f"stripped 2 [skill:…] tag(s), 1 index tag(s) → {dest}"
    assert _text(dest) == ["Acme — Java and Spring Boot"]
    assert _text(src) == [_LINE]


def test_without_output_the_input_is_rewritten_in_place(tmp_path: Path, capsys):
    src = _docx(tmp_path / "in.docx")

    assert main([str(src), "--no-skill-tags"]) == 0

    assert capsys.readouterr().out.strip() == f"stripped 2 [skill:…] tag(s) → {src}"
    assert _text(src) == ["[1.2] Acme — Java and Spring Boot"]
