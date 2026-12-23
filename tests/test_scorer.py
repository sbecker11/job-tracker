"""Tests for the JD Match Framework scoring engine (config/framework.yaml)."""

from __future__ import annotations

import re

import pytest

from job_tracker.scoring.scorer import dealbreaker_patterns, score_jd, should_run_llm_review


def test_load_bearing_dealbreaker_forces_pass():
    jd = """
    We are looking for a Golang engineer. You will write Go services daily.
    Must be an expert in Go, Go tooling, and Go microservices.
    """
    result = score_jd(jd)
    assert result.verdict == "pass"
    assert any(h.id == "golang" and h.load_bearing for h in result.dealbreaker_hits)


def test_single_mention_dealbreaker_does_not_force_pass():
    jd = """
    Senior Software Engineer — Python, AWS, Aurora Postgres, pgvector, RAG,
    LangChain. Occasional interop with a legacy Go service is a plus.
    """
    result = score_jd(jd)
    hits = [h for h in result.dealbreaker_hits if h.id == "golang"]
    assert hits and not hits[0].load_bearing
    assert result.verdict != "pass" or result.match_pct > 0  # not force-passed purely on the mention


def test_strong_skills_match_yields_pursue():
    jd = """
    Senior Software Engineer, AI Platform
    We use Java, Spring Boot, Spring AI, Python, FastAPI, LangChain, LangGraph,
    AWS, Aurora PostgreSQL, pgvector, Bedrock, ECS Fargate, RAG, LLM, React,
    TypeScript, Snowflake, and MLflow across our stack.
    """
    result = score_jd(jd)
    assert result.verdict == "pursue"
    assert result.match_pct > 0
    assert "python" in result.matched_skills


def test_thin_jd_text_yields_review_or_pass_not_crash():
    result = score_jd("Great opportunity, apply now!")
    assert result.verdict in {"pass", "review"}
    assert result.match_pct == 0.0


def test_c2c_only_is_structural_dealbreaker():
    jd = "This is a Corp-to-Corp only engagement, no W2 available."
    result = score_jd(jd)
    assert result.verdict == "pass"
    assert any(h.id == "c2c_only" for h in result.dealbreaker_hits)


def test_onsite_tag_in_title_is_dealbreaker():
    # Regression test (2026-07-06): a Des Moines, IA "(Onsite)" role slipped
    # through as a pursue before this dealbreaker existed.
    jd = "Sr. AI Full Stack Engineer in Des Moines, IA (Onsite). Java, Spring Boot, AWS, React."
    result = score_jd(jd)
    assert result.verdict == "pass"
    assert any(h.id == "onsite_only" and h.load_bearing for h in result.dealbreaker_hits)


def test_flexible_hybrid_mention_of_onsite_is_not_a_dealbreaker():
    jd = """
    Senior Software Engineer — mostly remote, with occasional onsite team
    days a few times a year. Python, AWS, React.
    """
    result = score_jd(jd)
    hits = [h for h in result.dealbreaker_hits if h.id == "onsite_only"]
    assert not hits or not hits[0].load_bearing


def test_spelled_out_days_per_week_onsite_is_a_dealbreaker():
    # Regression (2026-07-07): a Torrance, CA role slipped through because
    # "Expected onsite schedule is four days per week." used a spelled-out
    # number, which the old digit-only "5 days? (a week)? onsite" pattern
    # never caught.
    jd = """
    Senior Software Engineer

    Work Environment

    This position is based onsite at Acme's headquarters in Torrance, California.

    Expected onsite schedule is four days per week.

    Python, AWS, React.
    """
    result = score_jd(jd)
    assert result.verdict == "pass"
    assert any(h.id == "onsite_only" and h.load_bearing for h in result.dealbreaker_hits)


