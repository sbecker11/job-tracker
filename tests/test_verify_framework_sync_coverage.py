"""verify_framework_sync: the drift branches and the command line.

The profile is a made-up file under tmp_path, never the real one.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest
import yaml

from job_tracker.cli.verify_framework_sync import (
    _parse_compensation_floor,
    _section_slice,
    main,
    verify_framework_sync,
)

_PROFILE = """\
# Made-up profile

## 2. Targeting Parameters

- Contract: **$50/hr W2** minimum
- Permanent: **~$100K base** minimum

## 3. Dealbreakers

| Signal | Verdict |
|---|---|
| **C2C-only** | stop |
| **Go / Golang** as load-bearing requirement | stop |
| **Django** as load-bearing requirement | stop |
| **Angular** as load-bearing requirement | stop |
| **.NET / C#** as load-bearing requirement | stop |
| **Onsite-only** | stop |
| **Must be in the Eastern time zone** | stop |
| **Salesforce** as load-bearing requirement | stop |
| **Onsite in Salt Lake City** | stop |
| **W2-only** | fine |
| **1099 direct-to-individual** | fine |
| **US citizen required** | fine |
| **PHP** as load-bearing requirement | stop |

## 4. House Rules

Nothing here.
"""


def _framework() -> dict:
    return {
        "candidate": {"compensation_floor": {"contract_hourly_w2_usd": 50, "permanent_base_usd": 100000}},
        "dealbreakers": [
            {"id": i, "label": i}
            for i in (
                "c2c_only",
                "golang",
                "django",
                "angular",
                "dotnet",
                "onsite_only",
                "eastern_time_required",
                "php",
                "salesforce",
                "onsite_salt_lake_city",
            )
        ],
        "not_dealbreakers": [
            {"id": "w2_only", "label": "W2-only"},
            {"id": "us_citizen_or_no_sponsorship", "label": "US citizen"},
            {"id": "direct_1099", "label": "1099 direct-to-individual"},
        ],
        "skills": [{"keyword": "python", "weight": 3}],
    }


@pytest.fixture()
def files(tmp_path: Path):
    def write(framework: dict | None = None, profile: str = _PROFILE) -> tuple[Path, Path]:
        fw = tmp_path / "framework.yaml"
        fw.write_text(yaml.dump(framework if framework is not None else _framework()), encoding="utf-8")
        md = tmp_path / "PROFILE.md"
        md.write_text(profile, encoding="utf-8")
        return fw, md

    return write


def test_aligned_files_have_no_errors_or_warnings(files):
    fw, md = files()

    result = verify_framework_sync(framework_path=fw, claude_path=md)

    assert result["ok"] is True
    assert result["errors"] == [] and result["warnings"] == []
    assert result["notDealbreakerIds"] == ["direct_1099", "us_citizen_or_no_sponsorship", "w2_only"]


def test_missing_profile_file_is_an_error(tmp_path: Path, files):
    fw, _ = files()
    missing = tmp_path / "nope.md"

    result = verify_framework_sync(framework_path=fw, claude_path=missing)

    assert result == {"ok": False, "errors": [f"CLAUDE.md not found: {missing}"], "warnings": []}


def test_profile_without_a_dealbreaker_section_is_an_error(files):
    fw, md = files(profile="## 2. Targeting Parameters\n\nNothing.\n")

    result = verify_framework_sync(framework_path=fw, claude_path=md)

    assert result["ok"] is False
    assert "CLAUDE.md §3 (Dealbreakers) not found" in result["errors"]


def test_extra_framework_dealbreaker_is_only_a_warning(files):
    data = _framework()
    data["dealbreakers"].append({"id": "cobol", "label": "COBOL"})
    fw, md = files(data)

    result = verify_framework_sync(framework_path=fw, claude_path=md)

    assert result["ok"] is True
    assert result["warnings"] == ["framework.yaml has undeclared dealbreaker id(s): ['cobol']"]


def test_dealbreaker_missing_from_the_profile_is_an_error(files):
    fw, md = files(profile=_PROFILE.replace("| **Django** as load-bearing requirement | stop |\n", ""))

    result = verify_framework_sync(framework_path=fw, claude_path=md)

    assert result["ok"] is False
    assert any("missing marker for dealbreaker 'django'" in e for e in result["errors"])


def test_not_dealbreaker_missing_from_the_framework_is_an_error(files):
    data = _framework()
    data["not_dealbreakers"] = [d for d in data["not_dealbreakers"] if d["id"] != "w2_only"]
    fw, md = files(data)

    result = verify_framework_sync(framework_path=fw, claude_path=md)

    assert "framework.yaml missing not_dealbreaker id 'w2_only'" in result["errors"]


def test_not_dealbreaker_missing_from_the_profile_is_an_error(files):
    fw, md = files(profile=_PROFILE.replace("| **W2-only** | fine |\n", ""))

    result = verify_framework_sync(framework_path=fw, claude_path=md)

    assert any("missing marker for not-dealbreaker 'w2_only'" in e for e in result["errors"])


def test_profile_only_fit_without_a_framework_row_is_a_warning(files):
    data = _framework()
    data["not_dealbreakers"] = [d for d in data["not_dealbreakers"] if d["id"] != "direct_1099"]
    fw, md = files(data)

    result = verify_framework_sync(framework_path=fw, claude_path=md)

    assert result["ok"] is True
    assert any("'1099 direct-to-individual' as a fit" in w for w in result["warnings"])


def test_permanent_base_drift_is_an_error(files):
    data = _framework()
    data["candidate"]["compensation_floor"]["permanent_base_usd"] = 90000
    fw, md = files(data)

    result = verify_framework_sync(framework_path=fw, claude_path=md)

    assert result["errors"] == [
        "compensation floor permanent base mismatch: framework=90000 CLAUDE.md=100000"
    ]


def test_framework_without_skills_is_a_warning(files):
    data = _framework()
    data["skills"] = []
    fw, md = files(data)

    result = verify_framework_sync(framework_path=fw, claude_path=md)

    assert result["ok"] is True
    assert any("no skills: entries" in w for w in result["warnings"])


def test_section_slice_reads_to_the_next_heading_or_the_end():
    text = "## One\nfirst\n## Two\nsecond\n"
    assert _section_slice(text, "One").strip() == "first"
    assert _section_slice(text, "Two").strip() == "second"
    assert _section_slice(text, "One", "Missing").strip() == "first\n## Two\nsecond"
    assert _section_slice(text, "Three") == ""


def test_compensation_floor_is_none_when_the_profile_has_no_figures():
    assert _parse_compensation_floor("## 2. Targeting Parameters\n\nno numbers\n\n## 3. Dealbreakers\n") == (None, None)
    assert _parse_compensation_floor(_PROFILE) == (50, 100000)


def test_cli_prints_ok_for_aligned_files(files, capsys):
    fw, md = files()

    assert main(["--framework", str(fw), "--claude-md", str(md)]) == 0

    captured = capsys.readouterr()
    assert captured.out.strip() == f"OK — framework.yaml aligned with {md}"
    assert captured.err == ""


def test_cli_reports_drift_on_stderr_and_exits_one(files, capsys):
    data = _framework()
    data["candidate"]["compensation_floor"]["contract_hourly_w2_usd"] = 60
    data["skills"] = []
    fw, md = files(data)

    assert main(["--framework", str(fw), "--claude-md", str(md)]) == 1

    captured = capsys.readouterr()
    assert captured.out == ""
    assert f"DRIFT — framework.yaml vs {md}" in captured.err
    assert "  ERROR: compensation floor contract hourly mismatch: framework=60 CLAUDE.md=50" in captured.err
    assert "  warn: framework.yaml has no skills: entries" in captured.err


def test_cli_json_prints_the_result_dict(files, capsys):
    fw, md = files()

    assert main(["--framework", str(fw), "--claude-md", str(md), "--json"]) == 0

    result = json.loads(capsys.readouterr().out)
    assert result["ok"] is True
    assert result["frameworkPath"] == str(fw)
    assert result["claudePath"] == str(md)
    assert "django" in result["dealbreakerIds"]
