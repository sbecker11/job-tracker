"""How long recruiters wait for Shawn's reply.

The baseline measure for the multi-agent plan (recruiting-automation
`docs/MULTI_AGENT_ARCHITECTURE_PLAN.md` §1). Read-only.

A *wait* starts at a personal recruiter message (LIFE-8,
`pending_workflow.personal_recruiter_messages` is the one owner of
"personal") and ends at the first message Shawn sent after it. Several
recruiter messages in a row with no reply between them are one wait, counted
from the oldest. A wait with no reply yet is *open*.
"""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass
from datetime import datetime, timezone
from statistics import median

from job_tracker.pipeline.pending_workflow import _sort_time, personal_recruiter_messages
from job_tracker.pipeline.store import list_job_conversations

# Shares reported in the summary: replies sent within this many hours.
WITHIN_HOURS = (1, 4, 24, 72)


@dataclass(frozen=True)
class Wait:
    job_key: str
    started_at: datetime
    replied_at: datetime | None
    channel: str

    def hours(self, now: datetime) -> float:
        end = self.replied_at or now
        return (end - self.started_at).total_seconds() / 3600


def lead_waits(conn: sqlite3.Connection, job_key: str) -> list[Wait]:
    """This lead's waits, oldest first."""
    convs = list(list_job_conversations(conn, job_key))
    personal = sorted(
        ((_sort_time(c["occurred_at"]), c) for c in personal_recruiter_messages(conn, job_key, convs)),
        key=lambda pair: pair[0],
    )
    sent = sorted(_sort_time(c["occurred_at"]) for c in convs if (c["direction"] or "") == "outbound")
    waits: list[Wait] = []
    covered_until: datetime | None = None
    for at, conv in personal:
        if covered_until is not None and at <= covered_until:
            continue  # the reply that ended the last wait also answers this one
        reply = next((s for s in sent if s > at), None)
        waits.append(Wait(job_key, at, reply, (conv["channel"] or "").strip().lower() or "other"))
        if reply is None:
            break  # still open; later messages belong to the same wait
        covered_until = reply
    return waits


def all_waits(conn: sqlite3.Connection, *, since: datetime | None = None) -> list[Wait]:
    """Every wait on a non-deleted lead that started at or after `since`."""
    keys = [
        r[0]
        for r in conn.execute(
            "SELECT normalized_key FROM job_leads WHERE deleted_at IS NULL AND normalized_key IN "
            "(SELECT job_key FROM job_conversations WHERE direction = 'inbound')"
        )
    ]
    waits = [w for key in keys for w in lead_waits(conn, key)]
    if since is not None:
        waits = [w for w in waits if w.started_at >= since]
    return sorted(waits, key=lambda w: w.started_at)


def _percentile(sorted_values: list[float], fraction: float) -> float:
    index = min(len(sorted_values) - 1, int(round(fraction * (len(sorted_values) - 1))))
    return sorted_values[index]


def summarize(waits: list[Wait], *, now: datetime | None = None) -> dict:
    """Counts and reply times in hours. `now` ages the open waits."""
    now = now or datetime.now(timezone.utc)
    answered = sorted(w.hours(now) for w in waits if w.replied_at is not None)
    open_hours = sorted((w.hours(now) for w in waits if w.replied_at is None), reverse=True)
    summary: dict = {
        "waits": len(waits),
        "answered": len(answered),
        "open": len(open_hours),
        "medianHours": None,
        "p75Hours": None,
        "within": {},
        "overHours": {},
        "oldestOpenHours": round(open_hours[0], 1) if open_hours else None,
        "byChannel": {},
    }
    if answered:
        summary["medianHours"] = round(median(answered), 1)
        summary["p75Hours"] = round(_percentile(answered, 0.75), 1)
        for limit in WITHIN_HOURS:
            summary["within"][str(limit)] = round(100 * sum(h <= limit for h in answered) / len(answered), 1)
        summary["overHours"][str(WITHIN_HOURS[-1])] = round(
            100 * sum(h > WITHIN_HOURS[-1] for h in answered) / len(answered), 1
        )
    for channel in sorted({w.channel for w in waits}):
        hours = sorted(w.hours(now) for w in waits if w.channel == channel and w.replied_at is not None)
        summary["byChannel"][channel] = {
            "answered": len(hours),
            "open": sum(1 for w in waits if w.channel == channel and w.replied_at is None),
            "medianHours": round(median(hours), 1) if hours else None,
        }
    return summary


def format_summary(summary: dict, *, since: datetime | None = None) -> str:
    """The summary as plain text for a terminal."""
    scope = f" since {since.date().isoformat()}" if since else ""
    lines = [
        f"Recruiter messages needing a reply{scope}: {summary['waits']} "
        f"({summary['answered']} answered, {summary['open']} still open)"
    ]
    if summary["answered"]:
        lines.append(f"  median time to reply: {summary['medianHours']} h   (75th percentile {summary['p75Hours']} h)")
        lines.append(
            "  replied within "
            + ", ".join(f"{limit} h: {share}%" for limit, share in summary["within"].items())
            + "".join(f"; over {limit} h: {share}%" for limit, share in summary["overHours"].items())
        )
    if summary["open"]:
        lines.append(f"  oldest open wait: {summary['oldestOpenHours']} h")
    for channel, row in summary["byChannel"].items():
        med = f"{row['medianHours']} h" if row["medianHours"] is not None else "n/a"
        lines.append(f"  {channel}: {row['answered']} answered (median {med}), {row['open']} open")
    return "\n".join(lines)
