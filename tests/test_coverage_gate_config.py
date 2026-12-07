"""The coverage gate is set up the same way in every place that runs it."""

from __future__ import annotations

import re
import tomllib
from pathlib import Path

_ROOT = Path(__file__).resolve().parents[1]


def test_the_floor_is_the_same_everywhere_it_is_written():
    """coverage.sh and CI enforce it, the report page colours by it: one number."""
    root = _ROOT
    local = re.findall(r"check_per_file_coverage\.py.*--fail-under (\d+)", (root / "scripts" / "coverage.sh").read_text())
    ci = re.findall(
        r"check_per_file_coverage\.py.*--fail-under (\d+)", (root / ".github" / "workflows" / "tests.yml").read_text()
    )
    page = re.findall(r"^PER_FILE_FLOOR = (\d+)$", (root / "scripts" / "render_coverage_report.py").read_text(), re.MULTILINE)

    assert local == ci == page == ["85"]


def test_both_source_folders_are_measured():
    root = _ROOT
    config = tomllib.loads((root / "pyproject.toml").read_text())

    assert config["tool"]["coverage"]["run"]["source"] == ["job_tracker", "scripts"]
    # A narrower --cov=<name> on the command line would override that list.
    for runner in ("scripts/coverage.sh", ".github/workflows/tests.yml", "pending-actions-ui/package.json"):
        assert "--cov=" not in (root / runner).read_text(), runner
