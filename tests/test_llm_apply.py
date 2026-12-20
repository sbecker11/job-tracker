"""Tests for LLM-driven JD evaluation + résumé/cover-letter generation
(pipeline/llm_apply.py).

No real Anthropic API calls are made here — the client is always a fake
stand-in so the test suite runs offline and free of charge. The candidate
profile is also faked via an autouse fixture so tests don't depend on
~/CLAUDE.md existing on the machine running them.
"""

from __future__ import annotations

import json

import pytest
from docx import Document

from job_tracker.pipeline import llm_apply


class _FakeBlock:
    def __init__(self, text: str):
        self.type = "text"
        self.text = text


class _FakeUsage:
    def __init__(self, input_tokens: int, output_tokens: int):
        self.input_tokens = input_tokens
        self.output_tokens = output_tokens


class _FakeMessage:
    def __init__(self, text: str, input_tokens: int, output_tokens: int):
        self.content = [_FakeBlock(text)]
        self.usage = _FakeUsage(input_tokens, output_tokens)


class _FakeClient:
    """Stands in for anthropic.Anthropic. Scripted with a queue of responses
    consumed in call order, so multi-call flows (JSON repair, house-rule
    repair, evaluate-then-generate) can be tested deterministically."""

    def __init__(self, responses: list | None = None, error: Exception | None = None):
        # Each item is either a raw text string (defaults: 100 in / 50 out
        # tokens) or an (text, input_tokens, output_tokens) tuple.
        self.responses = list(responses or [])
        self.error = error
        self.calls: list[dict] = []
        self.messages = self

    def create(self, **kwargs):
        self.calls.append(kwargs)
        if self.error is not None:
            raise self.error
        if not self.responses:
            raise AssertionError("FakeClient ran out of scripted responses")
        item = self.responses.pop(0)
        if isinstance(item, tuple):
            text, input_tokens, output_tokens = item
        else:
            text, input_tokens, output_tokens = item, 100, 50
        return _FakeMessage(text, input_tokens, output_tokens)


@pytest.fixture(autouse=True)
def fake_profile(monkeypatch, tmp_path):
    """Point the module at a small throwaway candidate profile for every
    test, so nothing here depends on ~/CLAUDE.md existing."""
    profile_path = tmp_path / "CLAUDE.md"
    profile_path.write_text("FAKE CANDIDATE PROFILE FOR TESTS", encoding="utf-8")
    monkeypatch.setattr(llm_apply, "_CANDIDATE_PROFILE_PATH", profile_path)
    return profile_path


_EVAL_PAYLOAD_PURSUE = json.dumps(
    {
        "job_summary": "A backend role building agentic AI systems.",
        "dealbreaker_checks": [{"check": "Banned stack", "status": "clean", "notes": "Python/TypeScript only."}],
        "skills_alignment": [{"requirement": "Python", "evidence": "Years of Python work.", "strength": "strong"}],
        "match_pct": 85,
        "flags": ["Title reads senior but scope may be mid-level."],
        "structural_verdict": "JD structure matches resume",
        "next_step": "",
        "verdict": "pursue",
        "rationale": "Strong overall fit.",
        "framing_guidance": ["Lead with the agentic-AI throughline."],
        "cover_letter_strategy": "Frame the agentic-AI throughline as the core narrative.",
        "interview_prep": ["Open with the agentic-AI project as the go-to example."],
    }
)

_EVAL_PAYLOAD_PASS = json.dumps(
    {
        "job_summary": "A frontend-heavy role on a small team.",
        "dealbreaker_checks": [
            {"check": "Banned stack", "status": "fail", "notes": "Angular required as sole frontend framework."}
        ],
        "skills_alignment": [],
        "match_pct": 10,
        "flags": [],
        "structural_verdict": "JD structure does not match resume",
        "next_step": "",
        "verdict": "pass",
        "rationale": "Dealbreaker fires.",
        "framing_guidance": [],
        "cover_letter_strategy": "",
        "interview_prep": [],
    }
)

_CLEAN_CONTENT = {
    "resume": {
        "positioning_line": "Senior Software Engineer",
        "summary": "A summary.",
        "skills": ["Python", "React"],
        "experience": [
            {"employer": "HomePortfolio", "dates": "1997-2002", "role_note": "CTO", "bullets": ["Did things."], "subsections": []},
            {"employer": "Spexture (Independent Consulting)", "dates": "2019-present", "role_note": None, "bullets": ["Built things."], "subsections": [
                {"heading": "Spexture Portfolio Projects", "bullets": ["Built linkage-engine."]},
            ]},
            {"employer": "SeniorLink (now Careforth)", "dates": "02/2017 – 11/2019", "role_note": "Senior Data Engineer", "bullets": ["Ran pipelines."], "subsections": []},
            {"employer": "BigR.io", "dates": "09/2016 – 02/2017", "role_note": "Senior Software Engineer", "bullets": ["Built a service."], "subsections": []},
            {"employer": "ClipFile", "dates": "01/2011 – 02/2017", "role_note": "Co-founder", "bullets": ["Built a product."], "subsections": []},
            {"employer": "Sierra Vista Group", "dates": "12/2002 – 12/2011", "role_note": "Co-founder and Technical Lead", "bullets": ["Led clients."], "subsections": []},
        ],
        "education": ["PhD, Computer Vision — MIT Media Lab"],
    },
    "cover_letter": {
        "salutation": "Dear Hiring Team,",
        "paragraphs": ["I am excited to apply.", "I have relevant experience."],
    },
}


# --- evaluate_lead ---------------------------------------------------------


def test_evaluate_lead_parses_response_and_computes_metrics():
    client = _FakeClient(responses=[(_EVAL_PAYLOAD_PURSUE, 1000, 200)])
    result = llm_apply.evaluate_lead("some JD text", company="Acme", title="Engineer", model="grok-4.7", client=client)

    assert result.verdict == "pursue"
    assert result.match_pct == 85
    assert result.job_summary == "A backend role building agentic AI systems."
    assert result.dealbreaker_checks == [{"check": "Banned stack", "status": "clean", "notes": "Python/TypeScript only."}]
    assert result.skills_alignment == [{"requirement": "Python", "evidence": "Years of Python work.", "strength": "strong"}]
    assert result.flags == ["Title reads senior but scope may be mid-level."]
    assert result.rationale == "Strong overall fit."
    assert result.framing_guidance == ["Lead with the agentic-AI throughline."]
    assert result.structural_verdict == "JD structure matches resume"
    assert result.cover_letter_strategy == "Frame the agentic-AI throughline as the core narrative."
    assert result.interview_prep == ["Open with the agentic-AI project as the go-to example."]
    assert len(client.calls) == 1
    assert client.calls[0]["model"] == "grok-4.7"

    assert result.metrics is not None
    assert result.metrics.step == "evaluate"
    assert result.metrics.input_tokens == 1000
    assert result.metrics.output_tokens == 200
    assert result.metrics.cost_usd == pytest.approx(1000 / 1_000_000 * 4.00 + 200 / 1_000_000 * 12.00)


