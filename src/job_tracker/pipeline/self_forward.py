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

Anything that can't be read raises `SelfForwardError` with the reason, so
the caller reports it instead of guessing.
"""

from __future__ import annotations

import base64
import binascii
import json
import re
from dataclasses import dataclass, field
from urllib.parse import parse_qs, urlparse

from job_tracker.email.models import EmailMessage, ExtractedRole
from job_tracker.pipeline.store import _FORWARD_SUBJECT_RE, is_own_address

SOURCE = "self_forward"

_MARKER = re.compile(
    r"(?im)^[>\s]*(?:begin forwarded message:|-{2,}\s*forwarded message\s*-{2,}|-{2,}\s*original message\s*-{2,})"
)
_QUOTE = re.compile(r"^(?:[ \t]*>)+ ?")
_HEADER = re.compile(r"^(from|subject|date|sent|to|cc|reply-to):\s*(.*)$", re.I)
_EMAIL = re.compile(r"[\w.+'-]+@[\w-]+(?:\.[\w-]+)+")
_URL_IN_LINE = re.compile(r"<(https?://[^>\s]+)>")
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
_SUBJECT_TAIL = re.compile(r"[.!]?\s+\d+\s+more\b.*$", re.I)


class SelfForwardError(ValueError):
    """The forward can't be read as one posting; the message says why."""


@dataclass
class ForwardedBlock:
    sender: str
    subject: str
    lines: list[str] = field(default_factory=list)


@dataclass
class _Listing:
    title: str
    company: str
    location: str
    url: str
    index: int
    lines: list[str] = field(default_factory=list)


def forwarded_block(message: EmailMessage) -> ForwardedBlock:
    """The forwarded message's sender, subject and unquoted body lines.

    Read from the plain-text part only: converting the HTML part drops the
    `<address>` and `<link>` text this depends on."""
    text = message.body_plain
    if not text.strip():
        raise SelfForwardError("forward has no plain-text body")
    marker = _MARKER.search(text)
    if marker is None:
        raise SelfForwardError("no forwarded-message block in the body")
    lines = [_QUOTE.sub("", ln).rstrip() for ln in text[marker.end():].splitlines()]

    headers: dict[str, str] = {}
    body_start = len(lines)
    for i, line in enumerate(lines):
        m = _HEADER.match(line.strip())
        if m:
            headers.setdefault(m.group(1).lower(), m.group(2).strip())
            continue
        if not line.strip() and not headers:
            continue
        body_start = i
        break
    if "from" not in headers:
        raise SelfForwardError("forwarded block has no From: line")
    sender_match = _EMAIL.search(headers["from"])
    if sender_match is None:
        raise SelfForwardError(f"forwarded From: line has no address ({headers['from']!r})")
    if is_own_address(sender_match.group(0)):
        raise SelfForwardError("forwarded From: is one of Shawn's own addresses, not the poster")
    subject = headers.get("subject") or _FORWARD_SUBJECT_RE.sub("", message.subject or "").strip()
    return ForwardedBlock(sender=headers["from"], subject=subject, lines=lines[body_start:])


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
        if label and _ROLE_WORD.search(label) and not _CTA.match(label):
            # "Title <url>" then "Company" or "Company • Location • …".
            after = [s for _, s in _next_text(lines, i + 1) if not _URL_IN_LINE.search(s)]
            if not after:
                continue
            parts = _FIELD_SPLIT.split(after[0])
            company = parts[0].strip()
            location = parts[1].strip() if len(parts) > 1 else (after[1] if len(after) > 1 else "")
            if _ROLE_WORD.search(company) and len(parts) == 1:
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


def pick_posting(message: EmailMessage) -> ExtractedRole:
    """The one posting Shawn picked by forwarding this alert."""
    block = forwarded_block(message)
    listings = _listings(block.lines)
    if not listings:
        raise SelfForwardError(f"no job listing found in the forward from {block.sender}")
    subject = _fold(_SUBJECT_TAIL.sub("", block.subject))

    def rank(listing: _Listing) -> tuple[int, int, int]:
        title_named = int(bool(listing.title) and _fold(listing.title) in subject)
        company_named = int(bool(listing.company) and _fold(listing.company) in subject)
        return (title_named + company_named, title_named, -listing.index)

    best = max(listings, key=rank)
    snippet_lines = [f"Forwarded by Shawn from {block.sender}", f"Subject: {block.subject}", *best.lines]
    return ExtractedRole(
        company=best.company,
        title=best.title,
        apply_url=posting_url(best.url),
        source=SOURCE,
        confidence=0.9 if rank(best)[0] else 0.7,
        snippet="\n".join(snippet_lines),
    )
