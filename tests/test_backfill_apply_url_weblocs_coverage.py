"""Tests for scripts/backfill_apply_url_weblocs.py.

The script writes ``ApplyURL.webloc`` files into package folders. Every call
here gets a database and an output root under ``tmp_path``.
"""

from __future__ import annotations

import importlib.util
import plistlib
import sys
from pathlib import Path

import pytest

from job_tracker.pipeline.models import JobLead
from job_tracker.pipeline.store import connect, upsert_lead

_SCRIPT_PATH = Path(__file__).resolve().parents[1] / "scripts" / "backfill_apply_url_weblocs.py"


def _load():
    saved_path = list(sys.path)
    try:
        spec = importlib.util.spec_from_file_location("_cov_backfill_apply_url_weblocs", _SCRIPT_PATH)
        module = importlib.util.module_from_spec(spec)
        assert spec.loader is not None
        spec.loader.exec_module(module)
    finally:
        sys.path[:] = saved_path
    return module


weblocs = _load()


@pytest.fixture(autouse=True)
def _defaults_under_tmp(tmp_path, monkeypatch):
    """Belt and braces: even a call that forgot a flag stays inside tmp_path."""
    monkeypatch.setattr(weblocs, "DEFAULT_OUTPUT_ROOT", tmp_path / "default-root")
    monkeypatch.setattr(weblocs, "DEFAULT_DB_PATH", tmp_path / "default-leads.db")


@pytest.fixture
def root(tmp_path):
    r = tmp_path / "packages"
    r.mkdir()
    return r


@pytest.fixture
def db_path(tmp_path):
    return tmp_path / "leads.db"


def _add_lead(db_path: Path, company: str, title: str, apply_url: str) -> None:
    conn = connect(db_path)
    upsert_lead(
        conn,
        JobLead(
            company=company,
            title=title,
            source_message_id=f"m-{company}-{title}",
            source_label="test",
            apply_url=apply_url,
        ),
    )
    conn.commit()
    conn.close()


def _package(root: Path, company: str, title: str, *, webloc: bytes | None = None) -> Path:
    folder = root / company / title
    folder.mkdir(parents=True)
    (folder / "JobDescription.docx").write_bytes(b"jd")
    if webloc is not None:
        (folder / "ApplyURL.webloc").write_bytes(webloc)
    return folder


def _seed(db_path: Path, root: Path) -> dict[str, Path]:
    """Four leads: needs a shortcut (two roles at one company), already has
    one, has no package folder, and has no apply URL at all."""
    _add_lead(db_path, "Acme Corp", "Data Engineer", "https://jobs.example.com/acme/1?a=1&b=2")
    _add_lead(db_path, "Acme Corp", "Analyst", "https://jobs.example.com/acme/2")
    _add_lead(db_path, "Globex", "Analyst", "https://jobs.example.com/globex/9")
    _add_lead(db_path, "Initech", "Tester", "https://jobs.example.com/initech/3")
    _add_lead(db_path, "Umbrella", "Chemist", "")
    return {
        "acme_de": _package(root, "Acme_Corp", "Data_Engineer"),
        "acme_an": _package(root, "Acme_Corp", "Analyst"),
        "globex": _package(root, "Globex", "Analyst", webloc=b"existing"),
        "umbrella": _package(root, "Umbrella", "Chemist"),
    }


def _run(db_path: Path, root: Path, *flags: str) -> int:
    return weblocs.main(["--db", str(db_path), "--output-root", str(root), *flags])


def test_lead_folder_is_always_company_then_title(tmp_path):
    for multi_lead in (True, False):
        assert weblocs._lead_folder(
            tmp_path, company="Acme Corp", title="Sr. Data Engineer (Remote)", multi_lead=multi_lead
        ) == tmp_path / "Acme_Corp" / "Sr._Data_Engineer_Remote"


def test_dry_run_reports_and_writes_nothing(db_path, root, capsys):
    folders = _seed(db_path, root)

    assert _run(db_path, root, "--dry-run") == 0

    out = capsys.readouterr().out
    assert "[dry-run] would write ApplyURL.webloc: Acme Corp / Data Engineer" in out
    assert "[dry-run] would write ApplyURL.webloc: Acme Corp / Analyst" in out
    assert "total leads with a non-empty apply_url: 4" in out
    assert "already had ApplyURL.webloc: 1" in out
    assert "ApplyURL.webloc would be written: 2" in out
    assert "skipped, no JobDescription.docx on disk yet: 1" in out
    assert not (folders["acme_de"] / "ApplyURL.webloc").exists()
    assert not (folders["acme_an"] / "ApplyURL.webloc").exists()
    assert not (root / "Initech").exists()


def test_apply_writes_shortcuts_only_where_missing(db_path, root, capsys):
    folders = _seed(db_path, root)

    assert _run(db_path, root) == 0

    out = capsys.readouterr().out
    assert "writing ApplyURL.webloc: Acme Corp / Data Engineer" in out
    assert "[dry-run]" not in out
    assert "ApplyURL.webloc written: 2" in out
    with (folders["acme_de"] / "ApplyURL.webloc").open("rb") as fh:
        assert plistlib.load(fh) == {"URL": "https://jobs.example.com/acme/1?a=1&b=2"}
    with (folders["acme_an"] / "ApplyURL.webloc").open("rb") as fh:
        assert plistlib.load(fh) == {"URL": "https://jobs.example.com/acme/2"}
    # Untouched: the one that already existed, the lead without a URL, and
    # the lead without a package folder (no folder is created for it).
    assert (folders["globex"] / "ApplyURL.webloc").read_bytes() == b"existing"
    assert not (folders["umbrella"] / "ApplyURL.webloc").exists()
    assert not (root / "Initech").exists()


def test_second_run_finds_everything_already_present(db_path, root, capsys):
    _seed(db_path, root)
    _run(db_path, root)
    capsys.readouterr()

    assert _run(db_path, root) == 0

    out = capsys.readouterr().out
    assert "writing ApplyURL.webloc" not in out
    assert "already had ApplyURL.webloc: 3" in out
    assert "ApplyURL.webloc written: 0" in out


def test_empty_database_has_nothing_to_do(db_path, root, capsys):
    assert _run(db_path, root) == 0

    out = capsys.readouterr().out
    assert "total leads with a non-empty apply_url: 0" in out
    assert "ApplyURL.webloc written: 0" in out
    assert list(root.iterdir()) == []