def test_evaluate_lead_retries_a_missing_or_unknown_verdict():
    client = _FakeClient(responses=[json.dumps({"match_pct": 50}), json.dumps({"verdict": "Pass", "match_pct": 40})])
    result = llm_apply.evaluate_lead("JD", company="Acme", title="Eng", model="claude-haiku-4-5", client=client)
    assert result.verdict == "pass"
    assert result.match_pct == 40


def test_evaluate_lead_rejects_a_verdict_that_stays_invalid():
    client = _FakeClient(responses=[json.dumps({"verdict": "maybe"}), json.dumps({"verdict": "apply"})])
    with pytest.raises(llm_apply.LLMApplyError, match="verdict"):
        llm_apply.evaluate_lead("JD", company="Acme", title="Eng", model="claude-haiku-4-5", client=client)


def test_evaluate_lead_canonicalizes_legacy_structural_verdict():
    payload = json.loads(_EVAL_PAYLOAD_PURSUE)
    payload["structural_verdict"] = "PASS on structure"
    client = _FakeClient(responses=[(json.dumps(payload), 10, 10)])
    result = llm_apply.evaluate_lead("JD", company="Acme", title="Eng", model="claude-haiku-4-5", client=client)
    assert result.structural_verdict == "JD structure matches resume"
    assert (
        llm_apply._canonical_structural_verdict(
            "borderline PASS on structure — strong Java overlap"
        )
        == "JD structure partly matches resume — strong Java overlap"
    )
    assert (
        llm_apply._canonical_structural_verdict("Mixed / partial PASS on structure — AWS only")
        == "JD structure partly matches resume — AWS only"
    )
    assert (
        llm_apply._canonical_structural_verdict("weak/FAIL on structure")
        == "weak/JD structure does not match resume"
    )


# --- JSON parsing / repair retry --------------------------------------------


def test_call_and_parse_json_repairs_invalid_json_with_one_retry():
    broken = '{"a": "unescaped " quote"}'
    fixed = json.dumps({"a": "fixed"})
    client = _FakeClient(responses=[(broken, 500, 500), (fixed, 200, 50)])

    data, calls = llm_apply._call_and_parse_json(
        "system", "user", model="claude-haiku-4-5", client=client, step="evaluate"
    )

    assert data == {"a": "fixed"}
    assert len(client.calls) == 2
    assert [c.step for c in calls] == ["evaluate", "evaluate_json_repair"]


def test_effort_is_sent_only_when_given_and_reaches_the_repair_call():
    plain = _FakeClient(responses=[json.dumps({"x": 1})])
    llm_apply._call_and_parse_json("s", "u", model="claude-haiku-4-5", client=plain, step="evaluate")
    assert "output_config" not in plain.calls[0] and "thinking" not in plain.calls[0]

    client = _FakeClient(responses=["not json", json.dumps({"x": 1})])
    llm_apply._call_and_parse_json("s", "u", model="claude-haiku-4-5", client=client, step="evaluate", effort="low")
    assert [call["output_config"] for call in client.calls] == [{"effort": "low"}, {"effort": "low"}]
    assert all("thinking" not in call for call in client.calls)


def test_call_and_parse_json_strips_markdown_fence():
    payload = "```json\n" + json.dumps({"x": 1}) + "\n```"
    client = _FakeClient(responses=[payload])
    data, calls = llm_apply._call_and_parse_json("s", "u", model="claude-haiku-4-5", client=client, step="generate")
    assert data == {"x": 1}
    assert len(calls) == 1


def test_call_and_parse_json_raises_if_repair_also_fails():
    client = _FakeClient(responses=["not json", "still not json"])
    with pytest.raises(json.JSONDecodeError):
        llm_apply._call_and_parse_json("s", "u", model="claude-haiku-4-5", client=client, step="evaluate")


# --- house rule checks -------------------------------------------------------


def test_check_house_rules_flags_banned_term():
    content = {"resume": {"summary": "Worked at Cambria Health for years."}, "cover_letter": {}}
    warnings = llm_apply._check_house_rules(content, company="Acme")
    assert any("Cambria" in w for w in warnings)


def test_check_house_rules_flags_compensation_figure():
    content = {
        "resume": {},
        "cover_letter": {"paragraphs": ["I target $90/hr on W2, roughly $105/hr on C2C."]},
    }
    warnings = llm_apply._check_house_rules(content, company="Bellese")
    assert any("compensation" in w for w in warnings)


def test_check_house_rules_flags_work_authorization_statement():
    content = {
        "resume": {},
        "cover_letter": {"paragraphs": ["I am a US citizen and eligible for Public Trust clearance."]},
    }
    warnings = llm_apply._check_house_rules(content, company="Bellese")
    assert any("work-authorization" in w for w in warnings)


@pytest.mark.parametrize(
    "phrase",
    ["a base of $120,000 per year", "$75 an hour", "$80 hourly", "$140K", "$130,000", "my pay range", "$95/yr"],
)
def test_comp_figure_catches_common_phrasings(phrase):
    assert llm_apply._COMP_FIGURE_RE.search(phrase), phrase


@pytest.mark.parametrize(
    "phrase",
    ["U.S. citizen", "no need for visa sponsorship", "do not require sponsorship", "authorized to work in the US",
     "permanent resident", "H-1B", "holds a security clearance"],
)
def test_work_auth_catches_common_phrasings(phrase):
    assert llm_apply._WORK_AUTH_RE.search(phrase), phrase


def test_work_auth_checked_in_resume_too():
    content = {"resume": {"summary": "U.S. citizen; no sponsorship needed."}, "cover_letter": {}}
    assert any("résumé" in w for w in llm_apply._check_house_rules(content, company="Acme"))


