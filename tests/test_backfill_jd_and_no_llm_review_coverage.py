"""Tests for scripts/backfill_jd_and_no_llm_review.py.

The script re-renders `JobDescription.docx` and the rule-based
`no-LLM-review.docx` for leads that have stored JD text. Its defaults are the
real leads database and the real résumé folder, so every `main()` call here
passes `--db` and `--output-root` under `tmp_path`. It makes no LLM call.
"""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

from docx import Document

from job_tracker.pipeline.models import JobLead
from job_tracker.pipeline.store import connect, upsert_lead

_SCRIPT_PATH = Path(__file__).resolve().parents[1] / "scripts" / "backfill_jd_and_no_llm_review.py"
_MODULE_NAME = "scrllm_backfill_jd_and_no_llm_review"


def _load():
    saved_path = list(sys.path)
    spec = importlib.util.spec_from_file_location(_MODULE_NAME, _SCRIPT_PATH)
    module = importlib.util.module_from_spec(spec)
    sys.modules[_MODULE_NAME] = module
    assert spec.loader is not None
    try:
        spec.loader.exec_module(module)
    finally:
        sys.path[:] = saved_path
    return module


script = _load()

_JD = (
    "We build Python and PySpark data pipelines on AWS with Airflow and dbt.\n\n"
    "You will own Kafka event streaming and PostgreSQL models for a regulated business.\n\n"
    + "The team ships weekly and reviews every change. " * 3
)
assert len(_JD) >= script.MIN_JD_LEN


def _seed(db_path: Path, company: str, title: str, jd_text: str, *, status: str = "new") -> None:
    conn = connect(db_path)
    upsert_lead(
        conn,
        JobLead(
            company=company,
            title=title,
            source_message_id=f"m-{company}-{title}",
            source_label="single-jd",
            jd_text=jd_text,
            status=status,
        ),
    )
    conn.close()


def _args(tmp_path: Path) -> tuple[Path, Path, list[str]]:
    db_path = tmp_path / "leads.db"
    root = tmp_path / "packages"
    connect(db_path).close()  # the script opens the file with plain sqlite3; the schema must exist
    return db_path, root, ["--db", str(db_path), "--output-root", str(root)]


def _docx_text(path: Path) -> list[str]:
    return [p.text for p in Document(str(path)).paragraphs if p.text.strip()]


def test_lead_folder_computes_the_nested_path_without_creating_it(tmp_path):
    folder = script._lead_folder(tmp_path, company="Acme Corp", title="Data Engineer II", multi_lead=False)

    assert folder == tmp_path / "Acme_Corp" / "Data_Engineer_II"
    assert not (tmp_path / "Acme_Corp").exists()


def test_dry_run_reports_both_files_and_writes_nothing(tmp_path, capsys):
    db_path, root, args = _args(tmp_path)
    _seed(db_path, "Acme", "Data Engineer", _JD)

    rc = script.main(args + ["--dry-run"])

    out = capsys.readouterr().out
    assert rc == 0
    assert "[dry-run] would write JobDescription.docx: Acme / Data Engineer" in out
    assert "[dry-run] would write no-LLM-review.docx: Acme / Data Engineer" in out
    assert "total leads: 1" in out
    assert "JobDescription.docx would be written: 1" in out
    assert "no-LLM-review.docx would be written: 1" in out
    assert not root.exists()


