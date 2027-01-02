#!/usr/bin/env python3
"""CLI: log replies sent straight from the Spexture mailbox (its Sent folder)."""

from __future__ import annotations

import sys
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parents[1]
_SRC = _REPO_ROOT / "src"
if str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))

from job_tracker.cli.scan_spexture_sent import main  # noqa: E402

if __name__ == "__main__":
    raise SystemExit(main())