@pytest.mark.parametrize(
    "phrase",
    ["Built payment flows for Visa and Mastercard networks", "Cut AWS costs on a 2,000-node fleet",
     "3 NLP patents", "Java 21, Spring Boot 3.2.4", "149 tests, 94.5% instruction coverage"],
)
def test_safety_checks_leave_normal_text_alone(phrase):
    assert not llm_apply._COMP_FIGURE_RE.search(phrase) and not llm_apply._WORK_AUTH_RE.search(phrase), phrase


def test_check_house_rules_clean_content_has_no_warnings():
    warnings = llm_apply._check_house_rules(_CLEAN_CONTENT, company="Acme")
    assert warnings == []


# --- house rule auto-repair --------------------------------------------------


def test_repair_house_rule_violations_calls_model_and_returns_fixed_content():
    dirty = {"cover_letter": {"paragraphs": ["I am a US citizen."]}}
    clean = {"cover_letter": {"paragraphs": ["I bring relevant experience."]}}
    client = _FakeClient(responses=[(json.dumps(clean), 300, 100)])

    repaired, calls = llm_apply._repair_house_rule_violations(
        dirty, issues=["possible work-authorization statement"], model="claude-haiku-4-5", client=client
    )

    assert repaired == clean
    assert len(calls) == 1
    assert calls[0].step == "generate_house_rule_repair"


def test_repair_house_rule_violations_keeps_original_on_failure():
    dirty = {"cover_letter": {"paragraphs": ["I am a US citizen."]}}
    client = _FakeClient(responses=["not json", "still not json"])
    repaired, calls = llm_apply._repair_house_rule_violations(
        dirty, issues=["issue"], model="claude-haiku-4-5", client=client
    )
    assert repaired == dirty
    assert calls == []


# --- generate_package end-to-end --------------------------------------------


def test_generate_package_skips_generation_when_verdict_is_not_pursue(tmp_path):
    client = _FakeClient(responses=[(_EVAL_PAYLOAD_PASS, 900, 150)])
    result = llm_apply.generate_package(
        "JD text", company="Acme", title="Engineer", model="claude-haiku-4-5", client=client, output_root=tmp_path
    )

    assert result.evaluation.verdict == "pass"
    assert result.resume_path is None
    assert result.cover_letter_path is None
    assert result.generate_metrics is None
    assert len(client.calls) == 1  # only the evaluate call, no generation
    assert result.total_input_tokens == 900
    assert result.total_output_tokens == 150

    # The JD text + review are still written even on a non-pursue verdict.
    assert result.jd_path is not None and result.jd_path.exists()
    assert result.jd_path.name == "JobDescription.docx"
    assert result.review_path is not None and result.review_path.exists()
    assert result.review_path.name == "full-LLM-review.docx"
    # Both artifacts land together in one per-job folder — always nested
    # under <Company>/<Title>/ (even for a company's first lead).
    assert result.jd_path.parent == result.review_path.parent == tmp_path / "Acme" / "Engineer"

    review_doc = Document(result.review_path)
    review_text = "\n".join(cell.text for table in review_doc.tables for row in table.rows for cell in row.cells)
    assert "Angular required" in review_text


def test_generate_package_force_generates_despite_non_pursue_verdict(tmp_path):
    client = _FakeClient(
        responses=[
            (_EVAL_PAYLOAD_PASS, 900, 150),
            (json.dumps(_CLEAN_CONTENT), 2000, 3000),
        ]
    )
    result = llm_apply.generate_package(
        "JD text",
        company="Acme",
        title="Engineer",
        model="claude-haiku-4-5",
        client=client,
        output_root=tmp_path,
        force=True,
    )

    assert result.evaluation.verdict == "pass"
    assert result.resume_path is not None and result.resume_path.exists()
    assert result.cover_letter_path is not None and result.cover_letter_path.exists()
    assert result.generate_metrics is not None
    assert len(client.calls) == 2  # evaluate + generate, unlike the non-forced case


def test_generate_package_full_flow_saves_docx_and_aggregates_metrics(tmp_path):
    client = _FakeClient(
        responses=[
            (_EVAL_PAYLOAD_PURSUE, 1000, 200),
            (json.dumps(_CLEAN_CONTENT), 2000, 3000),
        ]
    )
    result = llm_apply.generate_package(
        "JD text", company="Bellese", title="Senior Engineer", model="grok-4.7", client=client, output_root=tmp_path
    )

    assert result.evaluation.verdict == "pursue"
    assert result.jd_path is not None and result.jd_path.exists()
    assert result.review_path is not None and result.review_path.exists()
    assert result.resume_path is not None and result.resume_path.exists()
    assert result.cover_letter_path is not None and result.cover_letter_path.exists()
    assert result.warnings == []
    # All four artifacts land in the same always-nested per-job folder.
    job_folder = tmp_path / "Bellese" / "Senior_Engineer"
    assert result.jd_path.parent == result.review_path.parent == job_folder
    assert result.resume_path.parent == result.cover_letter_path.parent == job_folder

    assert result.generate_metrics.input_tokens == 2000
    assert result.generate_metrics.output_tokens == 3000
    assert result.total_input_tokens == 1000 + 2000
    assert result.total_output_tokens == 200 + 3000
    expected_cost = (
        (1000 / 1_000_000 * 4.00 + 200 / 1_000_000 * 12.00)
        + (2000 / 1_000_000 * 4.00 + 3000 / 1_000_000 * 12.00)
    )
    assert result.total_cost_usd == pytest.approx(expected_cost)

    # HomePortfolio (listed first in _CLEAN_CONTENT) must be rendered last.
    doc = Document(result.resume_path)
    employer_lines = [p.text for p in doc.paragraphs if "HomePortfolio" in p.text or "Spexture" in p.text]
    assert employer_lines[-1].startswith("HomePortfolio")


def test_generate_package_multi_lead_nests_under_company_folder(tmp_path):
    client = _FakeClient(responses=[(_EVAL_PAYLOAD_PASS, 900, 150)])
    result = llm_apply.generate_package(
        "JD text",
        company="Acme",
        title="Engineer",
        model="claude-haiku-4-5",
        client=client,
        output_root=tmp_path,
        multi_lead=True,
        sibling_titles=("Manager",),
    )
    assert result.jd_path.parent == result.review_path.parent == tmp_path / "Acme" / "Engineer"


