"""CLI: log replies Shawn sends straight from the Spexture mailbox.

Added 2027-01-01. `scan_communications --include-sent` reads only the
recruiting Gmail account's Sent folder, and `triage_imap_inbox` reads only the
Spexture INBOX. Mail Shawn writes in Mail.app or webmail from
shawn.becker@spexture.com lands in the Spexture mailbox's own Sent folder,
which nothing read, so the lead kept saying the recruiter was waiting on him
until he clicked "Message sent?" (REQUIREMENTS LOG-7).

This reads that folder over IMAP and hands each message to the same matching
and logging `scan_communications` uses for Gmail Sent mail
(`scan_message`, direction outbound, no LLM fallback):

- Only Tier-1 matches are logged: a thread or a recipient the tracker already
  knows. Other sent mail (personal, non-recruiting) is left alone and retried
  on later runs until it ages out of `--newer-than`, exactly like Gmail Sent.
- A message already logged is not logged twice (`store.add_job_conversation`
  -> `find_duplicate_outbound`): a reply sent from the Pending Actions page
  (its Sent copy is filed here by `spexture_send`), a "Message sent?" row, or a
  decline letter logged by `decline_lead`.
- Message ids are `imap:<Message-Id>` (ING-4).
- Handled ids are kept in `var/spexture_sent_seen.json` so a re-run does not
  touch the lead again (re-recording the contact would move its
  last-contacted time). Nothing is written to the mailbox.

Missing SPEXTURE_IMAP_* settings or an unreachable server: prints why and exits
0, so the 3-minute cycle never fails on it.
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path

from job_tracker.cli.scan_communications import scan_message
from job_tracker.email.imap_reader import (
    ImapAccount,
    ImapMessageGoneError,
    connect,
    fetch_message,
    imap_since_criteria,
    list_message_uids,
)
from job_tracker.pipeline.llm_apply import DEFAULT_OUTPUT_ROOT
from job_tracker.pipeline.llm_extract import DEFAULT_MODEL as DEFAULT_LLM_EXTRACT_MODEL
from job_tracker.pipeline.spexture_send import SENT_FOLDER
from job_tracker.pipeline.store import DEFAULT_DB_PATH, is_communication_seen
from job_tracker.pipeline.store import connect as db_connect

_REPO_ROOT = Path(__file__).resolve().parents[3]
DEFAULT_SEEN_PATH = _REPO_ROOT / "var" / "spexture_sent_seen.json"
_SEEN_CAP = 2000
_DONE_ACTIONS = ("linked", "same pasted thread", "new lead created")
_LIST_LINE_RE = re.compile(r'^\((?P<flags>[^)]*)\)\s+(?:"[^"]*"|NIL)\s+(?P<name>.+)$')


def find_sent_folder(imap_conn, default: str = SENT_FOLDER) -> str:
    """The folder the server flags \\Sent (RFC 6154), else `default`."""
    try:
        status, data = imap_conn.list()
    except Exception:  # noqa: BLE001 — any LIST failure falls back to the known name
        return default
    if status != "OK":
        return default
    for raw in data or []:
        line = raw.decode("utf-8", "replace") if isinstance(raw, (bytes, bytearray)) else str(raw or "")
        match = _LIST_LINE_RE.match(line.strip())
        if match and "\\sent" in match.group("flags").lower():
            return match.group("name").strip().strip('"')
    return default


def load_seen(path: Path) -> list[str]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    return [str(x) for x in data] if isinstance(data, list) else []


def save_seen(path: Path, seen: list[str]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(seen[-_SEEN_CAP:], indent=0) + "\n", encoding="utf-8")


def scan_sent_folder(
    conn,
    imap_conn,
    *,
    folder: str,
    newer_than_days: int,
    limit: int | None,
    seen: list[str],
    dry_run: bool = False,
    output_root: Path = DEFAULT_OUTPUT_ROOT,
) -> list[dict]:
    """Log each Tier-1-matched sent message; appends handled ids to `seen`."""
    criteria = imap_since_criteria(newer_than_days) if newer_than_days else "ALL"
    uids = list_message_uids(imap_conn, folder=folder, criteria=criteria, limit=limit)
    seen_set = set(seen)
    results: list[dict] = []
    for uid in uids:
        try:
            message = fetch_message(imap_conn, uid, folder=folder)
        except ImapMessageGoneError:
            continue
        except Exception as exc:  # noqa: BLE001 — one bad message must not stop the rest
            print(f"[ERROR] {folder} uid={uid}: {exc!r}; retried next run", file=sys.stderr)
            continue
        message_id = message.id
        if message_id in seen_set or is_communication_seen(conn, message_id):
            continue
        result = scan_message(
            conn,
            message,
            message_id,
            direction="outbound",
            use_llm_fallback=False,
            llm_model=DEFAULT_LLM_EXTRACT_MODEL,
            dry_run=dry_run,
            output_root=output_root,
        )
        if not dry_run:
            conn.commit()
            if result["action"].startswith(_DONE_ACTIONS) or result["tier"] == "self_forward":
                seen.append(message_id)
                seen_set.add(message_id)
        results.append(result)
    return results


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Log replies sent straight from the Spexture mailbox (its Sent folder).")
    ap.add_argument("--db", type=Path, default=DEFAULT_DB_PATH)
    ap.add_argument("--imap-prefix", default="SPEXTURE", help="Env prefix for <PREFIX>_IMAP_* (default: SPEXTURE)")
    ap.add_argument("--folder", default="", help="Sent folder name (default: the server's \\Sent folder)")
    ap.add_argument("--newer-than", type=int, default=3, metavar="DAYS", help="Default: 3")
    ap.add_argument("--limit", type=int, default=40, help="Newest N messages per run (default: 40)")
    ap.add_argument("--seen-file", type=Path, default=DEFAULT_SEEN_PATH)
    ap.add_argument("--output-root", type=Path, default=DEFAULT_OUTPUT_ROOT)
    ap.add_argument("--dry-run", action="store_true", help="Show matches; write nothing")
    ap.add_argument("--json", action="store_true")
    args = ap.parse_args(argv)

    account = ImapAccount.from_env_if_configured(args.imap_prefix)
    if account is None:
        print(f"{args.imap_prefix} IMAP not configured; skipping the Sent folder.", file=sys.stderr)
        return 0
    try:
        imap_conn = connect(account)
    except Exception as exc:  # noqa: BLE001 — a mail-server outage must not fail the cycle
        print(f"Could not reach the {args.imap_prefix} mailbox: {exc!r}; retried next run.", file=sys.stderr)
        return 0

    conn = db_connect(args.db)
    seen = load_seen(args.seen_file)
    try:
        folder = args.folder or find_sent_folder(imap_conn)
        results = scan_sent_folder(
            conn,
            imap_conn,
            folder=folder,
            newer_than_days=args.newer_than,
            limit=args.limit,
            seen=seen,
            dry_run=args.dry_run,
            output_root=args.output_root,
        )
    except Exception as exc:  # noqa: BLE001
        print(f"Sent-folder scan stopped: {exc!r}; retried next run.", file=sys.stderr)
        return 0
    finally:
        conn.close()
        try:
            imap_conn.logout()
        except Exception:  # noqa: BLE001
            pass
    if not args.dry_run:
        save_seen(args.seen_file, seen)

    if args.json:
        print(json.dumps(results, indent=2))
    else:
        for r in results:
            print(f"[{r['action'] or r['tier']}] {r['subject'][:70]!r} -> <{r['to']}>  job_key={r['job_key']}")
        linked = sum(1 for r in results if r["action"].startswith("linked"))
        print(f"Spexture Sent ({folder}): {len(results)} new message(s), {linked} logged.", file=sys.stderr)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
