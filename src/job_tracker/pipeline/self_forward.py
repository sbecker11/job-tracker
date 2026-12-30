"""Read the posting out of a job alert Shawn forwarded to himself (REQUIREMENTS ING-1c).

A forward from one of his own addresses is his pick: he read the alert and
chose the posting its subject names. So this never fans a digest out into
every listing and never routes it to link-only / multi-JD review. It finds
the forwarded block, reads the original sender and subject, and picks the one
listing the subject names (or, when the subject names none, the alert's
first listing, which is its headline).

Company and title come from the listing's own lines in the forwarded body,
never from the subject's wording: "Data Engineer — Salt Lake City" names a
city after the dash, not a company.

The poster is the innermost sender who isn't Shawn. A forward can nest
("Fwd: Fwd:", Shawn forwarding mail he first got at another of his
addresses) or carry a thread ("On … wrote:"); every layer from one of his
own addresses (config/framework.yaml) is peeled away.

Anything that can't be read raises `SelfForwardError` with the reason, so
the caller reports it instead of guessing.
"""

from __future__ import annotations

import base64
import binascii
import json
import re
import sqlite3
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from email.utils import format_datetime, parsedate_to_datetime
from urllib.parse import parse_qs, urlparse
from zoneinfo import ZoneInfo

from job_tracker.email.models import EmailMessage, ExtractedRole
from job_tracker.pipeline.models import JobContact
from job_tracker.pipeline.qualifying_reply import extract_role_heuristic
from job_tracker.pipeline.store import (
    _FORWARD_SUBJECT_RE,
    bare_address,
    is_own_address,
    is_person_email,
    name_from_email,
    same_role,
)

SOURCE = "self_forward"

_MARKER = re.compile(
    r"(?i)^(?:begin forwarded message:|-{2,}\s*forwarded message\s*-{2,}|-{2,}\s*original message\s*-{2,})$"
)
_QUOTE = re.compile(r"^(?:[ \t]*>)+ ?")
_HEADER = re.compile(r"^(from|subject|date|sent|to|cc|reply-to):\s*(.*)$", re.I)
# Outlook quotes a reply as a bare "From: / Sent: / To: / Subject:" block.
_BARE_HEADER_NEXT = re.compile(r"^(sent|date|to|subject):", re.I)
_WROTE_START = re.compile(r"^On\s")
_WROTE_END = re.compile(r"\bwrote:\s*$", re.I)
# Mailbox providers anyone can sign up at: a shared domain says nothing
# about which company a sender works for.
_SHARED_MAIL_DOMAINS = frozenset(
    {
        "gmail.com", "googlemail.com", "yahoo.com", "outlook.com", "hotmail.com", "live.com", "msn.com",
        "aol.com", "icloud.com", "me.com", "mac.com", "proton.me", "protonmail.com", "gmx.com",
    }
)
_EMAIL = re.compile(r"[\w.+'-]+@[\w-]+(?:\.[\w-]+)+")
_URL_IN_LINE = re.compile(r"<(https?://[^>\s]+)>")
_BARE_URL = re.compile(r"https?://[^\s<>\"')]+")
_ROLE_WORD = re.compile(
    r"\b(?:engineer|developer|architect|manager|analyst|designer|scientist|lead|intern|"
    r"specialist|administrator|trainer|consultant|director|programmer|sre|devops)\b",
    re.I,
)
# Calls to action that carry a posting link but no title of their own: the
# title and company sit on the lines just above them (beBee's "Best match").
_CTA = re.compile(r"^(?:view (?:role|job|details)|apply(?: now)?|see job|1-click apply)$", re.I)
_FLAG_LINE = re.compile(r"^(?:★.*|best match|new|top match|easily apply|just posted|\d+ days? ago|be seen first)$", re.I)
_FIELD_SPLIT = re.compile(r"\s+[•·]\s+")
# A recruiter's own email can end a sentence that names a role with a link
# that isn't a posting (2026-12-18, ALKU: "…Software Developer… book a time
# with me directly using the link here! <calendly>" then "Best Regards,").
# None of these may become a listing.
_NOT_A_POSTING_HOST = re.compile(
    r"(?:^|\.)(?:calendly\.com|cal\.com|savvycal\.com|meetings\.hubspot\.com|zoom\.us|"
    r"teams\.microsoft\.com|meet\.google\.com|outlook\.office\.com|doodle\.com)$",
    re.I,
)
# Mail-system links at the foot of a recruiter's email (2026-12-18, ALKU: the
# Bullhorn unsubscribe link became the apply link). Never a posting.
_NOT_A_POSTING_PATH = re.compile(
    r"unsubscribe|opt[-_]?out|email[-_]?preferences|manage[-_]?(?:preferences|subscriptions)"
    r"|/rest-services/email/",
    re.I,
)