def test_onsite_only_near_lehi_is_not_a_dealbreaker():
    # Regression (2026-11-04): Net2Source "100% onsite at the Riverton office"
    # was auto-skipped although Riverton is a short commute from Lehi.
    jd = (
        "Location: 100% onsite at the Riverton office: 14850 Pony Express Road, "
        "Riverton, UT, 84065. Python, FastAPI, PostgreSQL, CI/CD."
    )
    assert not any(h.id == "onsite_only" for h in score_jd(jd).dealbreaker_hits)


def test_inline_nice_to_have_line_is_not_load_bearing():
    # Regression (2026-11-05): Isotalent Principal Engineer was force-passed on
    # "* Nice to have: C#/.NET (the established platform is .NET)".
    jd = """
    * Expert-level TypeScript and Python
    * Deep React experience
    * Nice to have: C#/.NET (the established platform is .NET), Next.js, Vite, or Vue.js
    """
    hits = [h for h in score_jd(jd).dealbreaker_hits if h.id == "dotnet"]
    assert hits and not hits[0].load_bearing


def test_dealbreaker_keyword_under_nice_to_have_heading_is_not_load_bearing():
    # Regression (2026-07-07): "Nice To Have\n\nExperience with Golang (Go)."
    # tripped golang's min_hits=2 (one hit from "golang", one from "(Go)")
    # even though the JD explicitly frames it as optional — a raw hit count
    # can't distinguish "required" from "nice to have" without knowing which
    # section a mention falls under.
    jd = """
    Senior Software Engineer — Python, AWS, Aurora Postgres, React, TypeScript.

    Requirements

    5+ years of professional software engineering experience.
    Strong experience with cloud-native architectures.

    Nice To Have

    Experience with Golang (Go).
    Experience with containerization platforms like Docker.
    """
    result = score_jd(jd)
    hits = [h for h in result.dealbreaker_hits if h.id == "golang"]
    assert hits and not hits[0].load_bearing
    assert result.verdict != "pass"


def test_match_pct_is_jd_relative_not_whole_career_vocabulary():
    # 2026-07-11 rescale: denominator is only vocabulary terms actually
    # present in *this* JD (candidate skills + generic reference terms),
    # not the candidate's entire ~40-term skill vocabulary regardless of
    # presence — so a JD whose entire recognizable stack happens to be
    # things the candidate knows can score near 100%, not cap at ~25%.
    jd = """
    Senior Software Engineer

    Requirements: Java, Spring Boot, Python, FastAPI, LangChain, AWS,
    Aurora PostgreSQL, pgvector, Bedrock, ECS Fargate, RAG, LLM, React,
    TypeScript, Snowflake, MLflow, Docker, Kubernetes, CI/CD.
    """
    result = score_jd(jd)
    assert result.match_pct >= 90.0
    assert result.relevant_weight >= 10


def test_thin_jd_below_relevant_weight_floor_forces_zero_match():
    # A single recognizable term (matched_weight == relevant_weight) would
    # otherwise spuriously score 100% no matter how thin/unreliable the
    # underlying text is (e.g. a mangled digest-email snippet). Below
    # MIN_RELEVANT_WEIGHT, match_pct is forced to 0 instead of trusting a
    # ratio computed from essentially no data.
    jd = "Full Stack Engineer — apply now, great opportunity!"
    result = score_jd(jd)
    assert result.match_pct == 0.0
    assert 0 < result.relevant_weight < 5
    assert any("too thin to score reliably" in r for r in result.rationale)


def test_should_run_llm_review_gates_on_threshold():
    strong_jd = """
    Senior Software Engineer
    Java, Spring Boot, Python, FastAPI, LangChain, AWS, Aurora PostgreSQL,
    pgvector, Bedrock, ECS Fargate, RAG, LLM, React, TypeScript, Snowflake,
    MLflow, Docker, Kubernetes, CI/CD.
    """
    weak_jd = "Full Stack Engineer using PHP and Laravel with some MySQL."
    assert should_run_llm_review(score_jd(strong_jd)) is True
    assert should_run_llm_review(score_jd(weak_jd)) is False


