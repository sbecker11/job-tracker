"""Decline a lead: a polite "no thank you" letter, a reasoned skip, and the
hooks Pending Actions uses when the recruiter writes back afterwards.

The pipeline never sends anything. Shawn copies the letter into LinkedIn or
Gmail; `record_decline` then logs it as an outbound conversation, skips the
lead, and stores the reason so a later reply can be judged against it.

Letters follow the ~/CLAUDE.md §12 short-form rules: "Best, Shawn" sign-off,
no compensation figures, no work-authorization statements.
"""

from __future__ import annotations

import re
import sqlite3
from dataclasses import dataclass

from job_tracker.pipeline.models import JobConversation
from job_tracker.pipeline.qualifying_reply import SIGNATURE, greeting_line, greeting_name
from job_tracker.pipeline.store import (
    add_job_conversation,
    advance_status,
    append_lead_note,
    utc_now_iso,
)


@dataclass(frozen=True)
class DeclineReason:
    code: str
    label: str
    sentence: str
    # Words in a recruiter's reply suggesting the declined-on term changed.
    terms_changed_re: re.Pattern[str] | None


DECLINE_REASONS: tuple[DeclineReason, ...] = (
    DeclineReason(
        "not_qualified",
        "Not fully qualified",
        "After reviewing the requirements, I don't think I'm a strong enough match for what the "
        "team needs, so I'll step aside rather than take up your time.",
        re.compile(r"(?i)\b(still (a )?(good|great|strong) (fit|match)|flexib\w*|nice[- ]to[- ]have|"
                   r"not (a )?(hard|strict) requirement|open to|would still like)\b"),
    ),
    DeclineReason(
        "rate_too_low",
        "Rate too low",
        "I appreciate the details, but the rate for this engagement is below what I can accept, "
        "so I'll pass on this one.",
        re.compile(r"(?i)\b(rate|budget|increase|raise|higher|bump|more room|negotiab\w*|flexib\w*)\b"),
    ),
    DeclineReason(
        "period_too_short",
        "Period too short",
        "I'm looking for a full-time role or an engagement of at least 12 months, so this one is "
        "shorter than I can commit to.",
        re.compile(r"(?i)\b(extend\w*|extension|renew\w*|long[- ]term|12\+? months|contract[- ]to[- ]hire|"
                   r"conversion|convert|full[- ]time|perm\w*)\b"),
    ),
    DeclineReason(
        "location",
        "Must be remote or a short commute",
        "I'm only considering roles that are 100% remote, or on-site within about a 15-minute "
        "commute of Lehi, Utah, so this one isn't a fit.",
        re.compile(r"(?i)\b(remote|work from home|wfh|lehi|utah|salt lake|provo|hybrid)\b"),
    ),
    DeclineReason(
        "no_travel",
        "Can't do on-site travel",
        "The on-site travel this role requires isn't something I'm able to take on, so I'll have "
        "to pass.",
        re.compile(r"(?i)\b(no travel|travel (is )?(optional|not required)|remote|waive\w*)\b"),
    ),
    DeclineReason("other", "Other", "", None),
)

_BY_CODE = {r.code: r for r in DECLINE_REASONS}

DECLINE_CLOSING = (
    "Thanks again for thinking of me, and please keep me in mind for future roles that are a "
    f"closer fit.\n\n{SIGNATURE}"
)


def decline_reason(code: str) -> DeclineReason:
    try:
        return _BY_CODE[code]
    except KeyError as exc:
        raise ValueError(f"unknown decline reason {code!r} (expected one of {sorted(_BY_CODE)})") from exc


# Lead fields the pipeline fills in before a recruiter names the role/client,
# e.g. "Role TBD" or "North Grand Technology (end-client TBD)".
_PLACEHOLDER_RE = re.compile(r"(?i)\b(tbd|unknown|n/a)\b")
_PLACEHOLDER_PAREN_RE = re.compile(r"\s*\([^)]*\b(?:tbd|unknown)\b[^)]*\)", re.IGNORECASE)


def first_name(recruiter_name: str) -> str:
    """Greeting name: "Kimber Gabryszak" -> "Kimber"; "Dr. Md Mostafizur Rahman" -> "Mostafizur".

    Blank, an email, or a title with no name left -> "there".
    """
    return greeting_name(recruiter_name) or "there"


def clean_role_fields(company: str = "", title: str = "") -> tuple[str, str]:
    """Drop pipeline placeholders ("Role TBD", "(end-client TBD)") before they reach a message."""
    title = (title or "").strip()
    if _PLACEHOLDER_RE.search(title):
        title = ""
    company = _PLACEHOLDER_PAREN_RE.sub("", company or "").strip()
    if _PLACEHOLDER_RE.search(company):
        company = ""
    return company, title


