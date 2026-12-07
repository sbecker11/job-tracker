"""Tests for scripts/extract_required_skills.py.

The script's defaults are the real leads database, a paid LLM, and (with no
flag to change it) the real résumé folder for `RequiredSkills.docx`. So every
test here: passes `--db` under `tmp_path`; points the script's
`DEFAULT_OUTPUT_ROOT` at `tmp_path` through an autouse fixture; and replaces
`extract_required_skills` (the only LLM call) with a fake.
"""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

import pytest
from docx import Document

from job_tracker.pipeline import db_lock
from job_tracker.pipeline.models import JobConversation, JobLead
from job_tracker.pipeline.required_skills import LeadSkill, SkillExtraction, input_hash, save_extraction
from job_tracker.pipeline.store import add_job_conversation, connect, upsert_lead

_SCRIPT_PATH = Path(__file__).resolve().parents[1] / "scripts" / "extract_required_skills.py"
_MODULE_NAME = "scrllm_extract_required_skills_script"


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

# Longer than the script's 400-character floor, with no dealbreaker stack in it.
_JD = "We build Python and PySpark data pipelines on AWS with Airflow, dbt, Kafka and PostgreSQL. " * 6
_TITLE = "Senior Software Engineer"


class _FakeExtract:
    """Stands in for `required_skills.extract_required_skills`; no LLM call."""

    def __init__(self, *, cost: float | None = 0.25, fail_for: tuple[str, ...] = (), no_skills_for: tuple[str, ...] = ()):
        self.cost = cost
        self.fail_for = fail_for
        self.no_skills_for = no_skills_for
        self.calls: list[dict] = []

    def __call__(self, *, job_key, company, title, jd_text, messages, model):
        self.calls.append(
            {"job_key": job_key, "company": company, "title": title, "jd_text": jd_text, "messages": messages, "model": model}
        )
        if company in self.fail_for:
            raise RuntimeError(f"no usable reply for {company}")
        skills = []
        if company not in self.no_skills_for:
            skills = [
                LeadSkill("Python", "Python", "language", "required", 5.0, "jd", "strong Python"),
                LeadSkill("Airflow", "Airflow", "data", "required", None, "jd", "Airflow"),
                LeadSkill("dbt", "dbt", "data", "preferred", None, "message", "dbt a plus"),
            ]
        return SkillExtraction(
            job_key=job_key,
            role_family="data",
            seniority="senior",
            years_required=5.0,
            engagement={"employment": "full_time", "remote": "remote"},
            skills=skills,
            model=model,
            cost_usd=self.cost,
            input_hash=input_hash(jd_text, messages),
        )


@pytest.fixture(autouse=True)
def _sandbox(tmp_path, monkeypatch):
    """Package folders resolve under tmp_path, and an unexpected LLM call fails the test."""
    monkeypatch.setattr(script, "DEFAULT_OUTPUT_ROOT", tmp_path / "packages")
    monkeypatch.setattr("job_tracker.pipeline.llm_apply.DEFAULT_OUTPUT_ROOT", tmp_path / "packages")

    def _unexpected(**_kwargs):
        raise AssertionError("extract_required_skills was called without a fake")

    monkeypatch.setattr(script, "extract_required_skills", _unexpected)


@pytest.fixture
def db_path(tmp_path) -> Path:
    path = tmp_path / "leads.db"
    connect(path).close()
    return path


def _seed(db_path: Path, company: str, title: str = _TITLE, *, status: str = "new", jd_text: str = _JD) -> str:
    conn = connect(db_path)
    lead = JobLead(
        company=company,
        title=title,
        source_message_id=f"m-{company}-{title}",
        source_label="single-jd",
        jd_text=jd_text,
        status=status,
    )
    upsert_lead(conn, lead)
    conn.close()
    return lead.normalized_key


def _args(db_path: Path, *extra: str) -> list[str]:
    return ["--db", str(db_path), "--model", "fake-model", "--workers", "1", *extra]


def _skill_rows(db_path: Path) -> dict[str, list[tuple[str, str]]]:
    conn = connect(db_path)
    out: dict[str, list[tuple[str, str]]] = {}
    for key, canonical, importance in conn.execute(
        "SELECT job_key, canonical, importance FROM lead_skills ORDER BY job_key, canonical"
    ):
        out.setdefault(key, []).append((canonical, importance))
    conn.close()
    return out


def _extraction_keys(db_path: Path) -> list[str]:
    conn = connect(db_path)
    keys = [r[0] for r in conn.execute("SELECT job_key FROM lead_skill_extractions ORDER BY job_key")]
    conn.close()
    return keys


