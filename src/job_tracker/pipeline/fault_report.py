"""Daily report of hourly runs that were cut short (REQUIREMENTS ALERT-2).

In December 2026 a Gmail rate limit cut short four hourly runs in five for
three weeks, and nobody saw it: each run logged one quiet line and exited 0.
This reads one day's `run-*.log` files from recruiting-automation, counts
what went wrong, and emails the result to Shawn's reminder address once a
day. It only reads logs; it changes nothing.
"""

from __future__ import annotations

import json
import re
import smtplib
from collections import Counter
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

from job_tracker.email.imap_reader import ImapAccount
from job_tracker.pipeline import fast_lane

SEND_FROM_HOUR = 8  # local; the report on yesterday goes out at or after this
# "Gmail quota exhausted during classify after 89 message(s); …" and
# "Gmail transient error (TimeoutError: …) during classify …"
_DEFERRAL_RE = re.compile(r"^Gmail (quota exhausted|transient error)(?: \([^)]*\))? during ([a-z_]+(?: [a-z]+)?)")
_FAILED_RE = re.compile(r"\] FAILED: (.+?) \(exit (\d+)\)")
_HALT_RE = re.compile(r"\] HALT\b")
_COMPLETE = "=== Cycle complete ==="
_START = "=== Cycle start ==="
_TRAILING_WORDS = (" after", " list", " labels")


@dataclass
class DayReport:
    day: date
    runs: int = 0
    complete: int = 0
    cut_short: int = 0  # runs with at least one Gmail deferral
    deferrals: Counter = field(default_factory=Counter)  # (kind, step) -> lines
    first_to_fail: Counter = field(default_factory=Counter)  # step -> runs
    failed_steps: Counter = field(default_factory=Counter)
    halts: int = 0

    @property
    def unfinished(self) -> int:
        return self.runs - self.complete

    @property
    def clean(self) -> bool:
        return not (self.cut_short or self.failed_steps or self.halts or self.unfinished)


def _step(raw: str) -> str:
    for word in _TRAILING_WORDS:
        if raw.endswith(word):
            return raw[: -len(word)]
    return raw


def day_report(logs_dir: Path, day: date) -> DayReport:
    report = DayReport(day)
    paths = sorted(logs_dir.glob(f"run-{day:%Y%m%d}-*.log")) if logs_dir.is_dir() else []
    for path in paths:
        text = path.read_text(encoding="utf-8", errors="replace")
        if _START not in text:
            continue  # a no-op tick (halted or outside the window), not a run
        report.runs += 1
        report.complete += _COMPLETE in text
        first = None
        for line in text.splitlines():
            match = _DEFERRAL_RE.match(line)
            if match:
                kind = "rate limit" if match.group(1) == "quota exhausted" else "connection"
                step = _step(match.group(2))
                report.deferrals[(kind, step)] += 1
                first = first or step
            failed = _FAILED_RE.search(line)
            if failed:
                report.failed_steps[failed.group(1)] += 1
            report.halts += bool(_HALT_RE.search(line))
        if first:
            report.cut_short += 1
            report.first_to_fail[first] += 1
    return report


def subject(report: DayReport) -> str:
    if report.runs == 0:
        return f"Pipeline {report.day:%b %d}: no hourly runs"
    if report.clean:
        return f"Pipeline {report.day:%b %d}: {report.runs} runs, no faults"
    parts = []
    if report.cut_short:
        parts.append(f"{report.cut_short} of {report.runs} runs cut short by Gmail")
    if report.failed_steps:
        parts.append(f"{sum(report.failed_steps.values())} failed step(s)")
    if report.halts:
        parts.append("HALT")
    if report.unfinished:
        parts.append(f"{report.unfinished} unfinished")
    return f"Pipeline {report.day:%b %d}: " + ", ".join(parts)


def body(report: DayReport) -> str:
    lines = [f"Hourly runs on {report.day:%A %Y-%m-%d}: {report.runs} ({report.complete} completed)."]
    if report.runs == 0:
        lines.append("Nothing ran. If that was not intended, check the schedule (status.sh).")
    elif report.clean:
        lines.append("No Gmail deferrals, no failed steps, no HALT.")
    if report.cut_short:
        lines.append(f"\nCut short by Gmail: {report.cut_short} run(s). First step to fail:")
        lines += [f"  {step}: {n} run(s)" for step, n in report.first_to_fail.most_common()]
        lines.append("All deferral lines, by cause and step:")
        lines += [f"  {kind}, {step}: {n}" for (kind, step), n in report.deferrals.most_common()]
    if report.failed_steps:
        lines.append("\nFailed steps:")
        lines += [f"  {step}: {n}" for step, n in report.failed_steps.most_common()]
    if report.halts:
        lines.append(f"\nHALT was written {report.halts} time(s).")
    if report.unfinished:
        lines.append(f"\n{report.unfinished} run(s) have no completion line (killed, or the machine slept).")
    return "\n".join(lines)


def run(
    logs_dir: Path,
    state_path: Path,
    *,
    now: datetime | None = None,
    to: str | None = None,
    account: ImapAccount | None = None,
    send=fast_lane.send_alert,
) -> list[str]:
    """Email yesterday's report once, at or after 08:00 Mountain. Returns log lines."""
    local = (now or datetime.now(timezone.utc)).astimezone(fast_lane.LOCAL_TZ)
    if local.hour < SEND_FROM_HOUR:
        return []
    yesterday = local.date() - timedelta(days=1)
    state = fast_lane.load_state(state_path)
    if state.get("reported") == yesterday.isoformat():
        return []
    to = fast_lane.reminder_address() if to is None else to
    if not to:
        return ["fault report: REMINDER_EMAIL is not set, nothing sent"]
    report = day_report(logs_dir, yesterday)
    alert = fast_lane.Alert("fault-report", yesterday.isoformat(), subject(report), body(report))
    try:
        send(alert, to=to, account=account or ImapAccount.from_env("SPEXTURE"))
    except (OSError, smtplib.SMTPException) as exc:
        return [f"fault report: could not send: {type(exc).__name__}"]
    state_path.parent.mkdir(parents=True, exist_ok=True)
    state_path.write_text(json.dumps({"reported": yesterday.isoformat()}) + "\n", encoding="utf-8")
    return [f"fault report: sent for {yesterday.isoformat()} ({alert.subject})"]
