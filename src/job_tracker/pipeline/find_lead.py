"""Find lead — the Pending Actions "Find lead" box (2026-12-28).

Searches every lead in `job_leads`, whatever its status, by company, title,
lead key, and recruiter name, email or phone. Each match comes back with a
short, dated summary of what has happened on it (stage changes, closes,
messages each way), so Shawn can tell which lead he means before opening it.

    find_leads(conn, "adobe forward")

Every word of the query must appear in one of those fields (case ignored).
"""

from __future__ import annotations

import sqlite3
from typing import Any

MAX_RESULTS = 25
MIN_QUERY_LEN = 2

# Stage timestamp column → what the summary says. Closing stages are worded
# as closes so the summary reads as a history, not as status codes.
_STAGE_EVENTS: tuple[tuple[str, str], ...] = (
    ("pursued_at", "Marked pursue"),
    ("package_generated_at", "Résumé package generated"),
    ("applied_at", "Applied"),
    ("following_up_at", "Followed up"),
    ("interviewing_at", "Interviewing"),
    ("offered_at", "Offer"),
    ("accepted_at", "Offer accepted"),
    ("started_at", "Started"),
    ("skipped_at", "Closed (skipped)"),
    ("rejected_at", "Rejected by them"),
    ("unavailable_at", "Closed (unavailable)"),
    ("deleted_at", "Deleted"),
    ("hired_at", "Closed (hired elsewhere)"),
    ("reopened_at", "Reopened"),
)


def _words(query: str) -> list[str]:
    return [w for w in (query or "").lower().split() if w]


def _day(value: str | None) -> str:
    return (value or "")[:10]


def _columns(conn: sqlite3.Connection) -> set[str]:
    return {row[1] for row in conn.execute("PRAGMA table_info(job_leads)")}


def _summary(lead: dict[str, Any], convs: list[dict[str, str]]) -> list[str]:
    """Dated lines, oldest first, then the latest message each way."""
    events: list[tuple[str, str]] = []
    if lead.get("first_seen"):
        events.append((lead["first_seen"], "Found"))
    for column, label in _STAGE_EVENTS:
        when = lead.get(column)
        if not when:
            continue
        if column == "skipped_at" and lead.get("duplicate_of_key"):
            label = "Closed as a duplicate"
        elif column == "skipped_at" and lead.get("decline_reason"):
            label = f"Declined ({lead['decline_reason'].replace('_', ' ')})"
        events.append((when, label))
    events.sort(key=lambda e: e[0])
    lines = [f"{_day(when)} {label}" for when, label in events]

    outbound = [c for c in convs if c["direction"] == "outbound"]
    inbound = [c for c in convs if c["direction"] == "inbound"]
    if convs:
        noun = "message" if len(convs) == 1 else "messages"
        lines.append(f"{len(convs)} {noun}: {len(inbound)} from them, {len(outbound)} from you")
    if outbound:
        last = outbound[-1]
        lines.append(f"Your last message: {_day(last['occurred_at'])} ({last['channel'] or 'email'})")
    if inbound:
        last = inbound[-1]
        lines.append(f"Their last message: {_day(last['occurred_at'])} ({last['channel'] or 'email'})")
    if lead.get("awaiting_response_since"):
        lines.append(f"Waiting on them since {_day(lead['awaiting_response_since'])}")
    return lines


def find_leads(conn: sqlite3.Connection, query: str, *, limit: int = MAX_RESULTS) -> dict[str, Any]:
    """Leads matching every word of `query`, most recently active first."""
    q = (query or "").strip()
    if len(q) < MIN_QUERY_LEN:
        return {"query": q, "leads": [], "error": f"Type at least {MIN_QUERY_LEN} characters."}
    words = _words(q)
    cols = _columns(conn)
    wanted = ["normalized_key", "company", "title", "status", "first_seen"]
    wanted += [c for c, _ in _STAGE_EVENTS]
    wanted += ["duplicate_of_key", "decline_reason", "awaiting_response_since"]
    select = ", ".join(c if c in cols else f"NULL AS {c}" for c in wanted)

    contacts: dict[str, list[tuple[str, str, str]]] = {}
    for row in conn.execute(
        "SELECT job_key, COALESCE(name,''), COALESCE(email,''), COALESCE(phone,'') FROM job_contacts"
        " WHERE deleted_at IS NULL"
    ):
        contacts.setdefault(row[0], []).append((row[1], row[2], row[3]))

    matches: list[dict[str, Any]] = []
    for row in conn.execute(f"SELECT {select} FROM job_leads"):
        lead = dict(zip(wanted, row))
        key = lead["normalized_key"] or ""
        haystack = " ".join(
            [lead["company"] or "", lead["title"] or "", key, *(" ".join(c) for c in contacts.get(key, []))]
        ).lower()
        if all(w in haystack for w in words):
            matches.append(lead)

    def last_activity(lead: dict[str, Any]) -> str:
        stamps = [lead.get(c) or "" for c, _ in _STAGE_EVENTS]
        # last_seen only moves when a job alert mentions the lead again, so it
        # is not Shawn's activity; stage changes are.
        return max([lead.get("first_seen") or "", *stamps])

    matches.sort(key=last_activity, reverse=True)
    total = len(matches)
    out: list[dict[str, Any]] = []
    for lead in matches[:limit]:
        key = lead["normalized_key"]
        convs = [
            {"direction": r[0], "channel": r[1], "occurred_at": r[2]}
            for r in conn.execute(
                "SELECT direction, channel, occurred_at FROM job_conversations"
                " WHERE job_key = ? AND direction IN ('inbound','outbound') ORDER BY occurred_at",
                (key,),
            )
        ]
        names = [name.strip() for name, _email, _phone in contacts.get(key, [])]
        out.append(
            {
                "normalized_key": key,
                "company": lead["company"] or "",
                "title": lead["title"] or "",
                "status": lead["status"] or "",
                "recruiter": next((n for n in names if n), ""),
                "summary": _summary(lead, convs),
            }
        )
    return {"query": q, "leads": out, "total": total, "error": ""}
