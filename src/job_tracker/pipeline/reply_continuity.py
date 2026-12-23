"""Resolve the best continuity reply link when a pending-action card lacks one.

LinkedIn InMails/replies often leave `threadUrl` empty and `message_id` blank
in `job_conversations`, while the same ping still exists in recruiting Gmail as
`hit-reply@linkedin.com` / `inmail-hit-reply@linkedin.com` mail. This module
searches that mailbox (read-only) and returns a recruiting-account Gmail deep
link (+ LinkedIn thread URL when present in the body).
"""

from __future__ import annotations

import re
import zlib
from datetime import datetime, timedelta, timezone
from typing import Any, Callable
from urllib.parse import urlencode

from job_tracker.pipeline.models import utc_now_iso
from job_tracker.pipeline.qualifying_reply import extract_linkedin_thread_url
from job_tracker.pipeline.store import _parse_iso

RECRUITING_GMAIL_USER = "shawnbecker.recruiting@gmail.com"
_GMAIL_API_ID_RE = re.compile(r"^[0-9a-f]{10,}$", re.I)
_LI_FROM = "(from:hit-reply@linkedin.com OR from:inmail-hit-reply@linkedin.com)"
_PAREN_RE = re.compile(r"\([^)]*\)")
_WORD_RE = re.compile(r"[A-Za-z][A-Za-z0-9'+-]{2,}")


def recruiting_gmail_message_url(message_id: str | None) -> str:
    """Gmail web URL for a Gmail API message id, pinned to the recruiting account."""
    mid = (message_id or "").strip()
    if not mid or not _GMAIL_API_ID_RE.fullmatch(mid):
        return ""
    continue_url = f"https://mail.google.com/mail/u/0/#all/{mid}"
    return "https://accounts.google.com/AccountChooser?" + urlencode(
        {"Email": RECRUITING_GMAIL_USER, "continue": continue_url}
    )


def _clean_person_name(name: str) -> str:
    return " ".join(_PAREN_RE.sub(" ", name or "").split())


def _company_token(company: str) -> str:
    cleaned = _PAREN_RE.sub(" ", company or "").strip()
    if not cleaned:
        return ""
    for tok in cleaned.replace("/", " ").split():
        if len(tok) >= 3 and tok.lower() not in {"llc", "inc", "ltd", "the", "and"}:
            return tok
    return cleaned.split()[0] if cleaned.split() else ""


_FOOTER_MARKERS = (
    "This email was intended",
    "Learn why we included",
    "Unsubscribe:",
    "You are receiving LinkedIn notification emails",
)


def _subject_keywords(subject: str) -> list[str]:
    skip = {
        "message",
        "replied",
        "remote",
        "opportunity",
        "linkedin",
        "follow",
        "up",
        "the",
        "and",
        "for",
        "with",
        "from",
        "position",
        "needed",
        "hiring",
        "contract",
        "fulltime",
        "full",
        "time",
        "term",
        "long",
        "role",
    }
    # Preserve order, drop duplicates (AI & Data - Data Engineer → Data once).
    out: list[str] = []
    seen: set[str] = set()
    for w in _WORD_RE.findall(subject or ""):
        if w.lower() in skip or len(w) < 4:
            continue
        key = w.lower()
        if key in seen:
            continue
        seen.add(key)
        out.append(w)
        if len(out) >= 6:
            break
    return out


def _strip_linkedin_footer(body: str) -> str:
    text = body or ""
    cut = len(text)
    for marker in _FOOTER_MARKERS:
        idx = text.find(marker)
        if idx > 80:
            cut = min(cut, idx)
    return text[:cut]


def _candidate_email_subject(body: str) -> str:
    for line in (body or "").splitlines()[:8]:
        if line.lower().startswith("subject:"):
            return line.split(":", 1)[1].strip()
    return ""


_PLACEHOLDER_COMPANY_RE = re.compile(r"(?i)^(undisclosed|unknown|tbd|confidential|direct|client|stub|agency)\b")


def body_names_company(body: str, company: str) -> bool:
    """True when a search hit names the lead's full company name (outside
    LinkedIn's footer; one word isn't enough — "Cox" matched a recruiter
    named Ashleigh Cox). Required for hits from company + title searches, where a role
    title alone matched other companies' InMails ("Sr Lead Software Engineer"
    at Cox → a CVS Health thread); hits found by the recruiter's name or
    email don't need it. Placeholder companies ("Undisclosed", "Direct
    client …") can't be checked and pass."""
    name = _PAREN_RE.sub(" ", company or "")
    name = re.sub(r"(?i)[,.]|\b(inc|llc|ltd|corp|corporation|co|company)\b", " ", name)
    words = name.split()
    if not words or _PLACEHOLDER_COMPANY_RE.match(company.strip()):
        return True
    phrase = r"\W+".join(re.escape(w) for w in words)
    return bool(re.search(rf"(?i)\b{phrase}\b", _strip_linkedin_footer(body or "")))


