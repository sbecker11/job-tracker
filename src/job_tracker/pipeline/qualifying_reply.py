"""Template qualifying replies for LinkedIn InMail pitches (2026-08-04).

Two first-touch tracks:

- **JD-first** (default): ask W2 / end client / remote / rate (and a pasted
  JD when the pitch is thin) before sending a résumé. Used when the InMail
  already has real JD substance, or when the recruiter is not asking for a
  résumé/call as the next step.
- **Screen-first**: recruiter wants a latest résumé and/or a call *before*
  they will share a JD (or even the end client). Send the generic latest
  résumé — never a JD-tailored package and never the indexed master file —
  offer to talk, and only name standing structural constraints (no C2C;
  100% remote or within ~15 minutes of Lehi). JD evaluation (§11) waits until they actually
  send a description.

Never auto-sends.

Also: free heuristic extraction of Position + agency/company from common
InMail shapes (e.g. Madhvendra / KPG99) so those pitches become stub leads
without waiting on LLM fallback.
"""

from __future__ import annotations

import re
from datetime import datetime
import sqlite3
from dataclasses import dataclass, field

from job_tracker.email.models import ExtractedRole
from job_tracker.pipeline.models import JobLead
from job_tracker.pipeline.signature import parse_signature
from job_tracker.pipeline import store
from job_tracker.scoring.scorer import score_jd

_THREAD_URL_RE = re.compile(
    r"(https://www\.linkedin\.com/messaging/thread/\S+)", re.I
)
# InMail notifications link through /comm/ with tracking params.
_COMM_THREAD_URL_RE = re.compile(
    r"https://www\.linkedin\.com/comm/messaging/thread/([^\s/?]+)", re.I
)
_SENDER_NAME_RE = re.compile(
    r"\n\s*([A-Z][\w.'\-]+(?: [A-Z][\w.'\-]+){0,3})\n\s*Reply\n",
)
# InMail layout: "Name, PhD" / headline / profile link.
_INMAIL_NAME_RE = re.compile(
    r"\n\s*([A-Z][\w.'\-]+(?: [A-Z][\w.'\-]+){0,3})(?:,\s*[A-Za-z.]{2,8})*[ \t]*\n"
    r"(?:[^\n]*\n)?\s*https://www\.linkedin\.com/(?:comm/)?in/",
)
_POSITION_RE = re.compile(
    r"(?im)^(?:Position|Role|Title)\s*[:\-]\s*(.+?)\s*$"
)
_COMPANY_SUFFIX = r"(?:Inc\.?|LLC|Corp\.?|Corporation|Incorporated|Ltd\.?|INC)"
_COMPANY_LINE_RE = re.compile(
    rf"(?m)^([A-Z0-9][\w.&,'/\- ]{{1,60}}{_COMPANY_SUFFIX})\s*$"
)
_RECRUITER_AT_RE = re.compile(
    r"(?im)^(?:Sr\.?\s+|Senior\s+)?(?:Technical\s+)?Recruiter\s+at\s+(.+?)\s*$"
)
_VIA_AGENCY_RE = re.compile(
    r"(?im)^(?:Best regards|Thanks|Thank you|Regards),?\s*\n"
    r"[A-Z][\w.'\-]+(?: [A-Z][\w.'\-]+){0,3}\s*\n"
    r".*\n"
    rf"([A-Z0-9][\w.&'/\- ]{{1,60}}{_COMPANY_SUFFIX})\s*$",
)
# Subject-line title fallback: recruiters often put the title in the subject
# ("Sr. Analytics Engineer - Remote - FTE"). Only the part before the first
# " - " / " | " separator, and only when it names a role noun, so subjects
# like "Exploring new opportunities together" never become titles.
_SUBJECT_SPLIT_RE = re.compile(r"\s+[-–—|]\s+|\s*\|\s*")
_SUBJECT_ROLE_NOUN_RE = re.compile(
    r"\b(?:Engineer|Developer|Architect|Scientist|Analyst|Programmer|Administrator|DBA|SRE)s?\b"
)
# Soft-theme subjects often use the discipline noun ("… Applied AI Engineering")
# rather than the job-title noun ("… Engineer"). Keep the structured heuristic
# on the stricter list; soft stubs accept either.
_SUBJECT_SOFT_THEME_RE = re.compile(
    r"\b(?:Engineers?|Engineering|Developers?|Development|Architects?|Architecture|"
    r"Scientists?|Analysts?|Programmers?|Administrators?|DBAs?|SREs?|"
    r"Infrastructure|ML|AI)\b",
    re.I,
)
_SUBJECT_TRAILING_NOISE_RE = re.compile(
    r"(?i)\s+(?:job\s+)?(?:opportunity|opening|position|role)\s*$"
)
_SUBJECT_LEADING_NOISE_RE = re.compile(
    r"(?i)^(?:(?:(?:100%\s*)?remote|hybrid|onsite|urgent(?:ly)?(?:\s+hiring)?|hiring|immediate\s+need)\s*[/:|\-–]+\s*)+"
    r"|^(?i:(?:job\s+)?(?:role|opening|opportunity|position|requirement)\s+(?:for|of)\s+(?:an?\s+)?)"
)
_LINKEDIN_FOOTER_MARKERS = ("This email was intended", "Learn why we included", "Unsubscribe:")

