#!/usr/bin/env python3
"""Fast lead-comms cycle: scan mailboxes, refresh pending-actions, alert on new inbound.

Designed to run every few minutes via LaunchAgent (see recruiting-automation
``install_comms_fast.sh``). Deliberately skips package generation and heavy
LLM extraction fallbacks — the hourly ``run_cycle.sh`` still owns those.

Alerts (macOS notification + optional browser open) fire when this tick newly
archives an **inbound** lead conversation or parks an unmatched inbound
message that needs human follow-up.

When those alerts fire, Pending Actions has already been regenerated in
``run_steps`` (``render_pending_actions.py --no-rescore``), and ``open_ui``
reloads Shawn's existing Chrome tab so the new cards — boosted to tier 0
"New message — just in" for ``new_message_priority_hours`` — appear at the
top of Sort = Task priority without a manual refresh.
"""

from __future__ import annotations

import argparse
import json
import os
import sqlite3
import subprocess
import sys
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parents[1]
_SRC = _REPO_ROOT / "src"
if str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))

from job_tracker.pipeline import db_lock, fast_lane, fault_report  # noqa: E402

REPO_ROOT = Path(__file__).resolve().parents[1]
DEFAULT_DB = REPO_ROOT / "var" / "leads.db"
DEFAULT_STATE = REPO_ROOT / "var" / "comms_fast_state.json"
DEFAULT_LOCK = db_lock.DEFAULT_LOCK_PATH
FAST_LANE_STATE = "fast_lane_alerts.json"
FAST_LANE_REVIEWS = "fast_lane_reviews.json"
# One full review, plus the package when the verdict is pursue.
FAST_LANE_REVIEW_TIMEOUT_S = 480
FAULT_REPORT_STATE = "fault_report_state.json"
UI_URL = "http://127.0.0.1:3174/"
WORKSPACE = REPO_ROOT.parent
COMMS_REPO = WORKSPACE / "comms-migration"


@dataclass(frozen=True)
class Snapshot:
    max_conversation_id: int
    conversation_ids: frozenset[int]
    unmatched_ids: frozenset[str]


def _venv_python(repo: Path) -> Path:
    return repo / ".venv" / "bin" / "python"


def _connect(db: Path) -> sqlite3.Connection:
    # timeout=30 so a brief overlap with the hourly run_cycle.sh's
    # heavier writes waits instead of immediately raising "database is
    # locked" (see store.connect's matching fix, 2026-08-18).
    conn = sqlite3.connect(db, timeout=30.0)
    conn.row_factory = sqlite3.Row
    return conn


def take_snapshot(db: Path) -> Snapshot:
    conn = _connect(db)
    try:
        max_id = int(conn.execute("SELECT COALESCE(MAX(id), 0) FROM job_conversations").fetchone()[0])
        conv_ids = frozenset(
            int(r[0]) for r in conn.execute("SELECT id FROM job_conversations WHERE id > ?", (max(0, max_id - 5000),))
        )
        # Full set of recent unmatched ids is enough for a 3-minute tick.
        unmatched = frozenset(
            str(r[0])
            for r in conn.execute(
                "SELECT message_id FROM unmatched_messages ORDER BY rowid DESC LIMIT 200"
            )
        )
        return Snapshot(max_id, conv_ids, unmatched)
    finally:
        conn.close()


def _run(cmd: list[str], *, cwd: Path, timeout: int) -> int:
    print(f"+ {' '.join(cmd)}", flush=True)
    try:
        completed = subprocess.run(cmd, cwd=str(cwd), timeout=timeout, check=False)
        return int(completed.returncode)
    except subprocess.TimeoutExpired:
        print(f"! timed out after {timeout}s: {' '.join(cmd)}", file=sys.stderr, flush=True)
        return 124


