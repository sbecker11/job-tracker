"""Tests for scripts/backfill_no_llm_review_from_jd_files.py.

The script walks an output root for `JobDescription.docx` files and writes a
rule-based `no-LLM-review.docx` next to each. Its defaults are the real leads
database and the real résumé folder, so every `main()` call here passes
`--db` and `--output-root` under `tmp_path`. The script makes no LLM call.
"""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

from docx import Document

from job_tracker.pipeline.models import JobLead
from job_tracker.pipeline.store import connect, upsert_lead
from job_tracker.scoring.scorer import DealbreakerHit, ScoreResult

_SCRIPT_PATH = Path(__file__).resolve().parents[1] / "scripts" / "backfill_no_llm_review_from_jd_files.py"
_MODULE_NAME = "scrllm_backfill_no_llm_review_from_jd_files"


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
    "We build Python and PySpark data pipelines on AWS with Airflow and dbt. "
    "You will own Kafka event streaming and PostgreSQL models for a regulated business."
)


def _write_jd_docx(folder: Path, *, heading: str | None, body: list[str]) -> Path:
    folder.mkdir(parents=True, exist_ok=True)
    doc = Document()
    if heading is not None:
        doc.add_heading(heading, level=1)
    for para in body:
        doc.add_paragraph(para)
    path = folder / "JobDescription.docx"
    doc.save(str(path))
    return path


def _docx_text(path: Path) -> list[str]:
    return [p.text for p in Document(str(path)).paragraphs if p.text.strip()]


def _seed_lead(db_path: Path, company: str, title: str, jd_text: str) -> None:
    conn = connect(db_path)
    upsert_lead(
        conn,
        JobLead(
            company=company,
            title=title,
            source_message_id=f"m-{company}-{title}",
            source_label="single-jd",
            jd_text=jd_text,
        ),
    )
    conn.close()


def _args(tmp_path: Path) -> tuple[Path, Path, list[str]]:
    db_path = tmp_path / "leads.db"
    root = tmp_path / "packages"
    root.mkdir()
    connect(db_path).close()  # the script opens the file with plain sqlite3; the schema must exist
    return db_path, root, ["--db", str(db_path), "--output-root", str(root)]


# --- helpers ---------------------------------------------------------------


def test_lead_folder_is_company_then_title_with_safe_names(tmp_path):
    folder = script._lead_folder(tmp_path, company="Acme Corp", title="Sr. Data Engineer (Remote)")

    assert folder == tmp_path / "Acme_Corp" / "Sr._Data_Engineer_Remote"
    assert not folder.exists()  # read-only helper: computes the path, creates nothing


def test_extract_jd_from_docx_reads_heading_and_body(tmp_path):
    path = _write_jd_docx(tmp_path / "a", heading="Data Engineer @ Acme", body=["First paragraph.", "   ", "Second paragraph."])

    assert script._extract_jd_from_docx(path) == ("Acme", "Data Engineer", "First paragraph.\n\nSecond paragraph.")


def test_extract_jd_from_docx_splits_on_the_last_at_sign(tmp_path):
    path = _write_jd_docx(tmp_path / "a", heading="Engineer @ Scale @ Globex", body=["Body."])

    assert script._extract_jd_from_docx(path) == ("Globex", "Engineer @ Scale", "Body.")


def test_extract_jd_from_docx_without_heading_keeps_everything_as_body(tmp_path):
    path = _write_jd_docx(tmp_path / "a", heading=None, body=["Just a pasted posting.", "More text."])

    assert script._extract_jd_from_docx(path) == ("", "", "Just a pasted posting.\n\nMore text.")


