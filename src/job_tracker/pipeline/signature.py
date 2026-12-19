"""Best-effort extraction of a recruiter's real contact details (name,
email, phone) from the free-text signature block at the end of a LinkedIn
InMail message.

Background (2026-07-17): these details often sit right in the message
body, but nothing previously parsed them out into a JobContact -- every
InMail's `From:` header is a generic relay address
(`inmail-hit-reply@linkedin.com`), and `GENERIC_RELAY_ADDRESSES` correctly
refuses to store that as *the* contact, which meant the pipeline had no
automatic contact signal for LinkedIn traffic at all, even when a real
name/email/phone was sitting in the text.

Two independent signal sources, used together:
  1. LinkedIn's own template always renders a short "sender block" right
     after the subject-repeated preview text:
         <Name>
           Reply
           https://www.linkedin.com/messaging/thread/...
     `<Name>` is LinkedIn's own display name for the sender -- reliable,
     but sometimes truncated ("Manish K." instead of "Manish Khemnani") if
     the sender's own LinkedIn display name is itself abbreviated.
  2. A free-text signature block the recruiter typed themselves, which may
     include a fuller name plus an "Email:"/"Cell:"/"Desk:" line -- present
     in only a minority of messages (entirely at the recruiter's
     discretion), but a strictly better signal than #1 when present.

Deliberately does NOT attempt to recover a LinkedIn profile URL: the only
link in these messages is a private "reply to this thread" URL, not the
sender's public profile -- there's nothing to parse there.

Pure regex, no LLM call -- safe to run on every message for free.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

_SENDER_BLOCK_RE = re.compile(
    r"\n\s*([A-Z][\w.'-]+(?: [A-Z][\w.'-]+){0,3})\n\s*Reply\n\s*(https://www\.linkedin\.com/messaging/thread/\S+)"
)
_EMAIL_LINE_RE = re.compile(r"(?:Email|E-mail)\s*[:\-]?\s*([\w.+\-]+@[\w\-]+\.[\w.\-]+)", re.I)
_PHONE_LINE_RE = re.compile(r"(?:Cell|Desk|Phone|Mobile|Direct|Tel)\s*[:\-]?\s*(\+?[\d][\d\s().\-]{6,17}\d)", re.I)
_FULL_NAME_LINE_RE = re.compile(r"^[A-Z][\w.'-]+(?: [A-Z][\w.'-]+){1,3}$")
# Plain-email signatures (2026-12-16): many mass-mail recruiter tools (Ceipal
# and similar) send a sign-off with no "Email:"/"Phone:" labels at all --
#   Thanks and Regards / Anika Kapoor / Technical Recruiter / anika@x.com
# so the labeled-line anchors above find nothing and the draft greets no one.
# A bare address on its own line anchors the name the same way, and a
# sign-off line ("Thanks and Regards", "Best,") marks where the name starts.
# The bare address is used ONLY to find the name, never returned as the
# contact's email: typed signatures carry typos (that one dropped an "s"
# from the sender's real domain), and the From header is the reliable one.
_BARE_EMAIL_LINE_RE = re.compile(r"^[ \t]*(?:mailto:)?([\w.+\-]+@[\w\-]+\.[\w.\-]+)[ \t]*$", re.M)
_SIGNOFF_LINE_RE = re.compile(
    r"^[ \t]*(?:thanks(?:[ \t]+(?:and|&)[ \t]+regards)?|thank[ \t]+you|many[ \t]+thanks|"
    r"(?:best|warm|kind|warmest)(?:[ \t]+regards)?|regards|sincerely|cheers)[ \t]*[,.!]?[ \t]*$",
    re.I | re.M,
)

# A plain "Firstname Lastname"-shaped line can just as easily be a job
# title or a company name ("Talent Acquisition Lead", "WaferWire Cloud
# Technologies") -- this blocklist keeps _nearby_full_name from mistaking
# either for the recruiter's actual name.
_TITLE_OR_COMPANY_WORDS = frozenset(
    {
        "lead", "specialist", "manager", "director", "recruiter", "recruiting",
        "acquisition", "talent", "engineer", "consultant", "president", "officer",
        "coordinator", "associate", "analyst", "executive", "staffing", "solutions",
        "technologies", "group", "global", "cloud", "inc", "llc", "corp",
        "corporation", "company", "partners", "regards", "sincerely", "thanks",
    }
)

# Both can legitimately appear in an archived message without being the
# recruiter's own address: the platform in footer boilerplate, Shawn's own
# address in the `To:` header baked into the combined text.
_EXCLUDED_EMAIL_DOMAINS = ("linkedin.com",)
_EXCLUDED_EMAILS = frozenset({"shawn.becker@spexture.com"})


@dataclass
class SignatureInfo:
    name: str = ""
    email: str = ""
    phone: str = ""

    def __bool__(self) -> bool:
        return bool(self.name or self.email or self.phone)


def _normalize(text: str) -> str:
    return text.replace("\r\n", "\n").replace("\r", "\n")


# Extra non-name words seen on sign-off-shaped lines in real mail (2026-12-16
# backfill dry run): "The Pattern Hiring Team", "OUR COMMITMENT TO APPLICANTS",
# "Western Governors University", "WAYSTAR PERKS", "Technology Hub Inc.".
_NOT_A_PERSON_WORDS = _TITLE_OR_COMPANY_WORDS | frozenset(
    {
        "team", "hiring", "the", "our", "commitment", "applicants", "university",
        "health", "perks", "hub", "workflow", "automation", "connecting", "best",
        "warm", "kind", "jobs", "careers", "support", "hr", "people", "systems",
        "consulting", "services", "technology", "software", "data",
    }
)
_NOREPLY_RE = re.compile(r"no-?reply|do-?not-?reply|jobalerts|notifications?@|alerts?@|messages-noreply", re.I)
# Shawn's own addresses show up in quoted headers and his own sign-offs.
_SHAWN_ADDRESSES = frozenset(
    {
        "shawn.becker@spexture.com", "sbecker@alum.mit.edu", "scbboston@gmail.com",
        "sbecker11@icloud.com", "shawnbecker.recruiting@gmail.com", "scbboston.sms@gmail.com",
        "shawn.becker@yahoo.com",
    }
)


def _is_person_name(line: str) -> bool:
    candidate = line.strip().split("|")[0].strip()
    if not _FULL_NAME_LINE_RE.match(candidate) or candidate.endswith("."):
        return False
    return not ({w.lower().strip(".,") for w in candidate.split()} & _NOT_A_PERSON_WORDS)


def _nearby_person_name(text: str, anchor_pos: int) -> str:
    """Like _nearby_full_name, with the stricter not-a-person word list."""
    for line in text[:anchor_pos].splitlines()[-8:]:
        if _is_person_name(line):
            return line.strip().split("|")[0].strip()
    return ""


def is_personal_sender(email: str) -> bool:
    """False for no-reply/alert relays and Shawn's own addresses."""
    e = (email or "").strip().lower()
    return bool(re.fullmatch(r"[\w.+\-]+@[\w\-]+(\.[\w\-]+)*\.[a-z]{2,}", e)) and e not in _SHAWN_ADDRESSES and not _NOREPLY_RE.search(e)