def decline_greeting(*, recruiter_name: str = "", company: str = "", title: str = "") -> str:
    who = greeting_line(recruiter_name)
    company, title = clean_role_fields(company, title)
    if title and company:
        about = f" about the {title} role at {company}"
    elif title:
        about = f" about the {title} role"
    elif company:
        about = f" about the role at {company}"
    else:
        about = ""
    end = "" if about.endswith(".") else "."
    return f"{who}\n\nThank you for reaching out{about}{end}"


def reason_sentence(code: str, note: str = "") -> str:
    reason = decline_reason(code)
    note = (note or "").strip()
    if reason.code == "other":
        if not note:
            raise ValueError("decline reason 'other' needs a note")
        return note
    return reason.sentence


def draft_decline_letter(
    code: str, *, recruiter_name: str = "", company: str = "", title: str = "", note: str = ""
) -> str:
    greeting = decline_greeting(recruiter_name=recruiter_name, company=company, title=title)
    return f"{greeting} {reason_sentence(code, note)} {DECLINE_CLOSING}"


def terms_changed(code: str, reply_text: str) -> bool:
    """Cheap keyword hint that a post-decline reply revisits the declined-on term."""
    reason = _BY_CODE.get(code or "")
    if reason is None or reason.terms_changed_re is None:
        return False
    return bool(reason.terms_changed_re.search(reply_text or ""))


# A reply after a decline that only signs off ("All good, thanks for the
# honesty. Have a great day!") needs no answer, so it gets no card
# (2026-12-21: such a reply sat in "Recruiter waiting for my reply" for 11
# days). Deliberately narrow: short, says a courtesy, asks nothing and brings
# nothing new. Anything else still surfaces.
_COURTESY_MAX_CHARS = 200
_COURTESY_RE = re.compile(
    r"(?i)\b(?:all good|no worries|no problem|not a problem|understood|understand|got it|"
    r"sounds good|fair enough|ok(?:ay)?|thanks?(?: you)?|appreciate|"
    r"have a (?:great|good|nice|wonderful) (?:day|one|week|weekend|evening)|"
    r"best of luck|good luck|take care|all the best|best wishes|"
    r"keep you in mind|stay in touch|keep in touch)\b"
)
_COURTESY_BLOCK_RE = re.compile(
    r"(?i)\?|\$|\bhttps?://|\b(?:however|but|another|other (?:role|position|opening)|new (?:role|position|opening)|"
    r"opening|opportunit|position|requirement|client|rate|salary|remote|hybrid|onsite|on-site|w-?2|c2c|1099|"
    r"call|chat|talk|speak|schedule|available|availability|resume|résumé|cv|interested|reconsider|"
    r"send|share|refer|referral|know (?:anyone|someone))\b"
)


def is_closing_courtesy(reply_text: str) -> bool:
    """True when a post-decline reply is only a polite sign-off: nothing to
    answer and nothing that could change the decision."""
    text = " ".join((reply_text or "").split())
    if not text or len(text) > _COURTESY_MAX_CHARS:
        return False
    if _COURTESY_BLOCK_RE.search(text):
        return False
    return bool(_COURTESY_RE.search(text))


# Dealbreakers a short recruiter pitch can settle on its own (REQUIREMENTS
# CARD-9). The stack ones (Go, Django, .NET, ...) depend on how central the
# stack is, which a pitch is too thin to show, so they wait for the full JD
# review. C2C-only gets the clarifier instead (DRAFT-8): a W2 option often exists.
_PITCH_DEALBREAKERS = {
    "onsite_only": ("location", ""),
    "onsite_salt_lake_city": ("location", ""),
}


@dataclass(frozen=True)
class PitchDealbreaker:
    label: str
    letter: str


def pitch_dealbreaker(
    body: str, *, subject: str = "", recruiter_name: str = "", title: str = "", framework: dict | None = None
) -> PitchDealbreaker | None:
    """A §3 dealbreaker the pitch itself states, with the decline letter for it."""
    from job_tracker.scoring.scorer import DEFAULT_FRAMEWORK_PATH, dealbreaker_patterns, load_framework

    framework = framework if framework is not None else load_framework(DEFAULT_FRAMEWORK_PATH)
    text = f"{subject}\n{body}"
    by_id = {d.get("id"): d for d in framework.get("dealbreakers") or []}
    for dealbreaker_id, (code, note) in _PITCH_DEALBREAKERS.items():
        entry = by_id.get(dealbreaker_id)
        if entry is None or (entry.get("skip_if") and re.search(entry["skip_if"], text, re.I)):
            continue
        # Raw text, not the JD sweep's hard/soft split: that split drops short
        # heading-shaped lines, and "Location: Austin, TX (Onsite)" is one.
        if any(re.search(p, text, re.I) for p in dealbreaker_patterns(entry)):
            letter = draft_decline_letter(code, recruiter_name=recruiter_name, title=title, note=note)
            return PitchDealbreaker(label=entry["label"], letter=letter)
    return None


