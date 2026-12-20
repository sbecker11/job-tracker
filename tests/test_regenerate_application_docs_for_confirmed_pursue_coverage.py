"""Tests for scripts/regenerate_application_docs_for_confirmed_pursue.py.

The script calls the paid LLM package generator and writes résumé and
cover-letter files. Here the generator, the repair call, the house-rule check
and both renderers are fakes, and every call gets a database and an output
root under ``tmp_path``.
"""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

import pytest

from job_tracker.pipeline.llm_apply import CallMetrics
from job_tracker.pipeline.models import JobLead
from job_tracker.pipeline.store import connect, upsert_lead

_SCRIPT_PATH = (
    Path(__file__).resolve().parents[1] / "scripts" / "regenerate_application_docs_for_confirmed_pursue.py"
)


def _load():
    saved_path = list(sys.path)
    try:
        spec = importlib.util.spec_from_file_location("_cov_regenerate_application_docs", _SCRIPT_PATH)
        module = importlib.util.module_from_spec(spec)
        assert spec.loader is not None
        spec.loader.exec_module(module)
    finally:
        sys.path[:] = saved_path
    return module


regen = _load()


class Fakes:
    """Records every call the script makes into the package generator."""

    def __init__(self, root: Path):
        self.root = root
        self.generated: list[dict] = []
        self.repaired: list[dict] = []
        self.rendered: list[dict] = []
        self.fail_for: set[str] = set()
        # title -> warnings returned for content that has not been repaired
        self.warn_for: dict[str, list[str]] = {}
        # titles whose warnings remain after the repair call
        self.unrepairable: set[str] = set()
        self.generate_cost: float | None = 0.25
        self.repair_cost: float | None = 0.05

    def generate(self, jd_text, *, company, title, model, client=None):
        self.generated.append({"jd_text": jd_text, "company": company, "title": title, "model": model})
        if title in self.fail_for:
            raise RuntimeError(f"generator down for {title}")
        content = {
            "resume": {"title": title, "repaired": False},
            "cover_letter": {"company": company, "repaired": False},
        }
        return content, [CallMetrics(step="generate", model=model, cost_usd=self.generate_cost)]

    def check(self, content, *, company):
        title = content["resume"]["title"]
        if content["resume"]["repaired"] and title not in self.unrepairable:
            return []
        return list(self.warn_for.get(title, []))

    def check_and_repair(self, content, *, company, title, model, client=None):
        """Stand-in for llm_apply.check_and_repair_content: check, one repair call, check again."""
        calls = []
        warnings = self.check(content, company=company)
        if warnings:
            content, calls = self.repair(content, issues=warnings, model=model)
            warnings = self.check(content, company=company)
        return content, warnings, calls

    def repair(self, content, *, issues, model, client=None):
        self.repaired.append({"title": content["resume"]["title"], "issues": issues, "model": model})
        fixed = {
            "resume": {**content["resume"], "repaired": True},
            "cover_letter": {**content["cover_letter"], "repaired": True},
        }
        return fixed, [CallMetrics(step="house_rule_repair", model=model, cost_usd=self.repair_cost)]

    def _render(self, kind, payload, *, company, title, out_dir, multi_lead, sibling_titles):
        self.rendered.append(
            {
                "kind": kind,
                "payload": payload,
                "company": company,
                "title": title,
                "out_dir": out_dir,
                "multi_lead": multi_lead,
                "sibling_titles": sibling_titles,
            }
        )
        assert Path(out_dir) == self.root, "renderer was pointed outside the test root"
        folder = Path(out_dir) / company / title.replace(" ", "_")
        folder.mkdir(parents=True, exist_ok=True)
        path = folder / f"{kind}.docx"
        path.write_bytes(b"fake")
        return path

    def render_resume(self, resume, **kwargs):
        return self._render("resume", resume, **kwargs)

    def render_cover_letter(self, cover_letter, **kwargs):
        return self._render("cover_letter", cover_letter, **kwargs)


@pytest.fixture
def root(tmp_path):
    r = tmp_path / "packages"
    r.mkdir()
    return r


@pytest.fixture
def db_path(tmp_path):
    return tmp_path / "leads.db"