def name_matches_address(name: str, email: str) -> bool:
    """The name's first or last word appears in the address's local part
    ("Anika Kapoor"/anika@, "Scott McLeod"/smcleod@)."""
    local = re.sub(r"[^a-z]", "", (email or "").split("@")[0].lower())
    words = [re.sub(r"[^a-z]", "", w.lower()) for w in (name or "").split()]
    words = [w for w in words if len(w) >= 3]
    return bool(local and words) and (words[0] in local or words[-1] in local)


def _name_after_signoff(text: str) -> str:
    """The first person-shaped line within 3 non-blank lines after the LAST
    sign-off line ("Thanks and Regards" -> "Anika Kapoor")."""
    matches = list(_SIGNOFF_LINE_RE.finditer(text))
    if not matches:
        return ""
    after = [ln for ln in text[matches[-1].end():].splitlines() if ln.strip()][:3]
    for line in after:
        if _is_person_name(line):
            return line.strip().split("|")[0].strip()
    return ""


def _name_matching_sender(text: str, sender_email: str) -> str:
    """A signature line whose first word is the sender address's leading name
    ("anika@..." or "anika.kapoor@..." -> "Anika Kapoor")."""
    local = (sender_email or "").split("@")[0].lower()
    first = re.split(r"[._\-+\d]", local)[0]
    if len(first) < 3:
        return ""
    for line in reversed(text.splitlines()):
        candidate = line.strip().split("|")[0].strip()
        if _is_person_name(candidate) and candidate.split()[0].lower() == first:
            return candidate
    return ""