def test_should_run_llm_review_ignores_rule_based_dealbreaker_sweep():
    # Deliberate design choice (2026-07-11): gate purely on match_pct, even
    # if the coarse rule-based dealbreaker sweep also fired — a real
    # historical case (Waystar) had a false-positive "Angular" hit (legacy-
    # migration context, not load-bearing) that only the full LLM review
    # could correctly discount. Gating on the rule-based sweep too would
    # have silently dropped a genuine "pursue" lead before the smarter pass
    # ever got a chance to catch the nuance.
    jd = """
    Senior Software Engineer — migrating our legacy Angular frontend to
    React. Java, Spring Boot, Python, FastAPI, LangChain, AWS, Aurora
    PostgreSQL, pgvector, Bedrock, ECS Fargate, RAG, LLM, React, TypeScript,
    Snowflake, MLflow, Docker, Kubernetes, CI/CD.
    """
    result = score_jd(jd)
    assert any(h.id == "angular" and h.load_bearing for h in result.dealbreaker_hits)
    assert should_run_llm_review(result) is True


def test_soft_section_ends_at_next_heading_even_if_unrecognized():
    # Regression (2026-07-07): once a "Nice to Have" section was entered,
    # the sweep previously stayed in "soft" mode for the rest of the
    # document unless it hit one of a fixed list of recognized hard
    # headings — so a genuine hard requirement (an onsite mandate) sitting
    # under an unrecognized heading like "Work Environment" was silently
    # exempted from the dealbreaker sweep. Any heading-shaped line must
    # reset back to "hard" by default.
    jd = """
    Senior Software Engineer — Python, AWS, React.

    Nice To Have

    Experience with Kubernetes and Docker.

    Work Environment

    This role is onsite only, no remote option.
    """
    result = score_jd(jd)
    hits = [h for h in result.dealbreaker_hits if h.id == "onsite_only"]
    assert hits and hits[0].load_bearing
    assert result.verdict == "pass"


def test_eval5_keywords_do_not_misfire():
    from job_tracker.scoring.scorer import _clean_keyword_label

    one099 = score_jd("Contract role. 1099 only. Python, AWS, Spark, SQL, Airflow, dbt required. Remote.")
    assert not any(h.id == "c2c_only" for h in one099.dealbreaker_hits)
    english = score_jd(
        "We go above and beyond. Our go-live is in March. Ready to go to market. "
        "Python, Java, Spring Boot, AWS, Kafka, PostgreSQL required."
    )
    assert not any(h.id == "golang" for h in english.dealbreaker_hits)
    real_go = score_jd("Requirements:\nStrong Go experience building services in Go and Golang. Kubernetes, AWS.")
    assert any(h.id == "golang" and h.load_bearing for h in real_go.dealbreaker_hits)
    js = score_jd("Requirements: JavaScript, React, TypeScript, Node.js, CSS, HTML.")
    assert "java" not in js.matched_skills
    assert "java" in score_jd("Java 21, Spring Boot, AWS, Kafka, PostgreSQL, Python.").matched_skills
    assert _clean_keyword_label(r"(?-i:\bGo\b)(?![- ](?:live|to)\b)") == "Go"


# 2026-12-10 (CLAUDE.md §3): PHP reinstated; Salesforce and onsite in Salt Lake City added.
def test_php_stack_is_load_bearing_dealbreaker():
    result = score_jd("Senior PHP Developer\nBuild and maintain our PHP 8 / Laravel services.")
    assert any(h.id == "php" and h.load_bearing for h in result.dealbreaker_hits)


def test_salesforce_platform_role_is_load_bearing_dealbreaker():
    result = score_jd("Salesforce Developer\nBuild Apex triggers and Lightning Web Components on Salesforce.")
    assert any(h.id == "salesforce" and h.load_bearing for h in result.dealbreaker_hits)