# Soft LinkedIn/recruiter pitches with a clear role theme but no end client
# become stub leads under this exact company placeholder (renamable later).
COMPANY_TBD_PLACEHOLDER = "company_TBD"

# Signals that engagement type / location / client are already answered.
# C2C is not on this list: a C2C-only pitch still needs the W2/1099 question.
_ENGAGEMENT_KNOWN_RE = re.compile(
    r"\b(w-?2|1099|full[\s\-]?time|fte|permanent)\b",
    re.I,
)
_REMOTE_KNOWN_RE = re.compile(
    r"^Location\s*[:\-].*\bremote\b|"
    r"\b(100%\s*remote|fully\s*remote|remote\s*only)\b|"
    r"^Type\s*[:\-].*\bremote\b|"
    r"^Location\s*[:\-]\s*Remote\b|"
    r"\b(on-?site|hybrid|in[- ]office)\b",
    re.I | re.M,
)
_END_CLIENT_KNOWN_RE = re.compile(
    r"(?im)^(?:End[\s\-]?[Cc]lient|Client|Company)\s*[:\-]\s*(?!\s*(?:TBD|unknown|unnamed)\b)\S+",
)
# "Client is IBM", or a vendor subject "Data Architect With Adobe : 100% Remote".
_END_CLIENT_NAMED_RE = re.compile(
    r"\b(?i:(?:end\s+)?client\s+is)\s+(?!(?i:TBD|unknown|confidential)\b)[A-Z][\w&.-]+"
    r"|\s(?:With|with)\s+[A-Z][\w&.'-]*(?:\s+[A-Z][\w&.'-]*){0,2}\s*[:|(]"
)
# "My name is Harshit Singh, and I'm a Sr. Recruiter with ClifyX".
_MY_NAME_IS_RE = re.compile(r"\b(?i:my name is|this is)\s+([A-Z][a-z'\-]+(?:[ \xa0]+[A-Z][a-z'\-]+){0,2})\b")
_RATE_ASKED_OR_GIVEN_RE = re.compile(
    r"(?i)\b(rate|\$\s*\d|/hr|per\s*hour|salary|compensation\s*range)\b",
)
_JD_SUBSTANCE_RE = re.compile(
    # Deliberately omit bare "job description" — thin InMails say
    # "I've attached the job description" with no substance (Evan T.).
    r"\b(required skills|responsibilities|qualifications|years of experience|"
    r"must have|what you.?ll do)\b|"
    r"^(?:Position|Role|Title)\s*[:\-]",
    re.I | re.M,
)

# Recruiter wants a résumé and/or a call before they will share a real JD.
_SCREEN_RESUME_ASK_RE = re.compile(
    r"(?i)\b("
    r"send (me )?(your |a |over a copy of your )?(resume|résumé|cv)|"
    r"copy of your (resume|résumé|cv)|"
    r"please (share|send|attach).{0,40}(resume|résumé|cv)|"
    r"looking forward to (receiving |seeing )?(your )?(resume|résumé|cv)"
    r")\b"
)
_SCREEN_CALL_BEFORE_JD_RE = re.compile(
    r"(?i)("
    r"availability to discuss|"
    r"some availability|"
    r"schedule a (quick |brief |short )?(call|chat|time)|"
    r"(hop|jump|get) on a (quick |brief |short )?call|"
    r"open to (a |an )?((quick|brief|short|confidential|informal|introductory)[ ,]+)*"
    r"(call|chat|conversation|discussion|connect)|"
    r"open to (connecting|chatting|talking|speaking)|"
    r"(chat|call|talk|connect|speak) to (explore|discuss|learn more)|"
    r"\bexplore (this|it|the (role|opportunity)) further|"
    r"time (to|for) (a )?(quick |brief )?(call|chat|talk|connect|speak)|"
    r"your availability|"
    r"when we speak|"
    r"once we (talk|speak|connect)|"
    r"after (we|our) (call|chat|conversation)|"
    r"share (who the client is|the (client|jd|job description)).{0,40}when|"
    r"i can share (who the client is|the client|more) when we"
    r")"
)
_CANDIDATE_MARKETING_RES = tuple(
    re.compile(p, re.I)
    for p in (
        r"\brelevant (?:to|for) your (?:team|hiring|company|org)",
        r"\bsend (?:you |over )?(?:the|his|her|their|this) (?:profile|resume|résumé|cv)\b",
        r"\bif you(?:'|’)?re (?:adding|hiring|growing|building out)\b",
        r"\b(?:he|she|they)(?:'|’)?(?:s|re) (?:particularly |especially |really )?(?:strong|available|open to)\b",
        r"\b\d+\s*(?:-|–|to)?\s*\d*\+?\s*YOE\b",
        r"\b(?:engineer|candidate|profile)s? from (?:the|my|our) network\b",
        r"\bprofile (?:at|of) this level\b",
    )
)


def is_candidate_marketing(body: str, *, subject: str = "") -> bool:
    """REQUIREMENTS CARD-12: a recruiter offering Shawn candidates for *his*
    team (Shawn as hiring manager), not offering him a role. Two signals
    required so a normal pitch that mentions "your team" once isn't dropped."""
    text = f"{subject}\n{body}"
    return sum(1 for rx in _CANDIDATE_MARKETING_RES if rx.search(text)) >= 2