def _not_a_posting(url: str) -> bool:
    """A booking/meeting link or a mail-system link: never a listing."""
    parts = urlparse(url)
    return bool(
        _NOT_A_POSTING_HOST.search(parts.netloc)
        or _NOT_A_POSTING_PATH.search(f"{parts.path}?{parts.query}")
    )


_SIGN_OFF = re.compile(
    r"^(?:(?:best|kind|warm|warmest|many)\s+)?(?:regards|thanks|thank you|sincerely|cheers|best)\b[\s,.!]*$",
    re.I,
)
_MAX_TITLE_WORDS = 14  # longer than any real job title: it's a sentence
_SUBJECT_TAIL = re.compile(r"[.!]?\s+\d+\s+more\b.*$", re.I)


class SelfForwardError(ValueError):
    """The forward can't be read as one posting; the message says why."""


@dataclass
class _Layer:
    sender: str
    address: str
    subject: str
    lines: list[str] = field(default_factory=list)
    date: str = ""


@dataclass
class ForwardedBlock:
    """The poster's part of a forward: the innermost sender who isn't Shawn,
    the subject they wrote under, and the lines of every layer they sent
    (innermost first)."""

    sender: str
    subject: str
    lines: list[str] = field(default_factory=list)
    address: str = ""
    messages: int = 1
    # The Date: (or Sent:) line of the poster's newest message, as written.
    date: str = ""


@dataclass
class _Listing:
    title: str
    company: str
    location: str
    url: str
    index: int
    lines: list[str] = field(default_factory=list)


def _address_in(text: str) -> str:
    m = _EMAIL.search(text or "")
    return m.group(0).lower() if m else ""


def _read_headers(lines: list[str], start: int) -> tuple[dict[str, str], int]:
    headers: dict[str, str] = {}
    i = start
    while i < len(lines):
        s = lines[i].strip()
        m = _HEADER.match(s)
        if m:
            headers.setdefault(m.group(1).lower(), m.group(2).strip())
        elif s or headers:
            break
        i += 1
    return headers, i


def _wrote_line(lines: list[str], i: int) -> tuple[str, int] | None:
    """An "On <date>, <sender> wrote:" attribution starting at line `i` (mail
    clients wrap it over up to three lines): the joined text and the next
    line's index."""
    if not _WROTE_START.match(lines[i].strip()):
        return None
    joined = ""
    for j in range(i, min(len(lines), i + 3)):
        joined = f"{joined} {lines[j].strip()}".strip()
        if _WROTE_END.search(joined):
            return joined, j + 1
    return None


def _layers(message: EmailMessage) -> list[_Layer]:
    """The outer message, then each forwarded or quoted message inside it,
    outermost first (so deeper is older)."""
    raw = [_QUOTE.sub("", ln).rstrip() for ln in message.body_plain.splitlines()]
    layers = [_Layer(message.from_address, bare_address(message.from_address), message.subject or "")]
    i = 0
    while i < len(raw):
        s = raw[i].strip()
        marker = bool(_MARKER.match(s))
        bare_header = (
            not marker
            and s.lower().startswith("from:")
            and any(_BARE_HEADER_NEXT.match(raw[k].strip()) for k in range(i + 1, min(len(raw), i + 4)))
        )
        if marker or bare_header:
            headers, i = _read_headers(raw, i + 1 if marker else i)
            sender = headers.get("from", "")
            layers.append(
                _Layer(
                    sender,
                    _address_in(sender),
                    headers.get("subject", ""),
                    date=headers.get("date") or headers.get("sent") or "",
                )
            )
            continue
        wrote = _wrote_line(raw, i)
        if wrote is not None:
            sender, i = wrote
            layers.append(_Layer(sender, _address_in(sender), ""))
            continue
        layers[-1].lines.append(raw[i])
        i += 1
    return layers