@pytest.fixture(autouse=True)
def fakes(tmp_path, root, monkeypatch):
    """Every test runs with the fakes in place and the defaults under tmp_path."""
    f = Fakes(root)
    monkeypatch.setattr(regen, "DEFAULT_OUTPUT_ROOT", tmp_path / "default-root")
    monkeypatch.setattr(regen, "DEFAULT_DB_PATH", tmp_path / "default-leads.db")
    monkeypatch.setattr(regen, "_generate_content", f.generate)
    monkeypatch.setattr(regen, "check_and_repair_content", f.check_and_repair)
    monkeypatch.setattr(regen, "content_is_empty", lambda content: False)
    monkeypatch.setattr(regen, "fit_resume_to_pages", lambda content, path, **kw: (content, path, [], []))
    monkeypatch.setattr(regen, "render_resume", f.render_resume)
    monkeypatch.setattr(regen, "render_cover_letter", f.render_cover_letter)
    return f


def _add_lead(
    db_path: Path,
    company: str,
    title: str,
    *,
    verdict: str = "pursue",
    llm_verdict: str | None = "pursue",
    jd_text: str = "python aws",
) -> None:
    conn = connect(db_path)
    lead = JobLead(
        company=company,
        title=title,
        source_message_id=f"m-{company}-{title}",
        source_label="test",
        jd_text=jd_text,
        verdict=verdict,
    )
    upsert_lead(conn, lead)
    conn.execute("UPDATE job_leads SET llm_verdict = ? WHERE normalized_key = ?", (llm_verdict, lead.normalized_key))
    conn.commit()
    conn.close()


def _seed(db_path: Path) -> None:
    _add_lead(db_path, "Globex", "Chemist", jd_text="chemistry jd")
    _add_lead(db_path, "Acme", "Data Engineer", jd_text="data jd")
    _add_lead(db_path, "Acme", "Analyst", jd_text="analyst jd")
    # Not selected: LLM said pass, keyword verdict is not pursue, no LLM verdict yet, no JD text.
    _add_lead(db_path, "Initech", "Tester", llm_verdict="pass")
    _add_lead(db_path, "Initech", "Clerk", verdict="review")
    _add_lead(db_path, "Initech", "Planner", llm_verdict=None)
    _add_lead(db_path, "Initech", "Writer", jd_text="")


def _run(db_path: Path, root: Path, *flags: str) -> int:
    return regen.main(["--db", str(db_path), "--output-root", str(root), "--model", "fake-model", *flags])


def test_dry_run_lists_leads_and_calls_nothing(db_path, root, fakes, capsys):
    _seed(db_path)

    assert _run(db_path, root, "--dry-run") == 0

    out = capsys.readouterr().out
    assert out.splitlines() == [
        "3 confirmed-pursue leads to regenerate application docs for.",
        "  - Acme / Analyst",
        "  - Acme / Data Engineer",
        "  - Globex / Chemist",
    ]
    assert fakes.generated == [] and fakes.rendered == []
    assert list(root.iterdir()) == []


def test_limit_keeps_only_the_first_leads(db_path, root, fakes, capsys):
    _seed(db_path)

    assert _run(db_path, root, "--dry-run", "--limit", "2") == 0

    out = capsys.readouterr().out
    assert "2 confirmed-pursue leads" in out
    assert "Globex" not in out


def test_regenerates_each_lead_and_totals_the_cost(db_path, root, fakes, capsys):
    _seed(db_path)

    assert _run(db_path, root) == 0

    out = capsys.readouterr().out
    assert "[1/3] Acme / Analyst ..." in out
    assert "[3/3] Globex / Chemist ..." in out
    assert out.count("    -> resume.docx, cover_letter.docx  ($0.2500)") == 3
    assert "warnings" not in out
    assert out.rstrip().endswith("Done. regenerated: 3  errors: 0  total LLM cost: $0.75")

    assert [(g["company"], g["title"], g["jd_text"], g["model"]) for g in fakes.generated] == [
        ("Acme", "Analyst", "analyst jd", "fake-model"),
        ("Acme", "Data Engineer", "data jd", "fake-model"),
        ("Globex", "Chemist", "chemistry jd", "fake-model"),
    ]
    assert fakes.repaired == []
    assert [(r["kind"], r["title"]) for r in fakes.rendered] == [
        ("resume", "Analyst"),
        ("cover_letter", "Analyst"),
        ("resume", "Data Engineer"),
        ("cover_letter", "Data Engineer"),
        ("resume", "Chemist"),
        ("cover_letter", "Chemist"),
    ]
    # The renderer gets the matching half of the generated content, and is
    # told about the company's other roles.
    first_resume, first_cover = fakes.rendered[0], fakes.rendered[1]
    assert first_resume["payload"] == {"title": "Analyst", "repaired": False}
    assert first_cover["payload"] == {"company": "Acme", "repaired": False}
    assert first_resume["multi_lead"] is True and first_resume["sibling_titles"] == ("Data Engineer",)
    chemist = fakes.rendered[4]
    assert chemist["multi_lead"] is False and chemist["sibling_titles"] == ()
    assert (root / "Globex" / "Chemist" / "resume.docx").is_file()
    assert (root / "Acme" / "Data_Engineer" / "cover_letter.docx").is_file()