def _nearby_full_name(text: str, anchor_pos: int) -> str:
    """A recruiter's own typed signature ("Manish Khemnani | Centraprise
    Global") is usually fuller than LinkedIn's sender-block display name --
    look a few lines above an email/phone match for a plain 'Firstname
    Lastname' line, optionally followed by '| Company'. Signature blocks
    consistently put the name ABOVE the title/company/contact lines, so
    scan the window top-to-bottom (not nearest-first) and take the first
    hit that doesn't look like a title or company."""
    prefix = text[:anchor_pos]
    window = prefix.splitlines()[-8:]
    for line in window:
        candidate = line.strip().split("|")[0].strip()
        if not _FULL_NAME_LINE_RE.match(candidate):
            continue
        words = {w.lower() for w in candidate.split()}
        if words & _TITLE_OR_COMPANY_WORDS:
            continue
        return candidate
    return ""


def parse_signature(text: str, *, sender_email: str = "", plain_signoff: bool = False) -> SignatureInfo:
    """Returns an empty (falsy) SignatureInfo if nothing usable was found --
    callers should treat that the same as "no signature," not an error."""
    if not text:
        return SignatureInfo()
    normalized = _normalize(text)

    name = ""
    sender_match = _SENDER_BLOCK_RE.search(normalized)
    if sender_match:
        name = sender_match.group(1).strip()

    email = ""
    for match in _EMAIL_LINE_RE.finditer(normalized):
        candidate = match.group(1).strip().lower()
        if candidate in _EXCLUDED_EMAILS or any(candidate.endswith(f"@{d}") for d in _EXCLUDED_EMAIL_DOMAINS):
            continue
        email = match.group(1).strip()
        name = _nearby_full_name(normalized, match.start()) or name
        break  # first non-excluded hit is the recruiter's own sign-off

    phone = ""
    phone_match = _PHONE_LINE_RE.search(normalized)
    if phone_match:
        phone = phone_match.group(1).strip()
        if not email:
            name = _nearby_full_name(normalized, phone_match.start()) or name

    # Opt-in (plain_signoff=True, or a sender_email given): the contact card
    # and the reply greeting want this name, but pitch_match's same-pitch
    # linking must not -- a recruiter's name there would merge her pitch for
    # a DIFFERENT role into her earlier lead (test_the_poster_on_a_different_
    # role_is_a_new_lead).
    if not name and (plain_signoff or sender_email):
        # Unlabeled plain-email sign-off: a bare address line anchors the
        # name (last one wins -- the sign-off sits at the end), then the line
        # after a "Regards"-style sign-off, then the sender's own address.
        for match in reversed(list(_BARE_EMAIL_LINE_RE.finditer(normalized))):
            candidate = match.group(1).strip().lower()
            if candidate in _EXCLUDED_EMAILS or not is_personal_sender(candidate) or any(
                candidate.endswith(f"@{d}") for d in _EXCLUDED_EMAIL_DOMAINS
            ):
                continue
            name = _nearby_person_name(normalized, match.start())
            break
    if not name and (plain_signoff or sender_email):
        name = _name_after_signoff(normalized)
    if not name and sender_email and is_personal_sender(sender_email):
        name = _name_matching_sender(normalized, sender_email)

    return SignatureInfo(name=name, email=email, phone=phone)