# --- helpers ---------------------------------------------------------------


def test_candidates_keeps_wheelhouse_leads_with_a_real_jd(db_path):
    _seed(db_path, "Acme")
    _seed(db_path, "Globex", "Engineering Manager")  # not a target role
    _seed(db_path, "Initech", jd_text="Too short to be a real JD.")
    _seed(db_path, "Umbrella", status="deleted")
    conn = connect(db_path)

    leads = script._candidates(conn, [])
    conn.close()

    assert leads == [
        {"key": "acme::senior software engineer", "company": "Acme", "title": _TITLE, "status": "new", "jd": _JD}
    ]


def test_candidates_with_explicit_keys_skips_the_wheelhouse_filter(db_path):
    _seed(db_path, "Acme")
    manager_key = _seed(db_path, "Globex", "Engineering Manager")
    short_key = _seed(db_path, "Initech", jd_text="Too short to be a real JD.")
    conn = connect(db_path)

    leads = script._candidates(conn, [manager_key, short_key])
    conn.close()

    # The named non-wheelhouse lead is included; the short-JD one still is not.
    assert [x["key"] for x in leads] == [manager_key]


def test_sample_takes_half_open_half_closed_spread_through_the_list():
    open_leads = [{"key": f"o{i}", "status": "applied"} for i in range(6)]
    closed_leads = [{"key": f"c{i}", "status": "skipped"} for i in range(4)]

    picked = script._sample(open_leads + closed_leads, 4)

    assert [x["key"] for x in picked] == ["o0", "o3", "c0", "c2"]
    # Odd N: the extra one goes to the open half.
    assert [x["key"] for x in script._sample(open_leads + closed_leads, 3)] == ["o0", "o3", "c0"]


def test_sample_fills_from_closed_leads_when_there_are_no_open_ones():
    closed_leads = [{"key": f"c{i}", "status": "rejected"} for i in range(3)]

    assert [x["key"] for x in script._sample(closed_leads, 2)] == ["c0", "c1"]
    assert script._sample([], 5) == []
    assert script._sample(closed_leads, 0) == []


# --- dry run ---------------------------------------------------------------


def test_dry_run_lists_leads_with_predicted_cost_and_writes_nothing(db_path, tmp_path, monkeypatch, capsys):
    _seed(db_path, "Acme", status="applied")
    _seed(db_path, "Globex")
    _seed(db_path, "Initech", "Engineering Manager")
    seen: list[tuple[str, list[str], str]] = []

    def fake_cost(jd, messages, *, model):
        seen.append((jd, messages, model))
        return 0.5

    monkeypatch.setattr(script, "predicted_cost", fake_cost)

    rc = script.main(_args(db_path))

    out = capsys.readouterr().out
    assert rc == 0
    assert "2 wheelhouse leads; 2 to extract; predicted ~$1.00 on fake-model" in out
    assert f"  [applied] Acme — {_TITLE}" in out
    assert f"  [new] Globex — {_TITLE}" in out
    assert "Initech" not in out
    assert "Dry run. Re-run with --apply to extract." in out
    assert seen == [(_JD, [], "fake-model"), (_JD, [], "fake-model")]
    assert _skill_rows(db_path) == {}
    assert not (tmp_path / "packages").exists()


def test_dry_run_truncates_a_long_list_after_forty(db_path, capsys):
    for i in range(42):
        _seed(db_path, f"Company{i:02d}")

    rc = script.main(_args(db_path))

    out = capsys.readouterr().out
    assert rc == 0
    assert "42 wheelhouse leads; 42 to extract" in out
    assert out.count(f" — {_TITLE}") == 40
    assert "  … and 2 more" in out


def test_sample_and_limit_narrow_the_dry_run(db_path, capsys):
    for i in range(4):
        _seed(db_path, f"Open{i}", status="applied")
    for i in range(4):
        _seed(db_path, f"Closed{i}", status="skipped")

    rc = script.main(_args(db_path, "--sample", "4", "--limit", "3"))

    out = capsys.readouterr().out
    assert rc == 0
    assert "4 wheelhouse leads; 3 to extract" in out
    assert out.count(f" — {_TITLE}") == 3
    assert "[skipped] Closed0" in out and "[applied] Open0" in out