def run_steps(*, db: Path, skip_classify: bool, state_dir: Path | None = None) -> list[str]:
    """Run cheap mailbox sweeps. Returns human-readable step error notes."""
    errors: list[str] = []
    jt_py = str(_venv_python(REPO_ROOT))
    comms_py = str(_venv_python(COMMS_REPO))

    def note(rc: int, label: str) -> None:
        if rc != 0:
            errors.append(f"{label} exited {rc}")

    if not skip_classify and COMMS_REPO.is_dir() and Path(comms_py).is_file():
        # Rules + LLM for brand-new senders on the recruiting funnel.
        # Tight newer-than / limit so a 3-minute tick cannot chew the backlog.
        note(
            _run(
                [
                    comms_py,
                    "scripts/run_classifier.py",
                    "--account",
                    "recruiting_funnel",
                    "--newer-than",
                    "1",
                    "--limit",
                    "25",
                    "--no-rule-telemetry",
                ],
                cwd=COMMS_REPO,
                timeout=120,
            ),
            "classify recruiting_funnel",
        )

    note(
        _run(
            [
                jt_py,
                "scripts/scan_communications.py",
                "--db",
                str(db),
                "--include-sent",
                "--newer-than",
                "1",
                "--limit",
                "40",
            ],
            cwd=REPO_ROOT,
            timeout=120,
        ),
        "scan recruiting",
    )

    # Replies Shawn sends straight from the Spexture mailbox (Mail.app,
    # webmail): its Sent folder, over IMAP (REQUIREMENTS LOG-7).
    note(
        _run(
            [
                jt_py,
                "scripts/scan_spexture_sent.py",
                "--db",
                str(db),
                "--newer-than",
                "3",
                "--limit",
                "40",
            ],
            cwd=REPO_ROOT,
            timeout=90,
        ),
        "scan spexture sent",
    )

    note(
        _run(
            [
                jt_py,
                "scripts/triage_recruiter_inbox.py",
                "--db",
                str(db),
                "--newer-than",
                "1",
                "--inbox-batch-message-cap",
                "12",
                "--inbox-batch-wall-budget-secs",
                "45",
                "--no-generate",
                "--offline",
            ],
            cwd=REPO_ROOT,
            timeout=90,
        ),
        "triage recruiting",
    )

    note(
        _run(
            [
                jt_py,
                "scripts/triage_imap_inbox.py",
                "--db",
                str(db),
                "--imap-prefix",
                "SPEXTURE",
                "--inbox-batch-message-cap",
                "12",
                "--inbox-batch-wall-budget-secs",
                "45",
                "--no-generate",
                "--offline",
            ],
            cwd=REPO_ROOT,
            timeout=90,
        ),
        "triage spexture imap",
    )

    note(
        _run(
            [
                jt_py,
                "scripts/triage_imap_inbox.py",
                "--db",
                str(db),
                "--imap-prefix",
                "ICLOUD",
                "--personal-mailbox",
                "--newer-than",
                "3",
                "--inbox-batch-message-cap",
                "12",
                "--inbox-batch-wall-budget-secs",
                "45",
                "--no-generate",
                "--offline",
            ],
            cwd=REPO_ROOT,
            timeout=90,
        ),
        "triage icloud imap",
    )

    # Before the render, so the page and the reply draft read the review.
    state_dir = state_dir or db.parent
    run_fast_lane_review(db, state_dir / FAST_LANE_STATE, state_dir / FAST_LANE_REVIEWS)

    note(
        _run(
            [
                jt_py,
                "scripts/render_pending_actions.py",
                "--db",
                str(db),
                "--no-rescore",
            ],
            cwd=REPO_ROOT,
            # The render is about 30s, then reply drafts get 90s and are saved
            # only when that budget ends. A shorter cap kills the process first.
            timeout=150,
        ),
        "render pending-actions",
    )
    return errors