@dataclass
class PitchGaps:
    needs_jd: bool = False
    needs_end_client: bool = True
    needs_engagement: bool = True
    needs_remote: bool = True
    needs_rate_band: bool = True
    # Recruiter wants a résumé and/or call before they will share a real JD.
    screen_first: bool = False


@dataclass
class QualifyingDraft:
    recruiter_name: str = ""
    first_name: str = ""
    thread_url: str = ""
    gaps: PitchGaps = field(default_factory=PitchGaps)
    body: str = ""
    company_guess: str = ""
    title_guess: str = ""


def extract_linkedin_thread_url(text: str) -> str:
    if not text:
        return ""
    text = text.replace("\r\n", "\n")
    m = _THREAD_URL_RE.search(text)
    if m:
        return m.group(1).rstrip(").,]'\"")
    m = _COMM_THREAD_URL_RE.search(text)
    return f"https://www.linkedin.com/messaging/thread/{m.group(1)}/" if m else ""


def extract_linkedin_sender_name(text: str) -> str:
    if not text:
        return ""
    sig = parse_signature(text)
    if sig.name:
        return sig.name
    text = "\n" + text.replace("\r\n", "\n")
    m = _SENDER_NAME_RE.search(text) or _INMAIL_NAME_RE.search(text) or _MY_NAME_IS_RE.search(text)
    return m.group(1).replace("\xa0", " ").strip() if m else ""


def _strip_linkedin_footer(text: str) -> str:
    for marker in _LINKEDIN_FOOTER_MARKERS:
        idx = text.find(marker)
        if idx > 80:
            return text[:idx].strip()
    return text.strip()


def _clean_subject_segment(segment: str) -> str:
    head = (segment or "").strip(" -–—|,")
    head = _SUBJECT_TRAILING_NOISE_RE.sub("", head).strip()
    for _ in range(2):
        head = _SUBJECT_LEADING_NOISE_RE.sub("", head).strip()
    return re.sub(r"\s{2,}", " ", head)


def _title_from_subject(subject: str) -> str:
    cleaned = re.sub(r"(?i)^\s*(?:re|fwd?)\s*:\s*", "", subject or "").strip()
    head = _clean_subject_segment(_SUBJECT_SPLIT_RE.split(cleaned, maxsplit=1)[0])
    if not _SUBJECT_ROLE_NOUN_RE.search(head) or len(head) > 80:
        return ""
    return head


_MESSAGE_REPLIED_SUBJECT_RE = re.compile(r"(?i)^\s*message\s+replied\s*:")


def _theme_title_from_subject(subject: str) -> str:
    """Role theme from a soft-pitch subject.

    Unlike `_title_from_subject` (first segment only), prefers the last
    dash/pipe segment that names a role theme so subjects like
    ``Texas Initiative – Data Infrastructure & Applied AI Engineering``
    yield the engineering theme, not the initiative label. LinkedIn
    ``Message replied: …`` notifications are never soft themes.
    """
    raw = subject or ""
    if _MESSAGE_REPLIED_SUBJECT_RE.match(raw):
        return ""
    cleaned = re.sub(r"(?i)^\s*(?:re|fwd?)\s*:\s*", "", raw).strip()
    if not cleaned:
        return ""
    parts = [_clean_subject_segment(p) for p in _SUBJECT_SPLIT_RE.split(cleaned)]
    candidates = [
        p for p in parts if p and _SUBJECT_SOFT_THEME_RE.search(p) and 4 <= len(p) <= 120
    ]
    if candidates:
        return candidates[-1]
    whole = _clean_subject_segment(cleaned)
    if whole and _SUBJECT_SOFT_THEME_RE.search(whole) and 4 <= len(whole) <= 120:
        return whole
    return ""


def _title_with_recruiter(theme: str, recruiter_name: str) -> str:
    """``Data Infrastructure … for Pawan`` when a first name is known."""
    theme = (theme or "").strip()
    first = (recruiter_name or "").strip().split()[0] if recruiter_name else ""
    if not theme:
        return ""
    if not first:
        return theme
    suffix = f" for {first}"
    if theme.lower().endswith(suffix.lower()):
        return theme
    combined = f"{theme}{suffix}"
    return combined if len(combined) <= 120 else theme


_GREETING_SUBJECT_RE = re.compile(
    r"(?i)^(hi|hello|hey)\b|^happy\s+\w+|^re:?$|pleasure to connect|"
    r"^good\s+(morning|afternoon|evening)\b|^just\s+checking\b"
)
_ENDCLIENT_TBD_VIA_RE = re.compile(r"(?i)^end[\s\-]?client\s+tbd\s+via\s+(.+)$")