def test_render_writes_dealbreakers_skills_rationale_and_gate_line(tmp_path):
    score = ScoreResult(
        match_pct=91.0,
        matched_skills=["python", "airflow"],
        dealbreaker_hits=[
            DealbreakerHit(id="django", label="Django", verdict="Dealbreaker", hit_count=3, load_bearing=True),
            DealbreakerHit(id="angular", label="Angular", verdict="Dealbreaker", hit_count=1, load_bearing=False),
        ],
        verdict="pass",
        rationale=["Django is load-bearing."],
        relevant_weight=12.0,
    )
    out_path = tmp_path / "no-LLM-review.docx"

    script._render_no_llm_review_to(out_path, score, company="Acme", title="Data Engineer")

    doc = Document(str(out_path))
    text = [p.text for p in doc.paragraphs]
    assert text[0] == "Data Engineer @ Acme"
    assert "Rule-based review — no LLM call made." in text
    assert "Dealbreaker sweep (rule-based)" in text
    assert "1 hard dealbreaker(s) fired." in text
    assert "Matched: airflow, python" in text
    assert "Match: ~91% (rule-based, JD-relative). Recognized JD tech vocabulary weight: 12." in text
    assert "Rationale" in text and "Django is load-bearing." in text
    assert "Recommendation: PASS" in text
    assert "This score clears the full-LLM-review threshold — a deeper LLM-backed review follows." in text
    cells = [[c.text for c in row.cells] for row in doc.tables[0].rows]
    assert cells[0] == ["Check", "Status", "Hits"]
    assert cells[1][0] == "Django" and "load-bearing" in cells[1][1] and cells[1][2] == "3"
    assert cells[2][0] == "Angular" and "not load-bearing" in cells[2][1] and cells[2][2] == "1"


def test_render_with_only_soft_mentions_and_low_score(tmp_path):
    score = ScoreResult(
        match_pct=10.0,
        dealbreaker_hits=[DealbreakerHit(id="angular", label="Angular", verdict="x", hit_count=1, load_bearing=False)],
        verdict="review",
    )
    out_path = tmp_path / "no-LLM-review.docx"

    script._render_no_llm_review_to(out_path, score, company="Globex", title="Engineer")

    text = _docx_text(out_path)
    assert "No hard dealbreakers." in text
    assert "No known skills matched against this JD text." in text
    assert "Rationale" not in text
    assert "Recommendation: REVIEW" in text
    assert "Below the full-LLM-review threshold — no LLM call made for this lead." in text


def test_render_with_no_dealbreaker_hits_omits_the_sweep_section(tmp_path):
    out_path = tmp_path / "no-LLM-review.docx"

    script._render_no_llm_review_to(out_path, ScoreResult(match_pct=55.0, verdict="pursue"), company="Globex", title="Engineer")

    doc = Document(str(out_path))
    assert "Dealbreaker sweep (rule-based)" not in [p.text for p in doc.paragraphs]
    assert doc.tables == []


# --- main: dry run ---------------------------------------------------------


def test_dry_run_reports_what_it_would_write_and_writes_nothing(tmp_path, capsys):
    db_path, root, args = _args(tmp_path)
    _seed_lead(db_path, "Acme", "Data Engineer", _JD)
    folder = root / "Acme" / "Data_Engineer"
    _write_jd_docx(folder, heading="Data Engineer @ Acme", body=["ignored: the stored JD text is used"])

    rc = script.main(args + ["--dry-run"])

    out = capsys.readouterr().out
    assert rc == 0
    assert f"found 1 JobDescription.docx file(s) under {root}" in out
    assert f"[dry-run] would write no-LLM-review.docx: {folder}" in out
    assert "would write no-LLM-review.docx: 1  (matched to DB lead: 1, extracted from docx: 0)" in out
    assert "failures: 0" in out
    assert not (folder / "no-LLM-review.docx").exists()


# --- main: apply -----------------------------------------------------------