def body_matches_lead_subject(body: str, subject: str, *, min_hits: int = 1) -> bool:
    """True when distinctive lead subject tokens appear in the *email Subject*.

    Falls back to footer-stripped body only when no ``Subject:`` line is present.
    LinkedIn notification footers include Shawn's headline (often \"Data
    Engineer\"), so matching against the full body falsely accepts unrelated
    InMails for the same staffing firm.
    """
    keys = _subject_keywords(subject)
    if not keys:
        return True
    email_subj = _candidate_email_subject(body)
    haystack = (email_subj or _strip_linkedin_footer(body)).lower()
    hits = sum(1 for w in keys if w.lower() in haystack)
    need = 2 if len(keys) >= 2 else min_hits
    return hits >= need


def build_continuity_gmail_queries(
    *,
    recruiter_name: str = "",
    company: str = "",
    subject: str = "",
    recruiter_email: str = "",
    newer_than_days: int = 60,
) -> list[str]:
    """Ordered Gmail search queries — most specific first.

    Corporate recruiter email beats company-only LinkedIn searches so a second
    Artech pitch cannot inherit Vibhor's GRC thread via ``Artech`` alone.
    """
    nt = f"newer_than:{max(1, int(newer_than_days))}d"
    queries: list[str] = []
    seen: set[str] = set()

    def add(q: str) -> None:
        q = " ".join(q.split())
        if q and q not in seen:
            seen.add(q)
            queries.append(q)

    person = _clean_person_name(recruiter_name)
    email = (recruiter_email or "").strip()
    co = _company_token(company)
    subj_words = _subject_keywords(subject)

    if person:
        add(f'{_LI_FROM} "{person}" {nt}')
        parts = person.split()
        if len(parts) >= 2:
            add(f'{_LI_FROM} "{parts[0]} {parts[-1]}" {nt}')

    if email and "@" in email and "linkedin.com" not in email.lower():
        add(f"from:{email} {nt}")
        add(f"to:{email} {nt}")

    if subj_words and person:
        add(f'{_LI_FROM} "{person}" {" ".join(subj_words[:2])} {nt}')
    if subj_words and co:
        add(f"{_LI_FROM} {co} {' '.join(subj_words[:2])} {nt}")
    if person and co:
        add(f'{_LI_FROM} "{person}" {co} {nt}')

    # Company-only LinkedIn is last-resort — high collision risk across roles.
    if co and subj_words:
        add(f"{_LI_FROM} {co} {' '.join(subj_words[:3])} {nt}")
    elif co and person:
        add(f"{_LI_FROM} {co} {nt}")

    return queries


def resolve_reply_continuity(
    *,
    recruiter_name: str = "",
    company: str = "",
    subject: str = "",
    recruiter_email: str = "",
    preferred_message_id: str = "",
    existing_gmail_url: str = "",
    existing_thread_url: str = "",
    newer_than_days: int = 60,
    search_gmail: Callable[[str, int], list[str]] | None = None,
    fetch_body: Callable[[str], str] | None = None,
) -> dict[str, str]:
    """Return ``{gmailUrl, threadUrl, messageId, source}`` — empty strings when unresolved."""
    out = {
        "gmailUrl": (existing_gmail_url or "").strip(),
        "threadUrl": (existing_thread_url or "").strip(),
        "messageId": "",
        "source": "",
    }
    if out["gmailUrl"] and out["threadUrl"]:
        return out

    pref = (preferred_message_id or "").strip()
    if not out["gmailUrl"] and _GMAIL_API_ID_RE.fullmatch(pref):
        out["gmailUrl"] = recruiting_gmail_message_url(pref)
        out["messageId"] = pref
        out["source"] = "preferred_message_id"
        if out["threadUrl"]:
            return out

    need_search = (not out["gmailUrl"]) or (not out["threadUrl"])
    if not need_search:
        return out

    if search_gmail is None or fetch_body is None:
        live = _live_gmail_helpers()
        if live is None:
            return out
        search_gmail, fetch_body = live

    queries = build_continuity_gmail_queries(
        recruiter_name=recruiter_name,
        company=company,
        subject=subject,
        recruiter_email=recruiter_email,
        newer_than_days=newer_than_days,
    )
    person = _clean_person_name(recruiter_name)
    identity_terms = [t for t in (person, (recruiter_email or "").strip()) if t]
    if person and len(person.split()) >= 2:
        identity_terms.append(f"{person.split()[0]} {person.split()[-1]}")
    tried: set[str] = set()
    for q in queries:
        by_identity = any(t and t in q for t in identity_terms)
        try:
            ids = search_gmail(q, 5)
        except Exception:
            continue
        for mid in ids:
            if mid in tried:
                continue
            tried.add(mid)
            body = ""
            try:
                body = fetch_body(mid) or ""
            except Exception:
                body = ""
            if subject and not body_matches_lead_subject(body, subject):
                continue
            if not by_identity and not body_names_company(body, company):
                continue
            thread = extract_linkedin_thread_url(body) or out["threadUrl"]
            gmail_url = out["gmailUrl"] or recruiting_gmail_message_url(mid)
            if not gmail_url and not thread:
                continue
            return {
                "gmailUrl": gmail_url,
                "threadUrl": thread,
                "messageId": mid,
                "source": f"gmail_search:{q[:80]}",
            }

    return out