def test_single_salesforce_integration_mention_is_not_load_bearing():
    result = score_jd("Senior Python Engineer\nBuild APIs on AWS; one service syncs leads to Salesforce.")
    assert not any(h.id == "salesforce" and h.load_bearing for h in result.dealbreaker_hits)


@pytest.mark.parametrize(
    "jd",
    [
        "Senior Data Engineer\nLocation: Salt Lake City, UT (Onsite)",
        "Senior Engineer\nThis is a hybrid role in our Salt Lake City office, three days a week.",
        "Senior Engineer\nMust work onsite in SLC.",
        # City and "onsite" in different sentences (Insight Global, 2026-12-22).
        "Data Architect\nI'm working on a Data Architect opportunity in Salt Lake City focused on"
        " building scalable data solutions.\nThe team is looking for SQL and Python.\n\n"
        "This is a 12-month contract, offering an onsite 9/80 schedule.",
        "Data Architect - 6 month Contract to hire - Salt Lake City, UT\n\nGood morning,\n"
        "The team needs SQL and Python. This is an onsite 9/80 schedule.",
        "Senior Engineer\nThis is a hybrid schedule, three days a week.\nThe role is based in Salt Lake City.",
    ],
)
def test_onsite_or_hybrid_in_salt_lake_city_is_dealbreaker(jd):
    result = score_jd(jd)
    assert any(h.id == "onsite_salt_lake_city" and h.load_bearing for h in result.dealbreaker_hits)


@pytest.mark.parametrize(
    "jd",
    [
        "Senior Engineer\nLocation: Lehi, UT (Onsite)",
        "Senior Engineer\nFully remote. Our headquarters are in Salt Lake City, with optional onsite events.",
        # A Salt Lake City company, with onsite mentioned elsewhere, is not the job's location.
        "Senior Engineer\nRemote (US). We are a Salt Lake City company.\nOnsite onboarding week is optional.",
        # Job-alert digest: one row's city and another row's "Hybrid" are unrelated jobs.
        "Principal Software Engineer\nSoftware Engineer $138K | Acme | Salt Lake City, UT Apply Now"
        " Software Engineer | Twilio | Remote Apply Now Senior Staff Engineer - Hybrid $126K | Other Co | Lehi, UT",
    ],
)
def test_lehi_onsite_or_fully_remote_slc_company_is_not_slc_dealbreaker(jd):
    result = score_jd(jd)
    assert not any(h.id == "onsite_salt_lake_city" for h in result.dealbreaker_hits)


# --- "near" rules: two patterns within N characters (scorer.dealbreaker_patterns) ---


def _fires(rule: dict, text: str) -> bool:
    return any(re.search(p, text, re.I) for p in dealbreaker_patterns({"near": [rule]}))


def test_near_rule_matches_either_order_within_one_sentence_by_default():
    rule = {"a": r"\bonsite\b", "b": r"\bDenver\b", "within": 30}

    assert _fires(rule, "Onsite in Denver.")
    assert _fires(rule, "Our Denver office, onsite.")
    assert not _fires(rule, "We are in Denver. Onsite visits are optional.")
    assert not _fires(rule, "Onsite " + "x" * 40 + " Denver")


def test_near_rule_can_cross_sentences_and_fix_the_order():
    rule = {"a": r"\bDenver\b", "b": r"\bonsite\b", "within": 60, "sentences": "any", "order": "a_then_b"}

    assert _fires(rule, "The role is in Denver.\nThis is an onsite schedule.")
    assert not _fires(rule, "This is an onsite schedule.\nThe role is in Denver.")


def test_dealbreaker_patterns_keeps_plain_keywords_alongside_near_rules():
    entry = {"keywords": ["foo"], "near": [{"a": "x", "b": "y", "within": 5}]}

    assert dealbreaker_patterns(entry)[0] == "foo"
    assert len(dealbreaker_patterns(entry)) == 2
    assert dealbreaker_patterns({}) == []
