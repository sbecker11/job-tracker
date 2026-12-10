"""Tests for scripts/render_coverage_report.py, the one-page coverage report."""

from __future__ import annotations

import importlib.util
import json
import re
from pathlib import Path

import pytest

_REPO_ROOT = Path(__file__).resolve().parents[1]
_SCRIPT = _REPO_ROOT / "scripts" / "render_coverage_report.py"
_spec = importlib.util.spec_from_file_location("_render_coverage_report_under_test", _SCRIPT)
assert _spec is not None and _spec.loader is not None
report = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(report)


def _py_file(covered: int, statements: int, *, branches: int = 0, covered_branches: int = 0, missing=()):
    return {
        "summary": {
            "covered_lines": covered,
            "num_statements": statements,
            "num_branches": branches,
            "covered_branches": covered_branches,
            "percent_branches_covered": 100 * covered_branches / branches if branches else 100.0,
        },
        "missing_lines": list(missing),
    }


PY_DATA = {
    "files": {
        "src/job_tracker/pipeline/store.py": _py_file(90, 100, branches=20, covered_branches=10, missing=[5, 6, 7, 30]),
        "src/job_tracker/__init__.py": _py_file(0, 0),
        "scripts/list_leads.py": _py_file(7, 8, missing=[12]),
        "scripts/old_backfill.py": _py_file(10, 40, missing=range(1, 31)),
    }
}


def _page_data(html: str) -> dict:
    match = re.search(r"^const DATA = (.*);$", html, re.MULTILINE)
    assert match, "the page carries its data as one JSON literal"
    return json.loads(match.group(1))


def test_ranges_collapses_runs_and_ignores_order_and_repeats():
    assert report.ranges([]) == ""
    assert report.ranges([7]) == "7"
    assert report.ranges([3, 1, 2, 2, 9, 11, 12]) == "1–3, 9, 11–12"


def test_shorten_keeps_short_text_and_cuts_long_text_to_the_limit():
    assert report.shorten("1–3, 9") == "1–3, 9"
    cut = report.shorten("x" * 200, limit=20)
    assert len(cut) == 20 and cut.endswith("…")


def test_pct_is_none_without_a_total():
    assert report.pct(0, 0) is None
    assert report.pct(1, 3) == 33.3


def test_python_suites_reports_package_and_scripts_separately():
    suites = report.python_suites(PY_DATA)

    assert [suite["name"] for suite, _ in suites] == ["job-tracker package", "job-tracker scripts"]
    (package, package_files), (scripts, script_files) = suites

    assert (package["linesCovered"], package["linesTotal"]) == (90, 100)
    assert (package["branchesCovered"], package["branchesTotal"]) == (10, 20)
    assert package["score"] == round(100 * (90 + 10) / (100 + 20), 1)
    assert package["belowFloor"] == 0

    assert (scripts["linesCovered"], scripts["linesTotal"]) == (17, 48)
    assert scripts["belowFloor"] == 1
    assert "1 is below it" in scripts["note"]
    assert f"{report.PER_FILE_FLOOR}%" in scripts["note"]
    # Lowest line coverage first.
    assert [row["file"] for row in script_files] == ["scripts/old_backfill.py", "scripts/list_leads.py"]
    # A file with nothing to measure sorts last and shows no percentage.
    assert [row["file"] for row in package_files][-1] == "src/job_tracker/__init__.py"
    assert package_files[-1]["linesPct"] is None


def test_python_file_row_shows_lines_branches_and_missing_ranges():
    row = report.python_file_row("src/job_tracker/pipeline/store.py", PY_DATA["files"]["src/job_tracker/pipeline/store.py"])

    assert row["linesPct"] == 90.0
    assert row["lines"] == "90/100"
    assert row["branchesPct"] == 50.0
    assert row["branches"] == "10/20"
    assert row["missing"] == "5–7, 30"

    no_branches = report.python_file_row("scripts/list_leads.py", PY_DATA["files"]["scripts/list_leads.py"])
    assert no_branches["branchesPct"] is None
    assert no_branches["branches"] == "—"


def test_python_suites_leaves_out_an_unmeasured_folder_and_keeps_stray_files():
    suites = report.python_suites({"files": {"tools/helper.py": _py_file(1, 2, missing=[2])}})

    assert len(suites) == 1
    suite, files = suites[0]
    assert suite["name"] == "job-tracker package"
    assert [row["file"] for row in files] == ["tools/helper.py"]


def test_load_python_coverage_asks_coverage_for_json_in_the_repo(monkeypatch):
    seen = {}

    def fake_check_call(cmd, cwd):
        seen["cmd"], seen["cwd"] = cmd, cwd
        Path(cmd[cmd.index("-o") + 1]).write_text(json.dumps(PY_DATA))

    monkeypatch.setattr(report.subprocess, "check_call", fake_check_call)

    assert report.load_python_coverage() == PY_DATA
    assert seen["cmd"][1:4] == ["-m", "coverage", "json"]
    assert seen["cwd"] == report.ROOT


