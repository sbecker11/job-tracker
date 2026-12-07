"""The command-line reports of scripts/find_duplicate_companies.py and
scripts/find_duplicate_titles.py. Both only read the database."""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

from job_tracker.pipeline.models import JobLead
from job_tracker.pipeline.store import connect, upsert_lead

_SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"


def _load(name: str):
    spec = importlib.util.spec_from_file_location(f"{name}_cov_near", _SCRIPTS / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    # The dataclasses in these scripts look their module up by name.
    sys.modules[f"{name}_cov_near"] = module
    assert spec.loader is not None
    spec.loader.exec_module(module)
    return module


companies = _load("find_duplicate_companies")
titles = _load("find_duplicate_titles")


def _db(tmp_path: Path, *leads: tuple[str, str]) -> Path:
    db = tmp_path / "leads.db"
    conn = connect(db)
    for company, title in leads:
        upsert_lead(
            conn,
            JobLead(company=company, title=title, source_message_id=f"m-{company}-{title}", source_label="single-jd"),
        )
    conn.close()
    return db


def _snapshot(db: Path) -> list[tuple]:
    conn = connect(db)
    rows = [tuple(r) for r in conn.execute("SELECT normalized_key, company, title, status FROM job_leads ORDER BY 1")]
    conn.close()
    return rows


class TestFindDuplicateCompaniesCli:
    def test_reports_a_suffix_pair_with_both_leads(self, tmp_path: Path, capsys):
        db = _db(tmp_path, ("Globex", "Software Engineer"), ("Globex, Inc.", "Data Engineer"))
        before = _snapshot(db)

        assert companies.main(["--db", str(db)]) == 0

        out = capsys.readouterr().out
        assert "1 likely-duplicate company pair(s) (threshold=0.9):" in out
        assert "'Globex' <-> 'Globex, Inc.'  (similarity=1.00)" in out
        assert "A: 'Software Engineer'" in out
        assert "B: 'Data Engineer'" in out
        assert "status=new" in out
        assert "merge-leads --rename-from" in out
        assert "Nothing was changed." in out
        assert _snapshot(db) == before

    def test_no_pairs_prints_one_line(self, tmp_path: Path, capsys):
        db = _db(tmp_path, ("Globex", "Software Engineer"), ("Initech", "Data Engineer"))

        assert companies.main(["--db", str(db)]) == 0

        assert capsys.readouterr().out.strip() == "No likely-duplicate companies found at threshold=0.9."

    def test_threshold_flag_widens_the_match(self, tmp_path: Path, capsys):
        db = _db(tmp_path, ("Globex Communications", "Engineer"), ("Globex Comm", "Engineer II"))

        assert companies.main(["--db", str(db)]) == 0
        assert "No likely-duplicate companies" in capsys.readouterr().out

        assert companies.main(["--db", str(db), "--threshold", "0.5"]) == 0
        out = capsys.readouterr().out
        assert "1 likely-duplicate company pair(s) (threshold=0.5):" in out
        assert "'Globex Comm' <-> 'Globex Communications'" in out


class TestFindDuplicateTitlesCli:
    def test_reports_an_abbreviated_title_pair(self, tmp_path: Path, capsys):
        db = _db(tmp_path, ("Globex", "Sr Software Engineer"), ("Globex", "Senior Software Engineer"))
        before = _snapshot(db)

        assert titles.main(["--db", str(db)]) == 0

        out = capsys.readouterr().out
        assert "1 likely-duplicate title pair(s) (threshold=0.85):" in out
        assert "'Globex'  (similarity=1.00)" in out
        assert "A: 'Sr Software Engineer'" in out
        assert "B: 'Senior Software Engineer'" in out
        assert _snapshot(db) == before

    def test_no_pairs_prints_one_line(self, tmp_path: Path, capsys):
        db = _db(tmp_path, ("Globex", "Software Engineer"), ("Globex", "Account Executive"))

        assert titles.main(["--db", str(db)]) == 0

        assert capsys.readouterr().out.strip() == "No likely-duplicate titles found at threshold=0.85."

    def test_same_title_at_two_companies_is_not_a_pair(self, tmp_path: Path, capsys):
        db = _db(tmp_path, ("Globex", "Software Engineer"), ("Initech", "Software Engineer"))

        assert titles.main(["--db", str(db)]) == 0

        assert "No likely-duplicate titles" in capsys.readouterr().out

    def test_threshold_flag_widens_the_match(self, tmp_path: Path, capsys):
        db = _db(tmp_path, ("Globex", "Software Engineer"), ("Globex", "Software Engineer, Payments"))

        assert titles.main(["--db", str(db), "--threshold", "0.99"]) == 0
        assert "No likely-duplicate titles" in capsys.readouterr().out

        assert titles.main(["--db", str(db), "--threshold", "0.6"]) == 0
        assert "1 likely-duplicate title pair(s) (threshold=0.6):" in capsys.readouterr().out