# --- _job_folder layout -------------------------------------------------------


def test_job_folder_always_nested_even_for_single_lead(tmp_path):
    folder = llm_apply._job_folder(tmp_path, company="Acme", title="Engineer", multi_lead=False)
    assert folder == tmp_path / "Acme" / "Engineer"


def test_job_folder_nested_when_multi_lead(tmp_path):
    folder = llm_apply._job_folder(tmp_path, company="Acme", title="Engineer", multi_lead=True)
    assert folder == tmp_path / "Acme" / "Engineer"


def test_job_folder_migrates_pure_flat_files_into_this_role_when_only_lead(tmp_path):
    flat_dir = tmp_path / "Acme"
    flat_dir.mkdir()
    (flat_dir / "JobDescription.docx").write_text("old JD", encoding="utf-8")

    folder = llm_apply._job_folder(tmp_path, company="Acme", title="Engineer", multi_lead=False)

    assert folder == flat_dir / "Engineer"
    assert (folder / "JobDescription.docx").exists()
    assert not (flat_dir / "JobDescription.docx").exists()


def test_job_folder_migrates_stale_flat_files_when_second_lead_appears(tmp_path):
    # Simulate a prior single-lead run that wrote flat files for "Manager".
    flat_dir = tmp_path / "Acme"
    flat_dir.mkdir()
    (flat_dir / "JobDescription.docx").write_text("old JD", encoding="utf-8")

    # A second lead ("Engineer") now shows up for the same company.
    folder = llm_apply._job_folder(
        tmp_path, company="Acme", title="Engineer", multi_lead=True, sibling_titles=("Manager",)
    )

    assert folder == flat_dir / "Engineer"
    migrated = flat_dir / "Manager" / "JobDescription.docx"
    assert migrated.exists()
    assert migrated.read_text(encoding="utf-8") == "old JD"
    assert not (flat_dir / "JobDescription.docx").exists()


def test_job_folder_does_not_guess_when_migration_is_ambiguous(tmp_path):
    flat_dir = tmp_path / "Acme"
    flat_dir.mkdir()
    (flat_dir / "JobDescription.docx").write_text("old JD", encoding="utf-8")

    # Two (or zero) apparent siblings -> ambiguous which lead the stray flat
    # files belong to; leave them alone rather than guessing wrong.
    folder = llm_apply._job_folder(
        tmp_path, company="Acme", title="Engineer", multi_lead=True, sibling_titles=("Manager", "Director")
    )

    assert folder == flat_dir / "Engineer"
    assert (flat_dir / "JobDescription.docx").exists()  # left in place, not moved


def test_job_folder_migrates_owned_flat_files_alongside_existing_role_subdir(tmp_path):
    company_dir = tmp_path / "Acme"
    company_dir.mkdir()
    (company_dir / "Acme_Other").mkdir()
    # Minimal DOCX with the Data Engineer heading so ownership can be detected.
    from docx import Document

    doc = Document()
    doc.add_paragraph("Engineer @ Acme")
    doc.add_paragraph("body")
    doc.save(company_dir / "JobDescription.docx")

    folder = llm_apply._job_folder(tmp_path, company="Acme", title="Engineer")
    assert folder == company_dir / "Engineer"
    assert (folder / "JobDescription.docx").exists()
    assert not (company_dir / "JobDescription.docx").exists()


def test_generate_package_auto_repairs_house_rule_violation_before_saving(tmp_path):
    dirty_content = {
        "resume": _CLEAN_CONTENT["resume"],
        "cover_letter": {"salutation": "Dear Hiring Team,", "paragraphs": ["I am a US citizen and eligible for Public Trust clearance."]},
    }
    repaired_content = {
        "resume": _CLEAN_CONTENT["resume"],
        "cover_letter": {"salutation": "Dear Hiring Team,", "paragraphs": ["I bring deep relevant experience."]},
    }
    client = _FakeClient(
        responses=[
            (_EVAL_PAYLOAD_PURSUE, 1000, 200),
            (json.dumps(dirty_content), 1500, 1500),
            (json.dumps(repaired_content), 400, 300),
        ]
    )
    result = llm_apply.generate_package(
        "JD text", company="Bellese", title="Senior Engineer", model="claude-haiku-4-5", client=client, output_root=tmp_path
    )

    assert result.warnings == []  # cleared after the repair pass
    assert len(client.calls) == 3  # evaluate, generate, house-rule repair
    # Repair-call tokens must be folded into the generate step total.
    assert result.generate_metrics.input_tokens == 1500 + 400
    assert result.generate_metrics.output_tokens == 1500 + 300

    doc = Document(result.cover_letter_path)
    full_text = "\n".join(p.text for p in doc.paragraphs)
    assert "citizen" not in full_text.lower()
    assert "deep relevant experience" in full_text


def test_generate_package_leaves_warnings_if_repair_cannot_clear_them(tmp_path):
    dirty_content = {
        "resume": _CLEAN_CONTENT["resume"],
        "cover_letter": {"paragraphs": ["I am a US citizen."]},
    }
    still_dirty_content = {
        "resume": _CLEAN_CONTENT["resume"],
        "cover_letter": {"paragraphs": ["I am still a US citizen, for emphasis."]},
    }
    client = _FakeClient(
        responses=[
            (_EVAL_PAYLOAD_PURSUE, 1000, 200),
            (json.dumps(dirty_content), 1000, 1000),
            (json.dumps(still_dirty_content), 400, 300),
        ]
    )
    result = llm_apply.generate_package(
        "JD text", company="Bellese", title="Senior Engineer", model="claude-haiku-4-5", client=client, output_root=tmp_path
    )

    assert result.warnings  # repair pass didn't fully clear the violation
    assert result.resume_path is not None  # still saved — warnings are non-blocking


# --- cost/metrics helpers -----------------------------------------------------


def test_cost_usd_known_model():
    cost = llm_apply._cost_usd("grok-4.7", 1_000_000, 1_000_000)
    assert cost == pytest.approx(4.00 + 12.00)
    cached = llm_apply._cost_usd("grok-4.7", 0, 0, 1_000_000)
    assert cached == pytest.approx(1.00)


def test_cost_usd_unknown_model_returns_none():
    assert llm_apply._cost_usd("some-future-model", 1000, 1000) is None


