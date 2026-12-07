"""Tests for scripts/backfill_apply_urls.py.

The script looks postings up on public job boards and rewrites ``apply_url``
plus ``JobDescription.docx``. Here the lookup is a fake, and every call gets a
database and an output root under ``tmp_path``.
"""

from __future__ import annotations

import importlib.util
import plistlib
import sys
from pathlib import Path

import pytest
from docx import Document

from job_tracker.pipeline.models import JobLead
from job_tracker.pipeline.store import connect, upsert_lead

_SCRIPT_PATH = Path(__file__).resolve().parents[1] / "scripts" / "backfill_apply_urls.py"


def _load():
    saved_path = list(sys.path)
    try:
        spec = importlib.util.spec_from_file_location("_cov_backfill_apply_urls", _SCRIPT_PATH)
        module = importlib.util.module_from_spec(spec)
        assert spec.loader is not None
        spec.loader.exec_module(module)
    finally:
        sys.path[:] = saved_path
    return module


urls = _load()

LINKEDIN_A = "https://www.linkedin.com/comm/jobs/view/111?trackingId=abc"
LINKEDIN_B = "https://www.linkedin.com/comm/jobs/view/222?trackingId=def"
LINKEDIN_C = "https://linkedin.com/jobs/view/333"
BOARD_A = "https://boards.example.com/acme/jobs/111"
BOARD_B = "https://boards.example.com/acme/jobs/222"
CAREERS = "https://careers.example.com/initech/7"


class FakeResolver:
    """Stands in for `run.resolve_jd_text` (which would call job-board APIs)."""

    def __init__(self, answers: dict[tuple[str, str], str]):
        self.answers = answers
        self.calls: list[tuple[str, str]] = []
        self.caches: list[dict] = []

    def __call__(self, company, title, *, verbose=False, postings_cache=None):
        self.calls.append((company, title))
        self.caches.append(postings_cache)
        url = self.answers.get((company, title), "")
        return ("resolved jd" if url else "", bool(url), url)


@pytest.fixture(autouse=True)
def _defaults_under_tmp(tmp_path, monkeypatch):
    """Belt and braces: no real paths, and no real lookup unless a test sets a fake."""
    monkeypatch.setattr(urls, "DEFAULT_OUTPUT_ROOT", tmp_path / "default-root")
    monkeypatch.setattr(urls, "DEFAULT_DB_PATH", tmp_path / "default-leads.db")

    def _refuse(*args, **kwargs):
        raise AssertionError("resolve_jd_text must be faked in this test")

    monkeypatch.setattr(urls, "resolve_jd_text", _refuse)


@pytest.fixture
def root(tmp_path):
    r = tmp_path / "packages"
    r.mkdir()
    return r


@pytest.fixture
def db_path(tmp_path):
    return tmp_path / "leads.db"


def _add_lead(db_path: Path, company: str, title: str, apply_url: str, jd_text: str = "") -> str:
    conn = connect(db_path)
    lead = JobLead(
        company=company,
        title=title,
        source_message_id=f"m-{company}-{title}",
        source_label="test",
        apply_url=apply_url,
        jd_text=jd_text,
    )
    upsert_lead(conn, lead)
    conn.commit()
    conn.close()
    return lead.normalized_key


def _apply_urls(db_path: Path) -> dict[str, str]:
    conn = connect(db_path)
    try:
        return {r["normalized_key"]: r["apply_url"] for r in conn.execute("SELECT normalized_key, apply_url FROM job_leads")}
    finally:
        conn.close()


def _seed(db_path: Path, root: Path) -> dict[str, str]:
    keys = {
        # Re-resolves, and already has a JobDescription.docx on disk.
        "with_doc": _add_lead(db_path, "Acme", "Data Engineer", LINKEDIN_A, "First paragraph.\n\nSecond paragraph."),
        # Re-resolves, no package folder yet.
        "no_doc": _add_lead(db_path, "Acme", "Analyst", LINKEDIN_B),
        # The lookup finds nothing.
        "unresolved": _add_lead(db_path, "Globex", "Chemist", LINKEDIN_C),
        # Not a LinkedIn link: never looked at.
        "other": _add_lead(db_path, "Initech", "Tester", CAREERS),
    }
    folder = root / "Acme" / "Data_Engineer"
    folder.mkdir(parents=True)
    (folder / "JobDescription.docx").write_bytes(b"stale")
    return keys


def _resolver() -> FakeResolver:
    return FakeResolver({("Acme", "Data Engineer"): BOARD_A, ("Acme", "Analyst"): BOARD_B})


def _run(db_path: Path, root: Path, *flags: str) -> int:
    return urls.main(["--db", str(db_path), "--output-root", str(root), *flags])