def _soft_stub_title(
    subject: str,
    recruiter_name: str,
    *,
    allow_role_tbd_fallback: bool = False,
) -> str:
    """Best-effort title for a company-less LinkedIn pitch.

    Scan path (no fallback): only a clear role-theme subject segment.
    Parked unmatched (``allow_role_tbd_fallback``): also accept a substantive
    non-greeting subject, else ``Role TBD`` — so thin ``Re:`` / fluff
    subjects do not invent scan-time stubs ahead of LLM matching.
    """
    if _MESSAGE_REPLIED_SUBJECT_RE.match(subject or ""):
        return ""
    theme = _theme_title_from_subject(subject)
    if theme:
        return _title_with_recruiter(theme, recruiter_name)
    if not allow_role_tbd_fallback:
        return ""
    cleaned = re.sub(r"(?i)^\s*(?:re|fwd?)\s*:\s*", "", subject or "").strip()
    cleaned = _clean_subject_segment(cleaned)
    if (
        cleaned
        and len(cleaned) >= 8
        and len(cleaned) <= 120
        and not _GREETING_SUBJECT_RE.search(cleaned)
    ):
        return _title_with_recruiter(cleaned, recruiter_name)
    return _title_with_recruiter("Role TBD", recruiter_name) or "Role TBD"


def _looks_like_linkedin_pitch(text: str, from_address: str = "") -> bool:
    """True for LinkedIn InMail / hit-reply traffic (not ordinary email)."""
    addr = (from_address or "").strip().lower()
    if "linkedin.com" in addr or addr.endswith("@linkedin.com"):
        return True
    blob = (text or "").lower()
    return "linkedin.com/messaging/thread/" in blob or "linkedin.com/comm/messaging/thread/" in blob


def extract_soft_theme_role(
    text: str,
    *,
    subject: str = "",
    from_address: str = "",
    allow_role_tbd_fallback: bool = False,
) -> ExtractedRole | None:
    """Soft LinkedIn pitch with no recoverable end client → ``company_TBD`` stub.

    Only LinkedIn-shaped pitches (hit-reply / messaging thread URL). Title
    comes from the subject theme when present, else a substantive subject
    line. ``Role TBD for <FirstName>`` is only used when
    ``allow_role_tbd_fallback`` is true (parked unmatched backfill) — the
    scan path keeps thin messages unmatched for LLM / human review.
    LinkedIn ``Message replied:`` notifications are never promoted.
    Structured Position:/agency pitches still go through
    ``extract_role_heuristic``. Ordinary email stays unmatched.
    """
    if _MESSAGE_REPLIED_SUBJECT_RE.match(subject or ""):
        return None
    if not _looks_like_linkedin_pitch(text, from_address):
        return None
    if extract_role_heuristic(text, subject=subject) is not None:
        return None
    gaps = detect_pitch_gaps(text or "", subject=subject)
    if not gaps.needs_end_client:
        return None
    name = extract_linkedin_sender_name(text or "")
    title = _soft_stub_title(
        subject, name, allow_role_tbd_fallback=allow_role_tbd_fallback
    )
    if not title or len(title) < 4:
        return None
    snippet = _strip_linkedin_footer((text or "").replace("\r\n", "\n").replace("\r", "\n"))
    return ExtractedRole(
        company=COMPANY_TBD_PLACEHOLDER,
        title=title,
        source="linkedin_soft_theme",
        confidence=0.55,
        snippet=snippet[:8000],
    )


def relabel_endclient_tbd_via_leads(
    conn: sqlite3.Connection,
    *,
    output_root=None,
    terminal_statuses: frozenset[str] | None = None,
) -> list[str]:
    """Relabel active ``End-client TBD via <name>`` leads to ``company_TBD``.

    Keeps ``normalized_key`` (historical CRM identity) but sets display
    ``company`` to the exact placeholder and uniquifies bare ``Role TBD``
    titles with the recruiter first name so package folders don't collide.
    Returns the relabeled job keys.
    """
    closed = terminal_statuses or frozenset(
        {"skipped", "rejected", "unavailable", "hired", "accepted", "started"}
    )
    rows = conn.execute(
        "SELECT normalized_key, company, title, status FROM job_leads "
        "WHERE ifnull(deleted_at, '') = ''"
    ).fetchall()
    relabeled: list[str] = []
    for row in rows:
        if (row["status"] or "") in closed:
            continue
        company = row["company"] or ""
        m = _ENDCLIENT_TBD_VIA_RE.match(company.strip())
        if not m:
            continue
        recruiter = m.group(1).strip()
        title = (row["title"] or "").strip() or "Role TBD"
        if title.lower() in {"role tbd", "opportunity (details pending)"}:
            title = _title_with_recruiter("Role TBD", recruiter) or "Role TBD"
        elif recruiter and recruiter.split()[0].lower() not in title.lower():
            # Keep a real role title; append recruiter only when missing.
            titled = _title_with_recruiter(title, recruiter)
            if titled:
                title = titled
        conn.execute(
            "UPDATE job_leads SET company = ?, title = ? WHERE normalized_key = ?",
            (COMPANY_TBD_PLACEHOLDER, title, row["normalized_key"]),
        )
        try:
            store.append_lead_note(
                conn,
                row["normalized_key"],
                f"company unconfirmed (relabeled from {company!r} → company_TBD)",
            )
        except ValueError:
            pass
        _ensure_stub_package_folder(
            company=COMPANY_TBD_PLACEHOLDER,
            title=title,
            output_root=output_root,
        )
        relabeled.append(row["normalized_key"])
    if relabeled:
        conn.commit()
    return relabeled


