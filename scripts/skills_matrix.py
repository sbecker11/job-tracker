#!/usr/bin/env python3
"""Build a skills experience matrix (skill, months, years of experience) for
the skills a lead asks for, or for any list of skills in a file
(REQUIREMENTS EVAL-16).

Evidence comes from the private catalog named by
JOB_TRACKER_EXPERIENCE_CATALOG_PATH. One LLM call maps new skills to catalog
rows; skills mapped before come from the cache, so a repeat run costs nothing.

Usage:
    python scripts/skills_matrix.py --lead "acme::senior software engineer"
    python scripts/skills_matrix.py --lead "acme::senior software engineer" --required-only --dry-run
    python scripts/skills_matrix.py --lead "acme::senior software engineer" --skills-file skills.txt
    python scripts/skills_matrix.py --skills-file skills.txt --out ~/Desktop/SkillsExperienceMatrix.xlsx

--lead writes SkillsExperienceMatrix.xlsx into that lead's package folder
unless --out says otherwise. --skills-file has one skill per line (blank lines
and lines starting with # are ignored) and replaces the lead's stored skills.

The leads database is opened read-only and no rows are written, so this
command needs no database lock and can run while the schedule is running.
"""

from __future__ import annotations

import argparse
import sqlite3
import sys
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parents[1]
_SRC = _REPO_ROOT / "src"
if str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))

from job_tracker.cli.import_linkedin_export import _open_read_only  # noqa: E402
from job_tracker.pipeline.experience_matrix import (  # noqa: E402
    XLSX_NAME,
    CatalogError,
    MappingError,
    build_matrix,
    format_table,
    lead_skill_names,
    load_catalog,
    map_skills,
    pending_skills,
    predicted_cost,
    unique_skills,
    write_xlsx,
)
from job_tracker.pipeline.llm_apply import DEFAULT_MODEL, DEFAULT_OUTPUT_ROOT, _fmt_usd  # noqa: E402
from job_tracker.pipeline.pending_workflow import _package_folder_abs  # noqa: E402
from job_tracker.pipeline.store import DEFAULT_DB_PATH  # noqa: E402


def read_skills_file(path: Path) -> list[str]:
    """One skill per line; blank lines and lines starting with # are ignored."""
    lines = (line.strip() for line in path.read_text(encoding="utf-8").splitlines())
    return unique_skills(line for line in lines if line and not line.startswith("#"))


def _fail(message: str) -> int:
    print(f"Error: {message}", file=sys.stderr)
    return 1


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0].replace("\n", " "))
    ap.add_argument("--lead", metavar="NORMALIZED_KEY", help="Use this lead's stored skills (lead_skills)")
    ap.add_argument("--skills-file", type=Path, help="One skill per line; replaces the lead's stored skills")
    ap.add_argument("--required-only", action="store_true", help="Leave out the lead's preferred skills")
    ap.add_argument("--out", type=Path, help=f"Output .xlsx (default: <the lead's package folder>/{XLSX_NAME})")
    ap.add_argument(
        "--dry-run", action="store_true", help="List the skills and the predicted cost; write and call nothing"
    )
    ap.add_argument("--db", type=Path, default=DEFAULT_DB_PATH)
    ap.add_argument("--model", default=DEFAULT_MODEL)
    args = ap.parse_args(argv)

    if not args.lead and not args.skills_file:
        ap.error("give --lead, --skills-file, or both")
    if not args.lead and not args.out and not args.dry_run:
        ap.error("--skills-file without --lead needs --out")
    if args.skills_file and args.required_only:
        print("Note: --required-only has no effect with --skills-file.")

    out_path = args.out.expanduser() if args.out else None
    skills: list[str] = []
    if args.skills_file:
        try:
            skills = read_skills_file(args.skills_file.expanduser())
        except (OSError, UnicodeDecodeError) as exc:
            return _fail(f"cannot read the skills file: {exc}")
    if args.lead:
        try:
            conn = _open_read_only(args.db)
            try:
                lead = conn.execute(
                    "SELECT company, title FROM job_leads WHERE normalized_key = ?", (args.lead,)
                ).fetchone()
                if lead is None:
                    return _fail(f"no lead with normalized_key {args.lead!r}")
                company, title = lead[0] or "", lead[1] or ""
                print(f"Lead: {company} — {title}")
                if not args.skills_file:
                    skills = lead_skill_names(conn, args.lead, required_only=args.required_only)
                if out_path is None:
                    folder, _ = _package_folder_abs(
                        conn, company=company, title=title, output_root=DEFAULT_OUTPUT_ROOT
                    )
                    out_path = Path(folder) / XLSX_NAME
            finally:
                conn.close()
        except sqlite3.Error as exc:
            return _fail(f"cannot read {args.db} (opened read-only): {exc}")
    if not skills:
        if args.skills_file:
            return _fail(f"{args.skills_file} lists no skills")
        return _fail(
            "this lead has no stored skills. Run scripts/extract_required_skills.py --key for it first, "
            "or pass --skills-file."
        )

    try:
        catalog = load_catalog()
    except CatalogError as exc:
        return _fail(str(exc))

    pending = pending_skills(skills, catalog)
    predicted = predicted_cost(pending, catalog, model=args.model)
    print(
        f"{len(skills)} skills; {len(pending)} need an LLM mapping; "
        f"predicted ~{_fmt_usd(predicted)} on {args.model}"
    )
    if args.dry_run:
        waiting = set(pending)
        for number, skill in enumerate(skills, 1):
            print(f"{number:>3}  {skill}  ({'needs mapping' if skill in waiting else 'cached'})")
        if out_path is not None:
            print(f"Would write {out_path}")
        print("Dry run. Nothing written, no LLM call made.")
        return 0

    try:
        result = map_skills(skills, catalog, model=args.model)
    except MappingError as exc:
        return _fail(f"{exc}. Nothing was written.")
    rows = build_matrix(result.mappings, catalog)
    assert out_path is not None  # --out is required whenever there is no lead
    write_xlsx(rows, out_path)
    print(format_table(rows))
    print(f"LLM calls: {result.llm_calls}; spent ~{_fmt_usd(result.cost_usd)}")
    print(f"Wrote {out_path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