@pytest.fixture
def ui_coverage(tmp_path, monkeypatch):
    covered = "/home/dev/job-tracker/pending-actions-ui/src/lib/printLeadCard.ts"
    summary = {
        "total": {"lines": {"covered": 8, "total": 10, "pct": 80}, "branches": {"covered": 1, "total": 2, "pct": 50}},
        covered: {"lines": {"covered": 8, "total": 10, "pct": 80}, "branches": {"covered": 1, "total": 2, "pct": 50}},
        "elsewhere/plain.ts": {"lines": {"covered": 0, "total": 0, "pct": 100}, "branches": {"covered": 0, "total": 0, "pct": 100}},
    }
    final = {
        covered: {
            "s": {"0": 3, "1": 0, "2": 0, "3": 0},
            "statementMap": {
                "0": {"start": {"line": 1}},
                "1": {"start": {"line": 4}},
                "2": {"start": {"line": 5}},
                "3": {},  # a statement with no position is skipped, not a crash
            },
        }
    }
    summary_path = tmp_path / "coverage-summary.json"
    final_path = tmp_path / "coverage-final.json"
    summary_path.write_text(json.dumps(summary))
    final_path.write_text(json.dumps(final))
    monkeypatch.setattr(report, "UI_SUMMARY", summary_path)
    monkeypatch.setattr(report, "UI_FINAL", final_path)
    monkeypatch.setattr(report, "OUT", tmp_path / "coverage-report.html")
    return tmp_path


def test_ui_files_lists_each_file_with_its_uncovered_lines(ui_coverage):
    suite, files = report.ui_files()

    assert suite["name"] == "Pending Actions UI"
    assert (suite["linesCovered"], suite["linesTotal"]) == (8, 10)
    assert suite["score"] is None
    # printLeadCard.ts is at 80%, under the floor; a file with no lines counts as covered.
    assert suite["belowFloor"] == 1
    assert f"must reach {report.PER_FILE_FLOOR}% line coverage" in suite["note"]
    assert "1 is below it" in suite["note"]
    by_file = {row["file"]: row for row in files}
    assert set(by_file) == {"pending-actions-ui/src/lib/printLeadCard.ts", "elsewhere/plain.ts"}
    lead_card = by_file["pending-actions-ui/src/lib/printLeadCard.ts"]
    assert lead_card["missing"] == "4–5"
    assert lead_card["branches"] == "1/2"
    assert by_file["elsewhere/plain.ts"]["branchesPct"] is None
    assert by_file["elsewhere/plain.ts"]["missing"] == ""


def test_uncovered_ui_lines_is_empty_without_the_detail_file(ui_coverage):
    report.UI_FINAL.unlink()

    assert report.uncovered_ui_lines() == {}
    _, files = report.ui_files()
    assert all(row["missing"] == "" for row in files)


def test_render_totals_every_suite_and_escapes_markup_in_the_data(ui_coverage):
    suites = [*report.python_suites(PY_DATA), report.ui_files()]
    suites[0][1][0]["file"] = "src/</script><b>.py"

    html = report.render(suites)

    data = _page_data(html)
    assert data["lines"] == "115/158"
    assert data["linesPct"] == round(100 * 115 / 158, 1)
    assert data["branches"] == "11/22"
    assert data["floor"] == report.PER_FILE_FLOOR
    assert [s["suite"]["name"] for s in data["suites"]] == [
        "job-tracker package",
        "job-tracker scripts",
        "Pending Actions UI",
    ]
    assert "</script><b>" not in html
    assert data["suites"][0]["files"][0]["file"] == "src/</script><b>.py"
    # Dark page, never pure white (workspace rule).
    assert "color-scheme: dark" in html
    assert "#fff" not in html.lower()


def test_main_writes_the_page_with_python_and_ui_sections(ui_coverage, monkeypatch, capsys):
    monkeypatch.setattr(report, "load_python_coverage", lambda: PY_DATA)

    report.main()

    out_path = ui_coverage / "coverage-report.html"
    data = _page_data(out_path.read_text())
    assert len(data["suites"]) == 3
    assert f"Wrote {out_path}" in capsys.readouterr().out


def test_main_stops_with_a_hint_when_the_ui_run_is_missing(ui_coverage, monkeypatch):
    report.UI_SUMMARY.unlink()
    monkeypatch.setattr(report, "load_python_coverage", lambda: pytest.fail("must stop before reading coverage"))

    with pytest.raises(SystemExit) as stopped:
        report.main()

    assert "Run npm test in pending-actions-ui first" in str(stopped.value)
    assert not (ui_coverage / "coverage-report.html").exists()
