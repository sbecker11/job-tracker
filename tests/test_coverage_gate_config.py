"""The coverage gate is set up the same way in every place that runs it."""

from __future__ import annotations

import re
import tomllib
from pathlib import Path

_ROOT = Path(__file__).resolve().parents[1]


def test_the_floor_is_the_same_everywhere_it_is_written():
    """coverage.sh, CI and the page's Vitest config enforce it, the report page colours by it: one number."""
    root = _ROOT
    local = re.findall(r"check_per_file_coverage\.py.*--fail-under (\d+)", (root / "scripts" / "coverage.sh").read_text())
    ci = re.findall(
        r"check_per_file_coverage\.py.*--fail-under (\d+)", (root / ".github" / "workflows" / "tests.yml").read_text()
    )
    page = re.findall(r"^PER_FILE_FLOOR = (\d+)$", (root / "scripts" / "render_coverage_report.py").read_text(), re.MULTILINE)
    # The Pending Actions page: Vitest's own per-file gate, run by `npm test`.
    ui = re.findall(
        r"thresholds: \{\s*perFile: true,\s*lines: (\d+),\s*\}",
        (root / "pending-actions-ui" / "vitest.config.ts").read_text(),
    )

    assert local == ci == page == ui == ["85"]


def test_the_page_tests_measure_every_source_file():
    """A narrower include would let a new, untested page file slip past the gate."""
    root = _ROOT
    config = (root / "pending-actions-ui" / "vitest.config.ts").read_text()

    assert "include: ['src/**/*.{ts,tsx}']," in config
    assert (
        "exclude: ['src/**/*.test.{ts,tsx}', 'src/**/*.d.ts', 'src/testing/**', 'src/main.tsx']," in config
    )
    package = (root / "pending-actions-ui" / "package.json").read_text()
    assert '"test": "vitest run --coverage"' in package


def test_both_source_folders_are_measured():
    root = _ROOT
    config = tomllib.loads((root / "pyproject.toml").read_text())

    assert config["tool"]["coverage"]["run"]["source"] == ["job_tracker", "scripts"]
    # A narrower --cov=<name> on the command line would override that list.
    for runner in ("scripts/coverage.sh", ".github/workflows/tests.yml", "pending-actions-ui/package.json"):
        assert "--cov=" not in (root / runner).read_text(), runner
