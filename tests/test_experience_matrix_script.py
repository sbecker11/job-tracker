"""Tests for scripts/skills_matrix.py (REQUIREMENTS EVAL-16).

The script's defaults are the real leads database, a private evidence catalog
in the home directory, the repo's `var/skills` cache, the real package folders
and a paid LLM. So every test here: passes `--db` under `tmp_path`; points the
catalog (env var), the mapping cache and the package root at `tmp_path`
through an autouse fixture; and replaces the model call with a fake. The
catalog, the lead and its skills are made up.
"""

from __future__ import annotations

import hashlib
import importlib.util
import json
import sqlite3
import sys
import zipfile
from pathlib import Path

import pytest

from job_tracker.pipeline import experience_matrix as em
from job_tracker.pipeline.store import connect

_SCRIPT_PATH = Path(__file__).resolve().parents[1] / "scripts" / "skills_matrix.py"
_MODULE_NAME = "scr_skills_matrix_script"
KEY = "acme::senior widget engineer"

CATALOG = {
    "engagements": [
        {
            "id": "eng-acme",
            "name": "Acme (consulting)",
            "first": "06/2017",
            "last": "11/2019",
            "credited_months": 36,
            "evidence": "Python batch jobs on a widget cluster.",
        },
        {"id": "eng-initech", "name": "Initech", "first": "10/2019", "last": "01/2020", "evidence": "Kafka streams."},
    ],
    "projects": [
        {"id": "proj-widget", "name": "widget-engine", "months_with_commits": ["2026-03"], "evidence": "Java service."}
    ],
}
REPLY = {
    "Python": {"rows": [{"id": "eng-acme", "quote": "Python batch jobs"}], "no_evidence": ""},
    "Kafka": {"rows": [{"id": "eng-initech", "quote": "Kafka streams"}], "no_evidence": "Four months only."},
    "Java": {"rows": [{"id": "proj-widget", "quote": "Java service"}], "no_evidence": ""},
    "Rust": {"rows": [], "no_evidence": ""},
}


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


class FakeLLM:
    def __init__(self):
        self.sent: list[list[str]] = []

    def __call__(self, system: str, user: str):
        skills = json.loads(user)["skills"]
        self.sent.append(skills)
        return {s: REPLY[s] for s in skills if s in REPLY}, 0.0123


@pytest.fixture(autouse=True)
def box(tmp_path, monkeypatch):
    catalog = tmp_path / "private" / "evidence_catalog.json"
    catalog.parent.mkdir()
    catalog.write_text(json.dumps(CATALOG), encoding="utf-8")
    monkeypatch.setenv(em.CATALOG_ENV, str(catalog))
    monkeypatch.setattr(em, "MAP_CACHE", tmp_path / "skills" / "experience_matrix_map.json")
    monkeypatch.setattr(script, "DEFAULT_OUTPUT_ROOT", tmp_path / "packages")
    llm = FakeLLM()
    monkeypatch.setattr(em, "_default_llm_call", lambda model, client: llm)

    db = tmp_path / "leads.db"
    conn = connect(db)
    conn.execute(
        "INSERT INTO job_leads (normalized_key, company, title, status) VALUES (?, 'Acme', 'Senior Widget Engineer', 'new')",
        (KEY,),
    )
    conn.execute(
        "INSERT INTO job_leads (normalized_key, company, title, status) VALUES ('globex::clerk', 'Globex', 'Clerk', 'new')"
    )
    for canonical, category, importance in [
        ("Rust", "language", "preferred"),
        ("Python", "language", "required"),
        ("Kafka", "data", "required"),
    ]:
        conn.execute(
            "INSERT INTO lead_skills (job_key, skill, canonical, category, importance) VALUES (?, ?, ?, ?, ?)",
            (KEY, canonical, canonical, category, importance),
        )
    conn.commit()
    conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    conn.close()

    class Box:
        pass

    b = Box()
    b.db, b.llm, b.catalog, b.cache = db, llm, catalog, em.MAP_CACHE
    b.default_out = tmp_path / "packages" / "Acme" / "Senior_Widget_Engineer" / "SkillsExperienceMatrix.xlsx"
    b.args = ["--db", str(db), "--model", "fake-model"]
    return b