def forwarded_block(message: EmailMessage) -> ForwardedBlock:
    """The poster's sender, subject and unquoted body lines.

    Read from the plain-text part only: converting the HTML part drops the
    `<address>` and `<link>` text this depends on."""
    if not message.body_plain.strip():
        raise SelfForwardError("forward has no plain-text body")
    inner = _layers(message)[1:]
    if not inner:
        raise SelfForwardError("no forwarded-message block in the body")
    posters = [layer for layer in inner if layer.address and not is_own_address(layer.address)]
    if not posters:
        unnamed = next((layer.sender for layer in inner if layer.sender and not layer.address), "")
        if unnamed:
            raise SelfForwardError(f"forwarded From: line has no address ({unnamed!r})")
        if not any(layer.sender for layer in inner):
            raise SelfForwardError("forwarded block has no From: line")
        raise SelfForwardError("every forwarded From: is one of Shawn's own addresses; no poster to read")
    poster = posters[-1]
    theirs = [layer for layer in reversed(inner) if layer.address == poster.address]
    subject = next((layer.subject for layer in theirs if layer.subject), "") or next(
        (layer.subject for layer in reversed(inner) if layer.subject), ""
    )
    if not subject:
        subject = _FORWARD_SUBJECT_RE.sub("", message.subject or "").strip()
    while _FORWARD_SUBJECT_RE.match(subject):
        subject = _FORWARD_SUBJECT_RE.sub("", subject).strip()
    lines = [ln for layer in theirs for ln in layer.lines]
    return ForwardedBlock(
        sender=poster.sender,
        subject=subject,
        lines=lines,
        address=poster.address,
        messages=len(theirs),
        date=next((layer.date for layer in reversed(theirs) if layer.date), ""),
    )


# A forwarded header's date is written in the forwarding mail client's own
# style and in Shawn's local time, often with a zone abbreviation.
_LOCAL_TZ = ZoneInfo("America/Denver")
_ZONE_OFFSET_HOURS = {
    "UTC": 0, "GMT": 0, "EST": -5, "EDT": -4, "CST": -6, "CDT": -5,
    "MST": -7, "MDT": -6, "PST": -8, "PDT": -7,
}  # fmt: skip
_HEADER_DATE = re.compile(r"\b\d{1,2} [A-Za-z]{3} \d{4} \d{1,2}:\d{2}")
_WEEKDAY_PREFIX = re.compile(r"(?i)^(?:mon|tue|wed|thu|fri|sat|sun)[a-z]*,?\s+")
_TRAILING_ZONE = re.compile(r"\s+([A-Z]{3,4})$")
_DATE_FORMATS = (
    "%B %d, %Y %I:%M:%S %p",
    "%B %d, %Y %I:%M %p",
    "%b %d, %Y %I:%M:%S %p",
    "%b %d, %Y %I:%M %p",
    "%B %d, %Y %H:%M:%S",
    "%B %d, %Y %H:%M",
    "%b %d, %Y %H:%M",
)


def forwarded_date(text: str) -> datetime | None:
    """When the forwarded message was sent, read from its Date: or Sent:
    line ("November 6, 2026 at 5:39:12 PM MST", "Fri, Nov 6, 2026 at 5:39 PM",
    "Friday, November 6, 2026 5:39 PM", or a mail header date). A time with
    no zone is Shawn's local time. None when it can't be read."""
    text = " ".join((text or "").replace("\u202f", " ").replace("\xa0", " ").split())
    if not text:
        return None
    if _HEADER_DATE.search(text):  # the lenient header parser misreads the other styles
        try:
            parsed = parsedate_to_datetime(text)
            return parsed if parsed.tzinfo else parsed.replace(tzinfo=_LOCAL_TZ)
        except (TypeError, ValueError):
            return None
    text = _WEEKDAY_PREFIX.sub("", text).replace(" at ", " ")
    tz: timezone | ZoneInfo = _LOCAL_TZ
    zone = _TRAILING_ZONE.search(text)
    if zone and zone.group(1) not in {"AM", "PM"}:
        if zone.group(1) in _ZONE_OFFSET_HOURS:
            tz = timezone(timedelta(hours=_ZONE_OFFSET_HOURS[zone.group(1)]))
        text = text[: zone.start()]
    for fmt in _DATE_FORMATS:
        try:
            return datetime.strptime(text, fmt).replace(tzinfo=tz)
        except ValueError:
            continue
    return None


