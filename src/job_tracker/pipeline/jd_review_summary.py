"""REQUIREMENTS CARD-22: the short JD-review summary shown above Manage
lead's "Take action" selector. One owner for what that summary says, so a
card, a one-card refresh and the Conversations view all show the same thing.

Read-only: it reports what the stored reviews already say and never scores."""

from __future__ import annotations

import json
import sqlite3

_GAP_STRENGTHS = {"minor_gap", "gap"}
_CONCERN_STATUSES = {"warning", "fail"}
_MAX_ITEMS = 4
_MAX_SUMMARY_CHARS = 280
_MAX_ITEM_CHARS = 90
# Below this the stored "JD" is a recruiter note or a digest line, not a
# posting (same floor as EVAL-13's wheelhouse test).
_MIN_JD_CHARS = 400


def _rows(raw: str | None) -> list[dict]:
    """A stored JSON list of objects; anything else (older rows hold plain
    text) reads as empty."""
    try:
        value = json.loads(raw or "[]")
    except (TypeError, ValueError):
        return []
    return [r for r in value if isinstance(r, dict)] if isinstance(value, list) else []


def _clip(text: str, limit: int) -> str:
    text = " ".join((text or "").split())
    return text if len(text) <= limit else text[: limit - 1].rstrip() + "…"


def _short_requirement(text: str) -> str:
    """"FHIR and related healthcare data standards (preferred)" -> without the
    trailing "(preferred)" / "(required)" tag, which the list heading implies."""
    text = " ".join((text or "").split())
    for tag in ("(preferred)", "(required)"):
        if text.lower().endswith(tag):
            text = text[: -len(tag)].rstrip()
    return _clip(text, _MAX_ITEM_CHARS)


def jd_review_summary(conn: sqlite3.Connection, job_key: str) -> dict | None:
    """The summary for one lead, or None when the lead is not on file.

    `source` says which review it comes from: "llm" (the full review),
    "rules" (only the free rule-based score) or "none" (no usable JD)."""
    if not job_key:
        return None
    row = conn.execute(
        """
        SELECT jd_text, match_pct, verdict, llm_verdict, llm_match_pct, llm_job_summary,
               llm_dealbreaker_notes, llm_skills_alignment, llm_evaluated_at
        FROM job_leads WHERE normalized_key = ?
        """,
        (job_key,),
    ).fetchone()
    if row is None:
        return None
    rule_pct = round(float(row["match_pct"] or 0.0), 1)
    if (row["llm_verdict"] or "").strip():
        concerns = [
            {"check": _clip(r.get("check") or "", _MAX_ITEM_CHARS), "status": r.get("status")}
            for r in _rows(row["llm_dealbreaker_notes"])
            if r.get("status") in _CONCERN_STATUSES and (r.get("check") or "").strip()
        ]
        # Hard fails first: they decide the lead.
        concerns.sort(key=lambda c: c["status"] != "fail")
        gaps = [
            _short_requirement(r.get("requirement") or "")
            for r in _rows(row["llm_skills_alignment"])
            if r.get("strength") in _GAP_STRENGTHS and (r.get("requirement") or "").strip()
        ]
        return {
            "source": "llm",
            "verdict": row["llm_verdict"].strip().lower(),
            "matchPct": round(float(row["llm_match_pct"] or 0.0), 1),
            "ruleMatchPct": rule_pct,
            "summary": _clip(row["llm_job_summary"] or "", _MAX_SUMMARY_CHARS),
            "concerns": concerns[:_MAX_ITEMS],
            "gaps": gaps[:_MAX_ITEMS],
            "moreGaps": max(0, len(gaps) - _MAX_ITEMS),
            "reviewedAt": row["llm_evaluated_at"] or "",
        }
    if len((row["jd_text"] or "").strip()) < _MIN_JD_CHARS:
        return {"source": "none"}
    return {
        "source": "rules",
        "verdict": (row["verdict"] or "").strip().lower(),
        "matchPct": rule_pct,
    }


def attach_jd_review(item: dict, conn: sqlite3.Connection) -> None:
    """Put the summary on a card as `jdReview` (cards without a lead get none)."""
    summary = jd_review_summary(conn, item.get("normalizedKey") or "")
    if summary is not None:
        item["jdReview"] = summary
