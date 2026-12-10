"""Tests for scripts/analyze_skills.py.

The script's defaults are the real leads database, the repo's `var/skills`
caches and page, a paid LLM, and the candidate profile in the home directory.
So every test here: passes `--db` and `--out` under `tmp_path`; points the
caches (and with them the run lock) at `tmp_path` through an autouse fixture;
replaces `run_merge` / `run_match` (the LLM steps) and
`_load_candidate_profile` with fakes; and only ever gives `--copy-to` a path
under `tmp_path`.
"""

from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path

import pytest

from job_tracker.pipeline import db_lock
from job_tracker.pipeline import skills_analysis as sa
from job_tracker.pipeline.required_skills import LeadSkill, SkillExtraction, save_extraction
from job_tracker.pipeline.store import connect

_SCRIPT_PATH = Path(__file__).resolve().parents[1] / "scripts" / "analyze_skills.py"
_MODULE_NAME = "scrllm_analyze_skills_script"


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


class _Recorder:
    """Fake for `run_merge` / `run_match`: records the call, fills the temp
    cache the way the real step would, and returns a made-up spend."""

    def __init__(self, cost: float, fill):
        self.cost = cost
        self.fill = fill
        self.calls: list[dict] = []

    def __call__(self, names, **kwargs):
        self.calls.append({"names": set(names), **kwargs})
        self.fill(names)
        return self.cost


@pytest.fixture(autouse=True)
def sandbox(tmp_path, monkeypatch):
    cache_dir = tmp_path / "skills"
    map_cache = cache_dir / "skill_map.json"
    match_cache = cache_dir / "skill_match.json"
    # The library functions read their own module's constants; the script has
    # its own copy of MAP_CACHE (used for the lock path and one read).
    monkeypatch.setattr(sa, "MAP_CACHE", map_cache)
    monkeypatch.setattr(sa, "MATCH_CACHE", match_cache)
    monkeypatch.setattr(script, "MAP_CACHE", map_cache)
    monkeypatch.setattr(script, "_load_candidate_profile", lambda: "(made-up profile)")

    def fill_map(names):
        cache = sa._read(map_cache)
        for n in names:
            cache[n.lower()] = {"standard": "API Design" if n.startswith("API") else n, "category": ""}
        sa._write(map_cache, cache)

    def fill_match(standards):
        cache = sa._read(match_cache)
        for s in standards:
            cache[s] = {"status": "met_client", "evidence": "made-up evidence", "close": ""}
        sa._write(match_cache, cache)

    merge = _Recorder(0.25, fill_map)
    match = _Recorder(0.5, fill_match)
    monkeypatch.setattr(script, "run_merge", merge)
    monkeypatch.setattr(script, "run_match", match)

    class Sandbox:
        pass

    box = Sandbox()
    box.cache_dir, box.map_cache, box.match_cache = cache_dir, map_cache, match_cache
    box.merge, box.match = merge, match
    box.db = tmp_path / "leads.db"
    box.out = tmp_path / "site" / "skills-analysis.html"
    box.args = ["--db", str(box.db), "--out", str(box.out), "--model", "fake-model"]
    box.lock = cache_dir / ".analyze.lock"
    return box


def _lead(conn, key: str, family: str, skills: list[tuple[str, str, str]]) -> None:
    conn.execute(
        "INSERT INTO job_leads (normalized_key, company, title, status) VALUES (?, ?, 'Data Engineer', 'new')",
        (key, key.title()),
    )
    save_extraction(
        conn,
        SkillExtraction(
            job_key=key,
            role_family=family,
            seniority="senior",
            years_required=None,
            engagement={},
            skills=[LeadSkill(n, n, c, imp, None, "jd", "") for n, c, imp in skills],
        ),
    )


def _seed(db_path: Path) -> None:
    conn = connect(db_path)
    _lead(conn, "acme", "data", [("Python", "language", "required"), ("API Development", "architecture", "required"), ("dbt", "data", "required")])
    _lead(conn, "globex", "ml_ai", [("Python", "language", "required"), ("API Design", "architecture", "preferred"), ("Kubernetes", "devops", "required")])
    conn.close()


def _page_data(path: Path) -> dict:
    html = path.read_text(encoding="utf-8")
    start = html.index('<script type="application/json" id="data">') + len('<script type="application/json" id="data">')
    return json.loads(html[start : html.index("</script>", start)].replace("<\\/", "</"))