def backfill_inbound_gmail_message_id(conn, job_key: str, gmail_id: str) -> bool:
    """Persist a discovered Gmail API id onto the newest inbound with no hex id."""
    if not job_key or not _GMAIL_API_ID_RE.fullmatch((gmail_id or "").strip()):
        return False
    rows = list(
        conn.execute(
            """
            SELECT id, message_id FROM job_conversations
            WHERE job_key = ? AND direction = 'inbound'
            ORDER BY occurred_at DESC
            """,
            (job_key,),
        )
    )
    for row in rows:
        mid = (row["message_id"] or "").strip()
        if not mid:
            conn.execute(
                "UPDATE job_conversations SET message_id = ? WHERE id = ?",
                (gmail_id, row["id"]),
            )
            conn.commit()
            return True
        if mid == gmail_id:
            return False
    return False


def _live_gmail_helpers() -> tuple[Callable[[str, int], list[str]], Callable[[str], str]] | None:
    try:
        from job_tracker.email import gmail_reader

        creds = gmail_reader.default_credentials_path(None)
        token = gmail_reader.default_token_path(None)
        if not creds.is_file() or not token.is_file():
            return None
        service = gmail_reader.get_gmail_service(creds, token, account=None)

        def search(query: str, limit: int) -> list[str]:
            return gmail_reader.list_message_ids(service, query=query, limit=limit)

        def body(message_id: str) -> str:
            raw = gmail_reader.execute_gmail(
                service.users()
                .messages()
                .get(
                    userId="me",
                    id=message_id,
                    format="metadata",
                    metadataHeaders=["Subject", "From"],
                )
            )
            headers = {
                (h.get("name") or "").lower(): (h.get("value") or "")
                for h in (raw.get("payload") or {}).get("headers") or []
            }
            subject = headers.get("subject") or ""
            snippet = raw.get("snippet") or ""
            # Always prefix Subject so lead-matching can ignore LinkedIn footers
            # that repeat Shawn's headline skills (e.g. "Data Engineer").
            if "linkedin.com/messaging/thread" in snippet.lower():
                return f"Subject: {subject}\n{snippet}"
            msg = gmail_reader.fetch_message(service, message_id)
            return f"Subject: {subject}\n{msg.combined_text or snippet}"

        return search, body
    except Exception:
        return None


# How long an answer that found no LinkedIn thread link is trusted before
# Gmail is asked again. A new inbound message on the lead ends it sooner.
UNRESOLVED_RETRY_HOURS = 24
# Each card waits up to this much longer, by a fixed amount worked out from its
# key. Answers stored by one rebuild then come due a few at a time, not all in
# the same rebuild a day later.
UNRESOLVED_RETRY_SPREAD_HOURS = 6


def _retry_after(cache_key: str) -> timedelta:
    """How long an answer with a link missing is trusted for this card."""
    spread = zlib.crc32(cache_key.encode()) % (UNRESOLVED_RETRY_SPREAD_HOURS * 3600)
    return timedelta(hours=UNRESOLVED_RETRY_HOURS, seconds=spread)


