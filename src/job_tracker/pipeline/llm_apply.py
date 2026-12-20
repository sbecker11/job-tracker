"""LLM-driven JD evaluation + résumé/cover-letter generation.

Runs the same "JD Match Framework" (dealbreaker sweep -> skills alignment ->
match % -> verdict) documented in ~/CLAUDE.md §10, and — only on a
"pursue" verdict — generates tailored résumé + cover letter content per
§5-§9 and §11, then renders it to real .docx files.

This is a plain two-stage function pipeline (evaluate, then generate), not a
service architecture: each stage is a single structured LLM call with a
fixed input/output shape, not an autonomous multi-step agent, so a
synchronous in-process call is the right level of complexity — see the
chat history for why this was deliberately NOT split into MCP/FastAPI
services.

Contact-info constants below are hardcoded from CLAUDE.md §1 rather than
left to the model to reproduce verbatim, since a hallucinated typo in an
email/phone number is a much worse failure mode than losing a little
creative freedom the model doesn't need for that text anyway.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import shutil
import subprocess
import tempfile
import time
from dataclasses import dataclass, field
from pathlib import Path
from xml.sax.saxutils import escape as _xml_escape

from docx import Document

from job_tracker.pipeline.letter_style import (
    add_muted_contact_line,
    apply_template_styles,
    hide_drawing_grid,
    looks_like_signature_line,
)
from job_tracker.pipeline.llm_call_log import log_call
from job_tracker.pipeline import llm_provider
from job_tracker.scoring.scorer import DealbreakerHit, ScoreResult, score_jd, should_run_llm_review

logger = logging.getLogger(__name__)

DEFAULT_MODEL = os.environ.get("JOB_TRACKER_APPLY_MODEL") or llm_provider.default_model("apply")


_CANDIDATE_PROFILE_PATH = Path(
    os.environ.get("JOB_TRACKER_CANDIDATE_PROFILE_PATH", str(Path.home() / "CLAUDE.md"))
)

DEFAULT_OUTPUT_ROOT = Path.home() / "Desktop" / "Resumes" / "2026"

CANDIDATE_NAME = "Shawn Becker"
CANDIDATE_EMAIL = "shawn.becker@spexture.com"
CANDIDATE_PHONE = "+1 857-891-0896"
CANDIDATE_LINKEDIN = "linkedin.com/in/shawnbecker"
CANDIDATE_GITHUB = "github.com/sbecker11"

# Canonical Spexture subsection headings (CLAUDE.md §5). Older model output
# may still emit the short forms — normalize at render time.
_SPEXTURE_SUBSECTION_HEADINGS = {
    "portfolio projects": "Spexture Portfolio Projects",
    "spexture portfolio projects": "Spexture Portfolio Projects",
    "client engagements": "Spexture Client Engagements",
    "spexture client engagements": "Spexture Client Engagements",
}

# CLAUDE.md §11 step 4 — skills-only structural read. Older reviews used
# "PASS/FAIL on structure", which collides with Recommendation: PASS (skip).
_STRUCTURAL_MATCH = "JD structure matches resume"
_STRUCTURAL_PARTIAL = "JD structure partly matches resume"
_STRUCTURAL_MISMATCH = "JD structure does not match resume"
_STRUCTURAL_VERDICT_ALIASES = {
    "pass on structure": _STRUCTURAL_MATCH,
    "fail on structure": _STRUCTURAL_MISMATCH,
    _STRUCTURAL_MATCH.casefold(): _STRUCTURAL_MATCH,
    _STRUCTURAL_PARTIAL.casefold(): _STRUCTURAL_PARTIAL,
    _STRUCTURAL_MISMATCH.casefold(): _STRUCTURAL_MISMATCH,
}
# "Partial/Borderline/Moderate PASS on structure" is a hedged skills read,
# not a clean match. Drop the hedge word so the line stays a judgement.
_QUALIFIED_PASS_RE = re.compile(
    r"(?i)(?:mixed\s*/\s*)?(?:partial|borderline|moderate|provisional)\s+pass on structure"
)


def _canonical_structural_verdict(raw: str) -> str:
    text = (raw or "").strip()
    if not text:
        return ""
    folded = re.sub(r"\s+", " ", text.casefold())
    if folded in _STRUCTURAL_VERDICT_ALIASES:
        return _STRUCTURAL_VERDICT_ALIASES[folded]
    text = _QUALIFIED_PASS_RE.sub(_STRUCTURAL_PARTIAL, text)
    text = re.sub(r"(?i)FAIL on structure", _STRUCTURAL_MISMATCH, text)
    return re.sub(r"(?i)PASS on structure", _STRUCTURAL_MATCH, text)

# CLAUDE.md §4 "Banned terms" — checked mechanically post-generation as a
# safety net; the prompt already instructs the model to avoid these, but a
# hardcoded name-collision (e.g. "Cambria" vs "Cambia Health Solutions") is
# exactly the kind of thing worth a belt-and-suspenders check.
_BANNED_TERMS = ["Spexture LLC", "sub-100ms response", "Cline", "Member Nav", "Cambria"]

# CLAUDE.md §4 house rule #11 bans any work-authorization statement outright.
# This is a natural-language rule an LLM can quietly overstep (observed in
# testing: it added a citizenship/clearance statement to a cover letter for
# a role that didn't ask for one), so it gets a regex safety net on top of
# the prompt.
_WORK_AUTH_RE = re.compile(
    r"\bU\.?\s?S\.?\s+citizen(ship)?\b|\bcitizenship\b|\bgreen card\b|\bpermanent resident\b|"
    r"authori[sz]ed to work|work authori[sz]ation|right to work|\bH-?1B\b|\bTN visa\b|\bvisa (status|sponsorship|holder)\b|"
    r"eligible for (a )?(public trust|security clearance|clearance)|\bsecurity clearance\b|"
    r"sponsorship (is )?(not )?(required|needed|available)|"
    r"(without|no need for|not (require|need)|do not (require|need)|don't (require|need))\s+(any\s+)?(visa\s+)?sponsorship",
    re.IGNORECASE,
)
# CLAUDE.md §4 house rule #12 (added 2026-07-05 after a real leak was found in
# the corpus review: a cover letter compared a W2 rate against an equivalent
# C2C rate). No dollar figure, hourly rate, or salary range belongs in either
# deliverable — compensation is a live conversation, never written down here.
_COMP_FIGURE_RE = re.compile(
    r"\$\s?\d[\d,.]*\s*(?:k\b)?\s*(?:/\s*(?:hr|hour|yr|year|annum)\b|per\s+(?:hour|hr|year|annum)\b|"
    r"an?\s+hour\b|a\s+year\b|hourly\b|annually\b|salary\b|base\b)|"
    r"\$\s?\d[\d,.]*\s*k\b|\$\s?\d{2,3}(?:,\d{3})+\b|"
    r"\b\d[\d,.]*\s*k\s*(?:/\s*yr|per\s*year|base|salary)|"
    r"\b(?:hourly|bill|pay)\s+rate\b|\b(?:salary|compensation|pay|rate)\s+range\b",
    re.IGNORECASE,
)

_UNSAFE_FILENAME_CHARS = re.compile(r"[^A-Za-z0-9_.-]")


class LLMApplyError(RuntimeError):
    """Raised when the candidate profile is missing or the LLM call fails unrecoverably."""


@dataclass
class CallMetrics:
    """Usage/cost accounting for one Anthropic API call."""

    step: str  # "evaluate" | "generate" | "house_rule_repair"
    model: str
    input_tokens: int = 0
    output_tokens: int = 0
    elapsed_s: float = 0.0
    cost_usd: float | None = None


def _cost_usd(
    model: str,
    input_tokens: int,
    output_tokens: int,
    cache_read_tokens: int = 0,
) -> float | None:
    from job_tracker.pipeline.llm_extract import _cost_usd as _extract_cost

    return _extract_cost(model, input_tokens, output_tokens, cache_read_tokens)


def _sum_metrics(step: str, model: str, calls: list[CallMetrics]) -> CallMetrics:
    """Roll up every call made in service of one logical step (including any
    JSON-repair or house-rule-repair retries) into a single step-level total,
    so "cost of the generate step" means everything it took to get a usable
    result, not just the first (possibly-failed) call."""
    input_tokens = sum(c.input_tokens for c in calls)
    output_tokens = sum(c.output_tokens for c in calls)
    elapsed_s = sum(c.elapsed_s for c in calls)
    costs = [c.cost_usd for c in calls if c.cost_usd is not None]
    cost_usd = sum(costs) if costs else None
    return CallMetrics(
        step=step, model=model, input_tokens=input_tokens, output_tokens=output_tokens,
        elapsed_s=elapsed_s, cost_usd=cost_usd,
    )


@dataclass
class EvaluationResult:
    verdict: str  # "pursue" | "review" | "pass"
    match_pct: float
    job_summary: str = ""
    # Each item: {"check": str, "status": "clean" | "warning" | "fail", "notes": str}.
    # One row per CLAUDE.md §3 dealbreaker plus comp floor / remote-location fit /
    # durability lens (§2) — the model derives the exact set from whatever the
    # loaded candidate profile's dealbreaker table actually contains, so this
    # isn't hardcoded to today's five checks.
    dealbreaker_checks: list[dict] = field(default_factory=list)
    # Each item: {"requirement": str, "evidence": str, "strength": "very_strong" |
    # "strong" | "moderate" | "minor_gap" | "gap"}.
    skills_alignment: list[dict] = field(default_factory=list)
    # Notable non-dealbreaker concerns worth flagging (e.g. a title/seniority
    # mismatch, an ambiguous hybrid policy) — things that don't fail the
    # dealbreaker sweep but should still shape how the candidate approaches it.
    flags: list[str] = field(default_factory=list)
    rationale: str = ""
    # Only on pursue/review — concrete guidance for how to position the
    # application (what to lead with, what to downplay, an angle for the
    # cover letter) given whatever `flags` surfaced. Empty on a clean pass.
    framing_guidance: list[str] = field(default_factory=list)
    # CLAUDE.md §11 step 4 — a short skills-only structural read, independent
    # of whether dealbreakers actually fired, e.g. "JD structure matches resume"
    # or "JD structure does not match resume". Lets the verdict line separate
    # "does this look good on paper" from the final pursue/review/pass call.
    structural_verdict: str = ""
    # CLAUDE.md §10 step 5 — only when a dealbreaker is soft/confirmable
    # rather than absolute (e.g. remote eligibility unstated, not ruled
    # out): the one concrete, low-effort action that would resolve it
    # before writing the role off. Empty when nothing is actionable.
    next_step: str = ""
    # CLAUDE.md §10 step 6 — only on pursue/review: a short closing
    # paragraph (2-4 sentences) synthesizing framing_guidance into one
    # coherent cover-letter narrative angle, not a list of separate tactics.
    # Empty on a clean pass.
    cover_letter_strategy: str = ""
    # CLAUDE.md §10 step 7 — only on pursue/review: concrete talking points
    # for presenting this background out loud in an interview — what to
    # lead with verbally, how to preempt any flags, which specific
    # engagement/project to have ready as the go-to example. Empty on pass.
    interview_prep: list[str] = field(default_factory=list)
    metrics: CallMetrics | None = None


@dataclass
class PackageResult:
    evaluation: EvaluationResult
    jd_path: Path | None = None
    review_path: Path | None = None
    resume_path: Path | None = None
    cover_letter_path: Path | None = None
    warnings: list[str] = field(default_factory=list)
    generate_metrics: CallMetrics | None = None

    @property
    def total_input_tokens(self) -> int:
        return (self.evaluation.metrics.input_tokens if self.evaluation.metrics else 0) + (
            self.generate_metrics.input_tokens if self.generate_metrics else 0
        )

    @property
    def total_output_tokens(self) -> int:
        return (self.evaluation.metrics.output_tokens if self.evaluation.metrics else 0) + (
            self.generate_metrics.output_tokens if self.generate_metrics else 0
        )

    @property
    def total_elapsed_s(self) -> float:
        return (self.evaluation.metrics.elapsed_s if self.evaluation.metrics else 0.0) + (
            self.generate_metrics.elapsed_s if self.generate_metrics else 0.0
        )

    @property
    def total_cost_usd(self) -> float | None:
        parts = [
            m.cost_usd
            for m in (self.evaluation.metrics, self.generate_metrics)
            if m is not None and m.cost_usd is not None
        ]
        return sum(parts) if parts else None


def _load_candidate_profile() -> str:
    if not _CANDIDATE_PROFILE_PATH.exists():
        raise LLMApplyError(
            f"Candidate profile not found at {_CANDIDATE_PROFILE_PATH}. Set "
            "JOB_TRACKER_CANDIDATE_PROFILE_PATH if it lives somewhere else."
        )
    return _CANDIDATE_PROFILE_PATH.read_text(encoding="utf-8")


# The SDK's default is 600s per attempt (with retries on top) — fine for a
# one-off call, but a batch run (e.g. triage_recruiter_inbox.py over a large
# backlog) can silently stall for an hour-plus if even one call/retry hits a
# slow patch, since nothing in this codebase's call sites has its own
# timeout. Real evaluate/generate calls finish in well under a minute; a
# call still running after 2 is almost certainly stuck, not just slow, and
# job-tracker's built-in JSON-repair retry (see `_call_and_parse_json`)
# already covers the "got a bad response, try once more" case on top of this.
_ANTHROPIC_TIMEOUT_S = 120.0


def _client():
    return llm_provider.client(timeout_s=_ANTHROPIC_TIMEOUT_S, error_cls=LLMApplyError)


def _parse_json_object(raw: str) -> dict:
    text = raw.strip()
    if text.startswith("```"):
        text = text.strip("`").strip()
        if text.lower().startswith("json"):
            text = text[4:].strip()
    data = json.loads(text)
    if not isinstance(data, dict):
        raise LLMApplyError(f"expected a JSON object, got {type(data).__name__}")
    return data


def _estimate_tokens(text: str) -> int:
    """Rough English token estimate (~4 chars/token). Good enough for pre-call cost."""
    return max(1, (len(text) + 3) // 4)


def _fmt_usd(cost: float | None) -> str:
    return f"${cost:.4f}" if cost is not None else "n/a"


def _predicted_call_cost(
    model: str, system: str, user: str, *, max_tokens: int
) -> tuple[float | None, int, int]:
    """Pre-call cost estimate: chars/4 for input, ~25% of max_tokens for expected output."""
    est_in = _estimate_tokens(system) + _estimate_tokens(user)
    est_out = max(64, min(max_tokens, max_tokens // 4))
    return _cost_usd(model, est_in, est_out), est_in, est_out


def _print_llm_call_pred(step: str, cost: float | None, est_in: int, est_out: int) -> None:
    print(
        f"    [llm {step}] pred ~{_fmt_usd(cost)} (est. {est_in} in / ~{est_out} out)",
        flush=True,
    )


def _print_llm_call_actual(metrics: CallMetrics) -> None:
    """Emit approximate USD cost immediately after every Anthropic API call."""
    print(
        f"    [llm {metrics.step}] actual ~{_fmt_usd(metrics.cost_usd)} "
        f"({metrics.input_tokens} in / {metrics.output_tokens} out, {metrics.elapsed_s:.1f}s)",
        flush=True,
    )


def _call(
    system: str,
    user: str,
    *,
    model: str,
    client=None,
    max_tokens: int = 4096,
    step: str = "call",
    thinking: dict | None = None,
    effort: str | None = None,
) -> tuple[str, CallMetrics]:
    """One call. `thinking` and `effort` are sent only when given: `effort`
    ("low" to "max") is how much the model reasons before it answers."""
    client = client or _client()
    pred_cost, est_in, est_out = _predicted_call_cost(model, system, user, max_tokens=max_tokens)
    _print_llm_call_pred(step, pred_cost, est_in, est_out)
    start = time.monotonic()
    extra: dict = {"thinking": thinking} if thinking is not None else {}
    if effort is not None:
        extra["output_config"] = {"effort": effort}
    response = client.messages.create(
        model=model,
        max_tokens=max_tokens,
        system=system,
        messages=[{"role": "user", "content": user}],
        **extra,
    )
    elapsed_s = time.monotonic() - start
    text = "".join(block.text for block in response.content if getattr(block, "type", "") == "text")
    usage = getattr(response, "usage", None)
    input_tokens = getattr(usage, "input_tokens", 0) or 0
    output_tokens = getattr(usage, "output_tokens", 0) or 0
    metrics = CallMetrics(
        step=step, model=model, input_tokens=input_tokens, output_tokens=output_tokens,
        elapsed_s=elapsed_s, cost_usd=_cost_usd(model, input_tokens, output_tokens),
    )
    _print_llm_call_actual(metrics)
    log_call(step=step, model=model, input_tokens=input_tokens, output_tokens=output_tokens, cost_usd=metrics.cost_usd)
    return text, metrics


_REPAIR_SYSTEM_PROMPT = (
    "The text below was supposed to be a single valid JSON object but failed to parse "
    f"({{error}}). Output ONLY the corrected, valid JSON object — same content and keys, "
    "just fix the syntax (e.g. escape stray quotes inside string values). No markdown fences, no prose."
)


def _call_and_parse_json(
    system: str,
    user: str,
    *,
    model: str,
    client=None,
    max_tokens: int = 4096,
    step: str = "call",
    thinking: dict | None = None,
    effort: str | None = None,
) -> tuple[dict, list[CallMetrics]]:
    """Call the model and parse its JSON response, with one repair retry if the
    first response isn't valid JSON (observed failure mode: an unescaped quote
    inside a generated string value, e.g. around a quoted program name).
    Returns the parsed dict plus every CallMetrics incurred (1 normally, 2 if
    a repair retry was needed)."""
    client = client or _client()
    raw, metrics = _call(
        system, user, model=model, client=client, max_tokens=max_tokens, step=step, thinking=thinking, effort=effort
    )
    if not raw.strip():
        # Nothing to repair: the output budget went to thinking before any text.
        raise LLMApplyError(f"{step}: empty response after {metrics.output_tokens} output tokens")
    try:
        return _parse_json_object(raw), [metrics]
    except (json.JSONDecodeError, LLMApplyError) as exc:
        logger.warning("JSON parse failed, retrying with a repair call: %s", exc)
        repaired, repair_metrics = _call(
            _REPAIR_SYSTEM_PROMPT.format(error=exc),
            raw,
            model=model,
            client=client,
            max_tokens=max_tokens,
            step=f"{step}_json_repair",
            thinking=thinking,
            effort=effort,
        )
        return _parse_json_object(repaired), [metrics, repair_metrics]


_EVAL_SYSTEM_PROMPT = """You evaluate a job description against a specific candidate's real background, \
using the candidate profile document below, which defines the "JD Match Framework" the candidate uses \
(see its "JD Match Framework" section). Follow that framework's steps exactly: dealbreaker sweep, then \
skills alignment, then an honest match percentage, then a verdict. Produce a review detailed enough that \
the candidate can decide whether to pursue this role WITHOUT re-reading the original JD.

