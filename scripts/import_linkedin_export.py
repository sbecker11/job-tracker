#!/usr/bin/env python3
"""Import a LinkedIn data export's messages (dry run unless --write).

    python scripts/import_linkedin_export.py ~/Downloads/<export>.zip
    python scripts/import_linkedin_export.py ~/Downloads/<export>.zip --write

See `job_tracker.cli.import_linkedin_export` for every option. A dry run only
reads. A write is a whole run of its own, so this entry point holds the shared
leads.db lock (SYS-3) while the import runs; it waits up to
--wait-lock-seconds for the hourly cycle or the 3-minute tick to finish.
"""

from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parents[1]
# `python3 scripts/import_linkedin_export.py` is often the system interpreter,
# which does not have this repo's dependencies. Switch to the venv before
# importing the package.
_VENV_PYTHON = _REPO_ROOT / ".venv" / "bin" / "python"
if (
    __name__ == "__main__"
    and _VENV_PYTHON.is_file()
    and Path(sys.executable).resolve() != _VENV_PYTHON.resolve()
):
    os.execv(str(_VENV_PYTHON), [str(_VENV_PYTHON), *sys.argv])

_SRC = _REPO_ROOT / "src"
if str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))

from job_tracker.cli.import_linkedin_export import main as import_main  # noqa: E402
from job_tracker.pipeline import db_lock  # noqa: E402


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(add_help=False)
    ap.add_argument("--write", action="store_true")
    ap.add_argument("--lock", type=Path, default=db_lock.DEFAULT_LOCK_PATH)
    ap.add_argument("--wait-lock-seconds", type=float, default=180.0)
    args, rest = ap.parse_known_args(argv)
    if not args.write:
        return import_main(rest)
    lock_fh = db_lock.acquire(args.lock, wait_seconds=args.wait_lock_seconds)
    if lock_fh is None:
        print(f"leads.db is busy (lock {args.lock}); try again in a minute.", file=sys.stderr)
        return db_lock.LOCK_BUSY_EXIT_CODE
    try:
        return import_main([*rest, "--write"])
    finally:
        db_lock.release(lock_fh)


if __name__ == "__main__":
    raise SystemExit(main())