def test_unchanged_inputs_are_skipped_unless_forced(db_path, monkeypatch, capsys):
    key = _seed(db_path, "Acme")
    conn = connect(db_path)
    add_job_conversation(
        conn,
        JobConversation(job_key=key, message_id="msg-1", direction="inbound", body_text="Must have Snowflake too."),
    )
    save_extraction(
        conn,
        SkillExtraction(
            job_key=key,
            role_family="data",
            seniority="senior",
            years_required=None,
            engagement={},
            input_hash=input_hash(_JD, ["Must have Snowflake too."]),
        ),
    )
    conn.close()

    assert script.main(_args(db_path)) == 0
    assert "1 wheelhouse leads; 0 to extract" in capsys.readouterr().out

    # Nothing to do on --apply either: no LLM call (the autouse fake would fail the test).
    assert script.main(_args(db_path, "--apply")) == 0
    assert "Done. Spent ~$0.00; wrote 0 RequiredSkills.docx files; 0 failed." in capsys.readouterr().out

    fake = _FakeExtract()
    monkeypatch.setattr(script, "extract_required_skills", fake)
    assert script.main(_args(db_path, "--apply", "--force", "--no-docx")) == 0
    assert "1 wheelhouse leads; 1 to extract" in capsys.readouterr().out
    assert fake.calls[0]["messages"] == ["Must have Snowflake too."]
    assert _skill_rows(db_path)[key] == [("Airflow", "required"), ("Python", "required"), ("dbt", "preferred")]


# --- apply -----------------------------------------------------------------


def test_apply_saves_skills_and_writes_docx_only_into_existing_folders(db_path, tmp_path, monkeypatch, capsys):
    acme = _seed(db_path, "Acme")
    globex = _seed(db_path, "Globex")
    initech = _seed(db_path, "Initech")
    acme_folder = tmp_path / "packages" / "Acme" / "Senior_Software_Engineer"
    acme_folder.mkdir(parents=True)
    initech_folder = tmp_path / "packages" / "Initech" / "Senior_Software_Engineer"
    initech_folder.mkdir(parents=True)
    fake = _FakeExtract(cost=0.25, no_skills_for=("Initech",))
    monkeypatch.setattr(script, "extract_required_skills", fake)

    rc = script.main(_args(db_path, "--apply"))

    out = capsys.readouterr().out
    assert rc == 0
    assert "3 wheelhouse leads; 3 to extract" in out
    assert "Dry run" not in out
    assert f"Acme — {_TITLE}: 2 required, 1 preferred" in out
    assert f"Initech — {_TITLE}: 0 required, 0 preferred" in out
    # Acme's folder exists; Globex has none; Initech returned no skills.
    assert "Done. Spent ~$0.75; wrote 1 RequiredSkills.docx files; 0 failed." in out

    assert sorted(c["job_key"] for c in fake.calls) == sorted([acme, globex, initech])
    assert all(c["model"] == "fake-model" and c["jd_text"] == _JD for c in fake.calls)
    rows = _skill_rows(db_path)
    assert rows[acme] == [("Airflow", "required"), ("Python", "required"), ("dbt", "preferred")]
    assert rows[globex] == rows[acme]
    assert initech not in rows
    assert _extraction_keys(db_path) == sorted([acme, globex, initech])

    docx_path = acme_folder / "RequiredSkills.docx"
    assert docx_path.is_file()
    assert Document(str(docx_path)).paragraphs[0].text == f"Required skills — Acme — {_TITLE}"
    assert not (tmp_path / "packages" / "Globex").exists()
    assert list(initech_folder.iterdir()) == []


def test_create_folders_writes_the_docx_for_a_lead_with_no_folder_yet(db_path, tmp_path, monkeypatch, capsys):
    _seed(db_path, "Globex")
    monkeypatch.setattr(script, "extract_required_skills", _FakeExtract())

    rc = script.main(_args(db_path, "--apply", "--create-folders"))

    assert rc == 0
    assert "wrote 1 RequiredSkills.docx files" in capsys.readouterr().out
    assert (tmp_path / "packages" / "Globex" / "Senior_Software_Engineer" / "RequiredSkills.docx").is_file()


def test_no_docx_saves_to_the_database_but_writes_no_file(db_path, tmp_path, monkeypatch, capsys):
    key = _seed(db_path, "Acme")
    folder = tmp_path / "packages" / "Acme" / "Senior_Software_Engineer"
    folder.mkdir(parents=True)
    monkeypatch.setattr(script, "extract_required_skills", _FakeExtract(cost=None))

    rc = script.main(_args(db_path, "--apply", "--no-docx"))

    out = capsys.readouterr().out
    assert rc == 0
    # A reply with no cost recorded counts as zero spend.
    assert "Done. Spent ~$0.00; wrote 0 RequiredSkills.docx files; 0 failed." in out
    assert key in _skill_rows(db_path)
    assert list(folder.iterdir()) == []