Rules:
- Never invent experience, skills, or history not present in the candidate profile.
- Use "pursue" when the dealbreaker sweep clears and the match is genuinely strong.
- Use "pass" when a real (load-bearing) dealbreaker fires, or the match is weak.
- Use "review" only for genuinely borderline cases worth a human's own judgment.
- Work authorization / citizenship (CRITICAL — evaluation vs deliverables): the candidate \
profile states (for targeting/evaluation only) that Shawn is a US citizen and needs no visa \
sponsorship. Treat JD requirements like 'US citizens only', 'must be a US citizen', 'authorized \
to work in the US without sponsorship', or equivalent as ✅ clean / a clear FIT in \
"dealbreaker_checks" — never "warning", never "fail", and never invent a next_step to \
"confirm citizenship". Do NOT choose verdict "review" solely because the JD requires \
citizenship or no-sponsorship work auth, and do NOT treat the deliverables ban on stating \
citizenship (house rule — résumé/cover letter must omit the topic) as an inability to \
confirm fit during evaluation. (Active security-clearance possession is a separate question \
from citizenship/sponsorship — only citizenship / no-sponsorship is auto-cleared here.)
- A skill or technology mentioned only as one alternative among several acceptable options \
(e.g. "React (or Angular)", "Golang, Java, Python, Ruby, C#, or similar") is NOT load-bearing on its own \
unless the surrounding text makes clear it's the team's actual primary/required choice.
- "job_summary": 2-3 plain sentences on what the role/team actually does, based on the JD text — not a \
sales pitch, just enough for the candidate to recall this specific posting later without re-reading it.
- "dealbreaker_checks": one row per check the candidate profile's dealbreaker table/targeting section \
defines (e.g. banned stack items, employment type, compensation floor, location/remote fit) PLUS the \
profile's "durability lens" if it has one. Each row's "status" is "clean" (no concern), "warning" (a \
soft/non-fatal concern worth noting), or "fail" (an actual dealbreaker). "notes" must be a SPECIFIC, \
narrative explanation that cites the JD's actual language for that check (quote or closely paraphrase the \
relevant phrase) — never a generic restatement of the rule with no citation. When citing the JD's exact \
wording, wrap it in single quotes ('...'), never double quotes.
- "skills_alignment": one row per significant JD requirement, each mapped to the candidate's actual \
matching evidence (a named real engagement or portfolio project from the profile, not a vague yes/no). \
"strength" is one of "very_strong", "strong", "moderate", "minor_gap", "gap" — "gap" only if the profile \
has genuinely nothing relevant to point to for that requirement. This is rendered later as a "Strong (real \
overlap):" list (requirement -> evidence, for very_strong/strong/moderate rows) followed by a single \
"Gaps:" line (for minor_gap/gap rows), so write each "evidence" string as a complete, standalone clause \
that reads well in that format (e.g. 'linkage-engine (Java 21, Spring Boot, Aurora PostgreSQL, ECS \
Fargate)'), not a sentence fragment that depends on surrounding table context.
- "flags": notable concerns that are NOT dealbreakers but still change how the candidate should approach \
this application — e.g. a title/seniority mismatch (JD's actual day-to-day responsibilities read as more \
junior or more senior than the title suggests), an unusually vague scope, a signal the team is much \
earlier/later stage than the durability lens prefers. Empty list if nothing stands out.
- "structural_verdict": a short skills-only structural read — exactly \
"JD structure matches resume" or "JD structure does not match resume" \
(never "PASS on structure" / "FAIL on structure", which collides with the \
pursue/review/pass recommendation). This is purely skills/experience fit, \
independent of whether any dealbreaker actually fired. It can (and often will) \
differ from "verdict" once dealbreakers are factored in — e.g. a strong skills \
match that still gets a "pass" verdict because of a hard location dealbreaker.
- "next_step": only when a dealbreaker is soft/confirmable rather than absolute (e.g. remote eligibility \
is unstated in the JD rather than explicitly ruled out, or a compensation range is unlisted) — name the \
ONE concrete, low-effort action that would resolve that open question before writing the role off (e.g. \
"ask the recruiter whether this specific req is remote-eligible before investing in a full application"). \
Empty string when there is nothing actionable to check (e.g. the dealbreaker is stated outright, or there \
are no dealbreaker concerns at all).
- "framing_guidance": only populate on "pursue" or "review" — concrete, specific advice for HOW to \
position the application given whatever "flags" surfaced (what to lead with, what to downplay or reframe, \
a concrete cover-letter angle). Not generic advice ("highlight your skills") — it must reference the \
specific flags/gaps found for this role. Empty list on "pass".
- "cover_letter_strategy": only on "pursue" or "review" — a short closing paragraph (2-4 sentences) that \
synthesizes "framing_guidance" into ONE coherent narrative angle for the cover letter (not a restatement of \
the bullet list). Empty string on "pass".
- "interview_prep": only on "pursue" or "review" — a list of concrete talking points for presenting this \
background out loud in an interview: what to lead with verbally, how to preempt/address any "flags" above, \
and which specific named engagement/project to have ready as the go-to example for this role's core \
requirement. Not generic advice. Empty list on "pass".

JSON output requirements — read carefully, your response is parsed by a strict JSON parser with no tolerance \
for the mistakes below:
- Every string value must contain ONLY single quotes for any quoting — NEVER a double-quote character (") \
anywhere inside a string value. Double quotes are reserved for JSON syntax itself; one stray unescaped " \
inside a value breaks the entire response.
- Every string value must be a single line: never put a literal line break inside a string. If a note needs \
multiple sentences, separate them with a space, not a newline.
- Keep every string field concise (1-3 sentences, or one short clause for "evidence"/"requirement") — this \
is a structured record for quick scanning, not an essay.

Respond with ONLY a raw JSON object (no markdown fences, no prose outside the JSON), with exactly these keys:
{
  "job_summary": string,
  "dealbreaker_checks": [ {"check": string, "status": "clean" | "warning" | "fail", "notes": string}, ... ],
  "skills_alignment": [
    {"requirement": string, "evidence": string, "strength": "very_strong" | "strong" | "moderate" | "minor_gap" | "gap"}, ...
  ],
  "match_pct": number (0-100),
  "flags": [string, ...],
  "structural_verdict": string,
  "next_step": string,
  "verdict": "pursue" | "review" | "pass",
  "rationale": string,
  "framing_guidance": [string, ...],
  "cover_letter_strategy": string,
  "interview_prep": [string, ...]
}

--- CANDIDATE PROFILE ---
{profile}
--- END CANDIDATE PROFILE ---
"""

_GENERATE_SYSTEM_PROMPT = """You write a tailored résumé and cover letter for a candidate applying to a \
specific job, using ONLY the real background documented in the candidate profile below. Follow every \
house rule, structure rule, and content rule in that document exactly (canonical résumé structure, career \
timeline/dates, education formatting, banned terms, IC-only framing, and the "Generation Workflow & Output \
Conventions" content rules) — especially:
- Do NOT invent experience, employers, projects, or skills not present in the profile.
- Do NOT include any compensation figure/range, availability statement, or work-authorization statement of \
any kind — this includes citizenship, residency, green-card, sponsorship, or security-clearance-eligibility \
statements, EVEN IF the job description requires them or mentions clearance/citizenship requirements. Simply \
omit the topic entirely; do not reassure the reader about it.
- Do NOT include years on any degree, patent, or certification.
- Tailor bullets/skills selection to this specific JD by choosing from the candidate's real portfolio \
projects and technical anchors — pick what's actually relevant, don't list everything.
- "experience" MUST contain all six employers, in exactly this order: Spexture (Independent Consulting), \
SeniorLink (now Careforth), BigR.io, ClipFile, Sierra Vista Group, HomePortfolio (always LAST). Never drop an \
employer to save space: an employer that matters less for this JD still gets its heading, dates, title and \
one short bullet. Titles for the two not named below: "Senior Software Engineer" for BigR.io and \
"Co-founder — AI/NLP Senior Full-Stack Engineer" for ClipFile.
- The résumé must fit on two pages, which in this template is about 550 words in total (summary, skills, \
every heading and bullet, education). Spend the space on the two or three engagements or projects that match \
this JD best, and keep every other entry to one or two short bullets.
- Every "experience" entry MUST include a "role_note" with an explicit job title — do not leave it null just \
because the JD doesn't emphasize titles. Use the candidate profile's canonical titles per employer (e.g. \
"Independent Consultant — Senior Software Engineer / Data Engineer" for Spexture, "Senior Data Engineer" or \
"Senior Software Engineer" for SeniorLink depending on which the JD skews toward, "Co-founder and Technical \
Lead" for Sierra Vista Group, "Co-founder & CTO" for HomePortfolio).
- Under Spexture (Independent Consulting), subsection headings must be exactly "Spexture Portfolio Projects" \
and "Spexture Client Engagements" (not the shorter "Portfolio Projects" / "Client Engagements").
- The cover letter body should tie 2-3 concrete real engagements/projects to this JD's stated needs.
- For BigR.io, write "voice-to-text service"; do NOT name Amazon Transcribe (the profile records an \
unresolved date conflict for it).
- Never write "exactly the" about a match between past work and this role; say "the same class of" or \
"closely mirrors".
- Do not write a salutation naming a specific person unless one is explicitly given in the job description \
below; otherwise use "Dear Hiring Team,".

Respond with ONLY a raw JSON object (no markdown fences, no prose outside the JSON), with exactly this shape:
{
  "resume": {
    "positioning_line": string,
    "summary": string,
    "skills": [string, ...],
    "experience": [
      {
        "employer": string,
        "dates": string,
        "role_note": string | null,
        "bullets": [string, ...],
        "subsections": [ {"heading": string, "bullets": [string, ...]}, ... ]
      }
    ],
    "education": [string, ...]
  },
  "cover_letter": {
    "salutation": string,
    "paragraphs": [string, ...]
  }
}

--- CANDIDATE PROFILE ---
{profile}
--- END CANDIDATE PROFILE ---
"""


_VERDICTS = ("pursue", "review", "pass")


def evaluate_lead(
    jd_text: str,
    *,
    company: str,
    title: str,
    model: str = DEFAULT_MODEL,
    client=None,
) -> EvaluationResult:
    profile = _load_candidate_profile()
    system = _EVAL_SYSTEM_PROMPT.replace("{profile}", profile)
    user = f"Company: {company}\nTitle: {title}\n\nJob description:\n{jd_text}"
    # max_tokens=16000 (raised from 8192 on 2026-07-12) — a batch run showed
    # ~25% of "evaluate" calls still truncating mid-JSON at 8192, always in
    # the schema's last fields (cover_letter_strategy/interview_prep) rather
    # than from a malformed/unescaped string, per direct inspection of the
    # raw (pre-parse) response text. The narrative-heavy 2026-07-11 schema
    # (job_summary, cited dealbreaker notes, per-row skills evidence,
    # framing_guidance/cover_letter_strategy/interview_prep) can genuinely
    # run past 8192 output tokens for a JD with many distinct requirements;
    # raising the ceiling doesn't raise cost since billing is by tokens
    # actually generated, not the ceiling.
    data, calls = _call_and_parse_json(system, user, model=model, client=client, max_tokens=16000, step="evaluate")
    verdict = str(data.get("verdict", "")).strip().lower()
    if verdict not in _VERDICTS:
        logger.warning("evaluate returned verdict %r, retrying once", data.get("verdict"))
        data, retry_calls = _call_and_parse_json(
            system, user, model=model, client=client, max_tokens=16000, step="evaluate"
        )
        calls = [*calls, *retry_calls]
        verdict = str(data.get("verdict", "")).strip().lower()
        if verdict not in _VERDICTS:
            raise LLMApplyError(f"evaluate returned verdict {data.get('verdict')!r}, expected one of {_VERDICTS}")

    def _dict_list(key: str, expected_keys: tuple[str, ...]) -> list[dict]:
        items = data.get(key) or []
        out = []
        for item in items:
            if isinstance(item, dict):
                out.append({k: str(item.get(k, "")) for k in expected_keys})
            elif item:
                # Defensive: tolerate an older/degraded flat-string response
                # (e.g. from a JSON-repair retry that lost structure) rather
                # than dropping the note entirely.
                out.append({expected_keys[0]: str(item)})
        return out

    return EvaluationResult(
        verdict=verdict,
        match_pct=float(data.get("match_pct", 0) or 0),
        job_summary=str(data.get("job_summary", "")),
        dealbreaker_checks=_dict_list("dealbreaker_checks", ("check", "status", "notes")),
        skills_alignment=_dict_list("skills_alignment", ("requirement", "evidence", "strength")),
        flags=[str(f) for f in (data.get("flags") or [])],
        rationale=str(data.get("rationale", "")),
        framing_guidance=[str(g) for g in (data.get("framing_guidance") or [])],
        structural_verdict=_canonical_structural_verdict(str(data.get("structural_verdict", ""))),
        next_step=str(data.get("next_step", "")),
        cover_letter_strategy=str(data.get("cover_letter_strategy", "")),
        interview_prep=[str(g) for g in (data.get("interview_prep") or [])],
        metrics=_sum_metrics("evaluate", model, calls),
    )


_STATUS_LABEL = {"clean": "✅ Clean", "warning": "⚠️ Warning", "fail": "🔴 Fail"}
_STRENGTH_LABEL = {
    "very_strong": "Very strong",
    "strong": "Strong",
    "moderate": "Moderate",
    "minor_gap": "Minor gap",
    "gap": "Gap",
}
_GAP_STRENGTHS = {"minor_gap", "gap"}


def _group_skills_alignment(skills_alignment: list[dict]) -> tuple[list[tuple[str, str]], str]:
    """Split skills_alignment rows into (a) "Strong (real overlap)" pairs of
    (requirement, evidence) for very_strong/strong/moderate rows, and (b) a
    single comma-joined "Gaps" summary string for minor_gap/gap rows — the
    grouped-prose format CLAUDE.md §10 step 2 specifies, mirroring how a
    live Claude-on-Chrome JD review presents this (table cells don't carry
    that narrative style as well as prose does)."""
    strong: list[tuple[str, str]] = []
    gap_parts: list[str] = []
    for row in skills_alignment:
        requirement = row.get("requirement", "")
        evidence = row.get("evidence", "")
        if row.get("strength", "") in _GAP_STRENGTHS:
            gap_parts.append(f"{requirement} ({evidence})" if evidence else requirement)
        else:
            strong.append((requirement, evidence))
    return strong, ", ".join(gap_parts)


def render_jd_review(evaluation: EvaluationResult, *, company: str, title: str) -> str:
    """Render an `EvaluationResult` as a human-readable markdown JD review —
    the "About the job / dealbreaker sweep / skills alignment / recommendation"
    report format the candidate reviews leads in (see chat history for the
    reference example this mirrors). Deterministic and free — pure formatting
    over already-computed evaluation data, no LLM call."""
    lines = [f"## {title} @ {company}", ""]

    if evaluation.job_summary:
        lines += ["### About the job", "", evaluation.job_summary, ""]

    if evaluation.dealbreaker_checks:
        lines += ["### Dealbreaker sweep", "", "| Check | Status | Notes |", "|---|---|---|"]
        for row in evaluation.dealbreaker_checks:
            status = _STATUS_LABEL.get(row.get("status", ""), row.get("status", ""))
            lines.append(f"| {row.get('check', '')} | {status} | {row.get('notes', '')} |")
        lines.append("")
        n_fail = sum(1 for r in evaluation.dealbreaker_checks if r.get("status") == "fail")
        lines.append("**No hard dealbreakers.**" if n_fail == 0 else f"**{n_fail} hard dealbreaker(s) fired.**")
        lines.append("")

    if evaluation.skills_alignment:
        strong, gaps = _group_skills_alignment(evaluation.skills_alignment)
        lines += ["### Skills alignment", ""]
        if strong:
            lines.append("**Strong (real overlap):**")
            lines += [f"- {req} → {ev}" if ev else f"- {req}" for req, ev in strong]
            lines.append("")
        if gaps:
            lines.append(f"**Gaps:** {gaps}")
            lines.append("")

    verdict_line = f"**Verdict: ~{evaluation.match_pct:.0f}% skills match"
    structural = _canonical_structural_verdict(evaluation.structural_verdict)
    if structural:
        verdict_line += f" / {structural}"
    verdict_line += ".**"
    if evaluation.rationale:
        verdict_line += f" {evaluation.rationale}"
    lines.append(verdict_line.strip())
    lines.append("")

    if evaluation.next_step:
        lines.append(f"**Next step:** {evaluation.next_step}")
        lines.append("")

    if evaluation.flags:
        lines += ["### Flags", ""]
        lines += [f"- {flag}" for flag in evaluation.flags]
        lines.append("")

    lines.append(f"### Recommendation: {evaluation.verdict.upper()}")
    if evaluation.framing_guidance:
        lines.append("")
        lines += [f"- {g}" for g in evaluation.framing_guidance]
    lines.append("")

    if evaluation.cover_letter_strategy:
        lines += ["### Cover letter strategy", "", evaluation.cover_letter_strategy, ""]

    if evaluation.interview_prep:
        lines += ["### Interview prep", ""]
        lines += [f"- {tip}" for tip in evaluation.interview_prep]
        lines.append("")

    return "\n".join(lines).rstrip() + "\n"


def _add_table(doc: Document, *, headers: tuple[str, ...], rows: list[tuple[str, ...]]) -> None:
    table = doc.add_table(rows=1, cols=len(headers))
    table.style = "Table Grid"
    for cell, header in zip(table.rows[0].cells, headers):
        cell.text = header
        for p in cell.paragraphs:
            for run in p.runs:
                run.bold = True
    for row in rows:
        cells = table.add_row().cells
        for cell, value in zip(cells, row):
            cell.text = value


_RULE_STATUS_LABEL = {True: "🔴 Fired (load-bearing)", False: "⚠️ Mentioned (not load-bearing)"}


def render_no_llm_review_docx(
    score: ScoreResult,
    *,
    company: str,
    title: str,
    out_dir: Path = DEFAULT_OUTPUT_ROOT,
    multi_lead: bool = False,
    sibling_titles: tuple[str, ...] = (),
) -> Path:
    """Render a `ScoreResult` (scoring.scorer.score_jd — free, deterministic,
    no LLM call) as `no-LLM-review.docx`: the first tier of the two-tier
    review pipeline (2026-07-11). Every lead gets one of these; only leads
    that clear `should_run_llm_review(score)` go on to a second,
    LLM-backed `full-LLM-review.docx` (see `render_jd_review_docx`)."""
    doc = Document()
    hide_drawing_grid(doc)
    doc.add_heading(f"{title} @ {company}", level=1)
    p = doc.add_paragraph()
    p.add_run("Rule-based review — no LLM call made.").italic = True

    if score.dealbreaker_hits:
        doc.add_heading("Dealbreaker sweep (rule-based)", level=2)
        _add_table(
            doc,
            headers=("Check", "Status", "Hits"),
            rows=[
                (h.label, _RULE_STATUS_LABEL[h.load_bearing], str(h.hit_count))
                for h in score.dealbreaker_hits
            ],
        )
        n_fail = sum(1 for h in score.dealbreaker_hits if h.load_bearing)
        p = doc.add_paragraph()
        p.add_run("No hard dealbreakers." if n_fail == 0 else f"{n_fail} hard dealbreaker(s) fired.").bold = True

    doc.add_heading("Skills alignment (rule-based, keyword match)", level=2)
    if score.matched_skills:
        doc.add_paragraph("Matched: " + ", ".join(sorted(score.matched_skills)))
    else:
        doc.add_paragraph("No known skills matched against this JD text.")

    p = doc.add_paragraph()
    p.add_run(f"Match: ~{score.match_pct:.0f}% (rule-based, JD-relative).").bold = True
    p.add_run(f" Recognized JD tech vocabulary weight: {score.relevant_weight:.0f}.")

    if score.rationale:
        doc.add_heading("Rationale", level=2)
        for line in score.rationale:
            doc.add_paragraph(line, style="List Bullet")

    doc.add_heading(f"Recommendation: {score.verdict.upper()}", level=2)
    gate = should_run_llm_review(score)
    doc.add_paragraph(
        "This score clears the full-LLM-review threshold — a deeper LLM-backed review follows."
        if gate
        else "Below the full-LLM-review threshold — no LLM call made for this lead."
    )

    out_path = (
        _job_folder(out_dir, company=company, title=title, multi_lead=multi_lead, sibling_titles=sibling_titles)
        / "no-LLM-review.docx"
    )
    doc.save(str(out_path))
    return out_path


def render_jd_review_docx(
    evaluation: EvaluationResult,
    *,
    company: str,
    title: str,
    out_dir: Path = DEFAULT_OUTPUT_ROOT,
    multi_lead: bool = False,
    sibling_titles: tuple[str, ...] = (),
) -> Path:
    """Render an `EvaluationResult` as `full-LLM-review.docx` in that job's
    folder — the docx counterpart of `render_jd_review()`'s markdown, with
    the dealbreaker sweep and skills alignment as real tables instead of
    markdown pipe-tables (this is a saved artifact, not a terminal print).

    2026-07-11 two-tier restructure: this is now specifically the *second*
    tier (LLM-backed, nuanced) of the review pipeline — see
    `render_no_llm_review_docx` for the free/deterministic first tier that
    gates whether this one ever runs (`scoring.scorer.should_run_llm_review`)."""
    doc = Document()
    hide_drawing_grid(doc)
    doc.add_heading(f"{title} @ {company}", level=1)

    if evaluation.job_summary:
        doc.add_heading("About the job", level=2)
        doc.add_paragraph(evaluation.job_summary)

    if evaluation.dealbreaker_checks:
        doc.add_heading("Dealbreaker sweep", level=2)
        _add_table(
            doc,
            headers=("Check", "Status", "Notes"),
            rows=[
                (
                    row.get("check", ""),
                    _STATUS_LABEL.get(row.get("status", ""), row.get("status", "")),
                    row.get("notes", ""),
                )
                for row in evaluation.dealbreaker_checks
            ],
        )
        n_fail = sum(1 for r in evaluation.dealbreaker_checks if r.get("status") == "fail")
        p = doc.add_paragraph()
        p.add_run(
            "No hard dealbreakers." if n_fail == 0 else f"{n_fail} hard dealbreaker(s) fired."
        ).bold = True

    if evaluation.skills_alignment:
        doc.add_heading("Skills alignment", level=2)
        strong, gaps = _group_skills_alignment(evaluation.skills_alignment)
        if strong:
            p = doc.add_paragraph()
            p.add_run("Strong (real overlap):").bold = True
            for req, ev in strong:
                doc.add_paragraph(f"{req} → {ev}" if ev else req, style="List Bullet")
        if gaps:
            p = doc.add_paragraph()
            p.add_run("Gaps: ").bold = True
            p.add_run(gaps)

    p = doc.add_paragraph()
    verdict_run_text = f"Verdict: ~{evaluation.match_pct:.0f}% skills match"
    structural = _canonical_structural_verdict(evaluation.structural_verdict)
    if structural:
        verdict_run_text += f" / {structural}"
    verdict_run_text += "."
    p.add_run(verdict_run_text).bold = True
    if evaluation.rationale:
        p.add_run(f" {evaluation.rationale}")

    if evaluation.next_step:
        p = doc.add_paragraph()
        p.add_run("Next step: ").bold = True
        p.add_run(evaluation.next_step)

    if evaluation.flags:
        doc.add_heading("Flags", level=2)
        for flag in evaluation.flags:
            doc.add_paragraph(flag, style="List Bullet")

    doc.add_heading(f"Recommendation: {evaluation.verdict.upper()}", level=2)
    for guidance in evaluation.framing_guidance:
        doc.add_paragraph(guidance, style="List Bullet")

    if evaluation.cover_letter_strategy:
        doc.add_heading("Cover letter strategy", level=2)
        doc.add_paragraph(evaluation.cover_letter_strategy)

    if evaluation.interview_prep:
        doc.add_heading("Interview prep", level=2)
        for tip in evaluation.interview_prep:
            doc.add_paragraph(tip, style="List Bullet")

    out_path = (
        _job_folder(out_dir, company=company, title=title, multi_lead=multi_lead, sibling_titles=sibling_titles)
        / "full-LLM-review.docx"
    )
    doc.save(str(out_path))
    return out_path


def _generate_content(
    jd_text: str,
    *,
    company: str,
    title: str,
    model: str,
    client=None,
) -> tuple[dict, list[CallMetrics]]:
    profile = _load_candidate_profile()
    system = _GENERATE_SYSTEM_PROMPT.replace("{profile}", profile)
    user = f"Company: {company}\nTitle: {title}\n\nJob description:\n{jd_text}"
    # max_tokens=16000 (raised from 8192 on 2026-08-19) — same fix as
    # evaluate_lead's 2026-07-12 change, for the same underlying failure
    # mode: a verbose JD (large candidate-profile context + a long JD, e.g.
    # a multi-generation-stack role) can genuinely push the résumé+cover-
    # letter JSON schema's output past 8192 tokens, truncating mid-string.
    # The existing repair retry (_call_and_parse_json's one-shot "fix the
    # syntax" call) is designed for a small unescaped-quote-style error, not
    # for recovering a truncated document — observed once (Pdsinc/LDS
    # Church lead) collapsing an entire résumé+cover-letter body down to
    # just the header when the repair call, given a JSON already cut off at
    # the token ceiling, "fixed" it by closing strings early instead of
    # regenerating the missing content. Raising the ceiling doesn't raise
    # cost since billing is by tokens actually generated, not the ceiling.
    return _call_and_parse_json(system, user, model=model, client=client, max_tokens=16000, step="generate")


_HOUSE_RULE_REPAIR_SYSTEM_PROMPT = """Rewrite the JSON object below, fixing ONLY these violations, and leave \
everything else exactly as-is:
{issues}

Specifically: remove any sentence or clause about citizenship, residency, green card, work authorization, or \
security-clearance eligibility (do not replace it with anything, just remove it and smooth the surrounding \
sentence); and remove any dollar figure, hourly rate, salary range, or compensation comparison (e.g. a \
W2-vs-C2C rate comparison) — again just remove it and smooth the surrounding sentence, don't replace it \
with a vaguer restatement of the same idea.

Respond with ONLY the corrected raw JSON object, same schema and keys, no markdown fences, no prose."""


def _repair_house_rule_violations(
    content: dict, *, issues: list[str], model: str, client=None
) -> tuple[dict, list[CallMetrics]]:
    system = _HOUSE_RULE_REPAIR_SYSTEM_PROMPT.format(issues="\n".join(f"- {i}" for i in issues))
    try:
        # max_tokens=16000 (2026-08-19, matches _generate_content above) —
        # this rewrites the full résumé+cover-letter JSON (same size as the
        # original generate call), so it's subject to the identical
        # truncation risk at the old 8192 ceiling.
        return _call_and_parse_json(
            system, json.dumps(content), model=model, client=client, max_tokens=16000, step="generate_house_rule_repair"
        )
    except (json.JSONDecodeError, LLMApplyError) as exc:
        logger.warning("House-rule repair pass failed (%s); keeping original content with warnings intact", exc)
        return content, []


def _check_house_rules_text(text: str) -> list[str]:
    """Same mechanical safety net as `_check_house_rules`, for callers that
    generate plain text rather than the résumé/cover-letter JSON shape
    (see `generate_followup_message` below)."""
    warnings = [f"banned term found: {term!r}" for term in _BANNED_TERMS if term.lower() in text.lower()]
    if _WORK_AUTH_RE.search(text):
        warnings.append(
            "possible work-authorization/citizenship/clearance statement found — remove before sending"
        )
    if _COMP_FIGURE_RE.search(text):
        warnings.append("possible compensation figure/rate/range found — remove before sending")
    return warnings


def _check_house_rules(content: dict, *, company: str) -> list[str]:
    """Mechanical safety net for the house rules the generation prompt states
    in natural language. Returns human-readable warning strings; never
    raises, and never silently edits content — callers should surface these
    to the user so they can review before sending anything out."""
    text = json.dumps(content)
    warnings = [f"banned term found: {term!r}" for term in _BANNED_TERMS if term.lower() in text.lower()]

    for part, label in (("resume", "résumé"), ("cover_letter", "cover letter")):
        if _WORK_AUTH_RE.search(json.dumps(content.get(part) or {})):
            warnings.append(
                f"possible work-authorization/citizenship/clearance statement found in {label} — "
                "CLAUDE.md bans these outright; remove before sending"
            )

    if _COMP_FIGURE_RE.search(text):
        warnings.append(
            "possible compensation figure/rate/range found — CLAUDE.md §4 rule 12 bans these outright "
            "(compensation is a live conversation, never written into the package); remove before sending"
        )

    return warnings


# CLAUDE.md §5: every tailored résumé lists all six employers, in this order.
# (marker matched in the employer heading, name used in warnings)
_CANONICAL_EMPLOYERS = (
    ("spexture", "Spexture (Independent Consulting)"),
    ("seniorlink", "SeniorLink (now Careforth)"),
    ("bigr", "BigR.io"),
    ("clipfile", "ClipFile"),
    ("sierra vista", "Sierra Vista Group"),
    ("homeportfolio", "HomePortfolio"),
)


def _experience_rank(entry: dict) -> int:
    employer = str(entry.get("employer", "")).lower()
    for rank, (marker, _name) in enumerate(_CANONICAL_EMPLOYERS):
        if marker in employer:
            return rank
    return len(_CANONICAL_EMPLOYERS) - 1  # unknown employer: ahead of HomePortfolio


def _check_experience_coverage(content: dict) -> list[str]:
    """Warn when the résumé leaves out one of the six employers. Kept apart
    from `_check_house_rules` on purpose: the repair pass only deletes text
    and has no profile to write a missing entry from, so these warnings go
    to the user without a repair call."""
    employers = " | ".join(
        str(e.get("employer", "")).lower() for e in (content.get("resume") or {}).get("experience") or []
    )
    return [
        f"résumé is missing employer {name!r} — CLAUDE.md §5 lists all six; add it before sending"
        for marker, name in _CANONICAL_EMPLOYERS
        if marker not in employers
    ]


# Two pages of the résumé template hold about 550 words. Calibrated 2026-12-19
# on generated packages: a 537-word résumé fills exactly two pages (checked in
# Word and in LibreOffice); six résumés of 586-791 words all ran to three.
_RESUME_MAX_WORDS = 550


def _resume_word_count(resume: dict) -> int:
    parts: list[str] = [str(resume.get("positioning_line") or ""), str(resume.get("summary") or "")]
    parts += [str(x) for x in resume.get("skills") or []]
    for entry in resume.get("experience") or []:
        parts += [str(entry.get("employer") or ""), str(entry.get("dates") or ""), str(entry.get("role_note") or "")]
        parts += [str(b) for b in entry.get("bullets") or []]
        for sub in entry.get("subsections") or []:
            parts.append(str(sub.get("heading") or ""))
            parts += [str(b) for b in sub.get("bullets") or []]
    parts += [str(x) for x in resume.get("education") or []]
    return sum(len(p.split()) for p in parts)


def _check_resume_length(content: dict) -> list[str]:
    words = _resume_word_count(content.get("resume") or {})
    if words <= _RESUME_MAX_WORDS:
        return []
    return [
        f"résumé is about {words} words; two pages hold about {_RESUME_MAX_WORDS} — "
        "it will likely run to a third page, trim before sending"
    ]


_RESUME_TRIM_SYSTEM_PROMPT = """The "resume" object in the JSON below is about {words} words and must come \
down to at most {limit} words so it fits on two pages. Shorten it and change nothing else:
- Keep every "experience" entry, in the same order, with its employer, dates and role_note unchanged.
- Shorten by tightening wording, merging or dropping the bullets least relevant to the role, and trimming the \
skills list. Cut most from the oldest employers; each must keep at least one bullet.
- Do not add any fact, number, tool or claim that is not already in the text.
- Leave "cover_letter" and "education" exactly as they are.

Respond with ONLY the corrected raw JSON object, same schema and keys, no markdown fences, no prose."""


def _trim_resume_to_length(
    content: dict, *, model: str, client=None, limit: int = _RESUME_MAX_WORDS
) -> tuple[dict, list[CallMetrics]]:
    """One model call that shortens an over-length résumé to `limit` words.
    Keeps the original if the call fails, drops an employer, or does not make
    it shorter."""
    words = _resume_word_count(content.get("resume") or {})
    system = _RESUME_TRIM_SYSTEM_PROMPT.format(words=words, limit=limit)
    try:
        trimmed, calls = _call_and_parse_json(
            system, json.dumps(content), model=model, client=client, max_tokens=16000, step="generate_length_trim"
        )
    except (json.JSONDecodeError, LLMApplyError) as exc:
        logger.warning("Résumé length-trim pass failed (%s); keeping the original length", exc)
        return content, []
    new_words = _resume_word_count(trimmed.get("resume") or {})
    lost = [w for w in _check_experience_coverage(trimmed) if w not in _check_experience_coverage(content)]
    if not new_words or new_words >= words or lost or not (trimmed.get("cover_letter") or {}).get("paragraphs"):
        logger.warning("Résumé length-trim pass returned unusable content; keeping the original")
        return content, calls
    return trimmed, calls


_RESUME_MAX_PAGES = 2
_SOFFICE_MAC = "/Applications/LibreOffice.app/Contents/MacOS/soffice"
_PDF_PAGE_RE = re.compile(rb"/Type\s*/Page(?![a-zA-Z])")


def _soffice_path() -> str | None:
    """LibreOffice's command-line program, or None when it is not installed."""
    found = os.environ.get("JOB_TRACKER_SOFFICE") or shutil.which("soffice")
    if found:
        return found
    return _SOFFICE_MAC if os.path.exists(_SOFFICE_MAC) else None


def docx_page_count(path: Path) -> int | None:
    """Pages the DOCX takes when rendered (LibreOffice, headless), or None when
    it cannot be measured: LibreOffice missing, the file missing, or the
    conversion failing. Never raises. A word count cannot stand in for this:
    résumés of 495-532 words ran to three pages while one of 537 fit on two
    (2026-12-19), because headings and short lines cost as much as full ones."""
    soffice = _soffice_path()
    if not soffice or not Path(path).is_file():
        return None
    try:
        with tempfile.TemporaryDirectory() as tmp:
            # Its own profile folder, so a LibreOffice the user has open cannot block it.
            subprocess.run(
                [
                    soffice, f"-env:UserInstallation=file://{tmp}/profile", "--headless",
                    "--convert-to", "pdf", "--outdir", tmp, str(path),
                ],
                capture_output=True, timeout=120, check=False,
            )
            pdf = Path(tmp) / (Path(path).stem + ".pdf")
            if not pdf.is_file():
                return None
            return len(_PDF_PAGE_RE.findall(pdf.read_bytes())) or None
    except (OSError, subprocess.SubprocessError) as exc:
        logger.warning("Could not count pages of %s: %s", path, exc)
        return None


def fit_resume_to_pages(
    content: dict, resume_path: Path, *, rerender, model: str, client=None, attempts: int = 3
) -> tuple[dict, Path, list[str], list[CallMetrics]]:
    """Measure the rendered résumé and, while it runs past two pages, shorten
    it by a tenth and render it again (`rerender(content) -> path`). Returns
    the content and path finally on disk, a warning if it is still too long,
    and the metrics of the trim calls. Does nothing when pages cannot be
    counted."""
    calls: list[CallMetrics] = []
    pages = docx_page_count(resume_path)
    for _ in range(attempts):
        if pages is None or pages <= _RESUME_MAX_PAGES:
            break
        words = _resume_word_count(content.get("resume") or {})
        trimmed, trim_calls = _trim_resume_to_length(content, model=model, client=client, limit=int(words * 0.9))
        calls += trim_calls
        if trimmed is content:
            break
        content = trimmed
        resume_path = rerender(content)
        pages = docx_page_count(resume_path)
    warnings = []
    if pages is not None and pages > _RESUME_MAX_PAGES:
        warnings.append(f"résumé renders to {pages} pages, the limit is {_RESUME_MAX_PAGES} — trim before sending")
    return content, resume_path, warnings, calls


_EMPTY_CONTENT_WARNING = (
    "the generator returned no résumé or cover-letter text — nothing was written; "
    "any earlier package in the folder is unchanged"
)


def content_is_empty(content: dict) -> bool:
    """True when a generate call came back without a résumé body or a letter
    (seen 2026-12-19 on a lead with a dealbreaker: the model declined, and a
    header-only résumé replaced the package already in the folder)."""
    resume = content.get("resume") or {}
    letter = content.get("cover_letter") or {}
    return not (resume.get("experience") or resume.get("summary") or letter.get("paragraphs"))


_FOLLOWUP_KINDS = ("thank_you", "status_check_in")

_THANK_YOU_SYSTEM_PROMPT = """You are drafting a short, warm, professional thank-you email from {name} to a \
contact after a job interview. 3-5 sentences: thank them for their time, reference any specific discussion \
points given below if there are any, reaffirm genuine interest in the role, and note you're glad to answer any \
follow-up questions. No subject line. Start with "Hi <FirstName>," (or "Hi," if no name is given) and sign off \
with "{name}" on its own line at the end — no other placeholder brackets anywhere in the output. Never invent \
interview details beyond what's given below. Never state a work-authorization/citizenship/clearance position, \
and never mention a dollar figure, hourly rate, salary, or compensation range.

Candidate background (for tone/context only — do not summarize or dump this into the letter):
{profile}"""

_STATUS_CHECK_IN_SYSTEM_PROMPT = """You are drafting a brief, polite check-in email from {name} to a recruiter \
or hiring contact, following up because some time has passed with no update on an application. 2-4 sentences: \
reference the role by name, note it's been a while since the last update, ask for a status update, and \
reaffirm continued interest — no pressure, impatience, or ultimatum in tone. No subject line. Start with "Hi \
<FirstName>," (or "Hi," if no name is given) and sign off with "{name}" on its own line at the end — no other \
placeholder brackets anywhere in the output. Never state a work-authorization/citizenship/clearance position, \
and never mention a dollar figure, hourly rate, salary, or compensation range.

Candidate background (for tone/context only — do not summarize or dump this into the letter):
{profile}"""


@dataclass
class FollowupMessageResult:
    kind: str  # "thank_you" | "status_check_in"
    text: str
    warnings: list[str] = field(default_factory=list)
    metrics: CallMetrics | None = None


def generate_followup_message(
    kind: str,
    *,
    company: str,
    title: str,
    contact_name: str = "",
    context: str = "",
    days_since_contact: int | None = None,
    model: str = DEFAULT_MODEL,
    client=None,
) -> FollowupMessageResult:
    """Draft a short follow-up email (never sent automatically — the caller
    saves/prints it for you to review and send by hand, same human-in-the-
    loop principle as the withdrawal-note idea in docs/JOB_CRM_VISION.md
    UC-8). `kind`:
      - "thank_you": post-interview thank-you note.
      - "status_check_in": a "haven't heard back in a while" nudge, meant
        to pair with `store.find_recent_rejection`'s sibling concept —
        `awaiting_response_since`/UC-6 — for deciding *when* one's overdue.
    """
    if kind not in _FOLLOWUP_KINDS:
        raise ValueError(f"kind must be one of {_FOLLOWUP_KINDS}, got {kind!r}")

    profile = _load_candidate_profile()
    template = _THANK_YOU_SYSTEM_PROMPT if kind == "thank_you" else _STATUS_CHECK_IN_SYSTEM_PROMPT
    system = template.format(name=CANDIDATE_NAME, profile=profile)

    user_lines = [f"Company: {company}", f"Role: {title}"]
    if contact_name:
        user_lines.append(f"Contact name: {contact_name}")
    if days_since_contact is not None:
        user_lines.append(f"Days since last contact: {days_since_contact}")
    if context:
        user_lines.append(f"Additional context: {context}")

    text, metrics = _call(
        system, "\n".join(user_lines), model=model, client=client, max_tokens=1024, step="generate_followup"
    )
    return FollowupMessageResult(kind=kind, text=text.strip(), warnings=_check_house_rules_text(text), metrics=metrics)


# macOS rejects a path component over 255 bytes ("File name too long"). A
# title that is really a sentence (2026-12-18, ALKU) made the lead's folder,
# and so its History export, fail. Longer names are cut and given a short hash
# so they stay distinct and come out the same every time; names at or under
# the cap are unchanged, so no existing folder moves.
_MAX_NAME_CHARS = 120


def _safe_filename(name: str) -> str:
    safe = _UNSAFE_FILENAME_CHARS.sub("", name.replace(" ", "_"))
    if len(safe) <= _MAX_NAME_CHARS and len(safe.encode("utf-8")) <= _MAX_NAME_CHARS * 2:
        return safe
    digest = hashlib.sha1(safe.encode("utf-8")).hexdigest()[:8]
    head = safe[: _MAX_NAME_CHARS - 9]
    while len(head.encode("utf-8")) > _MAX_NAME_CHARS * 2:
        head = head[:-1]
    return f"{head.rstrip('_.')}_{digest}"


def _legacy_flat_file_belongs(path: Path, *, company: str, title: str) -> bool:
    """True if a leftover flat file under `<Company>/` looks like it belongs
    to this role (used when migrating the pre-2026-08-14 flat layout).

    Prefers an explicit `{title} @ {company}` heading in DOCX/ODT/text;
    unknown binary types are left alone rather than guessed."""
    needle = f"{title} @ {company}".casefold()
    name = path.name.casefold()
    try:
        if path.suffix.casefold() == ".docx":
            from docx import Document

            doc = Document(str(path))
            head = "\n".join(p.text for p in doc.paragraphs[:8])
            return needle in head.casefold()
        if path.suffix.casefold() == ".odt":
            import zipfile

            with zipfile.ZipFile(path) as zf:
                content = zf.read("content.xml").decode("utf-8", errors="ignore")
            return needle in content.casefold()
        if path.suffix.casefold() in {".txt", ".md", ".html", ".webloc"}:
            return needle in path.read_text(encoding="utf-8", errors="ignore").casefold()
        # Résumé/cover naming often embeds company+title; treat as belonging
        # when both tokens appear in the filename.
        if "resume" in name or "cover" in name:
            return (
                _safe_filename(company).casefold() in name
                and _safe_filename(title).casefold() in name
            )
    except Exception:
        logger.debug("Could not inspect legacy flat file %s for ownership", path, exc_info=True)
    return False


def _job_folder(
    out_dir: Path,
    *,
    company: str,
    title: str,
    multi_lead: bool = True,
    sibling_titles: tuple[str, ...] = (),
) -> Path:
    """Where this job's artifacts (JD, reviews, résumé, cover letter) live.

    Layout (2026-08-14): **always** nest under `<Company>/<Title>/`, even
    for a company's first/only lead. Flat `<Company>/` packages stranded
    reviews at company level when a second role appeared later. Role
    subfolders used to be `<Company>/<Company>_<Title>/` — the company
    prefix was redundant once nested under `<Company>/` and was dropped
    the same day (see `scripts/rename_role_subfolders.py`).

    `multi_lead` is retained for call-site compatibility but ignored for
    path selection (always nested). `sibling_titles` still drives legacy
    flat-file migration when upgrading an old single-lead company folder.

    Created if missing. Legacy migration:
    - Pure flat `<Company>/` with no role subfolders + exactly one sibling
      title → move flat files into that sibling's new nested folder (second
      lead just appeared).
    - Pure flat `<Company>/` with no role subfolders + no siblings → claim
      flat files for *this* title's nested folder.
    - Pure flat + 2+ siblings, or role subfolders already exist + leftover
      flat files → move only files that clearly belong to this title;
      otherwise warn and leave them.
    """
    company_dir = out_dir / _safe_filename(company)
    lead_dir = company_dir / _safe_filename(title)
    company_dir.mkdir(parents=True, exist_ok=True)

    flat_files = [
        p for p in company_dir.iterdir() if p.is_file() and not p.name.startswith(".")
    ]
    role_subdirs = [p for p in company_dir.iterdir() if p.is_dir()]

    if flat_files and not role_subdirs:
        if len(sibling_titles) == 1:
            old_dir = company_dir / _safe_filename(sibling_titles[0])
            old_dir.mkdir(parents=True, exist_ok=True)
            for f in flat_files:
                dest = old_dir / f.name
                if not dest.exists():
                    f.rename(dest)
            logger.info(
                "Migrated %s's legacy flat files into %s now that a second lead exists",
                company,
                old_dir,
            )
        elif not sibling_titles:
            lead_dir.mkdir(parents=True, exist_ok=True)
            for f in flat_files:
                dest = lead_dir / f.name
                if not dest.exists():
                    f.rename(dest)
            logger.info(
                "Migrated %s's legacy flat files into always-nested %s",
                company,
                lead_dir,
            )
        else:
            owned = [f for f in flat_files if _legacy_flat_file_belongs(f, company=company, title=title)]
            if owned:
                lead_dir.mkdir(parents=True, exist_ok=True)
                for f in owned:
                    dest = lead_dir / f.name
                    if not dest.exists():
                        f.rename(dest)
            leftover = [f for f in flat_files if f.exists()]
            if leftover:
                logger.warning(
                    "%s has flat lead files directly in %s but %d sibling lead(s) in the DB — "
                    "couldn't safely auto-migrate %s; move them into their own "
                    "<Company>/<Title>/ folder manually.",
                    company,
                    company_dir,
                    len(sibling_titles),
                    [f.name for f in leftover],
                )
    elif flat_files:
        owned = [f for f in flat_files if _legacy_flat_file_belongs(f, company=company, title=title)]
        if owned:
            lead_dir.mkdir(parents=True, exist_ok=True)
            for f in owned:
                dest = lead_dir / f.name
                if not dest.exists():
                    f.rename(dest)
            logger.info(
                "Migrated %d leftover flat file(s) under %s into %s",
                len(owned),
                company_dir,
                lead_dir,
            )
        leftover = [f for f in flat_files if f.exists()]
        if leftover:
            logger.warning(
                "%s has leftover flat file(s) in %s alongside role subfolders — "
                "couldn't attribute %s to %r; move them into the right "
                "<Company>/<Title>/ folder manually.",
                company,
                company_dir,
                [f.name for f in leftover],
                title,
            )

    # multi_lead kept in signature for callers; layout is always nested.
    _ = multi_lead
    lead_dir.mkdir(parents=True, exist_ok=True)
    return lead_dir


def render_apply_url_webloc(
    apply_url: str,
    *,
    company: str,
    title: str,
    out_dir: Path = DEFAULT_OUTPUT_ROOT,
    multi_lead: bool = False,
    sibling_titles: tuple[str, ...] = (),
) -> Path | None:
    """Write `ApplyURL.webloc` — macOS's native Safari-style internet-
    shortcut format (a small XML plist) — into this lead's package folder,
    double-clickable straight into the default browser from Finder.

    Added 2026-07-19: `render_job_description`'s plain-text "Apply URL:"
    line turned out to be much less convenient in practice than a real
    Finder shortcut — it's not even a clickable hyperlink, so reading it
    still meant opening Word/Pages, selecting the text, and pasting it into
    a browser by hand. This gets called automatically from
    `render_job_description` below (same folder, same `apply_url`, so the
    two can never disagree) — call it directly only for a one-time backfill
    over already-generated folders (see `scripts/backfill_apply_url_weblocs.py`).

    Returns `None` (after removing any stale `ApplyURL.webloc` already
    there) when `apply_url` is empty — a shortcut to nothing is worse than
    no shortcut, since Finder can't tell "empty" apart from "broken" at a
    glance."""
    folder = _job_folder(out_dir, company=company, title=title, multi_lead=multi_lead, sibling_titles=sibling_titles)
    out_path = folder / "ApplyURL.webloc"
    if not apply_url:
        out_path.unlink(missing_ok=True)
        return None
    out_path.write_text(
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">\n'
        '<plist version="1.0">\n'
        "<dict>\n"
        "\t<key>URL</key>\n"
        f"\t<string>{_xml_escape(apply_url)}</string>\n"
        "</dict>\n"
        "</plist>\n",
        encoding="utf-8",
    )
    return out_path


def render_job_description(
    jd_text: str,
    *,
    company: str,
    title: str,
    apply_url: str = "",
    out_dir: Path = DEFAULT_OUTPUT_ROOT,
    multi_lead: bool = False,
    sibling_titles: tuple[str, ...] = (),
) -> Path:
    """Save the JD text this lead was actually evaluated against as its own
    docx, alongside the review/résumé/cover letter — so the full context for
    a decision is preserved even if the source email is later deleted or the
    ATS posting expires.

    Also stamps the lead's `apply_url` (2026-07-18) — the JD text alone
    doesn't tell a future reader *where* to go submit; without this, applying
    to an older lead meant separately hunting down the original job_leads row
    or the source email just to find the link again. And, since 2026-07-19,
    writes a companion `ApplyURL.webloc` Finder shortcut alongside it (see
    `render_apply_url_webloc` above) — the actually-convenient way to open
    the posting, kept in the same folder so it's always sitting right next
    to this docx."""
    doc = Document()
    hide_drawing_grid(doc)
    doc.add_heading(f"{title} @ {company}", level=1)
    p = doc.add_paragraph()
    p.add_run("Apply URL: ").bold = True
    p.add_run(apply_url or "(no apply URL captured)")
    for para in (jd_text or "(no JD text captured)").split("\n\n"):
        if para.strip():
            doc.add_paragraph(para.strip())

    out_path = (
        _job_folder(out_dir, company=company, title=title, multi_lead=multi_lead, sibling_titles=sibling_titles)
        / "JobDescription.docx"
    )
    doc.save(str(out_path))
    render_apply_url_webloc(
        apply_url, company=company, title=title, out_dir=out_dir, multi_lead=multi_lead, sibling_titles=sibling_titles,
    )
    return out_path


def render_resume(
    resume: dict,
    *,
    company: str,
    title: str,
    out_dir: Path = DEFAULT_OUTPUT_ROOT,
    multi_lead: bool = False,
    sibling_titles: tuple[str, ...] = (),
) -> Path:
    doc = Document()
    apply_template_styles(doc)
    doc.add_heading(CANDIDATE_NAME, level=1)
    doc.add_paragraph(resume.get("positioning_line") or "Senior Software Engineer & Independent Consultant")
    # CLAUDE.md §1: the résumé header omits the phone; only the cover letter carries it.
    add_muted_contact_line(doc, [CANDIDATE_EMAIL, CANDIDATE_LINKEDIN, CANDIDATE_GITHUB])

    if resume.get("summary"):
        doc.add_heading("Summary", level=2)
        doc.add_paragraph(resume["summary"])

    if resume.get("skills"):
        doc.add_heading("Skills", level=2)
        doc.add_paragraph(", ".join(resume["skills"]))

    experience = list(resume.get("experience") or [])
    # Safety net: canonical employer order (CLAUDE.md §5), HomePortfolio last,
    # regardless of what the model returned. The sort is stable, so entries
    # for an employer this list does not know keep their place before HomePortfolio.
    experience.sort(key=_experience_rank)

    if experience:
        doc.add_heading("Experience", level=2)
    for entry in experience:
        header_p = doc.add_paragraph()
        header_p.add_run(str(entry.get("employer", ""))).bold = True
        if entry.get("dates"):
            header_p.add_run(f"   ({entry['dates']})").italic = True
        if entry.get("role_note"):
            note_p = doc.add_paragraph(str(entry["role_note"]))
            for run in note_p.runs:
                run.italic = True
        for bullet in entry.get("bullets") or []:
            doc.add_paragraph(str(bullet), style="List Bullet")
        for sub in entry.get("subsections") or []:
            raw_heading = str(sub.get("heading", "")).strip()
            heading = _SPEXTURE_SUBSECTION_HEADINGS.get(raw_heading.lower(), raw_heading)
            sub_p = doc.add_paragraph()
            sub_p.add_run(heading).bold = True
            for bullet in sub.get("bullets") or []:
                doc.add_paragraph(str(bullet), style="List Bullet")

    if resume.get("education"):
        doc.add_heading("Education & Credentials", level=2)
        for item in resume["education"]:
            doc.add_paragraph(str(item), style="List Bullet")

    candidate = _safe_filename(CANDIDATE_NAME)
    out_path = _job_folder(
        out_dir, company=company, title=title, multi_lead=multi_lead, sibling_titles=sibling_titles
    ) / _safe_filename(f"{candidate}_Resume_{company}_{title}.docx")
    doc.save(str(out_path))
    return out_path


def render_cover_letter(
    cover_letter: dict,
    *,
    company: str,
    title: str,
    out_dir: Path = DEFAULT_OUTPUT_ROOT,
    multi_lead: bool = False,
    sibling_titles: tuple[str, ...] = (),
) -> Path:
    doc = Document()
    apply_template_styles(doc)
    doc.add_heading(CANDIDATE_NAME, level=1)
    add_muted_contact_line(doc, [CANDIDATE_EMAIL, CANDIDATE_PHONE, CANDIDATE_LINKEDIN, CANDIDATE_GITHUB])

    doc.add_paragraph(cover_letter.get("salutation") or "Dear Hiring Team,")
    for para in cover_letter.get("paragraphs") or []:
        text = str(para)
        if looks_like_signature_line(text, phone=CANDIDATE_PHONE, email=CANDIDATE_EMAIL):
            # The model occasionally emits a redundant name/contact line as
            # the first body paragraph, duplicating the header block above
            # (observed bug, 2026-07-12) — drop it rather than render it.
            logger.warning("Dropping duplicate contact/signature line from cover letter body: %r", text)
            continue
        doc.add_paragraph(text)

    doc.add_paragraph("Sincerely,")
    doc.add_paragraph(CANDIDATE_NAME)

    candidate = _safe_filename(CANDIDATE_NAME)
    out_path = _job_folder(
        out_dir, company=company, title=title, multi_lead=multi_lead, sibling_titles=sibling_titles
    ) / _safe_filename(f"{candidate}_Cover_Letter_{company}_{title}.docx")
    doc.save(str(out_path))
    return out_path


def check_and_repair_content(
    content: dict, *, company: str, title: str, model: str, client=None
) -> tuple[dict, list[str], list[CallMetrics]]:
    """Every check a generated package gets before it is written: house rules
    (one repair call), résumé length (one trim call) and employer coverage
    (warning only). Returns the content to render, the warnings still
    standing, and the metrics of any extra model calls."""
    generate_calls: list[CallMetrics] = []
    warnings = _check_house_rules(content, company=company)
    if warnings:
        logger.warning("Generated content for %s / %s failed house-rule checks: %s", company, title, warnings)
        content, repair_calls = _repair_house_rule_violations(content, issues=warnings, model=model, client=client)
        generate_calls += repair_calls
        warnings = _check_house_rules(content, company=company)
        if warnings:
            logger.warning("House-rule violations persisted after repair pass for %s / %s: %s", company, title, warnings)
    if _check_resume_length(content):
        content, trim_calls = _trim_resume_to_length(content, model=model, client=client)
        generate_calls += trim_calls
        warnings = [*_check_house_rules(content, company=company), *_check_resume_length(content)]
    coverage = _check_experience_coverage(content)
    if coverage:
        logger.warning("Generated résumé for %s / %s leaves out employers: %s", company, title, coverage)
        warnings = [*warnings, *coverage]
    return content, warnings, generate_calls


def generate_package(
    jd_text: str,
    *,
    company: str,
    title: str,
    apply_url: str = "",
    model: str = DEFAULT_MODEL,
    client=None,
    output_root: Path = DEFAULT_OUTPUT_ROOT,
    force: bool = False,
    multi_lead: bool = False,
    sibling_titles: tuple[str, ...] = (),
) -> PackageResult:
    """Evaluate a lead (always saving the JD text + LLM review into that
    job's folder — see `_job_folder`) and, on a "pursue" verdict (or any
    verdict when `force=True`), additionally generate + save a tailored
    résumé and cover letter into the same folder. Returns the evaluation
    either way — CLAUDE.md's "on a dealbreaker or pass, report the mismatch
    and stop" only means "don't generate a résumé/cover letter", not "don't
    write down the review".

    `force` exists for the human-already-decided case (e.g. a "review"
    verdict driven by missing/unwritten JD specifics rather than an actual
    dealbreaker, and the candidate already told the recruiter/hiring contact
    they'd send a résumé) — it does NOT bypass `_check_house_rules`, so
    banned content (comp figures, work-auth statements, etc.) is still
    caught and repaired the same as any other generated package.

    `multi_lead`/`sibling_titles` are retained for call-site compatibility;
    package folders are **always** nested under `<Company>/<Title>/`
    (see `_job_folder`, 2026-08-14). Callers may still pass sibling titles so
    legacy flat-file migration can attribute old company-level packages.
    """
    evaluation = evaluate_lead(jd_text, company=company, title=title, model=model, client=client)
    jd_path = render_job_description(
        jd_text, company=company, title=title, apply_url=apply_url, out_dir=output_root,
        multi_lead=multi_lead, sibling_titles=sibling_titles,
    )
    review_path = render_jd_review_docx(
        evaluation, company=company, title=title, out_dir=output_root,
        multi_lead=multi_lead, sibling_titles=sibling_titles,
    )
    if evaluation.verdict != "pursue" and not force:
        return PackageResult(evaluation=evaluation, jd_path=jd_path, review_path=review_path)

    content, generate_calls = _generate_content(jd_text, company=company, title=title, model=model, client=client)
    content, warnings, check_calls = check_and_repair_content(
        content, company=company, title=title, model=model, client=client
    )
    generate_calls += check_calls
    if content_is_empty(content):
        logger.warning("Generator returned no package content for %s / %s", company, title)
        return PackageResult(
            evaluation=evaluation, jd_path=jd_path, review_path=review_path,
            warnings=[_EMPTY_CONTENT_WARNING],
            generate_metrics=_sum_metrics("generate", model, generate_calls),
        )

    def _render(c: dict) -> Path:
        return render_resume(
            c.get("resume") or {}, company=company, title=title, out_dir=output_root,
            multi_lead=multi_lead, sibling_titles=sibling_titles,
        )

    content, resume_path, fit_warnings, fit_calls = fit_resume_to_pages(
        content, _render(content), rerender=_render, model=model, client=client
    )
    warnings = [*warnings, *fit_warnings]
    generate_calls += fit_calls
    cover_letter_path = render_cover_letter(
        content.get("cover_letter") or {}, company=company, title=title, out_dir=output_root,
        multi_lead=multi_lead, sibling_titles=sibling_titles,
    )
    return PackageResult(
        evaluation=evaluation,
        jd_path=jd_path,
        review_path=review_path,
        resume_path=resume_path,
        cover_letter_path=cover_letter_path,
        warnings=warnings,
        generate_metrics=_sum_metrics("generate", model, generate_calls),
    )


@dataclass
class TwoTierPackageResult:
    """Result of the two-tier review pipeline (2026-07-11): a free
    rule-based pass always runs first (`no_llm_score`/`no_llm_review_path`,
    saved as `no-LLM-review.docx`); only once that clears
    `scoring.scorer.should_run_llm_review` (or `force=True`) does an
    LLM-backed second pass run (`evaluation`/`full_llm_review_path`, saved
    as `full-LLM-review.docx`); only once *that* comes back "pursue" (or
    `force=True`) does a résumé/cover-letter package get generated."""

    no_llm_score: ScoreResult
    jd_path: Path | None = None
    no_llm_review_path: Path | None = None
    ran_full_llm_review: bool = False
    evaluation: EvaluationResult | None = None
    full_llm_review_path: Path | None = None
    resume_path: Path | None = None
    cover_letter_path: Path | None = None
    warnings: list[str] = field(default_factory=list)
    generate_metrics: CallMetrics | None = None

    @property
    def total_input_tokens(self) -> int:
        return (self.evaluation.metrics.input_tokens if self.evaluation and self.evaluation.metrics else 0) + (
            self.generate_metrics.input_tokens if self.generate_metrics else 0
        )

    @property
    def total_output_tokens(self) -> int:
        return (self.evaluation.metrics.output_tokens if self.evaluation and self.evaluation.metrics else 0) + (
            self.generate_metrics.output_tokens if self.generate_metrics else 0
        )

    @property
    def total_elapsed_s(self) -> float:
        return (self.evaluation.metrics.elapsed_s if self.evaluation and self.evaluation.metrics else 0.0) + (
            self.generate_metrics.elapsed_s if self.generate_metrics else 0.0
        )

    @property
    def total_cost_usd(self) -> float | None:
        parts = [
            m.cost_usd
            for m in ((self.evaluation.metrics if self.evaluation else None), self.generate_metrics)
            if m is not None and m.cost_usd is not None
        ]
        return sum(parts) if parts else None


def generate_two_tier_package(
    jd_text: str,
    *,
    company: str,
    title: str,
    apply_url: str = "",
    model: str = DEFAULT_MODEL,
    client=None,
    output_root: Path = DEFAULT_OUTPUT_ROOT,
    force: bool = False,
    force_llm_review: bool = False,
    generate: bool = True,
    multi_lead: bool = False,
    sibling_titles: tuple[str, ...] = (),
) -> TwoTierPackageResult:
    """Two-tier review pipeline (2026-07-11), replacing `generate_package`'s
    always-LLM flow for real pipeline use:

    1. Always run the free, deterministic rule-based scorer
       (`scoring.scorer.score_jd`) and save `no-LLM-review.docx`.
    2. Only if that score clears `scoring.scorer.should_run_llm_review`
       (or `force=True`/`force_llm_review=True`), spend an LLM call:
       `evaluate_lead` + save `full-LLM-review.docx`.
    3. Only if the LLM verdict is "pursue" (or `force=True`) AND
       `generate=True`, generate + save a tailored résumé and cover letter.

    `force=True` bypasses both gates — the human already decided this
    specific lead is worth the full treatment regardless of what the free
    pass says (e.g. a manual `apply_package.py --force` run on one lead
    someone already wants a full review of). It does NOT bypass
    `_check_house_rules` — banned content is still caught and repaired the
    same as any other generated package.

    `force_llm_review=True` bypasses only gate 2 (still respects gate 3 —
    résumé/cover letter only get generated on an actual "pursue" verdict
    from the LLM). Useful when the caller wants the LLM's nuanced judgment
    regardless of the free pass's score, but doesn't want to blindly
    generate application docs the way a bare `force=True` would.

    `generate=False` (e.g. `triage_recruiter_inbox.py --no-generate`)
    still respects both gates above for scoring purposes — it only
    additionally skips step 3's résumé/cover-letter generation, so a
    "score with the LLM but never spend on generation" preview still costs
    an LLM call only when the free pass says it's worth it.
    """
    jd_path = render_job_description(
        jd_text, company=company, title=title, apply_url=apply_url, out_dir=output_root,
        multi_lead=multi_lead, sibling_titles=sibling_titles,
    )
    no_llm_score = score_jd(jd_text)
    no_llm_review_path = render_no_llm_review_docx(
        no_llm_score, company=company, title=title, out_dir=output_root,
        multi_lead=multi_lead, sibling_titles=sibling_titles,
    )
    result = TwoTierPackageResult(no_llm_score=no_llm_score, jd_path=jd_path, no_llm_review_path=no_llm_review_path)

    if not (should_run_llm_review(no_llm_score) or force or force_llm_review):
        return result

    result.ran_full_llm_review = True
    evaluation = evaluate_lead(jd_text, company=company, title=title, model=model, client=client)
    result.evaluation = evaluation
    result.full_llm_review_path = render_jd_review_docx(
        evaluation, company=company, title=title, out_dir=output_root,
        multi_lead=multi_lead, sibling_titles=sibling_titles,
    )

    if (evaluation.verdict != "pursue" and not force) or not generate:
        return result

    content, generate_calls = _generate_content(jd_text, company=company, title=title, model=model, client=client)
    content, warnings, check_calls = check_and_repair_content(
        content, company=company, title=title, model=model, client=client
    )
    generate_calls += check_calls
    if content_is_empty(content):
        logger.warning("Generator returned no package content for %s / %s", company, title)
        result.warnings = [_EMPTY_CONTENT_WARNING]
        result.generate_metrics = _sum_metrics("generate", model, generate_calls)
        return result

    def _render(c: dict) -> Path:
        return render_resume(
            c.get("resume") or {}, company=company, title=title, out_dir=output_root,
            multi_lead=multi_lead, sibling_titles=sibling_titles,
        )

    content, result.resume_path, fit_warnings, fit_calls = fit_resume_to_pages(
        content, _render(content), rerender=_render, model=model, client=client
    )
    warnings = [*warnings, *fit_warnings]
    generate_calls += fit_calls
    result.cover_letter_path = render_cover_letter(
        content.get("cover_letter") or {}, company=company, title=title, out_dir=output_root,
        multi_lead=multi_lead, sibling_titles=sibling_titles,
    )
    result.warnings = warnings
    result.generate_metrics = _sum_metrics("generate", model, generate_calls)
    return result