def posting_url(url: str) -> str:
    """A durable posting link for a job-board tracking link, when one can be read.

    beBee wraps the posting URL in a base64 JSON token; Indeed's click link
    carries the job key, which `viewjob` opens. Others are returned as is."""
    parsed = urlparse(url)
    host = parsed.netloc.lower()
    if host.endswith("bebee.com") and "/api/t/c/" in parsed.path:
        token = parsed.path.rsplit("/", 1)[-1]
        try:
            payload = json.loads(base64.urlsafe_b64decode(token + "=" * (-len(token) % 4)))
        except (binascii.Error, ValueError):
            return url
        inner = payload.get("url") if isinstance(payload, dict) else None
        if isinstance(inner, str) and inner.startswith("http"):
            return inner.split("?", 1)[0]
        return url
    if host.endswith("indeed.com"):
        jk = parse_qs(parsed.query).get("jk")
        if jk:
            return f"https://www.indeed.com/viewjob?jk={jk[0]}"
    return url


def _next_text(lines: list[str], start: int, limit: int = 4) -> list[tuple[int, str]]:
    out = []
    for j in range(start, min(len(lines), start + limit + 3)):
        s = lines[j].strip()
        if s:
            out.append((j, s))
        if len(out) >= limit:
            break
    return out


def _listings(lines: list[str]) -> list[_Listing]:
    found: list[_Listing] = []
    for i, line in enumerate(lines):
        m = _URL_IN_LINE.search(line)
        if m is None:
            continue
        label = line[: m.start()].strip()
        url = m.group(1)
        if _not_a_posting(url):
            continue
        if label and _ROLE_WORD.search(label) and not _CTA.match(label):
            if len(label.split()) > _MAX_TITLE_WORDS:
                continue
            # "Title <url>" then "Company" or "Company • Location • …".
            after = [s for _, s in _next_text(lines, i + 1) if not _URL_IN_LINE.search(s)]
            if not after:
                continue
            parts = _FIELD_SPLIT.split(after[0])
            company = parts[0].strip()
            location = parts[1].strip() if len(parts) > 1 else (after[1] if len(after) > 1 else "")
            if _ROLE_WORD.search(company) and len(parts) == 1:
                continue
            if _SIGN_OFF.match(company):
                continue
            found.append(_Listing(label, company, location, url, len(found), [label, *after[:4]]))
        elif label and _CTA.match(label):
            # "Company / Title / Location / View role <url>".
            before = []
            for j in range(i - 1, max(-1, i - 8), -1):
                s = lines[j].strip()
                if not s:
                    continue
                if _URL_IN_LINE.search(s) or _FLAG_LINE.match(s):
                    break
                before.append(s)
                if len(before) == 3:
                    break
            before.reverse()
            if len(before) == 3 and _ROLE_WORD.search(before[1]):
                company, title, location = before
            elif len(before) >= 2 and _ROLE_WORD.search(before[-1]):
                company, title, location = before[-2], before[-1], ""
            else:
                continue
            found.append(_Listing(title, company, location, url, len(found), before))
    return found


def _fold(text: str) -> str:
    return re.sub(r"\s+", " ", re.sub(r"[—–-]", "-", text)).strip().casefold()


def _best_listing(block: ForwardedBlock, listings: list[_Listing]) -> tuple[_Listing, bool]:
    """The listing the alert's subject names (title, then company), else its
    first listing; and whether the subject named it."""
    subject = _fold(_SUBJECT_TAIL.sub("", block.subject))

    def rank(listing: _Listing) -> tuple[int, int, int]:
        title_named = int(bool(listing.title) and _fold(listing.title) in subject)
        company_named = int(bool(listing.company) and _fold(listing.company) in subject)
        return (title_named + company_named, title_named, -listing.index)

    best = max(listings, key=rank)
    return best, rank(best)[0] > 0


