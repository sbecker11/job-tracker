"""reveal_package without an injected opener: Finder is reached through
`subprocess.Popen`, which is faked here so nothing opens on the desktop."""

from __future__ import annotations

from pathlib import Path

import pytest

from job_tracker.pipeline import reveal_package as rp


@pytest.fixture()
def popen_calls(monkeypatch) -> list[list[str]]:
    calls: list[list[str]] = []

    def fake_popen(args, **_kwargs):
        calls.append(list(args))

    monkeypatch.setattr(rp.subprocess, "Popen", fake_popen)
    return calls


def test_missing_folder_under_the_root_is_refused(tmp_path: Path, popen_calls):
    with pytest.raises(ValueError, match="package folder not found"):
        rp.reveal_package(tmp_path / "Acme" / "Engineer", root=tmp_path)
    assert popen_calls == []


def test_folder_without_documents_is_opened_with_open(tmp_path: Path, popen_calls):
    folder = tmp_path / "Acme" / "Engineer"
    folder.mkdir(parents=True)

    result = rp.reveal_package(folder, root=tmp_path)

    assert result == {"ok": True, "folder": str(folder.resolve()), "files": []}
    assert popen_calls == [["open", str(folder.resolve())]]


def test_documents_are_selected_through_the_finder_script(tmp_path: Path, popen_calls):
    folder = tmp_path / "Acme" / "Engineer"
    folder.mkdir(parents=True)
    (folder / "Resume.docx").write_bytes(b"r")
    (folder / "Cover_Letter.docx").write_bytes(b"c")

    result = rp.reveal_package(folder, root=tmp_path)

    assert result["files"] == ["Resume.docx", "Cover_Letter.docx"]
    assert len(popen_calls) == 1
    command = popen_calls[0]
    assert command[:2] == ["osascript", "-e"]
    assert "reveal fileList" in command[2]
    assert command[3:] == [str(folder.resolve() / "Resume.docx"), str(folder.resolve() / "Cover_Letter.docx")]


def test_single_document_is_selected_not_opened(tmp_path: Path, popen_calls):
    folder = tmp_path / "Acme" / "Engineer"
    folder.mkdir(parents=True)
    (folder / "Resume.docx").write_bytes(b"r")

    rp.reveal_package(folder, root=tmp_path)

    assert popen_calls[0][0] == "osascript"
    assert popen_calls[0][3:] == [str(folder.resolve() / "Resume.docx")]