def test_sum_metrics_aggregates_multiple_calls():
    calls = [
        llm_apply.CallMetrics(step="generate", model="claude-haiku-4-5", input_tokens=100, output_tokens=50, elapsed_s=1.0, cost_usd=0.001),
        llm_apply.CallMetrics(step="generate_house_rule_repair", model="claude-haiku-4-5", input_tokens=40, output_tokens=20, elapsed_s=0.5, cost_usd=0.0005),
    ]
    total = llm_apply._sum_metrics("generate", "claude-haiku-4-5", calls)
    assert total.input_tokens == 140
    assert total.output_tokens == 70
    assert total.elapsed_s == pytest.approx(1.5)
    assert total.cost_usd == pytest.approx(0.0015)


def test_sum_metrics_handles_empty_call_list():
    total = llm_apply._sum_metrics("generate", "claude-haiku-4-5", [])
    assert total.input_tokens == 0
    assert total.cost_usd is None


# --- rendering helpers --------------------------------------------------------


def test_safe_filename_strips_unsafe_characters():
    assert llm_apply._safe_filename("Shawn Becker: Résumé (Draft)!.docx") == "Shawn_Becker_Rsum_Draft.docx"


def test_render_resume_places_homeportfolio_last_regardless_of_input_order(tmp_path):
    resume = {
        "experience": [
            {"employer": "HomePortfolio", "dates": "1997-2002", "bullets": ["a"]},
            {"employer": "Sierra Vista Group", "dates": "2002-2011", "bullets": ["b"]},
        ]
    }
    path = llm_apply.render_resume(resume, company="Acme", title="Engineer", out_dir=tmp_path)
    assert path.parent == tmp_path / "Acme" / "Engineer"
    doc = Document(path)
    employer_paras = [p.text for p in doc.paragraphs if "HomePortfolio" in p.text or "Sierra Vista" in p.text]
    assert employer_paras[0].startswith("Sierra Vista")
    assert employer_paras[1].startswith("HomePortfolio")


def test_render_cover_letter_includes_phone_and_salutation(tmp_path):
    cover_letter = {"salutation": "Dear Hiring Team,", "paragraphs": ["Body paragraph."]}
    path = llm_apply.render_cover_letter(cover_letter, company="Acme", title="Engineer", out_dir=tmp_path)
    assert path.parent == tmp_path / "Acme" / "Engineer"
    assert path.name == "Shawn_Becker_Cover_Letter_Acme_Engineer.docx"
    doc = Document(path)
    full_text = "\n".join(p.text for p in doc.paragraphs)
    assert llm_apply.CANDIDATE_PHONE in full_text
    assert "Dear Hiring Team," in full_text
    assert "Body paragraph." in full_text


def test_render_resume_omits_phone_and_renames_spexture_subsections(tmp_path):
    resume = {
        "positioning_line": "Senior Software Engineer",
        "experience": [
            {
                "employer": "Spexture (Independent Consulting)",
                "dates": "2019-present",
                "role_note": "Independent Consultant — Senior Software Engineer / Data Engineer",
                "bullets": [],
                "subsections": [
                    {"heading": "Portfolio Projects", "bullets": ["Built linkage-engine."]},
                    {"heading": "Client Engagements", "bullets": ["Cigna Kafka pipelines."]},
                ],
            }
        ],
    }
    path = llm_apply.render_resume(resume, company="Acme", title="Engineer", out_dir=tmp_path)
    doc = Document(path)
    full_text = "\n".join(p.text for p in doc.paragraphs)
    assert llm_apply.CANDIDATE_PHONE not in full_text  # CLAUDE.md §1
    assert llm_apply.CANDIDATE_EMAIL in full_text
    assert "Spexture Portfolio Projects" in full_text
    assert "Spexture Client Engagements" in full_text
    assert "\nPortfolio Projects\n" not in f"\n{full_text}\n"
    assert "\nClient Engagements\n" not in f"\n{full_text}\n"


def test_render_resume_and_cover_letter_share_the_same_job_folder(tmp_path):
    resume_path = llm_apply.render_resume({}, company="Acme", title="Engineer", out_dir=tmp_path)
    cover_letter_path = llm_apply.render_cover_letter({}, company="Acme", title="Engineer", out_dir=tmp_path)
    assert resume_path.parent == cover_letter_path.parent == tmp_path / "Acme" / "Engineer"


def test_render_resume_and_cover_letter_nest_under_company_when_multi_lead(tmp_path):
    resume_path = llm_apply.render_resume(
        {}, company="Acme", title="Engineer", out_dir=tmp_path, multi_lead=True, sibling_titles=("Manager",)
    )
    cover_letter_path = llm_apply.render_cover_letter(
        {}, company="Acme", title="Engineer", out_dir=tmp_path, multi_lead=True, sibling_titles=("Manager",)
    )
    assert resume_path.parent == cover_letter_path.parent == tmp_path / "Acme" / "Engineer"


# --- JD review rendering -------------------------------------------------------


def _sample_evaluation(**overrides) -> llm_apply.EvaluationResult:
    defaults = dict(
        verdict="pursue",
        match_pct=92.0,
        job_summary="A greenfield agentic-AI team in regulated healthcare.",
        dealbreaker_checks=[
            {"check": "Banned stack", "status": "clean", "notes": "Python/TypeScript, React/Next.js."},
            {"check": "Comp floor", "status": "clean", "notes": "$170K-$195K, well above floor."},
        ],
        skills_alignment=[
            {"requirement": "Agentic systems", "evidence": "healthcare-agentic-snowflake-rag", "strength": "strong"},
            {"requirement": "React/Next.js", "evidence": "React yes; Next.js not in portfolio", "strength": "minor_gap"},
        ],
        flags=["Title reads Senior but requirements read mid-level."],
        rationale="Cleanest skill fit in recent pipeline.",
        framing_guidance=["Lead with the healthcare-agentic-RAG throughline."],
        structural_verdict="PASS on structure",
        next_step="",
        cover_letter_strategy="Lead with the healthcare-agentic-RAG throughline as the core narrative.",
        interview_prep=["Open with the healthcare-agentic-RAG project as the go-to example."],
    )
    defaults.update(overrides)
    return llm_apply.EvaluationResult(**defaults)


