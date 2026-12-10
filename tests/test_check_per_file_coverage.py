"""Tests for scripts/check_per_file_coverage.py, the per-file coverage gate."""

from __future__ import annotations

import importlib.util
import json
from pathlib import Path

import pytest

_SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "check_per_file_coverage.py"
_spec = importlib.util.spec_from_file_location("_check_per_file_coverage_under_test", _SCRIPT)
assert _spec is not None and _spec.loader is not None
gate = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(gate)


def _report(tmp_path: Path, files: dict[str, tuple[int, int]]) -> Path:
    """Write a coverage.py-shaped JSON report; files maps name -> (covered, statements)."""
    covered = sum(c for c, _ in files.values())
    statements = sum(n for _, n in files.values())
    data = {
        "totals": {"num_statements": statements, "missing_lines": statements - covered},
        "files": {
            name: {"summary": {"num_statements": n, "covered_lines": c}} for name, (c, n) in files.items()
        },
    }
    path = tmp_path / "coverage.json"
    path.write_text(json.dumps(data), encoding="utf-8")
    return path


def test_missing_report_is_an_error(tmp_path, capsys):
    assert gate.main(["--coverage-json", str(tmp_path / "nope.json")]) == 1
    assert "run ./scripts/coverage.sh first" in capsys.readouterr().err


def test_report_only_never_fails_and_lists_files_below_target_lowest_first(tmp_path, capsys):
    path = _report(
        tmp_path,
        {"src/job_tracker/good.py": (95, 100), "scripts/weak.py": (60, 100), "scripts/worse.py": (10, 100)},
    )

    assert gate.main(["--coverage-json", str(path), "--threshold", "90"]) == 0

    out = capsys.readouterr().out
    assert "files below: 2/3" in out
    assert "165/300 statements" in out
    assert "good.py" not in out
    assert out.index("scripts/worse.py") < out.index("scripts/weak.py")
    assert "PASS" not in out


def test_report_says_so_when_every_file_meets_the_target(tmp_path, capsys):
    path = _report(tmp_path, {"a.py": (95, 100), "b.py": (90, 100)})

    assert gate.main(["--coverage-json", str(path), "--threshold", "90"]) == 0

    assert "All measured files meet the target." in capsys.readouterr().out


def test_fail_under_passes_when_every_file_is_at_or_above_the_floor(tmp_path, capsys):
    path = _report(tmp_path, {"a.py": (85, 100), "b.py": (17, 20)})

    assert gate.main(["--coverage-json", str(path), "--fail-under", "85"]) == 0

    assert "PASS: overall and all files ≥ 85%" in capsys.readouterr().out


def test_fail_under_fails_on_one_low_file_even_when_the_total_is_high(tmp_path, capsys):
    path = _report(tmp_path, {"big.py": (990, 1000), "small.py": (8, 10)})

    assert gate.main(["--coverage-json", str(path), "--fail-under", "85"]) == 1

    captured = capsys.readouterr()
    assert "FAIL: overall or 1 file(s) below fail-under=85%" in captured.err
    assert "PASS" not in captured.out


def test_fail_under_is_separate_from_the_reporting_threshold(tmp_path, capsys):
    # 87% is below the 90 reporting target (listed) but above the 85 floor (passes).
    path = _report(tmp_path, {"a.py": (87, 100)})

    assert gate.main(["--coverage-json", str(path), "--threshold", "90", "--fail-under", "85"]) == 0

    out = capsys.readouterr().out
    assert "files below: 1/1" in out
    assert "PASS" in out


def test_a_file_with_no_statements_counts_as_covered(tmp_path):
    path = _report(tmp_path, {"empty/__init__.py": (0, 0), "a.py": (9, 10)})

    assert gate.main(["--coverage-json", str(path), "--fail-under", "85"]) == 0


def test_an_empty_report_does_not_pass_the_gate(tmp_path):
    # Nothing measured means the run was misconfigured, not that all is well.
    path = _report(tmp_path, {})

    assert gate.main(["--coverage-json", str(path), "--fail-under", "85"]) == 1


@pytest.mark.parametrize(("pct", "colour"), [(95.0, gate.GREEN), (90.0, gate.GREEN), (70.0, gate.YELLOW), (69.9, gate.RED)])
def test_colour_bands(pct, colour):
    assert gate._fmt(pct).startswith(colour)
    assert gate._fmt(pct).endswith(gate.RESET)