def draft_post_decline_reply(*, recruiter_name: str = "", company: str = "", title: str = "") -> str:
    who = greeting_line(recruiter_name)
    _, title = clean_role_fields("", title)
    role = f" on the {title} role" if title else ""
    return (
        f"{who}\n\nThanks for getting back to me. My answer{role} is the same for now, "
        f"but I appreciate you keeping me in mind for anything that's a closer fit.\n\n{SIGNATURE}"
    )


def decline_unmatched(
    conn: sqlite3.Connection,
    message_id: str,
    *,
    code: str,
    note: str = "",
    letter: str = "",
    channel: str = "linkedin",
    when: str | None = None,
    company: str = "",
    title: str = "",
    contact_name: str = "",
) -> str:
    """Close an unmatched pitch as a skipped lead with a decline reason.

    Creates an end-client-TBD stub when the pitch names no company, attaches
    the parked message to that lead, then `record_decline`s it. A later note
    on the same thread matches the skipped lead instead of opening a new card.
    """
    from job_tracker.cli.record_unmatched_reply import stub_lead_names
    from job_tracker.pipeline.models import JobLead
    from job_tracker.pipeline.signature import parse_signature
    from job_tracker.pipeline.store import (
        get_job,
        get_unmatched_message,
        resolve_unmatched_message,
        upsert_lead,
        utc_now_iso,
    )

    decline_reason(code)
    row = get_unmatched_message(conn, message_id)
    if row is None:
        raise ValueError(f"no unmatched_messages row for message_id={message_id!r}")
    requested_id = message_id
    if row["superseded_by"]:
        survivor = get_unmatched_message(conn, row["superseded_by"])
        if survivor is not None:
            row = survivor

    sig = parse_signature(row["body_text"] or "")
    name = (contact_name or "").strip() or sig.name
    if row["resolved_job_key"]:
        job_key = row["resolved_job_key"]
    else:
        company, title = stub_lead_names(name, company, title or (row["subject"] or ""))
        job = get_job(conn, company, title)
        if job is None:
            lead = JobLead(
                company=company,
                title=title,
                source_message_id=row["message_id"],
                source_label="linkedin_message" if channel == "linkedin" else channel,
                extraction_confidence=0.5,
                verdict="pass",
                rationale=[f"Created when Shawn declined unmatched message {row['message_id']}"],
            )
            upsert_lead(conn, lead)
            job_key = lead.normalized_key
        else:
            job_key = job["normalized_key"]
        resolve_unmatched_message(
            conn,
            row["message_id"],
            job_key,
            contact_name=name,
            contact_email=sig.email,
            contact_phone=sig.phone,
            when=when,
        )
        if requested_id != row["message_id"]:
            conn.execute(
                "UPDATE unmatched_messages SET resolved_job_key = ?, resolved_at = ? "
                "WHERE message_id = ? AND resolved_at IS NULL",
                (job_key, when or utc_now_iso(), requested_id),
            )
            conn.commit()
    record_decline(
        conn,
        job_key,
        code=code,
        note=note,
        letter=letter,
        channel=channel,
        when=when,
    )
    return job_key


def record_decline(
    conn: sqlite3.Connection,
    normalized_key: str,
    *,
    code: str,
    note: str = "",
    letter: str = "",
    channel: str = "other",
    when: str | None = None,
) -> None:
    """Skip the lead with a structured reason; log the sent letter (if any) as outbound."""
    reason = decline_reason(code)
    row = conn.execute(
        "SELECT status FROM job_leads WHERE normalized_key = ?", (normalized_key,)
    ).fetchone()
    if row is None:
        raise ValueError(f"no lead with normalized_key {normalized_key!r}")
    when = when or utc_now_iso()
    label = reason.label if reason.code != "other" else f"Other: {(note or '').strip()}"
    if letter:
        add_job_conversation(
            conn,
            JobConversation(
                job_key=normalized_key,
                message_id=f"decline:{normalized_key}:{when}",
                channel=channel,
                direction="outbound",
                summary=f"Declined ({label})",
                occurred_at=when,
                body_text=letter,
            ),
            awaiting_response=False,
        )
    prior = row["status"]
    advance_status(conn, normalized_key, "skipped", when=when, force=True)
    conn.execute(
        """
        UPDATE job_leads
        SET awaiting_response_since = NULL, decline_reason = ?, decline_note = ?, declined_at = ?
        WHERE normalized_key = ?
        """,
        (reason.code, (note or "").strip(), when, normalized_key),
    )
    conn.commit()
    sent = "letter sent" if letter else "no letter"
    append_lead_note(
        conn, normalized_key, f"Declined {prior} -> skipped ({sent}): {label}", when=when
    )