def test_render_jd_review_includes_all_sections():
    text = llm_apply.render_jd_review(_sample_evaluation(), company="Talkiatry", title="Senior AI Engineer")

    assert "Senior AI Engineer @ Talkiatry" in text
    assert "About the job" in text
    assert "greenfield agentic-AI team" in text
    assert "Dealbreaker sweep" in text
    assert "Banned stack" in text and "✅ Clean" in text
    assert "No hard dealbreakers." in text
    assert "Skills alignment" in text
    assert "Strong (real overlap):" in text
    assert "Agentic systems" in text and "healthcare-agentic-snowflake-rag" in text
    assert "Gaps:" in text and "React/Next.js" in text
    assert "Verdict: ~92% skills match / JD structure matches resume." in text
    assert "Flags" in text
    assert "seniority" in text.lower() or "mid-level" in text.lower()
    assert "Recommendation: PURSUE" in text
    assert "healthcare-agentic-RAG throughline" in text
    assert "### Cover letter strategy" in text
    assert "core narrative" in text
    assert "### Interview prep" in text
    assert "go-to example" in text


def test_render_jd_review_reports_fired_dealbreaker():
    evaluation = _sample_evaluation(
        verdict="pass",
        dealbreaker_checks=[{"check": "Banned stack", "status": "fail", "notes": "Angular required."}],
        flags=[],
        framing_guidance=[],
    )
    text = llm_apply.render_jd_review(evaluation, company="Acme", title="Engineer")
    assert "1 hard dealbreaker(s) fired." in text
    assert "Recommendation: PASS" in text
    # No Flags section when there are no flags.
    assert "### Flags" not in text


def test_render_jd_review_includes_next_step_escape_hatch_when_present():
    evaluation = _sample_evaluation(next_step="Ask the recruiter to confirm remote eligibility before applying.")
    text = llm_apply.render_jd_review(evaluation, company="Acme", title="Engineer")
    assert "**Next step:** Ask the recruiter to confirm remote eligibility before applying." in text


def test_render_jd_review_docx_writes_llm_review_with_dealbreaker_table_and_grouped_skills(tmp_path):
    path = llm_apply.render_jd_review_docx(_sample_evaluation(), company="Talkiatry", title="Senior AI Engineer", out_dir=tmp_path)
    assert path.exists()
    assert path.name == "full-LLM-review.docx"
    assert path.parent == tmp_path / "Talkiatry" / "Senior_AI_Engineer"

    doc = Document(path)
    full_text = "\n".join(p.text for p in doc.paragraphs)
    assert "Senior AI Engineer @ Talkiatry" in full_text
    assert "greenfield agentic-AI team" in full_text
    assert "Verdict: ~92% skills match / JD structure matches resume." in full_text
    assert "Recommendation: PURSUE" in full_text
    assert "healthcare-agentic-RAG throughline" in full_text
    assert "Strong (real overlap):" in full_text
    assert "Agentic systems" in full_text and "healthcare-agentic-snowflake-rag" in full_text
    assert "Gaps: " in full_text and "React/Next.js" in full_text
    assert "Cover letter strategy" in full_text and "core narrative" in full_text
    assert "Interview prep" in full_text and "go-to example" in full_text

    # Skills alignment is grouped prose now, not a table — only the
    # dealbreaker sweep still renders as a real table.
    assert len(doc.tables) == 1
    dealbreaker_table_text = [cell.text for row in doc.tables[0].rows for cell in row.cells]
    assert "Banned stack" in dealbreaker_table_text
    assert "✅ Clean" in dealbreaker_table_text


def test_render_job_description_writes_docx(tmp_path):
    path = llm_apply.render_job_description(
        "We are hiring a Senior AI Engineer.\n\nResponsibilities:\n- Build things.",
        company="Talkiatry",
        title="Senior AI Engineer",
        out_dir=tmp_path,
    )
    assert path.exists()
    assert path.name == "JobDescription.docx"
    assert path.parent == tmp_path / "Talkiatry" / "Senior_AI_Engineer"

    doc = Document(path)
    full_text = "\n".join(p.text for p in doc.paragraphs)
    assert "Senior AI Engineer @ Talkiatry" in full_text
    assert "Build things." in full_text


def test_render_job_description_includes_apply_url(tmp_path):
    path = llm_apply.render_job_description(
        "JD text",
        company="Talkiatry",
        title="Senior AI Engineer",
        apply_url="https://boards.greenhouse.io/talkiatry/jobs/12345",
        out_dir=tmp_path,
    )
    doc = Document(path)
    full_text = "\n".join(p.text for p in doc.paragraphs)
    assert "https://boards.greenhouse.io/talkiatry/jobs/12345" in full_text


def test_render_job_description_placeholder_when_apply_url_missing(tmp_path):
    """2026-07-18: a lead created before apply_url was captured (or with a
    thin digest that never had one) should still say so explicitly rather
    than silently omitting the line — an empty JD folder shouldn't look
    identical to one where the URL was simply never recorded."""
    path = llm_apply.render_job_description(
        "JD text", company="Talkiatry", title="Senior AI Engineer", out_dir=tmp_path
    )
    doc = Document(path)
    full_text = "\n".join(p.text for p in doc.paragraphs)
    assert "(no apply URL captured)" in full_text


def test_render_job_description_also_writes_apply_url_webloc(tmp_path):
    """2026-07-19: render_job_description should always produce a
    double-clickable Finder shortcut alongside the docx, kept in sync since
    it's written from the exact same apply_url in the same call."""
    jd_path = llm_apply.render_job_description(
        "JD text",
        company="Talkiatry",
        title="Senior AI Engineer",
        apply_url="https://boards.greenhouse.io/talkiatry/jobs/12345",
        out_dir=tmp_path,
    )
    webloc_path = jd_path.parent / "ApplyURL.webloc"
    assert webloc_path.exists()
    content = webloc_path.read_text(encoding="utf-8")
    assert "<key>URL</key>" in content
    assert "https://boards.greenhouse.io/talkiatry/jobs/12345" in content


def test_render_job_description_skips_webloc_when_apply_url_missing(tmp_path):
    jd_path = llm_apply.render_job_description(
        "JD text", company="Talkiatry", title="Senior AI Engineer", out_dir=tmp_path
    )
    assert not (jd_path.parent / "ApplyURL.webloc").exists()