def backfill_company_tbd_stubs(
    conn: sqlite3.Connection,
    *,
    output_root=None,
) -> dict[str, list[str]]:
    """Promote open company-less unmatched + relabel active End-client TBD via leads."""
    promoted = promote_heuristic_unmatched(conn, output_root=output_root)
    relabeled = relabel_endclient_tbd_via_leads(conn, output_root=output_root)
    return {"promoted": promoted, "relabeled": relabeled}


def extract_role_heuristic(text: str, *, subject: str = "") -> ExtractedRole | None:
    """Free Position:/agency extraction for structured InMail pitches.

    Title comes from a `Position:`/`Role:`/`Title:` line, else from the
    subject line (see `_title_from_subject`). Returns None unless BOTH a
    title and a company/agency can be recovered — same bar as llm_new_lead
    so we don't create junk stubs.
    """
    if not text:
        return None
    normalized = text.replace("\r\n", "\n").replace("\r", "\n")

    title = ""
    m = _POSITION_RE.search(normalized)
    if m:
        title = re.sub(r"\s+", " ", m.group(1)).strip(" -–—|")
    if not title:
        title = _title_from_subject(subject)
    if not title or len(title) < 4 or len(title) > 120:
        return None

    company = ""
    at = _RECRUITER_AT_RE.search(normalized)
    if at:
        company = at.group(1).strip(" ,.-")
    if not company:
        # Prefer Inc/LLC lines near the signature (last 40% of the body).
        tail = normalized[len(normalized) // 2 :]
        hits = list(_COMPANY_LINE_RE.finditer(tail))
        if hits:
            company = hits[-1].group(1).strip(" ,.-")
    if not company:
        via = _VIA_AGENCY_RE.search(normalized)
        if via:
            company = via.group(1).strip(" ,.-")

    # Email domain fallback (kpgtech.com → KPG Tech) only when we already
    # have a title and a recruiter corporate email — weaker than an Inc line.
    if not company:
        sig = parse_signature(normalized)
        if sig.email and "@" in sig.email:
            domain = sig.email.split("@", 1)[1].lower()
            root = domain.split(".")[0]
            if root not in {"gmail", "yahoo", "outlook", "hotmail", "linkedin", "aol"}:
                company = root.upper() if len(root) <= 6 else root.title()

    if not company or len(company) < 2:
        return None

    # Prefer JD slice starting at Position: when present.
    snippet = normalized
    pos = _POSITION_RE.search(normalized)
    if pos:
        snippet = normalized[pos.start() :].strip()
    snippet = _strip_linkedin_footer(snippet)

    return ExtractedRole(
        company=company,
        title=title,
        source="linkedin_heuristic",
        confidence=0.7,
        snippet=snippet[:8000],
    )


# A recruiter's reply on a live thread is short and conversational ("Remote no
# Travel", "it's W2 only"), so any mention there answers the question even
# without the "Location: Remote" layout a pitch uses.
_REPLY_ANSWERS = {
    "remote": re.compile(r"(?i)\b(remote|on-?site|hybrid|in[- ]office)\b"),
    "engagement": re.compile(r"(?i)\b(w-?2|1099|c2c|corp[- ]to[- ]corp|full[- ]time|fte|permanent)\b"),
    "end_client": re.compile(r"(?i)\b(end[- ]?client|client|company)\s+(is|name\s+is)\s+\S+"),
}


def detect_pitch_gaps(text: str, *, subject: str = "", thread_replies: str = "") -> PitchGaps:
    """`thread_replies`: their later messages on a live thread, which can
    answer a question in a few words."""
    blob = f"{subject}\n{text or ''}\n{thread_replies or ''}"
    skill_hits = len(
        re.findall(r"(?i)\b(aws|python|java|spark|sql|llm|data|glue|emr)\b", blob)
    )
    has_jd = bool(_JD_SUBSTANCE_RE.search(blob)) or skill_hits >= 4
    gaps = PitchGaps(
        needs_jd=not has_jd,
        needs_end_client=not bool(_END_CLIENT_KNOWN_RE.search(blob) or _END_CLIENT_NAMED_RE.search(blob)),
        needs_engagement=not bool(_ENGAGEMENT_KNOWN_RE.search(blob)),
        needs_remote=not bool(_REMOTE_KNOWN_RE.search(blob)),
        needs_rate_band=not bool(_RATE_ASKED_OR_GIVEN_RE.search(blob)),
    )
    # Location: Remote settles remote; Type: Contract does NOT settle W2 vs C2C.
    if re.search(r"(?im)^Location\s*[:\-]\s*Remote\b", blob):
        gaps.needs_remote = False
    if thread_replies:
        if _REPLY_ANSWERS["remote"].search(thread_replies):
            gaps.needs_remote = False
        if _REPLY_ANSWERS["engagement"].search(thread_replies):
            gaps.needs_engagement = False
        if _REPLY_ANSWERS["end_client"].search(thread_replies):
            gaps.needs_end_client = False
    gaps.screen_first = bool(
        gaps.needs_jd
        and (
            _SCREEN_RESUME_ASK_RE.search(blob) or _SCREEN_CALL_BEFORE_JD_RE.search(blob)
        )
    )
    return gaps


_US_STATES = (
    "Alabama|Alaska|Arizona|Arkansas|California|Colorado|Connecticut|Delaware|Florida|Georgia|Hawaii|Idaho|"
    "Illinois|Indiana|Iowa|Kansas|Kentucky|Louisiana|Maine|Maryland|Massachusetts|Michigan|Minnesota|"
    "Mississippi|Missouri|Montana|Nebraska|Nevada|New Hampshire|New Jersey|New Mexico|New York|"
    "North Carolina|North Dakota|Ohio|Oklahoma|Oregon|Pennsylvania|Rhode Island|South Carolina|South Dakota|"
    "Tennessee|Texas|Utah|Vermont|Virginia|Washington|West Virginia|Wisconsin|Wyoming"
)
_PLACE_RE = re.compile(
    rf"\b(?:in|at|based in|located in|on-?site in|onsite in|hybrid in)\s+"
    rf"((?:[A-Z][a-z]+(?: [A-Z][a-z]+)*, [A-Z]{{2}}\b)|(?:{_US_STATES})\b)"
)

SIGNATURE = "Best, Shawn\nshawn.becker@spexture.com"


def extract_pitch_location(text: str) -> str:
    """A US place the pitch puts the client or role in ("New Jersey", "Bloomfield, CT")."""
    m = _PLACE_RE.search(text or "")
    return m.group(1) if m else ""


def _received_phrase(received_at: str) -> str:
    """ "on October 12" for the recruiter's message date (local time), or ""."""
    if not received_at:
        return ""
    try:
        when = datetime.fromisoformat(received_at.replace("Z", "+00:00"))
    except ValueError:
        return ""
    if when.tzinfo is not None:
        when = when.astimezone()
    return f" on {when.strftime('%B')} {when.day}"


# A courtesy title is not the name to greet. "Md" / "Mohd" at the start of a
# name is a Mohammad abbreviation, not a medical degree.
_TITLE_TOKENS = frozenset({
    "dr", "doctor", "mr", "mrs", "ms", "miss", "prof", "professor", "sir", "madam", "mx", "rev",
})
_GIVEN_NAME_ABBREV = frozenset({"md", "mohd"})
_GENERATIONAL = frozenset({"jr", "sr", "ii", "iii", "iv"})
# Written after the name: PhD, MD, M.D., and the other doctorate credentials.
_DOCTORATE_KEYS = frozenset({
    "phd", "dphil", "do", "dds", "dmd", "pharmd", "edd", "psyd", "dvm", "od", "drph", "dnp", "mbbs",
})


def _name_tokens(full_name: str) -> list[str]:
    tokens: list[str] = []
    for raw in (full_name or "").replace(",", " ").split():
        if "@" in raw:
            return []
        cleaned = raw.strip()
        if cleaned:
            tokens.append(cleaned)
    return tokens


def _bare(token: str) -> str:
    return token.strip(".").lower()


def _is_doctor_credential(token: str) -> bool:
    """True for a doctorate written after the name. "Md" alone is not MD."""
    compact = token.replace(".", "")
    key = compact.lower()
    if key in _DOCTORATE_KEYS:
        return True
    return key == "md" and (compact.isupper() or "." in token)


def _is_doctor(full_name: str) -> bool:
    tokens = _name_tokens(full_name)
    if not tokens:
        return False
    if _bare(tokens[0]) in {"dr", "doctor"}:
        return True
    return any(_is_doctor_credential(token) for token in tokens)


def _family_name(full_name: str) -> str:
    tokens = _name_tokens(full_name)
    while tokens and _bare(tokens[0]) in _TITLE_TOKENS:
        tokens.pop(0)
    while tokens and (_is_doctor_credential(tokens[-1]) or _bare(tokens[-1]) in _GENERATIONAL):
        tokens.pop()
    while len(tokens) > 1 and _bare(tokens[0]) in _GIVEN_NAME_ABBREV:
        tokens.pop(0)
    return tokens[-1].strip(".") if tokens else ""


def greeting_name(full_name: str) -> str:
    """Given name for "Hi <name>,". "Dr. Md Mostafizur Rahman" -> "Mostafizur"."""
    tokens = _name_tokens(full_name)
    while tokens and _bare(tokens[0]) in _TITLE_TOKENS:
        tokens.pop(0)
    while len(tokens) > 1 and _bare(tokens[0]) in _GIVEN_NAME_ABBREV:
        tokens.pop(0)
    while tokens and (_is_doctor_credential(tokens[0]) or _bare(tokens[0]) in _GENERATIONAL):
        tokens.pop(0)
    return tokens[0].strip(".") if tokens else ""


def greeting_line(full_name: str) -> str:
    """First line of a reply. A doctorate is "Hello, Dr. Becker." Otherwise "Hi Kimber,"."""
    if _is_doctor(full_name):
        last = _family_name(full_name)
        if last:
            return f"Hello, Dr. {last}."
    first = greeting_name(full_name)
    return f"Hi {first}," if first else "Hi,"


def greeting_mismatch(text: str, full_name: str) -> str:
    """Empty when the greeting names this person. A short warning otherwise.

    "Hi Mostafizur," and "Hello, Dr. Rahman." both fit Dr. Md Mostafizur Rahman.
    "Hi Dr Pandey," does not. A title by itself ("Hi Dr,") is not a name.
    """
    who = (full_name or "").strip()
    if not who or "@" in who:
        return ""
    expected = greeting_line(who)
    allowed = {
        _bare(token)
        for token in _name_tokens(who)
        if _bare(token) not in _TITLE_TOKENS
        and _bare(token) not in _GIVEN_NAME_ABBREV
        and _bare(token) not in _GENERATIONAL
        and not _is_doctor_credential(token)
    }
    line = (text or "").strip().splitlines()[0].strip() if text and text.strip() else ""
    match = re.match(r"^(?:Hi|Hello|Dear)\b\s*(.*)$", line, re.IGNORECASE)
    if not match:
        return f'No greeting. You are writing to {who}. Start with "{expected}"'
    said = match.group(1).strip(" \t,.")
    names = [
        _bare(token)
        for token in _name_tokens(said)
        if _bare(token) not in _TITLE_TOKENS
        and _bare(token) not in _GIVEN_NAME_ABBREV
        and _bare(token) not in _GENERATIONAL
        and not _is_doctor_credential(token)
    ]
    if not names:
        return f'The greeting has no name. You are writing to {who}. Start with "{expected}"'
    if any(token not in allowed for token in names):
        return f'This greets "{said}", but you are writing to {who}. Start with "{expected}"'
    return ""


def draft_qualifying_reply(
    text: str,
    *,
    subject: str = "",
    known_recruiter_name: str = "",
    received_at: str = "",
    thread_replies: str = "",
    followup: bool = False,
) -> QualifyingDraft:
    """`known_recruiter_name` (added 2026-08-25): when the caller already has
    a confirmed name for this recruiter on file (`job_contacts.name`, via
    `pending_workflow._recruiter_contact`), pass it here so the greeting uses
    it instead of relying solely on this function's own regex/signature
    extraction from the raw message text — that extraction is tuned for
    LinkedIn InMail chrome ("Name\\nReply\\n") and a plain email's sign-off
    often doesn't match it, silently falling back to a bare "Hi," even
    though the lead's contact card already has the right name (surfaced by
    a PurpleLab/Carlos Delgado lead whose reply greeted no one by name).

    `followup`: Shawn has already replied on this thread, so the draft
    thanks them for the update instead of "Thanks for reaching out", and
    `thread_replies` (their later messages) settle what they've answered."""
    extracted_name = extract_linkedin_sender_name(text)
    name = known_recruiter_name.strip() or extracted_name
    greeting = greeting_line(name)
    family = _family_name(name)
    first = f"Dr. {family}" if _is_doctor(name) and family else greeting_name(name)
    gaps = detect_pitch_gaps(text, subject=subject, thread_replies=thread_replies)
    role = extract_role_heuristic(text, subject=subject)

    if followup:
        interest = "Thanks for the update."
    else:
        interest = "Thanks for reaching out" + _received_phrase(received_at)
        if role and role.title:
            interest += f" about the {role.title} role"
        interest += "."

    if gaps.screen_first:
        body = _draft_screen_first_body(
            greeting=greeting,
            interest=interest,
            gaps=gaps,
        )
    else:
        asks: list[str] = []
        if gaps.needs_jd:
            asks.append(
                "Could you paste the job description into the thread (LinkedIn attachments don't always come through on my side)?"
            )
        if gaps.needs_end_client:
            asks.append("Who is the end client / hiring company?")
        if gaps.needs_engagement:
            asks.append(
                "Is the engagement W2 or 1099 direct-to-individual? I'm not set up for C2C."
            )
        if gaps.needs_remote:
            place = extract_pitch_location(text)
            asks.append(
                "Is the role fully remote (US), or is there an onsite/hybrid requirement"
                + (f" to be on-site with the client in {place}?" if place else "?")
            )
        if gaps.needs_rate_band:
            asks.append("What's the rate or salary band for the role?")

        if not asks:
            asks.append(
                "Happy to take a look — could you confirm end client, W2 vs 1099-direct (not C2C), remote status, and the rate/salary band?"
            )

        if len(asks) == 1:
            ask_block = asks[0]
        else:
            ask_block = "A few quick clarifiers before I send you my résumé:\n" + "\n".join(
                f"- {a}" for a in asks
            )
        body = f"{greeting}\n\n{interest} {ask_block}\n\n{SIGNATURE}"
    # House-rule safety: never invent a dollar figure; asking for their band is fine.
    return QualifyingDraft(
        recruiter_name=name,
        first_name=first,
        thread_url=extract_linkedin_thread_url(text),
        gaps=gaps,
        body=body,
        company_guess=role.company if role else "",
        title_guess=role.title if role else "",
    )


def _draft_screen_first_body(*, greeting: str, interest: str, gaps: PitchGaps) -> str:
    """Résumé + call now; JD (and tailored package) only after they talk."""
    notes: list[str] = []
    if gaps.needs_engagement:
        notes.append(
            "I'm targeting W2 or 1099 direct-to-individual — not set up for C2C."
        )
    if gaps.needs_remote:
        notes.append(
            "I'm looking for 100% remote, or onsite/hybrid within about 15 minutes of Lehi, UT."
        )
    notes_block = ""
    if notes:
        notes_block = (
            "A couple of structural notes so we don't waste the call:\n"
            + "\n".join(f"- {n}" for n in notes)
            + "\n\n"
        )
    return (
        f"{greeting}\n\n"
        f"{interest} I'll send my latest résumé with this note — happy to jump on a "
        f"call once you've had a look. Send a couple of times that work for you.\n\n"
        f"{notes_block}"
        f"If it's a fit after we talk, a pasted job description is the most useful "
        f"next step on my side.\n\n"
        f"{SIGNATURE}"
    )


def promote_heuristic_unmatched(
    conn: sqlite3.Connection,
    *,
    output_root=None,
) -> list[str]:
    """Backfill: unmatched InMails with a recoverable role → stub lead + resolve.

    Covers structured Position+company pitches and soft theme-only pitches
    (company placeholder ``company_TBD``). Called from pending-actions
    render so parked pitches don't wait for the next scan cycle. Returns
    promoted job_keys.
    """
    promoted: list[str] = []
    for row in store.list_unmatched_messages(conn):
        body = row["body_text"] or ""
        subject = row["subject"] or ""
        role = extract_role_heuristic(body, subject=subject) or extract_soft_theme_role(
            body,
            subject=subject,
            from_address=row["from_address"] or "",
            allow_role_tbd_fallback=True,
        )
        if role is None:
            continue
        promoted.append(promote_unmatched_row(conn, row, role, output_root=output_root))
    return promoted


def _ensure_stub_package_folder(
    *,
    company: str,
    title: str,
    output_root=None,
):
    """Create ``~/Desktop/Resumes/2026/<Company>/<Role>/`` so Find JD links work."""
    from pathlib import Path

    from job_tracker.pipeline.llm_apply import DEFAULT_OUTPUT_ROOT, _job_folder

    root = Path(output_root) if output_root is not None else DEFAULT_OUTPUT_ROOT
    return _job_folder(root, company=company, title=title)


def promote_unmatched_row(
    conn: sqlite3.Connection,
    row: sqlite3.Row,
    role: ExtractedRole,
    *,
    job_key: str | None = None,
    output_root=None,
) -> str:
    """Attach one parked unmatched message to a lead and resolve it.

    Uses `job_key` when given, else an existing lead matching the role's
    company + title, else a new stub lead scored by the free rule-based
    pass. Returns the job_key the message was resolved to.

    A heuristic role's snippet is already the JD slice of the body; an LLM
    role's excerpt is too short to score, so the whole InMail is used. The
    lead is dated by when the message was parked, not now, so the 21-day
    stale rule sees the real age of the pitch. Soft ``company_TBD`` stubs
    also get an empty package folder so Find JD can link it.
    """
    body = row["body_text"] or ""
    created_new = False
    if job_key is None:
        existing = store.find_matching_job(conn, role.company, role.title)
        job_key = existing.normalized_key if existing else None
    if job_key is None:
        heuristic_slice = (
            role.snippet
            if role.source in ("linkedin_heuristic", "linkedin_soft_theme")
            else ""
        )
        jd_text = (heuristic_slice or _strip_linkedin_footer(body)).strip()
        score = score_jd(jd_text) if jd_text else None
        seen = row["detected_at"] or store.utc_now_iso()
        rationale = list(score.rationale) if score else [
            f"Promoted from unmatched LinkedIn pitch ({role.source})"
        ]
        if role.company == COMPANY_TBD_PLACEHOLDER:
            rationale = [
                "Soft pitch stub: company placeholder company_TBD (unconfirmed; rename when end client is known)",
                *rationale,
            ]
        lead = JobLead(
            company=role.company,
            title=role.title,
            source_message_id=row["message_id"],
            source_label="linkedin_message",
            extraction_confidence=role.confidence,
            jd_resolved=bool(jd_text),
            jd_source="email_body" if jd_text else "",
            jd_text=jd_text,
            match_pct=score.match_pct if score else 0.0,
            matched_skills=list(score.matched_skills) if score else [],
            verdict=score.verdict if score else "review",
            rationale=rationale,
            first_seen=seen,
            last_seen=seen,
        )
        store.upsert_lead(conn, lead)
        job_key = lead.normalized_key
        created_new = True
        if role.company == COMPANY_TBD_PLACEHOLDER:
            try:
                store.append_lead_note(
                    conn,
                    job_key,
                    "company unconfirmed (placeholder company_TBD)",
                    when=seen,
                )
            except ValueError:
                pass

    job_row = conn.execute(
        "SELECT company, title FROM job_leads WHERE normalized_key = ?", (job_key,)
    ).fetchone()
    if job_row is not None and (
        created_new or (job_row["company"] or "") == COMPANY_TBD_PLACEHOLDER
    ):
        _ensure_stub_package_folder(
            company=job_row["company"],
            title=job_row["title"],
            output_root=output_root,
        )

    sig = parse_signature(body)
    store.resolve_unmatched_message(
        conn,
        row["message_id"],
        job_key,
        contact_name=sig.name or extract_linkedin_sender_name(body),
        contact_email=sig.email or "",
        contact_phone=sig.phone or "",
    )
    return job_key