def test_house_rule_warnings_trigger_one_repair_call(db_path, root, fakes, capsys):
    _add_lead(db_path, "Acme", "Analyst")
    _add_lead(db_path, "Acme", "Data Engineer")
    fakes.warn_for = {"Analyst": ["banned term found: 'x'"], "Data Engineer": ["states a rate"]}
    fakes.unrepairable = {"Data Engineer"}

    assert _run(db_path, root) == 0

    out = capsys.readouterr().out
    assert fakes.repaired == [
        {"title": "Analyst", "issues": ["banned term found: 'x'"], "model": "fake-model"},
        {"title": "Data Engineer", "issues": ["states a rate"], "model": "fake-model"},
    ]
    # The repaired content is what gets rendered, and the repair call's cost is added in.
    assert all(r["payload"]["repaired"] is True for r in fakes.rendered)
    lines = [line for line in out.splitlines() if line.startswith("    -> ")]
    assert lines == [
        "    -> resume.docx, cover_letter.docx  ($0.3000)",
        "    -> resume.docx, cover_letter.docx  ($0.3000)  ⚠ warnings: ['states a rate']",
    ]
    assert out.rstrip().endswith("Done. regenerated: 2  errors: 0  total LLM cost: $0.60")


def test_one_failing_lead_does_not_stop_the_batch(db_path, root, fakes, capsys):
    _seed(db_path)
    fakes.fail_for = {"Data Engineer"}

    assert _run(db_path, root) == 0

    out = capsys.readouterr().out
    assert "    ERROR: generator down for Data Engineer" in out
    assert out.rstrip().endswith("Done. regenerated: 2  errors: 1  total LLM cost: $0.50")
    assert [r["title"] for r in fakes.rendered if r["kind"] == "resume"] == ["Analyst", "Chemist"]
    assert not (root / "Acme" / "Data_Engineer").exists()


def test_unknown_cost_counts_as_zero(db_path, root, fakes, capsys):
    _add_lead(db_path, "Acme", "Analyst")
    fakes.generate_cost = None

    assert _run(db_path, root) == 0

    out = capsys.readouterr().out
    assert "($0.0000)" in out
    assert out.rstrip().endswith("Done. regenerated: 1  errors: 0  total LLM cost: $0.00")


def test_no_confirmed_pursue_leads_means_nothing_to_do(db_path, root, fakes, capsys):
    _add_lead(db_path, "Initech", "Tester", llm_verdict="pass")

    assert _run(db_path, root) == 0

    out = capsys.readouterr().out
    assert "0 confirmed-pursue leads to regenerate application docs for." in out
    assert out.rstrip().endswith("Done. regenerated: 0  errors: 0  total LLM cost: $0.00")
    assert fakes.generated == []
    assert list(root.iterdir()) == []


def test_lead_flag_regenerates_only_named_leads_whatever_their_verdict(db_path, root, fakes, capsys):
    _seed(db_path)

    assert _run(db_path, root, "--lead", "initech::tester", "--lead", "acme::analyst") == 0

    assert [(g["company"], g["title"]) for g in fakes.generated] == [("Acme", "Analyst"), ("Initech", "Tester")]


def test_lead_flag_stops_when_a_named_lead_has_no_stored_job_description(db_path, root, fakes, capsys):
    _seed(db_path)

    assert _run(db_path, root, "--lead", "initech::writer", "--lead", "acme::analyst") == 2

    assert fakes.generated == []
    assert "initech::writer" in capsys.readouterr().err