def test_dry_run_reports_pending_work_and_builds_the_page_without_llm_steps(sandbox, capsys):
    _seed(sandbox.db)

    rc = script.main(list(sandbox.args))

    out = capsys.readouterr().out
    assert rc == 0
    assert "2 leads, 5 skill names; 5 not merged yet" in out
    assert "5 standard skills; 5 not matched against the profile yet" in out
    assert "LLM spend" not in out
    assert f"Wrote {sandbox.out}" in out
    assert "Copied to" not in out
    assert sandbox.merge.calls == [] and sandbox.match.calls == []
    # A dry run takes no lock and leaves the caches alone.
    assert not sandbox.cache_dir.exists()

    data = _page_data(sandbox.out)
    assert data["leads"] == 2
    assert data["families"] == {"data": 1, "ml_ai": 1}
    by_skill = {s["skill"]: s for s in data["skills"]}
    assert set(by_skill) == {"Python", "API Development", "API Design", "dbt", "Kubernetes"}
    assert by_skill["Python"]["status"] == "unmapped"
    assert by_skill["Python"]["by"] == {"data": [1, 0], "ml_ai": [1, 0]}


def test_apply_runs_merge_and_match_then_builds_and_copies_the_page(sandbox, tmp_path, capsys):
    _seed(sandbox.db)
    copy_to = tmp_path / "copies" / "Skills_Analysis.html"
    copy_to.parent.mkdir()

    rc = script.main(sandbox.args + ["--apply", "--copy-to", str(copy_to)])

    out = capsys.readouterr().out
    assert rc == 0
    assert "2 leads, 5 skill names; 5 not merged yet" in out
    # "API Development" was merged into "API Design" before matching.
    assert "4 standard skills; 4 not matched against the profile yet" in out
    assert "LLM spend ~$0.75" in out
    assert f"Wrote {sandbox.out}" in out
    assert f"Copied to {copy_to}" in out

    (merge_call,) = sandbox.merge.calls
    assert merge_call["names"] == {"Python", "API Development", "API Design", "dbt", "Kubernetes"}
    assert merge_call["model"] == "fake-model"
    assert merge_call["counts"]["Python"] == 2 and merge_call["counts"]["dbt"] == 1
    (match_call,) = sandbox.match.calls
    assert match_call["names"] == {"Python", "API Design", "dbt", "Kubernetes"}
    assert match_call["profile"] == "(made-up profile)"
    assert match_call["model"] == "fake-model"

    assert copy_to.read_bytes() == sandbox.out.read_bytes()
    by_skill = {s["skill"]: s for s in _page_data(sandbox.out)["skills"]}
    assert set(by_skill) == {"Python", "API Design", "dbt", "Kubernetes"}
    assert by_skill["API Design"]["by"] == {"data": [1, 0], "ml_ai": [0, 1]}
    assert by_skill["dbt"]["status"] == "met_client"
    assert sandbox.lock.exists()


def test_apply_with_everything_already_cached_spends_nothing(sandbox, capsys):
    _seed(sandbox.db)
    assert script.main(sandbox.args + ["--apply"]) == 0
    capsys.readouterr()
    sandbox.merge.calls.clear()
    sandbox.match.calls.clear()

    rc = script.main(sandbox.args + ["--apply"])

    out = capsys.readouterr().out
    assert rc == 0
    assert "2 leads, 5 skill names; 0 not merged yet" in out
    assert "4 standard skills; 0 not matched against the profile yet" in out
    assert "LLM spend ~$0.00" in out
    assert sandbox.merge.calls == [] and sandbox.match.calls == []


def test_apply_skips_when_another_run_holds_the_lock(sandbox, capsys):
    _seed(sandbox.db)
    held = db_lock.try_acquire(sandbox.lock)
    assert held is not None
    try:
        rc = script.main(sandbox.args + ["--apply"])
    finally:
        db_lock.release(held)

    out = capsys.readouterr().out
    assert rc == 0
    assert out.strip() == "Another analyze_skills run is in progress; skipping."
    assert sandbox.merge.calls == [] and sandbox.match.calls == []
    assert not sandbox.out.exists()


def test_empty_database_still_writes_an_empty_page_and_copy_works_on_a_dry_run(sandbox, tmp_path, capsys):
    connect(sandbox.db).close()
    copy_to = tmp_path / "Skills_Analysis.html"

    rc = script.main(sandbox.args + ["--copy-to", str(copy_to)])

    out = capsys.readouterr().out
    assert rc == 0
    assert "0 leads, 0 skill names; 0 not merged yet" in out
    assert "0 standard skills; 0 not matched against the profile yet" in out
    assert f"Copied to {copy_to}" in out
    data = _page_data(sandbox.out)
    assert data["leads"] == 0 and data["skills"] == []
    assert copy_to.read_text(encoding="utf-8") == sandbox.out.read_text(encoding="utf-8")
    assert "Skills analysis" in copy_to.read_text(encoding="utf-8")