def collect_alerts(db: Path, before: Snapshot) -> list[dict]:
    conn = _connect(db)
    alerts: list[dict] = []
    try:
        rows = conn.execute(
            """
            SELECT c.id, c.job_key, c.direction, c.summary, c.occurred_at, c.message_id,
                   l.company, l.title
            FROM job_conversations c
            LEFT JOIN job_leads l ON l.normalized_key = c.job_key
            WHERE c.id > ?
              AND lower(c.direction) = 'inbound'
            ORDER BY c.id ASC
            """,
            (before.max_conversation_id,),
        ).fetchall()
        for r in rows:
            company = r["company"] or r["job_key"]
            title = r["title"] or ""
            summary = (r["summary"] or "").strip() or "(no summary)"
            alerts.append(
                {
                    "kind": "inbound",
                    "title": f"Lead reply: {company}",
                    "body": f"{title} — {summary}"[:180],
                    "job_key": r["job_key"],
                }
            )

        unmatched = conn.execute(
            """
            SELECT message_id, from_address, subject
            FROM unmatched_messages
            WHERE resolved_at IS NULL
              AND (dismissed_at IS NULL OR dismissed_at = '')
              AND (superseded_by IS NULL OR superseded_by = '')
            ORDER BY rowid DESC
            LIMIT 200
            """
        ).fetchall()
        for r in unmatched:
            mid = str(r["message_id"])
            if mid in before.unmatched_ids:
                continue
            # Second copy of an email we already alerted on (Gmail + IMAP).
            if conn.execute(
                """
                SELECT 1 FROM unmatched_messages
                WHERE superseded_by = ? AND from_address = ? AND subject = ?
                """,
                (mid, r["from_address"], r["subject"]),
            ).fetchone():
                continue
            subj = (r["subject"] or "").strip() or "(no subject)"
            frm = (r["from_address"] or "").strip() or "unknown"
            alerts.append(
                {
                    "kind": "unmatched",
                    "title": "Unmatched recruiting mail",
                    "body": f"{frm} — {subj}"[:180],
                    "job_key": None,
                }
            )
    finally:
        conn.close()
    return alerts


def notify_macos(title: str, body: str) -> None:
    # AppleScript string escaping
    def esc(s: str) -> str:
        return s.replace("\\", "\\\\").replace('"', '\\"')

    script = (
        f'display notification "{esc(body)}" with title "{esc(title)}" '
        f'subtitle "job-tracker" sound name "Glass"'
    )
    subprocess.run(["osascript", "-e", script], check=False)
    glass = Path("/System/Library/Sounds/Glass.aiff")
    if glass.is_file():
        subprocess.run(["afplay", str(glass)], check=False)


_REUSE_CHROME_TAB = """
on run argv
    set prefixA to item 1 of argv
    set prefixB to item 2 of argv
    if application "Google Chrome" is not running then return "none"
    tell application "Google Chrome"
        repeat with w in windows
            set i to 0
            repeat with t in tabs of w
                set i to i + 1
                set u to URL of t
                if u starts with prefixA or u starts with prefixB then
                    tell t to reload
                    set active tab index of w to i
                    set index of w to 1
                    activate
                    return "reused"
                end if
            end repeat
        end repeat
    end tell
    return "none"
end run
"""


def open_ui() -> None:
    """Reload the Pending Actions tab if Chrome already has one; otherwise open it.

    Plain `open URL` adds a new tab/window on every alert.
    """
    port_prefix = UI_URL.rstrip("/")
    alt_prefix = port_prefix.replace("127.0.0.1", "localhost")
    try:
        res = subprocess.run(
            ["osascript", "-e", _REUSE_CHROME_TAB, port_prefix, alt_prefix],
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
        )
        if res.returncode == 0 and res.stdout.strip() == "reused":
            return
    except (OSError, subprocess.TimeoutExpired):
        pass
    subprocess.run(["open", UI_URL], check=False)


def run_fast_lane_review(db: Path, alert_state_path: Path, attempts_path: Path) -> None:
    """Run the full review now for a lead whose recruiter is waiting (ALERT-3),
    in place of waiting for the hourly sweep. The tick already holds the DB
    lock. A failure here is logged and never fails the tick."""
    try:
        from job_tracker.cli.process_awaiting_llm_review import _llm_review_gate_pct
        from job_tracker.scoring.scorer import DEFAULT_FRAMEWORK_PATH

        attempts = fast_lane.load_state(attempts_path)
        conn = sqlite3.connect(f"file:{db}?mode=ro", uri=True, timeout=30.0)
        conn.row_factory = sqlite3.Row
        try:
            keys = fast_lane.review_keys(
                conn,
                fast_lane.load_state(alert_state_path),
                attempts,
                now=datetime.now(timezone.utc),
                gate_pct=_llm_review_gate_pct(DEFAULT_FRAMEWORK_PATH),
            )
        finally:
            conn.close()
        for key in keys:
            attempts[key] = int(attempts.get(key) or 0) + 1
            save_state(attempts_path, attempts)
            print(f"fast lane: full review now for {key}", flush=True)
            cmd = [str(_venv_python(REPO_ROOT)), "scripts/process_awaiting_llm_review.py", "--db", str(db), "--key", key]
            rc = _run(cmd, cwd=REPO_ROOT, timeout=FAST_LANE_REVIEW_TIMEOUT_S)
            if rc != 0:
                print(f"fast lane: review of {key} exited {rc}", file=sys.stderr, flush=True)
    except Exception as exc:  # the review still runs in the hourly cycle
        print(f"fast lane review failed: {exc!r}", file=sys.stderr, flush=True)