def _stored_resolution(conn, cache_key: str, job_key: str) -> dict[str, str] | None:
    """The answer a previous rebuild got from Gmail for this card, or None when
    there is none or it is due for another look.

    Every rebuild of the Pending Actions page used to search Gmail again for
    each card with no reply link: about 275 calls and 32 of the rebuild's 45
    seconds, every 3 minutes (measured 2026-12-22). An answer that found both
    links is kept for good. One that did not is kept for
    ``_retry_after`` (24 to 30 hours, fixed per card), or until the lead gets a newer inbound message
    (the one thing that can change the answer). Any database problem means
    "no stored answer", so the search still runs.
    """
    if conn is None:
        return None
    try:
        row = conn.execute(
            "SELECT gmail_url, thread_url, message_id, resolved_at "
            "FROM reply_link_cache WHERE cache_key = ?",
            (cache_key,),
        ).fetchone()
        if row is None:
            return None
        gmail_url, thread_url, message_id, resolved_at = row
        if not (gmail_url and thread_url):
            then = _parse_iso(resolved_at)
            if then is None or datetime.now(timezone.utc) - then > _retry_after(cache_key):
                return None
            if job_key:
                newest = conn.execute(
                    "SELECT MAX(occurred_at) FROM job_conversations "
                    "WHERE job_key = ? AND direction = 'inbound'",
                    (job_key,),
                ).fetchone()[0]
                newest_at = _parse_iso(newest)
                if newest_at and newest_at > then:
                    return None
    except Exception:
        return None
    return {"gmailUrl": gmail_url, "threadUrl": thread_url, "messageId": message_id}


def _store_resolution(conn, cache_key: str, resolved: dict[str, str]) -> None:
    """Remember what Gmail answered (found or not) for ``_stored_resolution``."""
    if conn is None:
        return
    try:
        conn.execute(
            "INSERT OR REPLACE INTO reply_link_cache "
            "(cache_key, gmail_url, thread_url, message_id, resolved_at) "
            "VALUES (?, ?, ?, ?, ?)",
            (
                cache_key,
                resolved.get("gmailUrl") or "",
                resolved.get("threadUrl") or "",
                resolved.get("messageId") or "",
                utc_now_iso(),
            ),
        )
        conn.commit()
    except Exception:
        pass


def enrich_item_reply_links(
    item: dict[str, Any],
    *,
    conn=None,
    search_gmail: Callable[[str, int], list[str]] | None = None,
    fetch_body: Callable[[str], str] | None = None,
    cache: dict[str, dict[str, str]] | None = None,
) -> dict[str, Any]:
    """Fill missing ``gmailUrl`` / ``threadUrl`` on a workflow card in place."""
    if item.get("gmailUrl") and item.get("threadUrl"):
        return item

    cache_key = "|".join(
        [
            (item.get("normalizedKey") or "").strip().lower(),
            (item.get("recruiterName") or "").strip().lower(),
            (item.get("company") or "").strip().lower(),
            (item.get("subject") or item.get("title") or "").strip().lower()[:80],
        ]
    )
    job_key = (item.get("normalizedKey") or "").strip()
    if cache is not None and cache_key in cache:
        resolved = cache[cache_key]
    else:
        resolved = _stored_resolution(conn, cache_key, job_key)
        if resolved is None:
            resolved = resolve_reply_continuity(
                recruiter_name=item.get("recruiterName") or "",
                company=item.get("company") or "",
                subject=item.get("subject") or item.get("title") or "",
                recruiter_email=item.get("recruiterEmail") or "",
                preferred_message_id=item.get("messageId") or "",
                existing_gmail_url=item.get("gmailUrl") or "",
                existing_thread_url=item.get("threadUrl") or "",
                search_gmail=search_gmail,
                fetch_body=fetch_body,
            )
            _store_resolution(conn, cache_key, resolved)
        if cache is not None:
            cache[cache_key] = resolved

    if resolved.get("gmailUrl") and not item.get("gmailUrl"):
        item["gmailUrl"] = resolved["gmailUrl"]
    if resolved.get("threadUrl") and not item.get("threadUrl"):
        item["threadUrl"] = resolved["threadUrl"]
    if resolved.get("messageId") and not (item.get("messageId") or "").strip():
        item["messageId"] = resolved["messageId"]

    gmail_id = (resolved.get("messageId") or "").strip()
    if conn is not None and job_key and gmail_id:
        try:
            backfill_inbound_gmail_message_id(conn, job_key, gmail_id)
        except Exception:
            pass

    return item