def test_lead_folder_is_always_company_then_title(tmp_path):
    for multi_lead in (True, False):
        assert urls._lead_folder(
            tmp_path, company="Acme Corp", title="Data Engineer", multi_lead=multi_lead
        ) == tmp_path / "Acme_Corp" / "Data_Engineer"


def test_dry_run_reports_and_changes_nothing(db_path, root, capsys, monkeypatch):
    keys = _seed(db_path, root)
    resolver = _resolver()
    monkeypatch.setattr(urls, "resolve_jd_text", resolver)
    before = _apply_urls(db_path)

    assert _run(db_path, root, "--dry-run") == 0

    captured = capsys.readouterr()
    assert "Leads with a linkedin.com apply_url: 3" in captured.out
    assert "Would fix: 2" in captured.out
    assert f"    old: {LINKEDIN_A}" in captured.out
    assert f"    new: {BOARD_A}" in captured.out
    assert "Could not re-resolve (left as-is, needs a human look): 1" in captured.out
    assert "'Globex'" in captured.out and "'Chemist'" in captured.out
    assert "[1/3] resolving" in captured.err
    assert sorted(resolver.calls) == [("Acme", "Analyst"), ("Acme", "Data Engineer"), ("Globex", "Chemist")]
    assert _apply_urls(db_path) == before
    assert before[keys["with_doc"]] == LINKEDIN_A
    assert (root / "Acme" / "Data_Engineer" / "JobDescription.docx").read_bytes() == b"stale"
    assert not (root / "Acme" / "Analyst").exists()


def test_apply_updates_database_and_rerenders_existing_job_description(db_path, root, capsys, monkeypatch):
    keys = _seed(db_path, root)
    resolver = _resolver()
    monkeypatch.setattr(urls, "resolve_jd_text", resolver)

    assert _run(db_path, root) == 0

    out = capsys.readouterr().out
    assert "Fixed: 2" in out
    assert "Would fix" not in out
    assert _apply_urls(db_path) == {
        keys["with_doc"]: BOARD_A,
        keys["no_doc"]: BOARD_B,
        keys["unresolved"]: LINKEDIN_C,
        keys["other"]: CAREERS,
    }
    # One shared cache is handed to every lookup, so a board is fetched once.
    assert all(cache is resolver.caches[0] for cache in resolver.caches)

    folder = root / "Acme" / "Data_Engineer"
    paragraphs = [p.text for p in Document(str(folder / "JobDescription.docx")).paragraphs]
    assert paragraphs == [
        "Data Engineer @ Acme",
        f"Apply URL: {BOARD_A}",
        "First paragraph.",
        "Second paragraph.",
    ]
    with (folder / "ApplyURL.webloc").open("rb") as fh:
        assert plistlib.load(fh) == {"URL": BOARD_A}
    # A lead without a JobDescription.docx does not get a folder made for it.
    assert not (root / "Acme" / "Analyst").exists()
    assert not (root / "Globex").exists()


def test_second_run_has_only_the_unresolved_lead_left(db_path, root, capsys, monkeypatch):
    _seed(db_path, root)
    monkeypatch.setattr(urls, "resolve_jd_text", _resolver())
    _run(db_path, root)
    capsys.readouterr()
    after_first = _apply_urls(db_path)
    resolver = _resolver()
    monkeypatch.setattr(urls, "resolve_jd_text", resolver)

    assert _run(db_path, root) == 0

    out = capsys.readouterr().out
    assert "Leads with a linkedin.com apply_url: 1" in out
    assert "Fixed: 0" in out
    assert "Could not re-resolve (left as-is, needs a human look): 1" in out
    assert resolver.calls == [("Globex", "Chemist")]
    assert _apply_urls(db_path) == after_first


def test_resolved_url_equal_to_the_stored_one_counts_as_unresolved(db_path, root, capsys, monkeypatch):
    key = _add_lead(db_path, "Acme", "Data Engineer", LINKEDIN_A)
    monkeypatch.setattr(urls, "resolve_jd_text", FakeResolver({("Acme", "Data Engineer"): LINKEDIN_A}))

    assert _run(db_path, root) == 0

    out = capsys.readouterr().out
    assert "Fixed: 0" in out
    assert "Could not re-resolve (left as-is, needs a human look): 1" in out
    assert _apply_urls(db_path) == {key: LINKEDIN_A}


def test_no_linkedin_leads_means_no_lookup(db_path, root, capsys):
    key = _add_lead(db_path, "Initech", "Tester", CAREERS)

    # The autouse fixture's refusing resolver is still in place: a lookup would fail the test.
    assert _run(db_path, root) == 0

    out = capsys.readouterr().out
    assert "Leads with a linkedin.com apply_url: 0" in out
    assert "Fixed: 0" in out
    assert _apply_urls(db_path) == {key: CAREERS}
    assert list(root.iterdir()) == []