def run_fast_lane(db: Path, state_path: Path) -> None:
    """Email Shawn about recruiter messages that just arrived (ALERT-1).
    A failure here is logged and never fails the tick."""
    try:
        conn = sqlite3.connect(f"file:{db}?mode=ro", uri=True, timeout=30.0)
        conn.row_factory = sqlite3.Row
        try:
            for line in fast_lane.run(conn, state_path):
                print(line, flush=True)
        finally:
            conn.close()
    except Exception as exc:  # the alert is a convenience; the tick must finish
        print(f"fast lane failed: {exc!r}", file=sys.stderr, flush=True)


def run_fault_report(logs_dir: Path, state_path: Path) -> None:
    """Email yesterday's cut-short-run report once a day (ALERT-2). Never fails the tick."""
    try:
        for line in fault_report.run(logs_dir, state_path):
            print(line, flush=True)
    except Exception as exc:  # a report is a convenience; the tick must finish
        print(f"fault report failed: {exc!r}", file=sys.stderr, flush=True)


def load_state(path: Path) -> dict:
    if not path.is_file():
        return {}
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return {}


def save_state(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--db", type=Path, default=DEFAULT_DB)
    ap.add_argument("--state", type=Path, default=DEFAULT_STATE)
    ap.add_argument("--lock", type=Path, default=DEFAULT_LOCK)
    ap.add_argument("--skip-classify", action="store_true")
    ap.add_argument("--no-open", action="store_true", help="Notify only; do not open the React UI")
    ap.add_argument("--dry-run-notify", action="store_true", help="Print alerts instead of notifying")
    ap.add_argument(
        "--wait-lock-seconds",
        type=float,
        default=0.0,
        help="If another tick holds the lock, wait up to N seconds before giving up "
        "(UI 'Reply sent' uses this; launchd keeps the default of 0 = skip immediately).",
    )
    args = ap.parse_args(argv)

    if not args.db.is_file():
        print(f"DB not found: {args.db}", file=sys.stderr)
        return 1

    lock_fh = db_lock.acquire(args.lock, wait_seconds=args.wait_lock_seconds)
    if lock_fh is None:
        print("comms_fast: previous tick still running — skip", flush=True)
        # Non-zero so the Reply-sent helper can surface a clear failure
        # instead of the UI spinning until generatedAt never changes.
        return db_lock.LOCK_BUSY_EXIT_CODE

    try:
        before = take_snapshot(args.db)
        errors = run_steps(db=args.db, skip_classify=args.skip_classify, state_dir=args.state.parent)
        alerts = collect_alerts(args.db, before)

        if alerts:
            print(f"Alerts: {len(alerts)}", flush=True)
            for a in alerts:
                print(f"  [{a['kind']}] {a['title']}: {a['body']}", flush=True)
                if args.dry_run_notify:
                    continue
                notify_macos(a["title"], a["body"])
            if not args.dry_run_notify and not args.no_open:
                open_ui()
        else:
            print("No new inbound lead communications.", flush=True)

        if not args.dry_run_notify:
            run_fast_lane(args.db, args.state.with_name(FAST_LANE_STATE))
            run_fault_report(WORKSPACE / "recruiting-automation" / "logs", args.state.with_name(FAULT_REPORT_STATE))

        state = load_state(args.state)
        state.update(
            {
                "last_max_conversation_id": take_snapshot(args.db).max_conversation_id,
                "last_alert_count": len(alerts),
                "last_errors": errors,
            }
        )
        save_state(args.state, state)

        if errors:
            print("Step errors: " + "; ".join(errors), file=sys.stderr, flush=True)
            # Still exit 0 so launchd interval does not thrash; errors are logged.
        return 0
    finally:
        db_lock.release(lock_fh)


if __name__ == "__main__":
    raise SystemExit(main())