def _digest(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _cells(path: Path) -> str:
    with zipfile.ZipFile(path) as archive:
        return archive.read("xl/sharedStrings.xml").decode("utf-8")


def test_lead_writes_the_matrix_into_the_package_folder(box, capsys):
    before = _digest(box.db)
    assert script.main(["--lead", KEY, *box.args]) == 0
    out = capsys.readouterr().out
    assert box.default_out.exists()
    assert box.llm.sent == [["Kafka", "Python", "Rust"]], "one call, required skills first"
    assert "Lead: Acme — Senior Widget Engineer" in out
    assert "3 skills; 3 need an LLM mapping" in out and "on fake-model" in out
    lines = out.splitlines()
    kafka = next(line for line in lines if line.split()[:2] == ["1", "Kafka"])
    assert kafka.split()[2:4] == ["4", "1"] and kafka.endswith('Four months only. | Initech ("Kafka streams")')
    python = next(line for line in lines if line.split()[:2] == ["2", "Python"])
    assert python.split()[2:4] == ["36", "3"] and python.endswith('Acme (consulting) ("Python batch jobs")')
    rust = next(line for line in lines if line.split()[:2] == ["3", "Rust"])
    assert rust.split()[2:4] == ["0", "0"] and em.NO_ROWS_NOTE in rust
    assert "LLM calls: 1; spent ~$0.0123" in out
    assert lines[-1] == f"Wrote {box.default_out}"
    assert 'Acme (consulting) ("Python batch jobs")' in _cells(box.default_out)
    assert _digest(box.db) == before, "the database file is not written"


def test_second_run_uses_the_cache(box, capsys):
    script.main(["--lead", KEY, *box.args])
    capsys.readouterr()
    assert script.main(["--lead", KEY, *box.args]) == 0
    out = capsys.readouterr().out
    assert len(box.llm.sent) == 1
    assert "3 skills; 0 need an LLM mapping; predicted ~$0.0000" in out
    assert "LLM calls: 0" in out


def test_dry_run_lists_skills_and_writes_and_calls_nothing(box, capsys):
    assert script.main(["--lead", KEY, "--dry-run", *box.args]) == 0
    out = capsys.readouterr().out
    assert box.llm.sent == []
    assert not box.default_out.exists() and not box.default_out.parent.exists()
    assert not box.cache.exists()
    assert "3 skills; 3 need an LLM mapping; predicted ~" in out
    assert "  1  Kafka  (needs mapping)" in out and "  3  Rust  (needs mapping)" in out
    assert f"Would write {box.default_out}" in out
    assert out.rstrip().endswith("Dry run. Nothing written, no LLM call made.")


def test_dry_run_after_a_real_run_shows_what_is_cached(box, capsys):
    script.main(["--lead", KEY, "--required-only", *box.args])
    capsys.readouterr()
    assert script.main(["--lead", KEY, "--dry-run", *box.args]) == 0
    out = capsys.readouterr().out
    assert "3 skills; 1 need an LLM mapping" in out
    assert "  1  Kafka  (cached)" in out and "  3  Rust  (needs mapping)" in out


def test_required_only_leaves_out_preferred_skills(box, capsys):
    assert script.main(["--lead", KEY, "--required-only", *box.args]) == 0
    assert box.llm.sent == [["Kafka", "Python"]]
    assert "Rust" not in capsys.readouterr().out


def test_skills_file_overrides_the_leads_skills(box, tmp_path, capsys):
    skills = tmp_path / "skills.txt"
    skills.write_text("# asked for on the call\nJava\n\n  Python  \n#Kafka\njava\n", encoding="utf-8")
    assert script.main(["--lead", KEY, "--skills-file", str(skills), "--required-only", *box.args]) == 0
    out = capsys.readouterr().out
    assert box.llm.sent == [["Java", "Python"]]
    assert "--required-only has no effect with --skills-file" in out
    assert box.default_out.exists(), "still the lead's package folder"
    assert 'widget-engine ("Java service")' in _cells(box.default_out)


def test_out_overrides_the_package_folder(box, tmp_path):
    out = tmp_path / "elsewhere" / "matrix.xlsx"
    assert script.main(["--lead", KEY, "--out", str(out), *box.args]) == 0
    assert out.exists() and not box.default_out.exists()


def test_existing_package_folder_is_used(box, tmp_path):
    flat = tmp_path / "packages" / "Acme"  # an older, flat package folder
    flat.mkdir(parents=True)
    assert script.main(["--lead", KEY, *box.args]) == 0
    assert (flat / "SkillsExperienceMatrix.xlsx").exists() and not box.default_out.exists()


def test_skills_file_alone_needs_out_and_never_opens_the_database(box, tmp_path, monkeypatch, capsys):
    skills = tmp_path / "skills.txt"
    skills.write_text("Python\nKafka\n", encoding="utf-8")
    opened = []
    monkeypatch.setattr(script, "_open_read_only", lambda path: opened.append(path))
    out = tmp_path / "matrix.xlsx"

    with pytest.raises(SystemExit) as err:
        script.main(["--skills-file", str(skills)])
    assert err.value.code == 2 and "needs --out" in capsys.readouterr().err

    assert script.main(["--skills-file", str(skills), "--out", str(out), "--model", "fake-model"]) == 0
    assert out.exists() and opened == []
    assert box.llm.sent == [["Python", "Kafka"]]
    assert capsys.readouterr().out.splitlines()[-1] == f"Wrote {out}"


def test_skills_file_alone_dry_run_needs_no_out(box, tmp_path, capsys):
    skills = tmp_path / "skills.txt"
    skills.write_text("Python\n", encoding="utf-8")
    assert script.main(["--skills-file", str(skills), "--dry-run", "--model", "fake-model"]) == 0
    out = capsys.readouterr().out
    assert "1 skills; 1 need an LLM mapping" in out and "Would write" not in out
    assert box.llm.sent == []


def test_neither_lead_nor_skills_file_is_a_usage_error(capsys):
    with pytest.raises(SystemExit) as err:
        script.main([])
    assert err.value.code == 2 and "--lead" in capsys.readouterr().err


def test_the_database_is_opened_read_only(box, monkeypatch):
    from job_tracker.cli import import_linkedin_export

    assert script._open_read_only is import_linkedin_export._open_read_only
    assert not hasattr(script, "connect"), "the writing connection (which runs migrations) is not used"
    conn = script._open_read_only(box.db)
    with pytest.raises(sqlite3.OperationalError, match="readonly"):
        conn.execute("DELETE FROM lead_skills")
    conn.close()

    opened = []

    def spy(path):
        opened.append(Path(path))
        return import_linkedin_export._open_read_only(path)

    monkeypatch.setattr(script, "_open_read_only", spy)
    assert script.main(["--lead", KEY, *box.args]) == 0
    assert opened == [box.db]


def test_script_takes_no_database_lock():
    source = _SCRIPT_PATH.read_text(encoding="utf-8") + Path(em.__file__).read_text(encoding="utf-8")
    assert "db_" + "lock" not in source and "comms_fast.lock" not in source


@pytest.mark.parametrize(
    ("args", "message"),
    [
        (["--lead", "nobody::nothing"], "no lead with normalized_key 'nobody::nothing'"),
        (["--lead", "globex::clerk"], "this lead has no stored skills"),
    ],
)
def test_lead_errors(box, capsys, args, message):
    assert script.main([*args, *box.args]) == 1
    assert message in capsys.readouterr().err
    assert box.llm.sent == []


def test_missing_or_foreign_database(box, tmp_path, capsys):
    assert script.main(["--lead", KEY, "--db", str(tmp_path / "absent.db")]) == 1
    assert "absent.db" in capsys.readouterr().err
    assert not (tmp_path / "absent.db").exists(), "a read-only open does not create the file"

    other = tmp_path / "other.db"
    sqlite3.connect(other).execute("CREATE TABLE unrelated (x)").connection.close()
    assert script.main(["--lead", KEY, "--db", str(other)]) == 1
    assert "no such table" in capsys.readouterr().err


def test_a_failed_mapping_call_is_reported_in_one_line(box, monkeypatch, capsys):
    def failing(model, client):
        def call(system, user):
            raise em.MappingError("the mapping call on some-model failed: request rejected")

        return call

    monkeypatch.setattr(em, "_default_llm_call", failing)
    assert script.main(["--lead", KEY, *box.args]) == 1
    captured = capsys.readouterr()
    assert captured.err.strip() == (
        "Error: the mapping call on some-model failed: request rejected. Nothing was written."
    )
    assert "Traceback" not in captured.err and not box.default_out.exists()


def test_missing_or_malformed_catalog(box, capsys):
    box.catalog.write_text('{"engagements": "none"}', encoding="utf-8")
    assert script.main(["--lead", KEY, *box.args]) == 1
    assert '"engagements" must be a list' in capsys.readouterr().err

    box.catalog.unlink()
    assert script.main(["--lead", KEY, *box.args]) == 1
    assert "Evidence catalog not found" in capsys.readouterr().err
    assert box.llm.sent == [] and not box.default_out.exists()


def test_skills_file_errors(box, tmp_path, capsys):
    empty = tmp_path / "empty.txt"
    empty.write_text("# nothing yet\n\n", encoding="utf-8")
    assert script.main(["--skills-file", str(empty), "--out", str(tmp_path / "m.xlsx")]) == 1
    assert "lists no skills" in capsys.readouterr().err

    assert script.main(["--skills-file", str(tmp_path / "absent.txt"), "--out", str(tmp_path / "m.xlsx")]) == 1
    assert "cannot read the skills file" in capsys.readouterr().err
    assert not (tmp_path / "m.xlsx").exists()


def test_read_skills_file(tmp_path):
    path = tmp_path / "skills.txt"
    path.write_text("Python\n\n# comment\n   # indented comment\nKafka  streams\nPYTHON\n", encoding="utf-8")
    assert script.read_skills_file(path) == ["Python", "Kafka streams"]