_PAY = re.compile(r"\$\s?\d[\d,.]*(?:\s?[kK])?(?:\s*[-–—]\s*\$\s?\d[\d,.]*(?:\s?[kK])?)?(?:\s*/\s*\w+|\s+(?:a|an|per)\s+\w+)?")


def picked_listing_text(message: EmailMessage) -> str | None:
    """The picked job's own lines from a forwarded alert (ING-1e): title,
    company, location, pay and link, with the alert's sender and subject.

    What a forward's conversation stores and its history shows, instead of
    the whole digest. None when the forward carries no alert listing (a
    recruiter's own email keeps its full text)."""
    try:
        block = forwarded_block(message)
    except SelfForwardError:
        return None
    listings = _listings(block.lines)
    if not listings:
        return None
    best, _ = _best_listing(block, listings)
    pay = next((m.group(0).strip() for ln in best.lines for m in [_PAY.search(ln)] if m), "")
    fields = [
        ("Title", best.title),
        ("Company", best.company),
        ("Location", best.location),
        ("Pay", pay),
        ("Link", posting_url(best.url)),
    ]
    head = f"Forwarded by Shawn from {block.sender}" + (f" — {block.subject}" if block.subject else "")
    return "\n".join([head, *(f"{name}: {value}" for name, value in fields if value)])


def pick_posting(message: EmailMessage) -> ExtractedRole:
    """The one posting Shawn picked by forwarding this alert."""
    block = forwarded_block(message)
    listings = _listings(block.lines)
    if not listings:
        # A recruiter's own email rather than a job alert: their
        # "Position:" line or subject names the role.
        role = extract_role_heuristic("\n".join(block.lines), subject=block.subject) or _recruiter_email_role(block)
        if role is None:
            raise SelfForwardError(f"no job listing found in the forward from {block.sender}")
        text = "\n".join(block.lines)
        # First link that could be a posting: never a booking, meeting or
        # unsubscribe link.
        url = next(
            (
                u
                for u in [*(m.group(1) for m in _URL_IN_LINE.finditer(text)), *(m.group(0) for m in _BARE_URL.finditer(text))]
                if not _not_a_posting(u)
            ),
            "",
        )
        return ExtractedRole(
            company=role.company,
            title=role.title,
            apply_url=posting_url(url) if url else "",
            source=SOURCE,
            confidence=0.6,
            snippet="\n".join(
                [f"Forwarded by Shawn from {block.sender}", f"Subject: {block.subject}", *block.lines[:12]]
            ),
        )
    best, named = _best_listing(block, listings)
    snippet_lines = [f"Forwarded by Shawn from {block.sender}", f"Subject: {block.subject}", *best.lines]
    return ExtractedRole(
        company=best.company,
        title=best.title,
        apply_url=posting_url(best.url),
        source=SOURCE,
        confidence=0.9 if named else 0.7,
        snippet="\n".join(snippet_lines),
    )


_ROLE_IN_SENTENCE = re.compile(
    r"\b(?:for|hiring|seeking|needs?)\s+(?:an?\s+)?((?:[A-Z][\w/+.#-]*\s+){0,4}"
    r"(?:Engineer|Developer|Architect|Analyst|Designer|Scientist|Programmer|Administrator|Consultant|Lead|Manager))\b"
)


def _recruiter_email_role(block: ForwardedBlock) -> ExtractedRole | None:
    """Last resort for a recruiter's own email that has no Position: line or
    company signature (2026-12-18, ALKU): the role her sentence names ("looking
    for a Software Developer"), else the subject; the company from her corporate
    address (alku.com -> ALKU). Returns None unless the email names a role."""
    domain = _domain(block.address)
    if not domain or domain in _SHARED_MAIL_DOMAINS:
        return None
    m = _ROLE_IN_SENTENCE.search(" ".join(block.lines))
    if m is None:
        return None
    title = m.group(1).strip()
    root = domain.split(".")[0]
    company = root.upper() if len(root) <= 6 else root.title()
    return ExtractedRole(
        company=company,
        title=title,
        apply_url="",
        source=SOURCE,
        confidence=0.4,
        snippet="\n".join([f"Forwarded by Shawn from {block.sender}", f"Subject: {block.subject}", *block.lines[:12]]),
    )