def test_apply_writes_reviews_for_db_matched_and_orphan_folders(tmp_path, capsys):
    db_path, root, args = _args(tmp_path)
    _seed_lead(db_path, "Acme", "Data Engineer", _JD)
    matched = root / "Acme" / "Data_Engineer"
    _write_jd_docx(matched, heading="Wrong Title @ Wrong Company", body=["short"])
    # No lead in the database for this folder: company/title/JD come from the docx itself.
    orphan = root / "Old_Layout" / "Globex_Platform"
    _write_jd_docx(orphan, heading="Platform Engineer @ Globex", body=[_JD])
    # No heading at all: the folder name stands in for both company and title.
    untitled = root / "Loose_Folder"
    _write_jd_docx(untitled, heading=None, body=[_JD])
    # Already has a review: left untouched.
    done = root / "Initech" / "Backend_Engineer"
    _write_jd_docx(done, heading="Backend Engineer @ Initech", body=[_JD])
    (done / "no-LLM-review.docx").write_bytes(b"existing review")

    rc = script.main(args)

    out = capsys.readouterr().out
    assert rc == 0
    assert f"found 4 JobDescription.docx file(s) under {root}" in out
    assert f"writing no-LLM-review.docx: {matched}" in out
    assert "already had no-LLM-review.docx: 1" in out
    assert "wrote no-LLM-review.docx: 3  (matched to DB lead: 1, extracted from docx: 2)" in out
    assert "failures: 0" in out

    # The DB row's canonical names win over whatever the docx heading says.
    assert _docx_text(matched / "no-LLM-review.docx")[0] == "Data Engineer @ Acme"
    orphan_text = _docx_text(orphan / "no-LLM-review.docx")
    assert orphan_text[0] == "Platform Engineer @ Globex"
    assert any(line.startswith("Matched: ") and "python" in line.lower() for line in orphan_text)
    assert any(line.startswith("Recommendation: ") for line in orphan_text)
    assert _docx_text(untitled / "no-LLM-review.docx")[0] == "Loose_Folder @ Loose_Folder"
    assert (done / "no-LLM-review.docx").read_bytes() == b"existing review"


def test_lead_with_no_stored_jd_text_falls_back_to_the_docx(tmp_path, capsys):
    db_path, root, args = _args(tmp_path)
    _seed_lead(db_path, "Acme", "Data Engineer", "")
    folder = root / "Acme" / "Data_Engineer"
    _write_jd_docx(folder, heading="Data Engineer @ Acme", body=[_JD])

    rc = script.main(args)

    out = capsys.readouterr().out
    assert rc == 0
    assert "wrote no-LLM-review.docx: 1  (matched to DB lead: 0, extracted from docx: 1)" in out
    assert _docx_text(folder / "no-LLM-review.docx")[0] == "Data Engineer @ Acme"


# --- main: nothing to do / failures ----------------------------------------


def test_empty_output_root_finds_nothing(tmp_path, capsys):
    _, root, args = _args(tmp_path)

    rc = script.main(args)

    out = capsys.readouterr().out
    assert rc == 0
    assert f"found 0 JobDescription.docx file(s) under {root}" in out
    assert "already had no-LLM-review.docx: 0" in out
    assert "wrote no-LLM-review.docx: 0  (matched to DB lead: 0, extracted from docx: 0)" in out
    assert "failures: 0" in out
    assert list(root.iterdir()) == []


def test_short_or_unreadable_jd_files_are_reported_and_the_run_continues(tmp_path, capsys):
    db_path, root, args = _args(tmp_path)
    thin = root / "Acme" / "Thin"
    _write_jd_docx(thin, heading="Engineer @ Acme", body=["Too short."])
    broken = root / "Globex" / "Broken"
    broken.mkdir(parents=True)
    (broken / "JobDescription.docx").write_text("this is not a docx file", encoding="utf-8")
    good = root / "Initech" / "Good"
    _write_jd_docx(good, heading="Engineer @ Initech", body=[_JD])

    rc = script.main(args)

    out = capsys.readouterr().out
    assert rc == 0
    assert "wrote no-LLM-review.docx: 1  (matched to DB lead: 0, extracted from docx: 2)" in out
    assert "failures: 2" in out
    assert f"  {thin}: extracted JD text too short to score" in out
    assert f"  {broken}: " in out
    assert not (thin / "no-LLM-review.docx").exists()
    assert not (broken / "no-LLM-review.docx").exists()
    assert (good / "no-LLM-review.docx").is_file()
