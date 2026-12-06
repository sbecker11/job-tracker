"""CLI: import both sides of every LinkedIn thread from LinkedIn's own data
export (REQUIREMENTS LOG-3, LOG-6, MAT-7).

Get the file by hand: LinkedIn → Settings → Data privacy → Get a copy of your
data → tick Messages → Request archive, then download the zip LinkedIn emails
a link to. This command only reads that file. It never asks LinkedIn for
anything.

Usage:
    import-linkedin-export ~/Downloads/<export>.zip            # dry run
    import-linkedin-export ~/Downloads/<export>.zip --details  # dry run, per conversation
    import-linkedin-export ~/Downloads/<export>.zip --write    # write

A path to `messages.csv` or to the unzipped folder works too. Without
`--write` the database is opened read-only and nothing changes. A conversation
that matches no lead, or more than one, is reported and skipped. Importing the
same file again, or a later export that overlaps it, adds nothing.

Run it as `scripts/import_linkedin_export.py`: that entry point takes the
shared leads.db lock for a write (SYS-3). This module never takes the lock; a
write here reads and writes inside one database transaction instead.
"""

from __future__ import annotations

import argparse
import sqlite3
import sys
from pathlib import Path

from job_tracker.pipeline.linkedin_export import (
    ExportFormatError,
    ImportPlan,
    apply_plan,
    plan_import,
    read_export,
)
from job_tracker.pipeline.store import DEFAULT_DB_PATH, connect


def _open_read_only(db_path: Path) -> sqlite3.Connection:
    conn = sqlite3.connect(f"{Path(db_path).resolve().as_uri()}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    return conn


def _report(plan: ImportPlan, *, write: bool, details: bool) -> str:
    c = plan.counts()
    add = "added" if write else "would be added"
    lines = [
        f"Messages in the file: {c['messages']}"
        + (f" ({c['drafts_skipped']} drafts left out)" if c["drafts_skipped"] else "")
        + (f" ({c['unreadable_rows']} rows with no conversation id or date left out)" if c["unreadable_rows"] else ""),
        f"Conversations in the file: {c['conversations']}",
        f"  matched to one lead: {c['matched']} "
        f"(thread {c['matched_by_thread']}, profile {c['matched_by_profile']}, name {c['matched_by_name']})",
        f"  ambiguous (more than one lead), skipped: {c['ambiguous']}",
        f"  no lead, skipped: {c['unmatched']}",
        "On the matched leads:",
        f"  outbound rows {add}: {c['outbound_to_add']}",
        f"  inbound rows {add}: {c['inbound_to_add']}",
        f"  already imported from an earlier export: {c['already_imported']}",
        f"  already on the lead from a notification, paste or logged send: {c['already_present']}",
        f"  inferred replies replaced by the real message: {c['inferred_replies_replaced']}",
        f"  leads whose wait clock changes: {c['turn_changes']}",
    ]
    if plan.export.missing_optional:
        lines.append("Columns not in this file (read as empty): " + ", ".join(plan.export.missing_optional))
    if details:
        lines.append("")
        for r in sorted(plan.results, key=lambda r: (r.match.outcome, r.match.job_key)):
            who = "; ".join(r.others) or "(unknown)"
            if r.match.outcome == "matched":
                out = sum(1 for row in r.new_rows if row.direction == "outbound")
                lines.append(
                    f"matched by {r.match.how}: {who} -> {r.match.job_key} "
                    f"(+{out} outbound, +{len(r.new_rows) - out} inbound of {r.messages})"
                )
            elif r.match.outcome == "ambiguous":
                lines.append(f"ambiguous by {r.match.how}: {who} -> {', '.join(r.match.candidates)}")
            else:
                lines.append(f"no lead: {who} ({r.messages} messages)")
    if not write:
        lines.append("")
        lines.append("Dry run: nothing was written. Run again with --write to import.")
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("export", type=Path, help="LinkedIn export zip, messages.csv, or the unzipped folder")
    ap.add_argument("--write", action="store_true", help="Write the rows (default: dry run)")
    ap.add_argument(
        "--me",
        default="",
        help="Your name as LinkedIn shows it, or your profile link. Only needed when the file "
        "cannot tell who the account owner is (for example a single conversation).",
    )
    ap.add_argument("--details", action="store_true", help="List every conversation and what happens to it")
    ap.add_argument("--db", type=Path, default=DEFAULT_DB_PATH, help=f"Leads DB path (default: {DEFAULT_DB_PATH})")
    args = ap.parse_args(argv)

    if not Path(args.db).exists():
        print(f"No leads DB found at {args.db}", file=sys.stderr)
        return 1
    try:
        export = read_export(args.export)
    except ExportFormatError as exc:
        print(str(exc), file=sys.stderr)
        return 2

    conn = connect(args.db) if args.write else _open_read_only(args.db)
    try:
        if args.write:
            # Decide and write in one transaction, so no other writer can add
            # a row between the two.
            conn.execute("BEGIN IMMEDIATE")
        plan = plan_import(conn, export, me=args.me)
        if args.write:
            apply_plan(conn, plan)
    except ExportFormatError as exc:
        conn.rollback()
        print(str(exc), file=sys.stderr)
        return 2
    finally:
        conn.close()
    print(_report(plan, write=args.write, details=args.details))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