def forward_contact(job_key: str, message: EmailMessage) -> JobContact | None:
    """The poster as the lead's contact, when the poster is a person writing
    about the role themselves. A job alert's sender is never stored, even one
    signed by a person ("Phil @ ZipRecruiter"), or every later alert from it
    would match this one lead."""
    try:
        block = forwarded_block(message)
    except SelfForwardError:
        return None
    if not is_person_email(block.address) or _listings(block.lines):
        return None
    name = block.sender.split("<", 1)[0].strip().strip('"').strip() if "<" in block.sender else ""
    if not name or _EMAIL.search(name) or _WROTE_START.match(name):
        name = name_from_email(block.address)
    return JobContact(job_key=job_key, name=name, email=block.address, role="recruiter", source_message_id=message.id)


def _domain(address: str) -> str:
    return address.rsplit("@", 1)[-1] if "@" in address else ""


def repeat_lead(conn: sqlite3.Connection, message: EmailMessage) -> tuple[str, str] | None:
    """The open lead this forward repeats, as (job_key, reason), or None.

    A repeat is the same poster writing about the same role: the poster's
    address is a contact on the lead, or their company domain is, or an
    earlier forward of theirs is on it — and the role this forward names
    matches the lead's company and title. The same poster on a different
    role is a new lead. Deleted leads are never matched."""
    try:
        block = forwarded_block(message)
        role = pick_posting(message)
    except SelfForwardError:
        return None
    sender, domain = block.address, _domain(block.address)
    company_domain = domain if is_person_email(sender) and domain not in _SHARED_MAIL_DOMAINS else ""
    rows = conn.execute(
        """
        SELECT l.normalized_key, l.company, l.title,
               CASE WHEN lower(c.email) = :sender THEN 'contact' ELSE 'domain' END AS why
          FROM job_leads l
          JOIN job_contacts c ON c.job_key = l.normalized_key
         WHERE lower(c.email) = :sender
            OR (:domain != '' AND lower(c.email) LIKE '%@' || :domain)
        UNION
        SELECT l.normalized_key, l.company, l.title, 'conversation' AS why FROM job_leads l
          JOIN job_conversations v ON v.job_key = l.normalized_key
         WHERE v.message_id = :message_id OR instr(lower(coalesce(v.body_text, '')), :sender) > 0
        """,
        {"sender": sender, "domain": company_domain, "message_id": message.id},
    ).fetchall()
    for row in rows:
        status = conn.execute(
            "SELECT status, deleted_at FROM job_leads WHERE normalized_key = ?", (row["normalized_key"],)
        ).fetchone()
        if status["deleted_at"] or status["status"] == "deleted":
            continue
        if same_role(role.company, role.title, row["company"], row["title"]):
            via = {
                "contact": "is a contact on it",
                "domain": f"shares the @{domain} domain with a contact on it",
                "conversation": "sent mail already on it",
            }[row["why"]]
            return row["normalized_key"], f"{sender} {via}; same role ({row['title']} @ {row['company']})"
    return None


# --- One lead's own job inside an automated job-alert digest (MAT-9, ING-1e) ---

_ANY_URL = re.compile(r"<?(https?://[^\s<>]+)>?")
_PCT_TAIL = re.compile(r"\s*\d{1,3}\s?%\s*$")
_CTA_WORDS = re.compile(r"\b(?:view role(?: and apply)?|apply now|see job)\b.*$", re.I)


def _alnum(text: str) -> str:
    return re.sub(r"[^0-9a-z]+", "", (text or "").casefold())


def _is_posting_link(url: str) -> bool:
    """A link that opens one job (beBee /us/jobs/<slug>, Indeed viewjob,
    LinkedIn /jobs/view/), not a search, home or company page."""
    path = urlparse(url).path.lower()
    if "/jobs/view/" in path or path.endswith("/viewjob"):
        return True
    m = re.search(r"/jobs?/([^/?#]+)", path)
    return bool(m and len(m.group(1)) > 10)


