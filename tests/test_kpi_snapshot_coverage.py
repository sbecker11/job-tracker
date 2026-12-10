"""scripts/kpi_snapshot.py: the KPI JSON printed for status.sh / run_cycle.sh.

Every path is under tmp_path: the database, the schedule state folder, the
package root the KPI counts look in, and the made-up profile file. The
`resync_labels.py` subprocess is faked.
"""

from __future__ import annotations

import functools
import importlib.util
import json
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from job_tracker.pipeline.models import JobLead
from job_tracker.pipeline.store import connect, upsert_lead

_SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "kpi_snapshot.py"
_spec = importlib.util.spec_from_file_location("kpi_snapshot_cov_near", _SCRIPT)
kpi = importlib.util.module_from_spec(_spec)
sys.modules["kpi_snapshot_cov_near"] = kpi
assert _spec.loader is not None
_spec.loader.exec_module(kpi)


@pytest.fixture()
def env(tmp_path: Path, monkeypatch):
    """A temp database, state folder and package root; no path under home."""
    db = tmp_path / "leads.db"
    state = tmp_path / "state"
    state.mkdir()
    packages = tmp_path / "packages"
    packages.mkdir()
    # build_kpi_counts binds its default package root at import time, so pass
    # a temp one explicitly instead of the one under the home directory.
    monkeypatch.setattr(
        kpi, "build_kpi_counts", functools.partial(kpi.build_kpi_counts, output_root=packages)
    )
    conn = connect(db)
    upsert_lead(conn, JobLead(company="Acme", title="Engineer", source_message_id="m-1", source_label="single-jd"))
    conn.execute(
        "INSERT INTO unmatched_messages (message_id, detected_at, subject, from_address) VALUES (?, ?, ?, ?)",
        ("mid-1", "2026-10-01T00:00:00+00:00", "Re: role", "pat@example.com"),
    )
    conn.commit()
    conn.close()
    return SimpleNamespace(db=db, state=state, base=["--db", str(db), "--state-dir", str(state)])


def _fake_run(monkeypatch, *, stdout: str = "", stderr: str = "", returncode: int = 0, raises=None) -> list:
    calls: list = []

    def run(cmd, **kwargs):
        calls.append((cmd, kwargs))
        if raises is not None:
            raise raises
        return SimpleNamespace(stdout=stdout, stderr=stderr, returncode=returncode)

    monkeypatch.setattr(kpi.subprocess, "run", run)
    return calls


def test_plain_run_prints_only_the_kpi_counts(env, capsys):
    assert kpi.main(env.base) == 0

    payload = json.loads(capsys.readouterr().out)
    assert set(payload) == {"kpis"}
    assert payload["kpis"]["counts"]["unmatchedCommunications"] == 1
    assert payload["kpis"]["counts"]["packagesReady"] == 0
    assert payload["kpis"]["schedule"]["halted"] is False
    assert payload["kpis"]["schedule"]["stateDir"] == str(env.state)


def test_halted_schedule_shows_in_the_kpis(env, capsys):
    (env.state / "HALT").write_text("lock timeout", encoding="utf-8")

    assert kpi.main(env.base) == 0

    schedule = json.loads(capsys.readouterr().out)["kpis"]["schedule"]
    assert schedule["halted"] is True
    assert schedule["haltReason"] == "lock timeout"


def test_check_spend_adds_the_spend_summary(env, capsys):
    conn = connect(env.db)
    conn.execute("UPDATE job_leads SET llm_eval_cost_usd = 0.25, llm_verdict = 'pursue'")
    conn.commit()
    conn.close()

    assert kpi.main([*env.base, "--check-spend"]) == 0

    spend = json.loads(capsys.readouterr().out)["spend"]
    assert spend["totalEvalCostUsd"] == 0.25
    assert spend["pursueLeads"] == 1
    assert spend["costPerPursueUsd"] == 0.25


def test_check_label_drift_reports_the_dry_run_count(env, capsys, monkeypatch):
    calls = _fake_run(monkeypatch, stdout="Dry run: 7 would need relabeling\n")

    assert kpi.main([*env.base, "--check-label-drift"]) == 0

    assert json.loads(capsys.readouterr().out)["labelDriftWouldRelabel"] == 7
    cmd, kwargs = calls[0]
    assert cmd[0] == sys.executable
    assert cmd[1].endswith("scripts/resync_labels.py")
    assert cmd[2:] == ["--dry-run"]
    assert kwargs["check"] is False and kwargs["capture_output"] is True


def test_label_drift_is_zero_when_the_dry_run_finds_nothing(monkeypatch):
    _fake_run(monkeypatch, stdout="all labels match\n")
    assert kpi._label_drift_count() == 0


def test_label_drift_is_zero_when_there_is_no_triaged_mail(monkeypatch):
    _fake_run(monkeypatch, stderr="No triaged messages to check.\n", returncode=1)
    assert kpi._label_drift_count() == 0


def test_label_drift_is_unknown_when_the_dry_run_fails(monkeypatch):
    _fake_run(monkeypatch, stderr="Traceback: boom\n", returncode=1)
    assert kpi._label_drift_count() is None


@pytest.mark.parametrize(
    "error",
    [OSError("cannot start"), subprocess.TimeoutExpired(cmd="resync_labels.py", timeout=120)],
)
def test_label_drift_is_unknown_when_the_dry_run_cannot_run(monkeypatch, error):
    _fake_run(monkeypatch, raises=error)
    assert kpi._label_drift_count() is None


def test_label_drift_is_unknown_when_the_script_is_missing(tmp_path: Path, monkeypatch):
    calls = _fake_run(monkeypatch, stdout="1 would need relabeling")
    monkeypatch.setattr(kpi, "_REPO_ROOT", tmp_path)

    assert kpi._label_drift_count() is None
    assert calls == []


_PROFILE = """\
## 2. Targeting Parameters

- Contract: **$50/hr W2** minimum
- Permanent: **~$100K base** minimum

## 3. Dealbreakers

| Signal | Verdict |
|---|---|
| **C2C-only** | stop |

## 4. House Rules
"""


def test_check_framework_compares_against_the_given_profile(env, tmp_path: Path, capsys):
    profile = tmp_path / "PROFILE.md"
    profile.write_text(_PROFILE, encoding="utf-8")

    assert kpi.main([*env.base, "--check-framework", "--claude-md", str(profile)]) == 0

    sync = json.loads(capsys.readouterr().out)["frameworkSync"]
    assert sync["claudePath"] == str(profile)
    assert sync["ok"] is False
    assert any("django" in e for e in sync["errors"])


def test_check_framework_reports_a_missing_profile(env, tmp_path: Path, capsys):
    missing = tmp_path / "nope.md"

    assert kpi.main([*env.base, "--check-framework", "--claude-md", str(missing)]) == 0

    sync = json.loads(capsys.readouterr().out)["frameworkSync"]
    assert sync == {"ok": False, "errors": [f"CLAUDE.md not found: {missing}"], "warnings": []}

