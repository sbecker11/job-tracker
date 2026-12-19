#!/usr/bin/env python3
"""Fill in recruiter names on contacts that have an email but no name.

Plain-email recruiters (Ceipal and similar mass-mail tools) sign off with no
"Email:"/"Phone:" labels, so contacts stored before 2026-12-16 often have no
name and their reply drafts greet no one ("Hi,"). This re-reads each such
contact's inbound messages with the plain-sign-off signature reader, which
also cross-checks the contact's own address ("anika@..." -> "Anika Kapoor").
A name is only set when it agrees with the address, and no-reply relays and
Shawn's own addresses are skipped.

Dry run by default: prints what it would set. --apply writes the names.

    python scripts/backfill_contact_names.py
    python scripts/backfill_contact_names.py --apply
"""

from __future__ import annotations

import argparse
import sqlite3
import sys
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(_REPO_ROOT / "src"))

from job_tracker.pipeline.signature import is_personal_sender, name_matches_address, parse_signature  # noqa: E402

DEFAULT_DB = _REPO_ROOT / "var" / "leads.db"


def find_names(conn: sqlite3.Connection) -> list[tuple[int, str, str, str]]:
    """(contact id, job key, email, name found) for each nameless contact we can name."""
    conn.row_factory = sqlite3.Row
    found = []
    contacts = conn.execute(
        "SELECT id, job_key, email FROM job_contacts "
        "WHERE COALESCE(name, '') = '' AND COALESCE(email, '') != '' AND deleted_at IS NULL"
    ).fetchall()
    for c in contacts:
        # Only this contact's own messages, only real people's addresses, and
        # only a name that agrees with the address -- a thread can carry other
        # people's sign-offs, so an unconfirmed name is left blank.
        if not is_personal_sender(c["email"]):
            continue
        bodies = conn.execute(
            "SELECT body_text FROM job_conversations "
            "WHERE direction = 'inbound' AND contact_id = ? ORDER BY occurred_at DESC",
            (c["id"],),
        ).fetchall()
        for row in bodies:
            name = parse_signature(row["body_text"] or "", sender_email=c["email"]).name
            if name and name_matches_address(name, c["email"]):
                found.append((c["id"], c["job_key"], c["email"], name))
                break
    return found


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--db", type=Path, default=DEFAULT_DB)
    ap.add_argument("--apply", action="store_true", help="Write the names (default: dry run)")
    args = ap.parse_args(argv)

    uri = f"file:{args.db}" + ("" if args.apply else "?mode=ro")
    conn = sqlite3.connect(uri, uri=True)
    found = find_names(conn)
    for cid, key, email, name in found:
        print(f"{'set' if args.apply else 'would set'}: {name:<28} {email:<45} {key}")
    if args.apply and found:
        conn.executemany("UPDATE job_contacts SET name = ? WHERE id = ? AND COALESCE(name, '') = ''",
                         [(name, cid) for cid, _, _, name in found])
        conn.commit()
    print(f"{len(found)} contact(s) {'named' if args.apply else 'would be named'}.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