def is_alert_body(summary: str, body: str) -> bool:
    """Stored mail that is an automated job alert listing jobs: digest wording
    (`store.JOB_ALERT_DIGEST_RE`) in the subject or the body's start, or
    beBee's tracking links (beBee sends nothing else)."""
    from job_tracker.pipeline.store import JOB_ALERT_DIGEST_RE

    head = f"{summary or ''}\n{(body or '')[:800]}"
    return bool(JOB_ALERT_DIGEST_RE.search(head)) or "bebee.com/api/t/c/" in (body or "")


def alert_listing(body: str, *, company: str, title: str) -> dict | None:
    """The lead's own job in a job-alert digest body: its title, company,
    location, pay and durable posting link, plus how many jobs the alert
    listed. None when no listing names both the lead's company and title.

    Works on the stored plain text, where links sit inline (`<url>Company ·
    Place`, `View role <url>`) and beBee prefixes each card with the
    company's initial ("PStaff Software Engineer55%")."""
    want_title, want_company = _alnum(title), _alnum(company)
    if not want_title or not want_company:
        return None
    rows: list[tuple[str, list[str]]] = []
    for raw in (body or "").splitlines():
        urls = [posting_url(u) for u in _ANY_URL.findall(raw)]
        text = _ANY_URL.sub(" ", raw)
        text = _CTA_WORDS.sub("", text)
        text = re.sub(r"\s+", " ", text).strip()
        rows.append((text, urls))
    postings = {u for _, urls in rows for u in urls if _is_posting_link(u)}

    for i, (text, _) in enumerate(rows):
        if not text or want_title not in _alnum(text):
            continue
        shown = _PCT_TAIL.sub("", text)
        if len(shown.split()) > _MAX_TITLE_WORDS:
            continue
        folded = _alnum(shown)
        if folded != want_title and folded[1:] == want_title and shown[:1].isupper():
            shown = shown[1:]  # beBee's company-initial avatar
        found_company = location = ""
        window = [j for j in range(max(0, i - 3), min(len(rows), i + 4)) if j != i and rows[j][0]]
        for j in sorted(window, key=lambda j: (j < i, abs(j - i))):
            line = rows[j][0]
            parts = _FIELD_SPLIT.split(line)
            if _alnum(parts[0]).startswith(want_company) or want_company in _alnum(parts[0]):
                found_company = parts[0].strip()
                if len(parts) > 1:
                    location = parts[1].strip()
                elif j < i:
                    nxt = next((rows[k][0] for k in range(i + 1, min(len(rows), i + 3)) if rows[k][0]), "")
                    location = nxt if nxt and not _ROLE_WORD.search(nxt) and "%" not in nxt else ""
                break
        if not found_company:
            continue
        # The posting link follows the title, before the next job's title
        # (a "Best match" card puts it several lines down, after "View role").
        link = ""
        for j in range(i, min(len(rows), i + 12)):
            if j > i + 1 and _ROLE_WORD.search(rows[j][0]):
                break
            link = next((u for u in rows[j][1] if _is_posting_link(u)), "")
            if link:
                break
        span = " ".join(rows[j][0] for j in range(max(0, i - 3), min(len(rows), i + 4)))
        pay = next((m.group(0).strip() for m in [_PAY.search(span)] if m), "")
        location = re.sub(r"\s+(?:Mon|Tue|Wed|Thu|Fri|Sat|Sun), \w{3} \d{1,2}$", "", location).strip()
        return {
            "title": shown.strip(" ,"),
            "company": found_company,
            "location": location,
            "pay": pay,
            "link": link,
            "listed": len(postings),
        }
    return None


def alert_listing_text(body: str, *, company: str, title: str) -> str | None:
    """`alert_listing` as the lines a history or a lead's JD shows: Title,
    Company, Location, Pay and Link, then how many jobs the alert listed."""
    found = alert_listing(body, company=company, title=title)
    if found is None:
        return None
    fields = [
        ("Title", found["title"]),
        ("Company", found["company"]),
        ("Location", found["location"]),
        ("Pay", found["pay"]),
        ("Link", found["link"]),
    ]
    lines = [f"{name}: {value}" for name, value in fields if value]
    if found["listed"] > 1:
        lines.append(f"(One of {found['listed']} jobs in this alert; only this lead's job is shown.)")
    return "\n".join(lines)