def test_one_failed_lead_is_reported_and_the_rest_still_run(db_path, monkeypatch, capsys):
    acme = _seed(db_path, "Acme")
    globex = _seed(db_path, "Globex")
    monkeypatch.setattr(script, "extract_required_skills", _FakeExtract(fail_for=("Acme",)))

    rc = script.main(_args(db_path, "--apply", "--no-docx"))

    out = capsys.readouterr().out
    assert rc == 0
    assert f"Acme — {_TITLE}: failed: no usable reply for Acme" in out
    assert "Done. Spent ~$0.25; wrote 0 RequiredSkills.docx files; 1 failed." in out
    assert _extraction_keys(db_path) == [globex]
    assert acme not in _skill_rows(db_path)


class _LazyFuture:
    def __init__(self, fn, arg):
        self._fn, self._arg = fn, arg

    def result(self):
        return self._fn(self._arg)


class _LazyPool:
    """Runs each submitted call only when its result is read, in submission
    order, so "work not started yet when the budget ran out" is deterministic."""

    def __init__(self, max_workers):
        self.max_workers = max_workers

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def submit(self, fn, arg):
        return _LazyFuture(fn, arg)


def test_max_cost_stops_before_starting_any_further_lead(db_path, monkeypatch, capsys):
    first = _seed(db_path, "Acme")
    _seed(db_path, "Globex")
    _seed(db_path, "Initech")
    fake = _FakeExtract(cost=6.0)
    monkeypatch.setattr(script, "extract_required_skills", fake)
    monkeypatch.setattr(script, "ThreadPoolExecutor", _LazyPool)
    monkeypatch.setattr(script, "as_completed", lambda futures: list(futures))

    rc = script.main(_args(db_path, "--apply", "--no-docx", "--max-cost", "5"))

    out = capsys.readouterr().out
    assert rc == 0
    assert out.count("Stopping: spend $6.00 reached --max-cost $5.00") == 1
    assert "Done. Spent ~$6.00; wrote 0 RequiredSkills.docx files; 0 failed." in out
    assert [c["job_key"] for c in fake.calls] == [first]
    assert _extraction_keys(db_path) == [first]


# --- --lock ----------------------------------------------------------------


def test_lock_is_taken_and_released_around_each_write(db_path, tmp_path, monkeypatch, capsys):
    key = _seed(db_path, "Acme")
    lock_path = tmp_path / "locks" / "db.lock"
    monkeypatch.setattr(script, "extract_required_skills", _FakeExtract())

    rc = script.main(_args(db_path, "--apply", "--no-docx", "--lock", str(lock_path), "--lock-wait", "0"))

    assert rc == 0
    assert "1 failed" not in capsys.readouterr().out
    assert _extraction_keys(db_path) == [key]
    # Released afterwards: a fresh attempt gets the lock straight away.
    handle = db_lock.try_acquire(lock_path)
    assert handle is not None
    db_lock.release(handle)


def test_busy_lock_raises_and_nothing_is_saved(db_path, tmp_path, monkeypatch):
    _seed(db_path, "Acme")
    lock_path = tmp_path / "db.lock"
    monkeypatch.setattr(script, "extract_required_skills", _FakeExtract())
    held = db_lock.try_acquire(lock_path)
    assert held is not None
    try:
        with pytest.raises(RuntimeError, match="could not acquire"):
            script.main(_args(db_path, "--apply", "--no-docx", "--lock", str(lock_path), "--lock-wait", "0"))
    finally:
        db_lock.release(held)

    assert _extraction_keys(db_path) == []
    assert _skill_rows(db_path) == {}


def test_busy_lock_stops_the_llm_calls_still_queued(db_path, tmp_path, monkeypatch):
    # A result that cannot be saved ends the run. The leads queued behind it
    # must not be sent to the paid LLM on the way out: nothing would save them.
    import threading

    for n in range(6):
        _seed(db_path, f"Company{n}")
    lock_path = tmp_path / "db.lock"
    never = threading.Event()

    class _SlowAfterFirst(_FakeExtract):
        def __call__(self, **kwargs):
            if self.calls:
                never.wait(timeout=0.3)  # an LLM call takes time; the first one is back already
            return super().__call__(**kwargs)

    fake = _SlowAfterFirst()
    monkeypatch.setattr(script, "extract_required_skills", fake)
    held = db_lock.try_acquire(lock_path)
    assert held is not None
    try:
        with pytest.raises(RuntimeError, match="could not acquire"):
            script.main(_args(db_path, "--apply", "--no-docx", "--lock", str(lock_path), "--lock-wait", "0"))
    finally:
        db_lock.release(held)

    # The first call, and at most the one already in flight when the save failed.
    assert len(fake.calls) <= 2
    assert _extraction_keys(db_path) == []
