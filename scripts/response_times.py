#!/usr/bin/env python3
"""Report how long recruiters wait for Shawn's reply. Read-only.

    .venv/bin/python scripts/response_times.py              # last 120 days
    .venv/bin/python scripts/response_times.py --days 30 --json
"""

from __future__ import annotations

import argparse
import json
import sqlite3
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parents[1]
_SRC = _REPO_ROOT / "src"
if str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))

from job_tracker.pipeline.response_times import all_waits, format_summary, summarize  # noqa: E402
from job_tracker.pipeline.store import DEFAULT_DB_PATH  # noqa: E402


def open_read_only(db_path: Path) -> sqlite3.Connection:
    """A connection that cannot write, so this never needs the db lock."""
    conn = sqlite3.connect(f"file:{Path(db_path)}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    return conn


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--db", type=Path, default=DEFAULT_DB_PATH)
    parser.add_argument("--days", type=int, default=120, help="count waits that started in the last N days (0 = all)")
    parser.add_argument("--json", action="store_true", help="print JSON instead of text")
    args = parser.parse_args(argv)

    now = datetime.now(timezone.utc)
    since = now - timedelta(days=args.days) if args.days > 0 else None
    conn = open_read_only(args.db)
    try:
        summary = summarize(all_waits(conn, since=since), now=now)
    finally:
        conn.close()
    if args.json:
        print(json.dumps({"since": since.isoformat() if since else None, **summary}, indent=2))
    else:
        print(format_summary(summary, since=since))
    return 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