def test_render_apply_url_webloc_removes_stale_file_when_url_cleared(tmp_path):
    """If a lead's apply_url is later blanked out (shouldn't normally
    happen, but e.g. a manual DB edit), a previously-written shortcut must
    not be left pointing at a URL that's no longer considered current."""
    llm_apply.render_apply_url_webloc(
        "https://example.com/jobs/1", company="Acme", title="Engineer", out_dir=tmp_path
    )
    webloc_path = tmp_path / "Acme" / "Engineer" / "ApplyURL.webloc"
    assert webloc_path.exists()

    result = llm_apply.render_apply_url_webloc("", company="Acme", title="Engineer", out_dir=tmp_path)
    assert result is None
    assert not webloc_path.exists()


def test_render_apply_url_webloc_escapes_xml_special_characters(tmp_path):
    url = "https://example.com/jobs?ref=a&b=c<>\"'"
    webloc_path = llm_apply.render_apply_url_webloc(url, company="Acme", title="Engineer", out_dir=tmp_path)
    content = webloc_path.read_text(encoding="utf-8")
    assert "&b=c" not in content or "&amp;b=c" in content
    assert "<>\"'" not in content


def test_generate_two_tier_package_threads_apply_url_into_jd_doc(tmp_path, monkeypatch):
    """Regression guard for the apply_url plumbing itself (2026-07-18) —
    render_job_description's own apply_url handling is covered above, but
    nothing previously asserted that generate_two_tier_package (the function
    every real caller — apply_package.py, triage.py — actually goes through)
    forwards its apply_url kwarg down to that call rather than silently
    dropping it."""
    monkeypatch.setattr(llm_apply, "should_run_llm_review", lambda score: False)
    result = llm_apply.generate_two_tier_package(
        "Some JD text that scores below the LLM-review gate.",
        company="Acme",
        title="Engineer",
        apply_url="https://example.com/jobs/999",
        output_root=tmp_path,
    )
    assert result.ran_full_llm_review is False
    doc = Document(result.jd_path)
    full_text = "\n".join(p.text for p in doc.paragraphs)
    assert "https://example.com/jobs/999" in full_text


def test_job_description_and_review_share_the_same_job_folder(tmp_path):
    jd_path = llm_apply.render_job_description("JD text", company="Acme", title="Engineer", out_dir=tmp_path)
    review_path = llm_apply.render_jd_review_docx(_sample_evaluation(), company="Acme", title="Engineer", out_dir=tmp_path)
    assert jd_path.parent == review_path.parent == tmp_path / "Acme" / "Engineer"


def test_job_description_and_review_nest_under_company_when_multi_lead(tmp_path):
    jd_path = llm_apply.render_job_description(
        "JD text", company="Acme", title="Engineer", out_dir=tmp_path, multi_lead=True, sibling_titles=("Manager",)
    )
    review_path = llm_apply.render_jd_review_docx(
        _sample_evaluation(), company="Acme", title="Engineer", out_dir=tmp_path,
        multi_lead=True, sibling_titles=("Manager",),
    )
    assert jd_path.parent == review_path.parent == tmp_path / "Acme" / "Engineer"


# --- candidate profile loading -------------------------------------------------


def test_load_candidate_profile_raises_when_missing(monkeypatch, tmp_path):
    monkeypatch.setattr(llm_apply, "_CANDIDATE_PROFILE_PATH", tmp_path / "does_not_exist.md")
    with pytest.raises(llm_apply.LLMApplyError):
        llm_apply._load_candidate_profile()


# --- generate_followup_message -------------------------------------------------


def test_generate_followup_message_thank_you_returns_stripped_text_and_no_warnings():
    client = _FakeClient(responses=["Hi Jane,\n\nThanks so much for your time today!\n\nShawn Becker"])
    result = llm_apply.generate_followup_message(
        "thank_you", company="Acme", title="Engineer", contact_name="Jane", client=client
    )
    assert result.kind == "thank_you"
    assert result.text == "Hi Jane,\n\nThanks so much for your time today!\n\nShawn Becker"
    assert result.warnings == []
    assert result.metrics.step == "generate_followup"
    # Contact name and role should reach the model as part of the user turn.
    user_content = client.calls[0]["messages"][0]["content"]
    assert "Acme" in user_content and "Engineer" in user_content and "Jane" in user_content


def test_generate_followup_message_status_check_in_includes_days_since_contact():
    client = _FakeClient(responses=["Hi,\n\nJust checking in.\n\nShawn Becker"])
    llm_apply.generate_followup_message(
        "status_check_in", company="Acme", title="Engineer", days_since_contact=21, client=client
    )
    user_content = client.calls[0]["messages"][0]["content"]
    assert "21" in user_content


def test_generate_followup_message_rejects_unknown_kind():
    with pytest.raises(ValueError):
        llm_apply.generate_followup_message("subject_line", company="Acme", title="Engineer", client=_FakeClient())


def test_generate_followup_message_flags_banned_term_and_comp_figure():
    client = _FakeClient(responses=["Hi,\n\nSpexture LLC is thrilled. We discussed $90/hr.\n\nShawn Becker"])
    result = llm_apply.generate_followup_message("thank_you", company="Acme", title="Engineer", client=client)
    assert any("banned term" in w for w in result.warnings)
    assert any("compensation" in w for w in result.warnings)


def test_generate_followup_message_flags_work_authorization_statement():
    client = _FakeClient(responses=["Hi,\n\nI am a US citizen and available immediately.\n\nShawn Becker"])
    result = llm_apply.generate_followup_message("thank_you", company="Acme", title="Engineer", client=client)
    assert any("work-authorization" in w for w in result.warnings)


def test_check_experience_coverage_names_each_missing_employer():
    content = {"resume": {"experience": [
        {"employer": "Spexture (Independent Consulting)"}, {"employer": "SeniorLink (now Careforth)"},
        {"employer": "Sierra Vista Group"}, {"employer": "HomePortfolio"},
    ]}}
    warnings = llm_apply._check_experience_coverage(content)
    assert len(warnings) == 2
    assert any("BigR.io" in w for w in warnings) and any("ClipFile" in w for w in warnings)
    assert llm_apply._check_experience_coverage(_CLEAN_CONTENT) == []