def test_apply_writes_both_files_then_a_second_run_finds_them_complete(tmp_path, capsys):
    db_path, root, args = _args(tmp_path)
    _seed(db_path, "Acme", "Data Engineer", _JD)
    _seed(db_path, "Acme", "Staff Engineer", _JD)

    rc = script.main(args)

    out = capsys.readouterr().out
    assert rc == 0
    assert "writing JobDescription.docx: Acme / Data Engineer" in out
    assert "writing no-LLM-review.docx: Acme / Staff Engineer" in out
    assert "already complete (JD + no-LLM-review present): 0" in out
    assert "JobDescription.docx written: 2" in out
    assert "no-LLM-review.docx written: 2" in out
    assert "skipped, no/thin jd_text stored (<200 chars): 0" in out
    assert "--- skipped" not in out

    folder = root / "Acme" / "Data_Engineer"
    jd_text = _docx_text(folder / "JobDescription.docx")
    assert jd_text[0] == "Data Engineer @ Acme"
    assert "You will own Kafka event streaming and PostgreSQL models for a regulated business." in jd_text
    review_text = _docx_text(folder / "no-LLM-review.docx")
    assert review_text[0] == "Data Engineer @ Acme"
    assert "Rule-based review — no LLM call made." in review_text
    assert (root / "Acme" / "Staff_Engineer" / "no-LLM-review.docx").is_file()
    assert not list(root.rglob("full-LLM-review.docx"))

    before = (folder / "no-LLM-review.docx").stat().st_mtime_ns
    rc = script.main(args)

    out = capsys.readouterr().out
    assert rc == 0
    assert "writing" not in out
    assert "already complete (JD + no-LLM-review present): 2" in out
    assert "JobDescription.docx written: 0" in out
    assert "no-LLM-review.docx written: 0" in out
    assert (folder / "no-LLM-review.docx").stat().st_mtime_ns == before


def test_only_the_missing_file_is_written(tmp_path, capsys):
    db_path, root, args = _args(tmp_path)
    _seed(db_path, "Acme", "Data Engineer", _JD)
    _seed(db_path, "Globex", "Platform Engineer", _JD)
    has_jd = root / "Acme" / "Data_Engineer"
    has_jd.mkdir(parents=True)
    (has_jd / "JobDescription.docx").write_bytes(b"existing JD")
    has_review = root / "Globex" / "Platform_Engineer"
    has_review.mkdir(parents=True)
    (has_review / "no-LLM-review.docx").write_bytes(b"existing review")

    rc = script.main(args)

    out = capsys.readouterr().out
    assert rc == 0
    assert "writing no-LLM-review.docx: Acme / Data Engineer" in out
    assert "writing JobDescription.docx: Acme / Data Engineer" not in out
    assert "writing JobDescription.docx: Globex / Platform Engineer" in out
    assert "writing no-LLM-review.docx: Globex / Platform Engineer" not in out
    assert "JobDescription.docx written: 1" in out
    assert "no-LLM-review.docx written: 1" in out
    # Files that were already there are never regenerated.
    assert (has_jd / "JobDescription.docx").read_bytes() == b"existing JD"
    assert (has_review / "no-LLM-review.docx").read_bytes() == b"existing review"
    assert _docx_text(has_jd / "no-LLM-review.docx")[0] == "Data Engineer @ Acme"
    assert _docx_text(has_review / "JobDescription.docx")[0] == "Platform Engineer @ Globex"


def test_leads_with_thin_or_no_jd_text_are_skipped_and_listed(tmp_path, capsys):
    db_path, root, args = _args(tmp_path)
    _seed(db_path, "Acme", "Data Engineer", "Only a short snippet.", status="pursued")
    _seed(db_path, "Globex", "Platform Engineer", "")

    rc = script.main(args)

    out = capsys.readouterr().out
    assert rc == 0
    assert "total leads: 2" in out
    assert "JobDescription.docx written: 0" in out
    assert "skipped, no/thin jd_text stored (<200 chars): 2" in out
    assert "--- skipped (no recoverable JD text) ---" in out
    assert "  pursued      'Acme'                         'Data Engineer'" in out
    assert "  new          'Globex'                       'Platform Engineer'" in out
    assert not root.exists()


def test_empty_database_is_a_clean_no_op(tmp_path, capsys):
    _, root, args = _args(tmp_path)

    rc = script.main(args)

    out = capsys.readouterr().out
    assert rc == 0
    assert "total leads: 0" in out
    assert "already complete (JD + no-LLM-review present): 0" in out
    assert "--- skipped" not in out
    assert not root.exists()