def test_render_resume_puts_employers_in_canonical_order(tmp_path):
    names = ["HomePortfolio", "ClipFile", "Sierra Vista Group", "BigR.io", "Spexture (Independent Consulting)", "SeniorLink (now Careforth)"]
    resume = {"experience": [{"employer": n, "dates": "x", "role_note": "t", "bullets": ["b"]} for n in names]}
    path = llm_apply.render_resume(resume, company="Acme", title="Engineer", out_dir=tmp_path)
    text = "\n".join(p.text for p in Document(path).paragraphs)
    order = [text.index(n) for n in ["Spexture", "SeniorLink", "BigR.io", "ClipFile", "Sierra Vista", "HomePortfolio"]]
    assert order == sorted(order)


def test_generate_package_warns_about_missing_employer_without_a_repair_call(tmp_path):
    thin = {"resume": {**_CLEAN_CONTENT["resume"], "experience": [e for e in _CLEAN_CONTENT["resume"]["experience"] if e["employer"] != "BigR.io"]},
            "cover_letter": _CLEAN_CONTENT["cover_letter"]}
    client = _FakeClient(responses=[(_EVAL_PAYLOAD_PURSUE, 1000, 200), (json.dumps(thin), 1500, 1500)])
    result = llm_apply.generate_package(
        "JD text", company="Acme", title="Engineer", model="claude-haiku-4-5", client=client, output_root=tmp_path
    )
    assert len(client.calls) == 2  # evaluate, generate: no repair call for a missing employer
    assert len(result.warnings) == 1 and "BigR.io" in result.warnings[0]


def _long_content(words_per_bullet: int) -> dict:
    resume = json.loads(json.dumps(_CLEAN_CONTENT["resume"]))
    resume["experience"][0]["bullets"] = [" ".join(["word"] * words_per_bullet)]
    return {"resume": resume, "cover_letter": _CLEAN_CONTENT["cover_letter"]}


def test_check_resume_length_flags_only_over_length_resumes():
    assert llm_apply._check_resume_length(_CLEAN_CONTENT) == []
    warnings = llm_apply._check_resume_length(_long_content(700))
    assert len(warnings) == 1 and "third page" in warnings[0]


def test_generate_package_trims_an_over_length_resume(tmp_path):
    client = _FakeClient(responses=[
        (_EVAL_PAYLOAD_PURSUE, 1000, 200),
        (json.dumps(_long_content(700)), 1500, 1500),
        (json.dumps(_long_content(100)), 900, 600),
    ])
    result = llm_apply.generate_package(
        "JD text", company="Acme", title="Engineer", model="claude-haiku-4-5", client=client, output_root=tmp_path
    )
    assert len(client.calls) == 3  # evaluate, generate, length trim
    assert result.warnings == []
    assert result.generate_metrics.output_tokens == 1500 + 600
    text = "\n".join(p.text for p in Document(result.resume_path).paragraphs)
    assert len(text.split()) < 300


def test_generate_package_keeps_original_and_warns_when_trim_drops_an_employer(tmp_path):
    bad = _long_content(100)
    bad["resume"]["experience"] = [e for e in bad["resume"]["experience"] if e["employer"] != "ClipFile"]
    client = _FakeClient(responses=[
        (_EVAL_PAYLOAD_PURSUE, 1000, 200),
        (json.dumps(_long_content(700)), 1500, 1500),
        (json.dumps(bad), 900, 600),
    ])
    result = llm_apply.generate_package(
        "JD text", company="Acme", title="Engineer", model="claude-haiku-4-5", client=client, output_root=tmp_path
    )
    assert len(result.warnings) == 1 and "third page" in result.warnings[0]
    assert "ClipFile" in "\n".join(p.text for p in Document(result.resume_path).paragraphs)


def test_docx_page_count_is_none_without_libreoffice(tmp_path):
    path = llm_apply.render_resume(_CLEAN_CONTENT["resume"], company="Acme", title="Engineer", out_dir=tmp_path)
    assert llm_apply.docx_page_count(path) is None
    assert llm_apply.docx_page_count(tmp_path / "missing.docx") is None


def test_generate_package_trims_until_the_resume_renders_on_two_pages(tmp_path, monkeypatch):
    pages = iter([3, 3, 2])
    monkeypatch.setattr(llm_apply, "docx_page_count", lambda path: next(pages))
    client = _FakeClient(responses=[
        (_EVAL_PAYLOAD_PURSUE, 1000, 200),
        (json.dumps(_long_content(300)), 1500, 1500),
        (json.dumps(_long_content(250)), 500, 400),
        (json.dumps(_long_content(200)), 500, 300),
    ])
    result = llm_apply.generate_package(
        "JD text", company="Acme", title="Engineer", model="claude-haiku-4-5", client=client, output_root=tmp_path
    )
    assert len(client.calls) == 4  # evaluate, generate, two trims
    assert result.warnings == []
    assert result.generate_metrics.output_tokens == 1500 + 400 + 300
    text = "\n".join(p.text for p in Document(result.resume_path).paragraphs)
    assert text.count("word") == 200  # the second trim is what is on disk


def test_generate_package_warns_when_the_resume_stays_over_two_pages(tmp_path, monkeypatch):
    monkeypatch.setattr(llm_apply, "docx_page_count", lambda path: 3)
    client = _FakeClient(responses=[
        (_EVAL_PAYLOAD_PURSUE, 1000, 200),
        (json.dumps(_long_content(300)), 1500, 1500),
        (json.dumps(_long_content(300)), 500, 400),  # trim call that does not shorten it
    ])
    result = llm_apply.generate_package(
        "JD text", company="Acme", title="Engineer", model="claude-haiku-4-5", client=client, output_root=tmp_path
    )
    assert len(client.calls) == 3
    assert result.warnings == ["résumé renders to 3 pages, the limit is 2 — trim before sending"]


def test_generate_package_writes_nothing_when_the_generator_returns_no_content(tmp_path):
    empty = {"resume": {"experience": []}, "cover_letter": {"paragraphs": []}}
    client = _FakeClient(responses=[(_EVAL_PAYLOAD_PURSUE, 1000, 200), (json.dumps(empty), 1500, 20)])
    result = llm_apply.generate_package(
        "JD text", company="Acme", title="Engineer", model="claude-haiku-4-5", client=client, output_root=tmp_path
    )
    assert result.resume_path is None and result.cover_letter_path is None
    assert len(result.warnings) == 1 and "nothing was written" in result.warnings[0]
    assert not list(tmp_path.rglob("Shawn_Becker_Resume_*.docx"))
