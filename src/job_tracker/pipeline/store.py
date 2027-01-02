"""SQLite-backed dedup store for discovered job leads.

One row per unique (company, title) normalized key. Re-seeing the same role
(e.g. a digest re-sends it, or it appears via two different senders) updates
last_seen instead of creating a duplicate row.
"""

from __future__ import annotations

import functools
import html
import json
import re
import sqlite3
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from difflib import SequenceMatcher
from email.utils import parseaddr
from pathlib import Path
from urllib.parse import parse_qs, urlparse

import yaml

from job_tracker.email.models import normalize_rfc_id
from job_tracker.pipeline.models import (
    company_identity,
    fold_for_key,
    JobContact,
    JobConversation,
    JobDocument,
    JobLead,
    JobMeeting,
    JobOffer,
    normalize_key,
    UnmatchedMessage,
    utc_now_iso,
)

_REPO_ROOT = Path(__file__).resolve().parents[3]
DEFAULT_DB_PATH = _REPO_ROOT / "var" / "leads.db"

_SCHEMA = """
CREATE TABLE IF NOT EXISTS job_leads (
    normalized_key TEXT PRIMARY KEY,
    company TEXT NOT NULL,
    title TEXT NOT NULL,
    source_message_id TEXT,
    source_label TEXT,
    apply_url TEXT,
    extraction_confidence REAL,
    jd_resolved INTEGER,
    jd_source TEXT,
    jd_text TEXT,
    match_pct REAL,
    matched_skills TEXT,
    verdict TEXT,
    rationale TEXT,
    status TEXT DEFAULT 'new',
    first_seen TEXT,
    last_seen TEXT,
    times_seen INTEGER DEFAULT 1,
    awaiting_response_since TEXT,
    -- NULL = not yet reviewed (default forever, until a human decides via
    -- review_direct_recruiter_outreach.py) — see models.JobLead's docstring.
    direct_recruiter_outreach INTEGER
);

-- One row per email message ever sent through the LLM extraction fallback
-- (pipeline/llm_extract.py), keyed by Gmail message id. Caches the raw
-- parsed response (even when it's an empty list) so re-running the pipeline
-- over the same backlog never re-bills the Anthropic API for a message it
-- has already classified.
CREATE TABLE IF NOT EXISTS llm_extraction_cache (
    message_id TEXT PRIMARY KEY,
    model TEXT,
    roles_json TEXT NOT NULL,
    created_at TEXT
);

-- One row per email message ever run through the triage flow
-- (pipeline/triage.py, scripts/triage_recruiter_inbox.py), keyed by Gmail
-- message id. This is the message-level outcome (PURSUE/SKIP/NEEDS_REVIEW)
-- applied as a Gmail label + archive — distinct from job_leads' per-
-- (company, title) verdict, since one message can fan out into zero, one,
-- or several leads. Also doubles as the "already processed, skip it" check
-- so a re-run of the triage CLI never re-labels or re-bills a message.
CREATE TABLE IF NOT EXISTS processed_messages (
    message_id TEXT PRIMARY KEY,
    outcome TEXT NOT NULL,
    subject TEXT,
    from_address TEXT,
    lead_keys TEXT,
    label_applied TEXT,
    archived INTEGER DEFAULT 0,
    processed_at TEXT
);

-- Job CRM join tables (docs/JOB_CRM_VISION.md). Each hangs off a job_leads
-- row via job_key = job_leads.normalized_key. job_leads remains the Job
-- identity row; these answer "who's involved, what was said, what
-- documents exist, what's scheduled, what was offered."
CREATE TABLE IF NOT EXISTS job_contacts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    job_key TEXT NOT NULL,
    contact_ref TEXT,
    name TEXT,
    email TEXT,
    phone TEXT,
    role TEXT DEFAULT 'recruiter',
    source_message_id TEXT,
    first_contacted_at TEXT,
    last_contacted_at TEXT
);

CREATE TABLE IF NOT EXISTS job_conversations (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    job_key TEXT NOT NULL,
    contact_id INTEGER,
    message_id TEXT,
    channel TEXT DEFAULT 'email',
    direction TEXT DEFAULT 'inbound',
    summary TEXT,
    occurred_at TEXT
);

CREATE TABLE IF NOT EXISTS job_documents (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    job_key TEXT NOT NULL,
    doc_type TEXT NOT NULL,
    path_or_url TEXT,
    version INTEGER DEFAULT 1,
    created_at TEXT
);

CREATE TABLE IF NOT EXISTS job_meetings (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    job_key TEXT NOT NULL,
    contact_id INTEGER,
    scheduled_at TEXT,
    kind TEXT DEFAULT 'other',
    status TEXT DEFAULT 'proposed',
    notes TEXT
);

CREATE TABLE IF NOT EXISTS job_offers (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    job_key TEXT NOT NULL,
    base_salary REAL,
    bonus REAL,
    equity TEXT,
    benefits_notes TEXT,
    deadline TEXT,
    received_at TEXT,
    decision TEXT DEFAULT 'pending'
);

-- pipeline/comms_match.py's parking lot (2026-07-17) for a communication
-- that couldn't be confidently attached to any tracked job — see
-- models.UnmatchedMessage. message_id is the primary key so a re-scan is
-- naturally idempotent (INSERT OR IGNORE); resolved_job_key/resolved_at
-- stay NULL until scripts/resolve_communication.py (or a later scan that
-- resolves the same thread_id) fills them in. Rows are never deleted, even
-- once resolved, so the manual-resolution history stays auditable.
CREATE TABLE IF NOT EXISTS unmatched_messages (
    message_id TEXT PRIMARY KEY,
    thread_id TEXT,
    direction TEXT DEFAULT 'inbound',
    from_address TEXT,
    to_address TEXT,
    subject TEXT,
    body_text TEXT,
    detected_at TEXT,
    resolved_job_key TEXT,
    resolved_at TEXT,
    -- Set when Shawn dismisses a LinkedIn reply card from pending-actions
    -- (2026-08-04) without resolving onto a job — keeps the audit row but
    -- drops it from the unmatched / LinkedIn-replies queues.
    dismissed_at TEXT,
    -- message_id of the newer row in the same conversation (2026-10-14):
    -- the Gmail-API and IMAP copies of one notification, or an older
    -- message in the same LinkedIn thread. Hidden from the queue.
    superseded_by TEXT
);

-- Required-skills extraction (2026-10-24): one row per lead that was run
-- through pipeline/required_skills.py, plus one row per skill it lists.
-- input_hash lets a re-run skip leads whose JD + messages haven't changed.
CREATE TABLE IF NOT EXISTS lead_skill_extractions (
    job_key TEXT PRIMARY KEY,
    input_hash TEXT,
    model TEXT,
    extracted_at TEXT,
    input_tokens INTEGER,
    output_tokens INTEGER,
    cost_usd REAL,
    role_family TEXT,
    seniority TEXT,
    years_required REAL,
    engagement_json TEXT,
    raw_json TEXT
);
CREATE TABLE IF NOT EXISTS lead_skills (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    job_key TEXT NOT NULL,
    skill TEXT NOT NULL,
    canonical TEXT NOT NULL,
    category TEXT,
    importance TEXT,
    years REAL,
    source TEXT,
    quote TEXT
);
CREATE INDEX IF NOT EXISTS idx_lead_skills_job ON lead_skills(job_key);
CREATE INDEX IF NOT EXISTS idx_lead_skills_canonical ON lead_skills(canonical);
-- Per-lead lookups (list_job_conversations, contacts for a lead) run once or
-- more per lead on every Pending Actions rebuild; without these each one
-- scanned the whole table (2026-12-22).
CREATE INDEX IF NOT EXISTS idx_job_conversations_job ON job_conversations(job_key, occurred_at);
CREATE INDEX IF NOT EXISTS idx_job_contacts_job ON job_contacts(job_key);
-- Remembered answers of reply_continuity's Gmail search, so a rebuild does
-- not ask Gmail the same question again (see reply_continuity.py).
CREATE TABLE IF NOT EXISTS reply_link_cache (
    cache_key TEXT PRIMARY KEY,
    gmail_url TEXT NOT NULL DEFAULT '',
    thread_url TEXT NOT NULL DEFAULT '',
    message_id TEXT NOT NULL DEFAULT '',
    resolved_at TEXT NOT NULL
);
"""

# Columns added after the initial release. New databases get them via
# _SCHEMA above; this backfills any pre-existing var/leads.db in place so
# upgrading never requires deleting stored leads. Table name is explicit
# (rather than assumed to always be job_leads) since 2026-07-14, when the
# first migration targeting a *different* table (job_contacts.phone) showed
# up — see _apply_migrations() below.
_MIGRATIONS: list[tuple[str, str, str]] = [
    ("job_leads", "jd_text", "ALTER TABLE job_leads ADD COLUMN jd_text TEXT"),
    # LLM-based evaluation (pipeline/llm_apply.py, CLAUDE.md's JD Match
    # Framework) — kept separate from the original keyword-scorer columns
    # above (match_pct/verdict/rationale) since the two disagree often enough
    # to matter (the keyword scorer produced false "pass"es the LLM verdict
    # caught as genuine "pursue"s in testing) and both are worth keeping for
    # comparison rather than overwriting one with the other.
    ("job_leads", "llm_verdict", "ALTER TABLE job_leads ADD COLUMN llm_verdict TEXT"),
    ("job_leads", "llm_match_pct", "ALTER TABLE job_leads ADD COLUMN llm_match_pct REAL"),
    ("job_leads", "llm_dealbreaker_notes", "ALTER TABLE job_leads ADD COLUMN llm_dealbreaker_notes TEXT"),
    ("job_leads", "llm_skills_alignment", "ALTER TABLE job_leads ADD COLUMN llm_skills_alignment TEXT"),
    ("job_leads", "llm_rationale", "ALTER TABLE job_leads ADD COLUMN llm_rationale TEXT"),
    ("job_leads", "llm_eval_input_tokens", "ALTER TABLE job_leads ADD COLUMN llm_eval_input_tokens INTEGER"),
    ("job_leads", "llm_eval_output_tokens", "ALTER TABLE job_leads ADD COLUMN llm_eval_output_tokens INTEGER"),
    ("job_leads", "llm_eval_cost_usd", "ALTER TABLE job_leads ADD COLUMN llm_eval_cost_usd REAL"),
    ("job_leads", "llm_evaluated_at", "ALTER TABLE job_leads ADD COLUMN llm_evaluated_at TEXT"),
    # Richer JD-review fields (2026-07-07) — job_summary/flags/framing_guidance
    # are new; llm_dealbreaker_notes/llm_skills_alignment above now hold JSON
    # lists of dicts (check/status/notes and requirement/evidence/strength)
    # instead of flat strings, but keep their original column names since
    # they're still "the dealbreaker sweep" and "the skills alignment table"
    # per CLAUDE.md §10 — just structured instead of prose now.
    ("job_leads", "llm_job_summary", "ALTER TABLE job_leads ADD COLUMN llm_job_summary TEXT"),
    ("job_leads", "llm_flags", "ALTER TABLE job_leads ADD COLUMN llm_flags TEXT"),
    ("job_leads", "llm_framing_guidance", "ALTER TABLE job_leads ADD COLUMN llm_framing_guidance TEXT"),
    # CLAUDE.md §10 steps 4-7 (2026-07-11) — structural_verdict/next_step
    # split "does this look good on paper" from the final dealbreaker-aware
    # verdict and surface a concrete escape-hatch action when a dealbreaker
    # is soft/confirmable; cover_letter_strategy/interview_prep synthesize
    # framing_guidance into a narrative paragraph and interview talking
    # points, respectively — see llm_apply.py's _EVAL_SYSTEM_PROMPT.
    ("job_leads", "llm_structural_verdict", "ALTER TABLE job_leads ADD COLUMN llm_structural_verdict TEXT"),
    ("job_leads", "llm_next_step", "ALTER TABLE job_leads ADD COLUMN llm_next_step TEXT"),
    ("job_leads", "llm_cover_letter_strategy", "ALTER TABLE job_leads ADD COLUMN llm_cover_letter_strategy TEXT"),
    ("job_leads", "llm_interview_prep", "ALTER TABLE job_leads ADD COLUMN llm_interview_prep TEXT"),
    # Lifecycle timeline (models.LEAD_STAGES) — one nullable timestamp column
    # per stage after "new", stamped by advance_status() below whenever a
    # lead's status moves forward. Lets a lead's history stay visible (e.g.
    # "applied 2026-06-01, interviewing 2026-06-15") instead of only ever
    # showing whatever stage it's currently in.
    ("job_leads", "pursued_at", "ALTER TABLE job_leads ADD COLUMN pursued_at TEXT"),
    ("job_leads", "package_generated_at", "ALTER TABLE job_leads ADD COLUMN package_generated_at TEXT"),
    ("job_leads", "applied_at", "ALTER TABLE job_leads ADD COLUMN applied_at TEXT"),
    ("job_leads", "following_up_at", "ALTER TABLE job_leads ADD COLUMN following_up_at TEXT"),
    ("job_leads", "interviewing_at", "ALTER TABLE job_leads ADD COLUMN interviewing_at TEXT"),
    ("job_leads", "offered_at", "ALTER TABLE job_leads ADD COLUMN offered_at TEXT"),
    ("job_leads", "accepted_at", "ALTER TABLE job_leads ADD COLUMN accepted_at TEXT"),
    ("job_leads", "started_at", "ALTER TABLE job_leads ADD COLUMN started_at TEXT"),
    ("job_leads", "skipped_at", "ALTER TABLE job_leads ADD COLUMN skipped_at TEXT"),
    # Rejection tracking (2026-07-14) — "rejected" is its own LEAD_STAGES
    # off-ramp, distinct from "skipped" (see models.py). rejected_at is the
    # stage timestamp advance_status() stamps; the other three hold the
    # rejection email's own details for reference/audit, filled in whenever
    # a detected rejection is confirmed against this lead (a manual step —
    # see docs on the pending-rejection review flow).
    ("job_leads", "rejected_at", "ALTER TABLE job_leads ADD COLUMN rejected_at TEXT"),
    ("job_leads", "rejection_source", "ALTER TABLE job_leads ADD COLUMN rejection_source TEXT"),
    ("job_leads", "rejection_email_text", "ALTER TABLE job_leads ADD COLUMN rejection_email_text TEXT"),
    ("job_leads", "rejection_message_id", "ALTER TABLE job_leads ADD COLUMN rejection_message_id TEXT"),
    # Soft-delete (2026-07-16) — "deleted" LEAD_STAGES off-ramp; hides from
    # default list/pending views while keeping the row + CRM children.
    ("job_leads", "deleted_at", "ALTER TABLE job_leads ADD COLUMN deleted_at TEXT"),
    # Req no longer available (2026-07-16) — closed/filled/withdrawn.
    ("job_leads", "unavailable_at", "ALTER TABLE job_leads ADD COLUMN unavailable_at TEXT"),
    # Already hired (2026-07-16) — you took another offer, or this req hired
    # someone else. Distinct from accepted_at/started_at (this lead's offer).
    ("job_leads", "hired_at", "ALTER TABLE job_leads ADD COLUMN hired_at TEXT"),
    # "Whose turn is it" (2026-07-14) — orthogonal to `status`/LEAD_STAGES
    # (see models.py): a lead can be `applied` *and* waiting-on-them, or
    # `interviewing` *and* waiting-on-them, so this isn't a stage of its
    # own. Auto-set to now by add_job_conversation() whenever an `outbound`
    # conversation is logged (you just spoke, it's their turn), auto-cleared
    # whenever an `inbound` one comes in (they responded) — with a manual
    # override available via the same function for conversations that don't
    # cleanly fit that rule (e.g. a phone call logged after the fact).
    ("job_leads", "awaiting_response_since", "ALTER TABLE job_leads ADD COLUMN awaiting_response_since TEXT"),
    # "Has a human recruiter personally reached out about this lead" flag
    # (2026-07-21) — see models.JobLead.direct_recruiter_outreach's
    # docstring. NULL ("not yet reviewed") by default; only ever set by a
    # human via scripts/review_direct_recruiter_outreach.py.
    ("job_leads", "direct_recruiter_outreach", "ALTER TABLE job_leads ADD COLUMN direct_recruiter_outreach INTEGER"),
    # Free-text human notes (added 2026-08-26, formalizing append_lead_note()
    # below) — several prior sessions had already hand-patched this column
    # onto the one production var/leads.db via a one-off raw ALTER TABLE, but
    # it was never added here, so any *other* leads.db (every test DB, and
    # any freshly-installed machine) never had it at all. Backfilling it into
    # the migration list makes append_lead_note()/set-lead-status work
    # anywhere `connect()` runs, not just on the one DB that got patched by
    # hand.
    ("job_leads", "notes", "ALTER TABLE job_leads ADD COLUMN notes TEXT"),
    ("job_contacts", "phone", "ALTER TABLE job_contacts ADD COLUMN phone TEXT"),
    # LinkedIn per-thread email bridge (2026-08-11) — Reply-To on hit-reply
    # notifications (uuid@reply.linkedin.com). Mailto + outbound Sent match
    # when the recruiter never left a real signature email.
    (
        "job_contacts",
        "linkedin_reply_to",
        "ALTER TABLE job_contacts ADD COLUMN linkedin_reply_to TEXT",
    ),
    # Communications archival (2026-07-17) — see models.JobConversation and
    # pipeline/comms_match.py's Tier-1 thread-id matching.
    ("job_conversations", "thread_id", "ALTER TABLE job_conversations ADD COLUMN thread_id TEXT"),
    ("job_conversations", "body_text", "ALTER TABLE job_conversations ADD COLUMN body_text TEXT"),
    # Cross-mailbox thread matching (2026-10-22, MAT-4) — see find_job_by_rfc_ids().
    ("job_conversations", "rfc_message_id", "ALTER TABLE job_conversations ADD COLUMN rfc_message_id TEXT"),
    # LinkedIn reply-card dismiss from pending-actions (2026-08-04).
    ("unmatched_messages", "dismissed_at", "ALTER TABLE unmatched_messages ADD COLUMN dismissed_at TEXT"),
    # One open row per conversation (2026-10-14) — see record_unmatched_message().
    ("unmatched_messages", "superseded_by", "ALTER TABLE unmatched_messages ADD COLUMN superseded_by TEXT"),
    # Duplicate-lead linkage (2026-08-17) — see mark_duplicate()/
    # list_duplicates_of() below. NULL for every lead skipped for its own
    # reasons (dealbreaker, JD mismatch, no longer interested, etc.); only
    # set when a lead is the same real opportunity as another row already
    # in job_leads, so "what did I skip because of *this* lead" stays
    # answerable after the fact — a plain `status='skipped'` alone doesn't
    # say why.
    ("job_leads", "duplicate_of_key", "ALTER TABLE job_leads ADD COLUMN duplicate_of_key TEXT"),
    # Structured "why I said no" (pipeline/decline.py) so a recruiter's
    # later reply can be checked against the term that was declined on.
    ("job_leads", "decline_reason", "ALTER TABLE job_leads ADD COLUMN decline_reason TEXT"),
    ("job_leads", "decline_note", "ALTER TABLE job_leads ADD COLUMN decline_note TEXT"),
    ("job_leads", "declined_at", "ALTER TABLE job_leads ADD COLUMN declined_at TEXT"),
    ("job_leads", "reopened_at", "ALTER TABLE job_leads ADD COLUMN reopened_at TEXT"),
    ("job_contacts", "linkedin_url", "ALTER TABLE job_contacts ADD COLUMN linkedin_url TEXT"),
    # Read by scripts/backfill_contact_names.py; older databases already have it.
    ("job_contacts", "deleted_at", "ALTER TABLE job_contacts ADD COLUMN deleted_at TEXT"),
]

# models.LEAD_STAGES -> the timestamp column stamped when a lead enters that
# stage. "new" has none (first_seen already covers it).
_STAGE_DATE_COLUMNS: dict[str, str] = {
    "pursued": "pursued_at",
    "package_generated": "package_generated_at",
    "applied": "applied_at",
    "following_up": "following_up_at",
    "interviewing": "interviewing_at",
    "offered": "offered_at",
    "accepted": "accepted_at",
    "started": "started_at",
    "skipped": "skipped_at",
    "rejected": "rejected_at",
    "deleted": "deleted_at",
    "unavailable": "unavailable_at",
    "hired": "hired_at",
    "reopened": "reopened_at",
}

# Magic-path stages in forward order (excludes off-ramps). Used by
# advance_status's regression guard (2026-08-04) so triage cannot bounce an
# already-applied lead back to package_generated when an ATS "thanks for
# applying" mail is re-scored as a pursue JD.
_FORWARD_STATUS_ORDER: tuple[str, ...] = (
    "new",
    "pursued",
    "package_generated",
    "applied",
    "following_up",
    "interviewing",
    "offered",
    "accepted",
    "started",
)
_OFF_RAMP_STATUSES: frozenset[str] = frozenset(
    {"skipped", "rejected", "deleted", "unavailable", "hired"}
)
# Statuses that still mean "not yet submitted" for Ready-to-apply / heal logic.
_PRE_APPLIED_STATUSES: frozenset[str] = frozenset({"new", "pursued", "package_generated"})
# Sibling already past the apply gate → same posting should not stay Ready.
_APPLIED_OR_BEYOND_STATUSES: frozenset[str] = frozenset(
    {"applied", "following_up", "interviewing", "offered", "accepted", "started"}
)


def _migrate_pursued_skipped_rename(conn: sqlite3.Connection) -> None:
    """One-time migration (2026-07-07): LEAD_STAGES' "approved"/"passed"
    stages were renamed to "pursued"/"skipped" to match the Gmail PURSUE/SKIP
    outcome labels (see gmail_writer.PURSUE_LABEL/SKIP_LABEL). Renames the
    matching timestamp columns in place (preserving their data, rather than
    letting `_apply_migrations`' generic add-missing-column loop below add
    fresh empty pursued_at/skipped_at columns and orphan the old ones) and
    rewrites any already-stored status values to match. Must run before that
    loop. Idempotent: a no-op on every run after the first for a given DB,
    including brand-new ones that never had the old columns at all.
    """
    existing = {row["name"] for row in conn.execute("PRAGMA table_info(job_leads)")}
    if "approved_at" in existing and "pursued_at" not in existing:
        conn.execute("ALTER TABLE job_leads RENAME COLUMN approved_at TO pursued_at")
        conn.execute("UPDATE job_leads SET status = 'pursued' WHERE status = 'approved'")
    if "passed_at" in existing and "skipped_at" not in existing:
        conn.execute("ALTER TABLE job_leads RENAME COLUMN passed_at TO skipped_at")
        conn.execute("UPDATE job_leads SET status = 'skipped' WHERE status = 'passed'")
    conn.commit()


def _apply_migrations(conn: sqlite3.Connection) -> None:
    _migrate_pursued_skipped_rename(conn)
    existing_by_table: dict[str, set[str]] = {}
    for table, column, ddl in _MIGRATIONS:
        if table not in existing_by_table:
            existing_by_table[table] = {row["name"] for row in conn.execute(f"PRAGMA table_info({table})")}
        if column not in existing_by_table[table]:
            conn.execute(ddl)
            existing_by_table[table].add(column)
    conn.commit()


def connect(db_path: Path = DEFAULT_DB_PATH, *, timeout: float = 30.0) -> sqlite3.Connection:
    db_path = Path(db_path)
    db_path.parent.mkdir(parents=True, exist_ok=True)
    # timeout=30 (was the sqlite3 default of 5s) + WAL: the hourly
    # run_cycle.sh's triage_recruiter_inbox step can hold this DB open for
    # 10+ minutes of LLM-heavy work interleaved with per-lead commits, while
    # the independent 3-minute comms_fast_cycle.py LaunchAgent tick writes
    # to the same file — a 5s busy-wait wasn't always enough margin and
    # surfaced as "sqlite3.OperationalError: database is locked" (which
    # HALTs the whole automated schedule). WAL journal mode also lets
    # readers proceed without blocking on a writer, shrinking how often
    # contention happens at all. Added 2026-08-18.
    conn = sqlite3.connect(str(db_path), timeout=timeout)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.executescript(_SCHEMA)
    conn.commit()
    _apply_migrations(conn)
    return conn


def canonicalize_company_casing(conn: sqlite3.Connection, company: str) -> str:
    """Reuse whichever casing is already on file for this company (e.g. an
    incoming "NiCE" becomes "NICE" if "NICE" is already stored), rather than
    letting two casing variants of the same normalized_key-company-prefix
    sit side by side (the exact bug fixed manually on 2026-07-21 for
    NICE/NiCE and Latter-Day/Latter-day). Added 2026-07-21 to stop it from
    recurring, at ingestion time, automatically.

    Exact match only (case-insensitive, punctuation-insensitive — the same
    fold `normalize_key()` itself applies via `fold_for_key()`) — a company
    only gets its casing rewritten here if doing so is 100% risk-free,
    i.e. it doesn't change the resulting normalized_key at all. Deliberately
    NOT a fuzzy or corporate-suffix-stripped match (e.g. "Scribd" vs.
    "Scribd, Inc.") — that's a different, riskier question ("is this
    actually the same company, just written differently?") that changes
    which normalized_key a lead lands under, so it belongs to the
    human-reviewed `find_duplicate_companies.py` + `merge_leads.py` flow
    instead of silent auto-rewriting here.

    Also refuses to reuse a stored `company` whose own fold does not match
    the incoming fold (2026-08-04). Legacy rows can have
    `company="Diverse Lynx"` under `normalized_key` prefix `diverselynx::`
    (key computed from a different spelling than the display company); taking
    that company string would rewrite "Diverselynx" → "Diverse Lynx" and
    change the lead's normalized_key after the existence check, crashing
    upsert with UNIQUE constraint failed.
    """
    folded = fold_for_key(company)
    if not folded:
        return company
    row = conn.execute(
        "SELECT company FROM job_leads WHERE normalized_key LIKE ? || '::%' LIMIT 1",
        (folded,),
    ).fetchone()
    if row is not None and row["company"] != company:
        # Guard: stored company must fold to the same prefix we matched on.
        if fold_for_key(row["company"]) == folded:
            return row["company"]
    return company


def same_posting_lead(conn: sqlite3.Connection, company: str, title: str) -> sqlite3.Row | None:
    """The lead already on file for this posting when only the company's
    spelling differs: same `company_identity`, same folded title, a different
    key (REQUIREMENTS MAT-8). None when the exact key exists (nothing to
    reconcile) or no such lead does.

    With several candidates, a lead that is not deleted wins, then the one
    with the most conversations, then the one seen first. A legacy row whose
    stored names no longer fold to its own key is never returned, since taking
    its names would not lead back to it."""
    identity, folded_title = company_identity(company), fold_for_key(title)
    if not identity or not folded_title:
        return None
    exact_key = normalize_key(company, title)
    candidates = []
    for row in conn.execute(
        "SELECT normalized_key, company, title, status, deleted_at, first_seen FROM job_leads "
        "WHERE normalized_key LIKE '%::' || ?",
        (folded_title,),
    ):
        if row["normalized_key"] == exact_key:
            return None
        if fold_for_key(row["title"] or "") != folded_title or company_identity(row["company"] or "") != identity:
            continue
        if normalize_key(row["company"] or "", row["title"] or "") != row["normalized_key"]:
            continue
        candidates.append(row)
    if not candidates:
        return None
    if len(candidates) == 1:
        return candidates[0]

    def rank(row) -> tuple:
        deleted = bool(row["deleted_at"]) or row["status"] == "deleted"
        conversations = conn.execute(
            "SELECT COUNT(*) FROM job_conversations WHERE job_key = ?", (row["normalized_key"],)
        ).fetchone()[0]
        return (deleted, -conversations, row["first_seen"] or "", row["normalized_key"])

    return min(candidates, key=rank)


def upsert_lead(conn: sqlite3.Connection, lead: JobLead) -> bool:
    """Insert a new lead or refresh an existing one. Returns True if new.

    The lead's company (and, for MAT-8, title) may be rewritten to the
    spelling already on file, so read `lead.normalized_key` after this call,
    not before."""
    # Canonicalize *before* the existence check so the key we look up is the
    # same key we would insert. (canonicalize is fold-preserving by contract,
    # but doing it first also covers any future change to that contract.)
    lead.company = canonicalize_company_casing(conn, lead.company)
    key = lead.normalized_key
    existing = conn.execute(
        "SELECT normalized_key, status FROM job_leads WHERE normalized_key = ?", (key,)
    ).fetchone()
    if existing is None:
        # MAT-8: the same posting under another spelling of the company
        # ("Acme" / "Acme Group") is the lead already on file, not a new one.
        # The lead object takes that lead's names, so the caller's
        # `lead.normalized_key` after this call is the stored key.
        same = same_posting_lead(conn, lead.company, lead.title)
        if same is not None:
            lead.company, lead.title = same["company"], same["title"]
            key = lead.normalized_key
            existing = same

    if existing is None:
        try:
            conn.execute(
                """
                INSERT INTO job_leads (
                    normalized_key, company, title, source_message_id, source_label,
                    apply_url, extraction_confidence, jd_resolved, jd_source, jd_text,
                    match_pct, matched_skills, verdict, rationale, status,
                    first_seen, last_seen, times_seen, direct_recruiter_outreach
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 1, ?)
                """,
                (
                    key,
                    lead.company,
                    lead.title,
                    lead.source_message_id,
                    lead.source_label,
                    lead.apply_url,
                    lead.extraction_confidence,
                    int(lead.jd_resolved),
                    lead.jd_source,
                    lead.jd_text,
                    lead.match_pct,
                    json.dumps(lead.matched_skills),
                    lead.verdict,
                    json.dumps(lead.rationale),
                    lead.status,
                    lead.first_seen,
                    lead.last_seen,
                    None if lead.direct_recruiter_outreach is None else int(lead.direct_recruiter_outreach),
                ),
            )
            conn.commit()
            return True
        except sqlite3.IntegrityError:
            # Race or legacy key/company mismatch: fall through to UPDATE.
            conn.rollback()

    # Preserve any manual status the user already set (e.g. "pursued"),
    # just bump last_seen/times_seen and refresh scoring (and the JD text it
    # was based on) if it's still "new". Once a human has triaged a lead,
    # a re-send of the same digest shouldn't silently overwrite their record.
    conn.execute(
        """
        UPDATE job_leads
        SET last_seen = ?,
            times_seen = times_seen + 1,
            match_pct = CASE WHEN status = 'new' THEN ? ELSE match_pct END,
            matched_skills = CASE WHEN status = 'new' THEN ? ELSE matched_skills END,
            verdict = CASE WHEN status = 'new' THEN ? ELSE verdict END,
            rationale = CASE WHEN status = 'new' THEN ? ELSE rationale END,
            jd_resolved = CASE WHEN status = 'new' THEN ? ELSE jd_resolved END,
            jd_source = CASE WHEN status = 'new' THEN ? ELSE jd_source END,
            jd_text = CASE WHEN status = 'new' THEN ? ELSE jd_text END
        WHERE normalized_key = ?
        """,
        (
            utc_now_iso(),
            lead.match_pct,
            json.dumps(lead.matched_skills),
            lead.verdict,
            json.dumps(lead.rationale),
            int(lead.jd_resolved),
            lead.jd_source,
            lead.jd_text,
            key,
        ),
    )
    conn.commit()
    return False


def get_llm_cache(conn: sqlite3.Connection, message_id: str) -> list[dict] | None:
    """Return the cached LLM extraction items for `message_id`, or None on a
    cache miss (never called yet for this message)."""
    row = conn.execute(
        "SELECT roles_json FROM llm_extraction_cache WHERE message_id = ?", (message_id,)
    ).fetchone()
    if row is None:
        return None
    return json.loads(row["roles_json"])


def set_llm_cache(conn: sqlite3.Connection, message_id: str, model: str, items: list[dict]) -> None:
    conn.execute(
        """
        INSERT INTO llm_extraction_cache (message_id, model, roles_json, created_at)
        VALUES (?, ?, ?, ?)
        ON CONFLICT(message_id) DO UPDATE SET
            model = excluded.model,
            roles_json = excluded.roles_json,
            created_at = excluded.created_at
        """,
        (message_id, model, json.dumps(items), utc_now_iso()),
    )
    conn.commit()


def get_reply_link_cache(conn: sqlite3.Connection, cache_key: str) -> sqlite3.Row | None:
    """The stored answer of reply_continuity's Gmail search for one card
    (`gmail_url`, `thread_url`, `message_id`, `resolved_at`), or None when
    there is none. Whether it is still trusted is reply_continuity's call."""
    return conn.execute(
        "SELECT gmail_url, thread_url, message_id, resolved_at FROM reply_link_cache WHERE cache_key = ?",
        (cache_key,),
    ).fetchone()


def set_reply_link_cache(
    conn: sqlite3.Connection, cache_key: str, *, gmail_url: str, thread_url: str, message_id: str
) -> None:
    conn.execute(
        """
        INSERT INTO reply_link_cache (cache_key, gmail_url, thread_url, message_id, resolved_at)
        VALUES (?, ?, ?, ?, ?)
        ON CONFLICT(cache_key) DO UPDATE SET
            gmail_url = excluded.gmail_url,
            thread_url = excluded.thread_url,
            message_id = excluded.message_id,
            resolved_at = excluded.resolved_at
        """,
        (cache_key, gmail_url, thread_url, message_id, utc_now_iso()),
    )
    conn.commit()


def list_leads(
    conn: sqlite3.Connection,
    *,
    verdict: str | None = None,
    include_deleted: bool = False,
) -> list[sqlite3.Row]:
    """All leads, optionally filtered by keyword-scorer verdict.

    Soft-deleted / unavailable / hired leads (`status` in
    `deleted`/`unavailable`/`hired`) are omitted by default so day-to-day
    review CLIs and pending-actions don't keep resurfacing duplicates, junk,
    closed reqs, or leads closed because someone was already hired. Pass
    `include_deleted=True` (or filter `--status deleted` /
    `--status unavailable` / `--status hired` in list_leads.py) when you
    need them back.
    """
    clauses: list[str] = []
    params: list[str] = []
    if verdict:
        clauses.append("verdict = ?")
        params.append(verdict)
    if not include_deleted:
        clauses.append("status NOT IN ('deleted', 'unavailable', 'hired')")
    where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
    return list(
        conn.execute(
            f"SELECT * FROM job_leads {where} ORDER BY match_pct DESC, last_seen DESC",
            params,
        )
    )


def get_job(conn: sqlite3.Connection, company: str, title: str) -> sqlite3.Row | None:
    """Exact-match lookup by (company, title) — the "find the job I meant"
    helper shared by the manual CLIs (log_contact.py, attach_document.py,
    generate_message.py) that identify a job by company/title rather than
    by normalized_key directly."""
    return conn.execute(
        "SELECT * FROM job_leads WHERE normalized_key = ?", (normalize_key(company, title),)
    ).fetchone()


def get_job_by_key(conn: sqlite3.Connection, normalized_key: str) -> sqlite3.Row | None:
    """Lookup by the stored ``normalized_key``. Use this when the caller has
    the key: a lead stored under a placeholder company or title keeps that
    key after the names are filled in, so ``get_job`` cannot find it."""
    return conn.execute(
        "SELECT * FROM job_leads WHERE normalized_key = ?", (normalized_key,)
    ).fetchone()


def get_sibling_titles(conn: sqlite3.Connection, company: str, *, exclude_title: str | None = None) -> list[str]:
    """All distinct titles already tracked for this company (any status).
    Still useful for UI labels / sibling awareness; package folder layout
    always nests as `<Company>/<Title>/` regardless of sibling
    count (see llm_apply._job_folder, 2026-08-14)."""
    rows = conn.execute("SELECT DISTINCT title FROM job_leads WHERE company = ?", (company,)).fetchall()
    titles = [r[0] for r in rows]
    if exclude_title is not None:
        titles = [t for t in titles if t != exclude_title]
    return titles


def list_leads_needing_llm_eval(conn: sqlite3.Connection) -> list[sqlite3.Row]:
    """Leads with JD text on file that haven't been through the LLM-based
    evaluator (pipeline/llm_apply.evaluate_lead) yet — the batch this repo's
    evaluate-backlog CLI should spend money on."""
    return list(
        conn.execute(
            """
            SELECT * FROM job_leads
            WHERE llm_verdict IS NULL AND jd_text IS NOT NULL AND jd_text != ''
            ORDER BY first_seen ASC
            """
        )
    )


def list_leads_awaiting_full_llm_review(conn: sqlite3.Connection, min_match_pct: float) -> list[sqlite3.Row]:
    """Mirrors `render_pending_actions.py`'s "Awaiting full-LLM-review" bucket
    criteria exactly (2026-07-19): still `status='new'` (nothing past initial
    triage has happened, so no human decision to preserve), a real rule-based
    verdict (not the special "REVIEW NEEDED" unresolved-JD marker — that's a
    different dashboard bucket entirely), JD text on file to actually
    evaluate, no full-LLM-review yet, and the free rule-based score already
    at or above the cost gate (`config/framework.yaml`'s
    `llm_review_min_pct`, passed in by the caller rather than hardcoded here
    so `scoring.scorer`'s copy of that threshold stays the single source of
    truth).

    Added to close a real gap found live (2026-07-19): leads land here via
    two paths — a normal digest whose rule-based score cleared the gate but
    whose LLM call hadn't run yet at triage time, or (more often, in
    practice) `scan_communications.py`'s deliberate "no happy path" stub-lead
    creation (see that module's docstring), which creates a lead with only a
    free rule-based score and explicitly stops there. Either way, nothing
    in `run_cycle.sh` used to ever revisit these — some sat here for 12+ days
    with a 100% match and zero further action. `cli/process_awaiting_llm_review.py`
    is the automated sweep that now closes the loop every hour."""
    return list(
        conn.execute(
            """
            SELECT * FROM job_leads
            WHERE status = 'new'
              AND verdict != 'REVIEW NEEDED'
              AND (llm_verdict IS NULL OR llm_verdict = '')
              AND jd_text IS NOT NULL AND jd_text != ''
              AND match_pct >= ?
              AND deleted_at IS NULL
            ORDER BY first_seen ASC
            """,
            (min_match_pct,),
        )
    )


def _forward_status_rank(stage: str | None) -> int | None:
    """Index in `_FORWARD_STATUS_ORDER`, or None for off-ramps / unknown."""
    if stage is None:
        return None
    try:
        return _FORWARD_STATUS_ORDER.index(stage)
    except ValueError:
        return None


def apply_url_identity(url: str | None) -> str:
    """Stable identity for "same job posting" matching across title twins.

    Prefers ATS job ids (`gh_jid`, common Ashby/Lever path UUIDs); falls back
    to host+path with a trailing-dot strip. Empty/missing URLs → "".
    """
    raw = (url or "").strip().rstrip(".")
    if not raw:
        return ""
    parsed = urlparse(raw)
    host = (parsed.netloc or "").lower()
    if not host:
        return raw.lower()
    qs = parse_qs(parsed.query)
    for key in ("gh_jid", "ghId", "jobId", "jid", "lever-origin"):
        vals = qs.get(key) or []
        if vals and vals[0]:
            return f"{host}|{key}={vals[0]}"
    path = (parsed.path or "").rstrip("/").lower()
    return f"{host}{path}"


def advance_status(
    conn: sqlite3.Connection,
    normalized_key: str,
    stage: str,
    *,
    when: str | None = None,
    force: bool = False,
) -> bool:
    """Move a lead to `stage` (one of models.LEAD_STAGES) and, unless it's
    "new", stamp the matching `<stage>_at` timestamp column with `when`
    (defaults to now). Never rewrites an already-set stage timestamp if
    called again for the same stage (e.g. re-running the triage CLI over an
    already-pursued lead), so the timeline records the *first* time a lead
    reached that stage.

    Forward-only by default (2026-08-04): pipeline callers cannot regress a
    lead along the magic path (e.g. applied → package_generated) or revive a
    lead out of an off-ramp. Off-ramp stages (skipped/rejected/deleted/…)
    always apply. Pass `force=True` for deliberate human edits
    (`list_leads.py --set-status`). Returns True if status was written.
    """
    from job_tracker.pipeline.models import LEAD_STAGES

    if stage not in LEAD_STAGES:
        raise ValueError(f"unknown lead stage {stage!r}; must be one of {LEAD_STAGES}")

    if not force:
        current = get_lead_status(conn, normalized_key)
        if current is not None and current != stage:
            if stage not in _OFF_RAMP_STATUSES and current in _OFF_RAMP_STATUSES:
                return False
            cur_rank = _forward_status_rank(current)
            tgt_rank = _forward_status_rank(stage)
            if cur_rank is not None and tgt_rank is not None and tgt_rank < cur_rank:
                return False

    date_column = _STAGE_DATE_COLUMNS.get(stage)
    if date_column is None:
        conn.execute("UPDATE job_leads SET status = ? WHERE normalized_key = ?", (stage, normalized_key))
    else:
        conn.execute(
            f"""
            UPDATE job_leads
            SET status = ?, {date_column} = COALESCE({date_column}, ?)
            WHERE normalized_key = ?
            """,
            (stage, when or utc_now_iso(), normalized_key),
        )
    conn.commit()
    return True


def append_lead_note(
    conn: sqlite3.Connection, normalized_key: str, note: str, *, when: str | None = None
) -> None:
    """Append a timestamped line to `job_leads.notes` (added 2026-08-26 —
    every prior "add a note explaining X" request had been hand-rolled as a
    one-off raw SQL UPDATE, e.g. the Thyme Care/PurpleLab status corrections,
    with no shared helper and no guarantee of appending vs. clobbering
    whatever was already there). Preserves existing notes; each entry is its
    own `[timestamp] note` line, newest last, matching the format those
    ad-hoc updates already used by hand.
    """
    stamped = f"[{when or utc_now_iso()}] {note}"
    existing = conn.execute(
        "SELECT notes FROM job_leads WHERE normalized_key = ?", (normalized_key,)
    ).fetchone()
    if existing is None:
        raise ValueError(f"no lead found with normalized_key={normalized_key!r}")
    prior = (existing["notes"] or "").strip()
    combined = f"{prior}\n{stamped}" if prior else stamped
    conn.execute(
        "UPDATE job_leads SET notes = ? WHERE normalized_key = ?", (combined, normalized_key)
    )
    conn.commit()


def mark_duplicate(
    conn: sqlite3.Connection, normalized_key: str, *, duplicate_of_key: str, when: str | None = None
) -> bool:
    """Skip `normalized_key` and record that it's a duplicate of
    `duplicate_of_key` — the other `job_leads` row representing the same
    real opportunity (e.g. the same posting shopped by a second recruiter,
    or a bad extraction that turned out to be a second copy of an
    already-tracked lead). Unlike a plain `advance_status(key, "skipped")`,
    this leaves a queryable trail: `list_duplicates_of(duplicate_of_key)`
    can later answer "what did I skip because of this lead", which a bare
    status flip can't. `duplicate_of_key` need not itself be active — two
    dead-end copies of the same declined opportunity can still point at
    each other (whichever was evaluated first is the natural anchor).

    Added 2026-08-17 after a session of manual duplicate cleanup (see
    `merge_leads.py`'s MERGE mode for the destructive alternative — full
    CRM-history merge + hard delete — when you don't want to keep the
    duplicate's row at all) left no queryable trace of which lead
    superseded which.

    Raises ValueError if `duplicate_of_key` equals `normalized_key` or
    doesn't name a real row. Returns whatever `advance_status(..., "skipped")`
    returns (True unless somehow already past that off-ramp in a way that
    blocks it — in practice always True, since "skipped" is an off-ramp
    that always applies).
    """
    if duplicate_of_key == normalized_key:
        raise ValueError("a lead cannot be a duplicate of itself")
    survivor = conn.execute(
        "SELECT 1 FROM job_leads WHERE normalized_key = ?", (duplicate_of_key,)
    ).fetchone()
    if survivor is None:
        raise ValueError(f"duplicate_of_key not found in job_leads: {duplicate_of_key!r}")

    ok = advance_status(conn, normalized_key, "skipped", when=when, force=True)
    conn.execute(
        "UPDATE job_leads SET duplicate_of_key = ? WHERE normalized_key = ?",
        (duplicate_of_key, normalized_key),
    )
    conn.commit()
    return ok


def list_duplicates_of(conn: sqlite3.Connection, normalized_key: str) -> list[dict]:
    """Every lead whose `duplicate_of_key` points at `normalized_key` — i.e.
    what got skipped specifically *because* this lead is the same real
    opportunity. Sorted most-recently-skipped first. See `mark_duplicate()`."""
    rows = conn.execute(
        """
        SELECT normalized_key, company, title, status, first_seen, skipped_at
        FROM job_leads
        WHERE duplicate_of_key = ?
        ORDER BY skipped_at DESC
        """,
        (normalized_key,),
    ).fetchall()
    return [dict(r) for r in rows]


def heal_applied_status_lags(
    conn: sqlite3.Connection, *, dry_run: bool = False
) -> list[dict[str, str]]:
    """Advance leads that have `applied_at` set but are still pre-applied.

    Returns a list of `{normalized_key, reason, applied_at}` dicts for each
    row healed (or that would be, when `dry_run`).
    """
    rows = conn.execute(
        """
        SELECT normalized_key, status, applied_at, company, title
        FROM job_leads
        WHERE applied_at IS NOT NULL AND applied_at != ''
          AND status IN ('new', 'pursued', 'package_generated')
        """
    ).fetchall()
    actions: list[dict[str, str]] = []
    for row in rows:
        actions.append(
            {
                "normalized_key": row["normalized_key"],
                "company": row["company"],
                "title": row["title"],
                "reason": f"applied_at set ({row['applied_at']}) but status={row['status']!r}",
                "applied_at": row["applied_at"],
            }
        )
        if not dry_run:
            advance_status(
                conn, row["normalized_key"], "applied", when=row["applied_at"], force=True
            )
    return actions


def heal_same_apply_url_twins(
    conn: sqlite3.Connection, *, dry_run: bool = False
) -> list[dict[str, str]]:
    """Mark pre-applied leads applied when a sibling shares the same posting URL.

    Title twins (Mainstay AI vs non-AI, Freenome SSE vs SSE II) that point at
    the same Greenhouse/Ashby id must not sit in Ready to apply after one
    sibling was submitted.
    """
    rows = conn.execute(
        """
        SELECT normalized_key, company, title, status, applied_at, apply_url
        FROM job_leads
        WHERE apply_url IS NOT NULL AND trim(apply_url) != ''
        """
    ).fetchall()
    by_id: dict[str, list[sqlite3.Row]] = {}
    for row in rows:
        ident = apply_url_identity(row["apply_url"])
        if not ident:
            continue
        by_id.setdefault(ident, []).append(row)

    actions: list[dict[str, str]] = []
    for ident, group in by_id.items():
        donors = [r for r in group if r["status"] in _APPLIED_OR_BEYOND_STATUSES]
        if not donors:
            continue
        donor = min(donors, key=lambda r: r["applied_at"] or r["normalized_key"])
        when = donor["applied_at"] or utc_now_iso()
        for row in group:
            if row["status"] not in _PRE_APPLIED_STATUSES:
                continue
            actions.append(
                {
                    "normalized_key": row["normalized_key"],
                    "company": row["company"],
                    "title": row["title"],
                    "reason": (
                        f"same apply URL as {donor['normalized_key']} "
                        f"(status={donor['status']!r}; id={ident})"
                    ),
                    "applied_at": when,
                }
            )
            if not dry_run:
                advance_status(conn, row["normalized_key"], "applied", when=when, force=True)
                add_job_conversation(
                    conn,
                    JobConversation(
                        job_key=row["normalized_key"],
                        channel="other",
                        direction="outbound",
                        summary=(
                            "CRM hygiene: marked applied — same posting URL as "
                            f"{donor['company']} / {donor['title']}."
                        ),
                        occurred_at=utc_now_iso(),
                        body_text=(
                            f"Sibling key: {donor['normalized_key']}\n"
                            f"Apply URL identity: {ident}\n"
                            f"URL: {row['apply_url']}"
                        ),
                    ),
                )
    return actions


def heal_applied_crm(conn: sqlite3.Connection, *, dry_run: bool = False) -> list[dict[str, str]]:
    """Run applied_at-lag + same-URL-twin heals. Safe to re-run (idempotent)."""
    return heal_applied_status_lags(conn, dry_run=dry_run) + heal_same_apply_url_twins(
        conn, dry_run=dry_run
    )


def get_lead_status(conn: sqlite3.Connection, normalized_key: str) -> str | None:
    """Current `job_leads.status` for `normalized_key`, or None if no such
    lead exists. Added 2026-07-22 for `pipeline/post_application.py`'s
    forward-only stage guard, which needs to know a lead's CURRENT stage
    before deciding whether an auto-detected signal (rejection/application-
    received/interview-invite) is safe to apply."""
    row = conn.execute("SELECT status FROM job_leads WHERE normalized_key = ?", (normalized_key,)).fetchone()
    return row["status"] if row is not None else None


def record_rejection(
    conn: sqlite3.Connection,
    normalized_key: str,
    *,
    source: str = "",
    email_text: str = "",
    message_id: str = "",
    when: str | None = None,
) -> None:
    """Confirm a detected rejection against a specific lead: advances it to
    the "rejected" stage (stamping rejected_at, same as any other
    advance_status() call) and fills in the rejection's own audit details.
    Always a deliberate, one-at-a-time call — never invoked automatically
    from the triage pipeline itself (see find_recent_rejection() for the
    read-side disqualification check that consumes what this writes)."""
    advance_status(conn, normalized_key, "rejected", when=when)
    conn.execute(
        """
        UPDATE job_leads
        SET rejection_source = ?, rejection_email_text = ?, rejection_message_id = ?
        WHERE normalized_key = ?
        """,
        (source, email_text, message_id, normalized_key),
    )
    conn.commit()


def mark_lead_deleted(
    conn: sqlite3.Connection,
    normalized_key: str,
    *,
    when: str | None = None,
    reason: str = "",
) -> None:
    """Soft-delete a lead: set status='deleted' (stamping deleted_at) and
    optionally log a conversation note with `reason`. CRM children are kept.
    Clears awaiting_response_since so deleted leads don't show up as waiting.
    """
    _mark_lead_hidden(
        conn,
        normalized_key,
        stage="deleted",
        when=when,
        reason=reason,
        summary_prefix="deleted",
    )


def mark_lead_unavailable(
    conn: sqlite3.Connection,
    normalized_key: str,
    *,
    when: str | None = None,
    reason: str = "",
) -> None:
    """Mark a lead no-longer-available (req closed/filled/withdrawn):
    status='unavailable' (stamping unavailable_at). CRM children kept.
    Clears awaiting_response_since.
    """
    _mark_lead_hidden(
        conn,
        normalized_key,
        stage="unavailable",
        when=when,
        reason=reason or "no longer available",
        summary_prefix="unavailable",
    )


def mark_lead_hired(
    conn: sqlite3.Connection,
    normalized_key: str,
    *,
    when: str | None = None,
    reason: str = "",
) -> None:
    """Mark a lead already-hired (you took another offer, or this req hired
    someone else): status='hired' (stamping hired_at). Distinct from
    accepted/started on *this* lead's offer. CRM children kept.
    Clears awaiting_response_since.
    """
    _mark_lead_hidden(
        conn,
        normalized_key,
        stage="hired",
        when=when,
        reason=reason or "already hired",
        summary_prefix="hired",
    )


def _mark_lead_hidden(
    conn: sqlite3.Connection,
    normalized_key: str,
    *,
    stage: str,
    when: str | None,
    reason: str,
    summary_prefix: str,
) -> None:
    advance_status(conn, normalized_key, stage, when=when)
    conn.execute(
        "UPDATE job_leads SET awaiting_response_since = NULL WHERE normalized_key = ?",
        (normalized_key,),
    )
    if reason:
        from job_tracker.pipeline.models import JobConversation

        add_job_conversation(
            conn,
            JobConversation(
                job_key=normalized_key,
                channel="other",
                direction="other",
                summary=f"{summary_prefix}: {reason}",
                occurred_at=when or utc_now_iso(),
            ),
            awaiting_response=False,
        )
    else:
        conn.commit()


def rename_company(conn: sqlite3.Connection, *, from_company: str, to_company: str) -> int:
    """Relabel every `job_leads.company` cell that exactly matches
    `from_company` to `to_company` — for the common
    `find_duplicate_companies.py` case where two spellings really are the
    same company but the flagged leads are genuinely *different job
    postings* (different titles), so merging them into one lead would
    wrongly discard one posting's own identity and CRM history. Compare
    `merge_leads()`, which is for two rows that are the same posting.

    Does NOT touch `normalized_key` on any row (each lead's key, and every
    CRM child row's `job_key`, is completely unaffected) — this only
    changes the display string and, therefore, which company-folder
    `render_pending_actions.py`'s `_lead_folder_and_count` groups a lead
    under going forward. Nothing on the filesystem is touched — if a
    renamed lead already had a package folder generated under the old
    company name, move those files to the new folder by hand.

    Matches `from_company` by exact string, not a fold/fuzzy match — pass
    the precise spelling `find_duplicate_companies.py` printed. Returns the
    number of rows updated.
    """
    cur = conn.execute("UPDATE job_leads SET company = ? WHERE company = ?", (to_company, from_company))
    conn.commit()
    return cur.rowcount


def merge_leads(conn: sqlite3.Connection, *, keep_key: str, absorb_key: str) -> dict[str, int]:
    """Merge two leads that are actually the same real job/company — e.g. a
    `find_duplicate_companies.py`-flagged pair like "Scribd" / "Scribd, Inc."
    that `canonicalize_company_casing()` couldn't safely reconcile on its
    own (different normalized_key, so it's a human call). Written for
    `cli/merge_leads.py` (2026-07-21); not reachable from the ingestion
    pipeline.

    Every CRM child row (contacts, conversations, documents, meetings,
    offers) currently under `absorb_key` is re-keyed to `keep_key`, and any
    `unmatched_messages.resolved_job_key` pointer is updated too, so nothing
    is silently orphaned. Leads marked a duplicate of the absorbed lead and
    `processed_messages.lead_keys` are repointed too, and the absorbed lead's
    extracted skills are dropped. The surviving `keep_key` row is enriched with
    whatever the absorbed row had that it didn't — the earlier of the two
    `first_seen`, the later of the two `last_seen`, summed `times_seen`, the
    absorbed row's `direct_recruiter_outreach` decision if the survivor was
    still undecided, and the absorbed row's `jd_text` if the survivor's was
    empty. Every other field on the surviving row (status, verdict, match_pct,
    etc.) is left exactly as-is — pick which key to `--keep` based on which
    one has the more-advanced status/real history.

    The absorbed `job_leads` row itself is then hard-deleted. Deliberately
    does NOT touch anything on the filesystem — if `absorb_key` had its own
    documents folder on disk, review/move those files manually.

    Raises ValueError if `keep_key == absorb_key` or either key isn't a
    real row. Returns per-table reassignment counts plus `absorbed_lead: 1`.
    """
    if keep_key == absorb_key:
        raise ValueError("--keep and --absorb must refer to two different leads")

    keep_row = conn.execute("SELECT * FROM job_leads WHERE normalized_key = ?", (keep_key,)).fetchone()
    absorb_row = conn.execute("SELECT * FROM job_leads WHERE normalized_key = ?", (absorb_key,)).fetchone()
    if keep_row is None:
        raise ValueError(f"--keep key not found in job_leads: {keep_key!r}")
    if absorb_row is None:
        raise ValueError(f"--absorb key not found in job_leads: {absorb_key!r}")

    new_dro = keep_row["direct_recruiter_outreach"]
    if new_dro is None:
        new_dro = absorb_row["direct_recruiter_outreach"]
    conn.execute(
        """
        UPDATE job_leads
        SET first_seen = ?,
            last_seen = ?,
            times_seen = ?,
            direct_recruiter_outreach = ?,
            jd_text = ?
        WHERE normalized_key = ?
        """,
        (
            min(keep_row["first_seen"], absorb_row["first_seen"]),
            max(keep_row["last_seen"], absorb_row["last_seen"]),
            (keep_row["times_seen"] or 0) + (absorb_row["times_seen"] or 0),
            new_dro,
            keep_row["jd_text"] or absorb_row["jd_text"],
            keep_key,
        ),
    )

    counts = {
        "contacts": conn.execute(
            "UPDATE job_contacts SET job_key = ? WHERE job_key = ?", (keep_key, absorb_key)
        ).rowcount,
        "conversations": conn.execute(
            "UPDATE job_conversations SET job_key = ? WHERE job_key = ?", (keep_key, absorb_key)
        ).rowcount,
        "documents": conn.execute(
            "UPDATE job_documents SET job_key = ? WHERE job_key = ?", (keep_key, absorb_key)
        ).rowcount,
        "meetings": conn.execute(
            "UPDATE job_meetings SET job_key = ? WHERE job_key = ?", (keep_key, absorb_key)
        ).rowcount,
        "offers": conn.execute(
            "UPDATE job_offers SET job_key = ? WHERE job_key = ?", (keep_key, absorb_key)
        ).rowcount,
        "unmatched_messages": conn.execute(
            "UPDATE unmatched_messages SET resolved_job_key = ? WHERE resolved_job_key = ?",
            (keep_key, absorb_key),
        ).rowcount,
    }
    # Skills were extracted from the absorbed lead's own JD and messages; the
    # surviving lead's inputs have just changed, so its next extraction run
    # redoes them. Leaving these rows would point at a lead that is gone.
    counts["skills"] = conn.execute("DELETE FROM lead_skills WHERE job_key = ?", (absorb_key,)).rowcount
    conn.execute("DELETE FROM lead_skill_extractions WHERE job_key = ?", (absorb_key,))
    # Leads marked a duplicate of the absorbed lead now point at the survivor.
    conn.execute(
        "UPDATE job_leads SET duplicate_of_key = NULL WHERE normalized_key = ? AND duplicate_of_key = ?",
        (keep_key, absorb_key),
    )
    counts["duplicate_pointers"] = conn.execute(
        "UPDATE job_leads SET duplicate_of_key = ? WHERE duplicate_of_key = ?", (keep_key, absorb_key)
    ).rowcount
    # processed_messages remembers which leads each mail produced (resync_labels
    # re-derives a mail's label from them).
    counts["processed_messages"] = 0
    for row in conn.execute(
        "SELECT message_id, lead_keys FROM processed_messages WHERE lead_keys LIKE ?",
        (f"%{json.dumps(absorb_key)[1:-1]}%",),
    ).fetchall():
        try:
            keys = json.loads(row["lead_keys"] or "[]")
        except ValueError:
            continue
        if absorb_key not in keys:
            continue
        merged = list(dict.fromkeys(keep_key if k == absorb_key else k for k in keys))
        conn.execute(
            "UPDATE processed_messages SET lead_keys = ? WHERE message_id = ?",
            (json.dumps(merged), row["message_id"]),
        )
        counts["processed_messages"] += 1
    conn.execute("DELETE FROM job_leads WHERE normalized_key = ?", (absorb_key,))
    conn.commit()
    counts["absorbed_lead"] = 1
    return counts


def find_same_posting_pairs(conn: sqlite3.Connection) -> list[tuple[sqlite3.Row, sqlite3.Row]]:
    """Pairs of leads that are one posting stored twice because the company
    was spelled two ways (same `company_identity`, same folded title, MAT-8),
    as `(keep, absorb)`. Read-only; `merge-leads --same-postings` lists them.

    The lead to keep is the one that is not skipped, deleted or otherwise
    closed, then the one with the most conversations, then the one seen first.
    Legacy rows whose stored names no longer fold to their own key are left
    out: they are a different problem."""
    closed = {"skipped", "deleted", "rejected", "unavailable", "hired"}
    groups: dict[tuple[str, str], list[sqlite3.Row]] = {}
    for row in conn.execute(
        "SELECT l.normalized_key, l.company, l.title, l.status, l.deleted_at, l.first_seen, "
        "(SELECT COUNT(*) FROM job_conversations c WHERE c.job_key = l.normalized_key) AS conversations "
        "FROM job_leads l"
    ):
        company, title = row["company"] or "", row["title"] or ""
        if normalize_key(company, title) != row["normalized_key"]:
            continue
        identity, folded_title = company_identity(company), fold_for_key(title)
        if identity and folded_title:
            groups.setdefault((identity, folded_title), []).append(row)

    def rank(row) -> tuple:
        return (
            bool(row["deleted_at"]) or row["status"] in closed,
            -row["conversations"],
            row["first_seen"] or "",
            row["normalized_key"],
        )

    pairs: list[tuple[sqlite3.Row, sqlite3.Row]] = []
    for rows in groups.values():
        if len(rows) < 2:
            continue
        ordered = sorted(rows, key=rank)
        pairs.extend((ordered[0], other) for other in ordered[1:])
    pairs.sort(key=lambda pair: (pair[0]["company"].lower(), pair[0]["title"].lower()))
    return pairs


def purge_lead(conn: sqlite3.Connection, normalized_key: str) -> dict[str, int]:
    """Hard-delete a lead and all CRM children (contacts, conversations,
    documents, meetings, offers). Irreversible. Returns per-table delete counts.
    """
    counts = {
        "conversations": conn.execute(
            "DELETE FROM job_conversations WHERE job_key = ?", (normalized_key,)
        ).rowcount,
        "contacts": conn.execute(
            "DELETE FROM job_contacts WHERE job_key = ?", (normalized_key,)
        ).rowcount,
        "documents": conn.execute(
            "DELETE FROM job_documents WHERE job_key = ?", (normalized_key,)
        ).rowcount,
        "meetings": conn.execute(
            "DELETE FROM job_meetings WHERE job_key = ?", (normalized_key,)
        ).rowcount,
        "offers": conn.execute(
            "DELETE FROM job_offers WHERE job_key = ?", (normalized_key,)
        ).rowcount,
        "leads": conn.execute(
            "DELETE FROM job_leads WHERE normalized_key = ?", (normalized_key,)
        ).rowcount,
    }
    conn.commit()
    return counts


def is_message_processed(conn: sqlite3.Connection, message_id: str) -> bool:
    row = conn.execute(
        "SELECT 1 FROM processed_messages WHERE message_id = ?", (message_id,)
    ).fetchone()
    return row is not None


def processed_at(conn: sqlite3.Connection, message_id: str) -> str | None:
    """The message's `processed_at` timestamp, or None if never processed.
    Used to resume a `--force` batch that was interrupted partway through
    (see `--force-since` in `cli/triage_recruiter_inbox.py`) without
    re-billing whatever it already got through before stopping."""
    row = conn.execute(
        "SELECT processed_at FROM processed_messages WHERE message_id = ?", (message_id,)
    ).fetchone()
    return row[0] if row else None


def list_processed_messages_with_leads(conn: sqlite3.Connection) -> list[dict]:
    """Every `processed_messages` row that has at least one linked lead
    (`lead_keys` non-empty) — i.e. everything `cli/resync_labels.py` could
    possibly have a reason to relabel. NEEDS_REVIEW messages with no
    extracted roles at all (`lead_keys == []`) are excluded here since
    there's no lead verdict to resync against; they stay however they were
    left at initial triage. `lead_keys` comes back already JSON-decoded."""
    rows = conn.execute(
        "SELECT message_id, outcome, label_applied, lead_keys FROM processed_messages "
        "WHERE lead_keys IS NOT NULL AND lead_keys != '' AND lead_keys != '[]'"
    ).fetchall()
    result = []
    for row in rows:
        keys = json.loads(row["lead_keys"] or "[]")
        if keys:
            result.append({"message_id": row["message_id"], "outcome": row["outcome"], "lead_keys": keys})
    return result


def record_message_processed(
    conn: sqlite3.Connection,
    message_id: str,
    *,
    outcome: str,
    subject: str = "",
    from_address: str = "",
    lead_keys: list[str] | None = None,
    label_applied: str = "",
    archived: bool = False,
) -> None:
    conn.execute(
        """
        INSERT INTO processed_messages (
            message_id, outcome, subject, from_address, lead_keys,
            label_applied, archived, processed_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(message_id) DO UPDATE SET
            outcome = excluded.outcome,
            subject = excluded.subject,
            from_address = excluded.from_address,
            lead_keys = excluded.lead_keys,
            label_applied = excluded.label_applied,
            archived = excluded.archived,
            processed_at = excluded.processed_at
        """,
        (
            message_id,
            outcome,
            subject,
            from_address,
            json.dumps(lead_keys or []),
            label_applied,
            int(archived),
            utc_now_iso(),
        ),
    )
    conn.commit()


# --- Job CRM: contacts, conversations, documents, meetings, offers --------
# (docs/JOB_CRM_VISION.md §4). Kept in this file rather than a separate
# module since they share `conn` and the same simple insert/list shape as
# everything above.


def add_job_contact(conn: sqlite3.Connection, contact: JobContact) -> int | None:
    """Insert a JobContact, or — if a matching row already exists for this
    job_key — just bump `last_contacted_at` (and backfill `name`/`phone` if
    this call supplies one the stored row doesn't have yet — e.g. a manual
    `log_contact.py` call filling in a phone number for a contact
    auto-created from an email that never had one) and return the existing
    row's id. This is what makes UC-1 (ingest) and UC-2 (dedupe) safe to call
    repeatedly for the same sender without piling up duplicate contact rows.

    Two dedupe keys, tried in order: (job_key, email) when this call has an
    email; falling back to (job_key, name) among the job's other
    email-less contacts when it doesn't — added 2026-07-17 after
    `pipeline/signature.py` backfilling from several messages for the same
    job (each with a name but no email) started piling up duplicate
    name-only rows that the email-only key never caught.

    `linkedin_reply_to` (2026-08-11) is never stored in `email` — if a caller
    passes a reply.linkedin.com address as `email`, it is moved to
    `linkedin_reply_to` so Tier-2 identity matching stays clean.

    Returns None (stores nothing) for Shawn's own address — he is never a
    contact on his own leads.
    """
    email = (contact.email or "").strip().lower()
    if is_own_address(email):
        return None
    if not is_linkedin_thread_reply_address(email):
        contact.name, email, _ = clean_contact_fields(contact.name or "", email, "")
        contact.email = email
    li_reply = (contact.linkedin_reply_to or "").strip().lower()
    if is_linkedin_thread_reply_address(email):
        li_reply = li_reply or email
        email = ""
        contact.email = ""
        contact.linkedin_reply_to = li_reply
    elif li_reply and not is_linkedin_thread_reply_address(li_reply):
        li_reply = ""
        contact.linkedin_reply_to = ""
    name = (contact.name or "").strip().lower()
    existing = None
    if email:
        existing = conn.execute(
            "SELECT id, name, phone, email, linkedin_reply_to FROM job_contacts "
            "WHERE job_key = ? AND lower(email) = ?",
            (contact.job_key, email),
        ).fetchone()
    if existing is None and not email and li_reply:
        existing = conn.execute(
            "SELECT id, name, phone, email, linkedin_reply_to FROM job_contacts "
            "WHERE job_key = ? AND lower(linkedin_reply_to) = ?",
            (contact.job_key, li_reply),
        ).fetchone()
    if existing is None and not email and name:
        existing = conn.execute(
            "SELECT id, name, phone, email, linkedin_reply_to FROM job_contacts "
            "WHERE job_key = ? AND lower(name) = ? "
            "AND (email IS NULL OR email = '')",
            (contact.job_key, name),
        ).fetchone()
    if existing is not None:
        new_li = li_reply or (existing["linkedin_reply_to"] or "")
        conn.execute(
            "UPDATE job_contacts SET last_contacted_at = ?, name = ?, phone = ?, "
            "email = ?, linkedin_reply_to = ? WHERE id = ?",
            (
                utc_now_iso(),
                contact.name or existing["name"],
                contact.phone or existing["phone"],
                email or (existing["email"] or ""),
                new_li,
                existing["id"],
            ),
        )
        conn.commit()
        return existing["id"]

    cursor = conn.execute(
        """
        INSERT INTO job_contacts (
            job_key, contact_ref, name, email, phone, linkedin_reply_to, role,
            source_message_id, first_contacted_at, last_contacted_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            contact.job_key,
            contact.contact_ref,
            contact.name,
            email,
            contact.phone,
            li_reply,
            contact.role,
            contact.source_message_id,
            contact.first_contacted_at,
            contact.last_contacted_at,
        ),
    )
    conn.commit()
    return cursor.lastrowid


_LINKEDIN_URL_RE = re.compile(r"(?i)^(?:https?://)?(?:www\.)?linkedin\.com/\S+$")


def clean_contact_fields(name: str, email: str, linkedin_url: str) -> tuple[str, str, str]:
    """(name, email, linkedin_url) with each value in its own field
    (REQUIREMENTS CON-1, CON-2): an email address is never a name, and a
    LinkedIn link typed into the email box moves to `linkedin_url`; anything
    else that isn't an address is dropped from `email`."""
    name, email, linkedin_url = (name or "").strip(), (email or "").strip(), (linkedin_url or "").strip()
    if "@" in name:
        name = ""
    if email and not _EMAIL_FORMAT_RE.match(email):
        if _LINKEDIN_URL_RE.match(email) and not linkedin_url:
            linkedin_url = email if email.lower().startswith("http") else f"https://www.{email.removeprefix('www.')}"
        email = ""
    return name, email.lower(), linkedin_url


def save_lead_contact(
    conn: sqlite3.Connection,
    job_key: str,
    *,
    name: str = "",
    email: str = "",
    phone: str = "",
    linkedin_url: str = "",
    role: str = "recruiter",
) -> int:
    """Record a contact Shawn found by hand (Manage lead → Search for sender →
    Save contact). Updates the job's contact with the same email — or, failing
    that, the same name — filling in only the fields given; otherwise inserts."""
    name, email, linkedin_url = clean_contact_fields(name, email, linkedin_url)
    phone = phone.strip()
    existing = None
    if email:
        existing = conn.execute(
            "SELECT * FROM job_contacts WHERE job_key = ? AND lower(email) = ?", (job_key, email)
        ).fetchone()
    if existing is None and name:
        existing = conn.execute(
            "SELECT * FROM job_contacts WHERE job_key = ? AND lower(name) = ? ORDER BY id LIMIT 1",
            (job_key, name.lower()),
        ).fetchone()
    now = utc_now_iso()
    if existing is not None:
        undelete = ", deleted_at = NULL" if "deleted_at" in existing.keys() else ""
        conn.execute(
            "UPDATE job_contacts SET name = ?, email = ?, phone = ?, linkedin_url = ?, role = ?"
            f"{undelete} WHERE id = ?",
            (
                name or existing["name"],
                email or existing["email"],
                phone or existing["phone"],
                linkedin_url or existing["linkedin_url"],
                role,
                existing["id"],
            ),
        )
        conn.commit()
        return existing["id"]
    cursor = conn.execute(
        "INSERT INTO job_contacts (job_key, name, email, phone, linkedin_url, role, "
        "first_contacted_at, last_contacted_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        (job_key, name, email, phone, linkedin_url, role, now, now),
    )
    conn.commit()
    return cursor.lastrowid


def list_job_contacts(conn: sqlite3.Connection, job_key: str) -> list[sqlite3.Row]:
    return list(
        conn.execute(
            "SELECT * FROM job_contacts WHERE job_key = ? ORDER BY first_contacted_at ASC",
            (job_key,),
        )
    )


def list_all_contacts(
    conn: sqlite3.Connection, *, company: str | None = None, contact: str | None = None
) -> list[sqlite3.Row]:
    """Every JobContact across every job, joined with the job's own
    company/title — the basis for `list_contacts.py`'s report, since
    `job_contacts` alone has no company column (it's implicit via job_key).

    `contact` (added 2026-07-24) matches against the contact's own name,
    email, or phone — the "a recruiter I've worked with before just called,
    who are they and what have we got going with them" lookup. Since one
    JobContact row exists per job_key the person is attached to, a recruiter
    who's sourced multiple leads naturally surfaces every one of them here
    rather than needing a separate join per company."""
    sql = """
        SELECT jc.*, jl.company AS job_company, jl.title AS job_title
        FROM job_contacts jc
        JOIN job_leads jl ON jl.normalized_key = jc.job_key
    """
    clauses: list[str] = []
    params: list[str] = []
    if company:
        clauses.append("lower(jl.company) LIKE ?")
        params.append(f"%{company.lower()}%")
    if contact:
        clauses.append("(lower(jc.name) LIKE ? OR lower(jc.email) LIKE ? OR jc.phone LIKE ?)")
        needle = f"%{contact.lower()}%"
        params.extend([needle, needle, f"%{contact}%"])
    if clauses:
        sql += " WHERE " + " AND ".join(clauses)
    sql += " ORDER BY jl.company ASC, jc.first_contacted_at ASC"
    return list(conn.execute(sql, tuple(params)))


_LINKEDIN_REPLIED_RE = re.compile(r"^\s*Message replied\b", re.I)
INFERRED_REPLY_PREFIX = "inferred-reply:"


def inferred_reply_due(
    conn: sqlite3.Connection, job_key: str, summary: str, occurred_at: str, *, exclude_id: int | None = None
) -> datetime | None:
    """REQUIREMENTS TURN-6: LinkedIn sends "Message replied: …" only when someone
    answers a message Shawn sent, but never emails Shawn's own message. Returns
    the notice's time when nothing outbound is logged since their previous
    message, else None. Back-to-back notices are the recruiter writing twice,
    not two replies. `exclude_id`: the notice's own row, when already stored."""
    if not _LINKEDIN_REPLIED_RE.match(summary or ""):
        return None
    when = _parse_iso((occurred_at or "").replace("Z", "+00:00"))
    if when is None:
        return None
    earlier = []
    for r in conn.execute(
        "SELECT id, direction, occurred_at, summary FROM job_conversations WHERE job_key = ? "
        "AND direction IN ('inbound', 'outbound')",
        (job_key,),
    ):
        if r["id"] == exclude_id:
            continue
        at = _parse_iso((r["occurred_at"] or "").replace("Z", "+00:00"))
        if at is not None and at <= when:
            earlier.append((at, r["direction"], r["summary"] or ""))
    if earlier:
        _, direction, prior = max(earlier)
        if direction == "outbound" or _LINKEDIN_REPLIED_RE.match(prior):
            return None
    return when


def insert_inferred_reply(
    conn: sqlite3.Connection, *, job_key: str, contact_id: int | None, message_id: str, notice_at: datetime
) -> None:
    conn.execute(
        """
        INSERT INTO job_conversations (job_key, contact_id, message_id, channel, direction, summary, occurred_at, body_text)
        VALUES (?, ?, ?, 'linkedin', 'outbound', ?, ?, '')
        """,
        (
            job_key,
            contact_id,
            f"{INFERRED_REPLY_PREFIX}{message_id}",
            "You replied on LinkedIn (inferred from LinkedIn's \"Message replied\" notice; text not captured)",
            (notice_at - timedelta(minutes=1)).isoformat(),
        ),
    )


def _log_inferred_linkedin_reply(conn: sqlite3.Connection, conversation: JobConversation) -> None:
    when = inferred_reply_due(conn, conversation.job_key, conversation.summary, conversation.occurred_at)
    if when is not None:
        insert_inferred_reply(
            conn,
            job_key=conversation.job_key,
            contact_id=conversation.contact_id,
            message_id=conversation.message_id,
            notice_at=when,
        )


def add_job_conversation(
    conn: sqlite3.Connection, conversation: JobConversation, *, awaiting_response: bool | None = None
) -> int:
    """Insert a JobConversation and update the job's `awaiting_response_since`
    ("whose turn is it" — see the migration comment in _MIGRATIONS) as a
    side effect: an `outbound` conversation (you spoke) sets it to this
    conversation's `occurred_at`; an `inbound` one (they spoke) clears it.
    `direction == "other"` leaves it untouched by default. `awaiting_response`
    overrides that inference outright (True -> set, False -> clear,
    regardless of direction) for cases direction alone doesn't capture well
    — e.g. a phone call you logged after the fact where you left a
    voicemail and are still the one waiting.

    An inbound message that is already logged on this lead (same id, or the
    Gmail and IMAP copies of one email — see `find_duplicate_inbound`) is not
    inserted again; the existing row's id is returned and whose-turn is left
    alone, so a late copy can't undo a reply sent in between. Outbound works
    the same way (`find_duplicate_outbound`)."""
    if conversation.direction == "inbound":
        existing = find_duplicate_inbound(conn, conversation)
        if existing is not None:
            return existing
        _log_inferred_linkedin_reply(conn, conversation)
    if conversation.direction == "outbound":
        existing = find_duplicate_outbound(conn, conversation)
        if existing is not None:
            _upgrade_marked_sent_row(conn, existing, conversation)
            return existing
    cursor = conn.execute(
        """
        INSERT INTO job_conversations (
            job_key, contact_id, message_id, channel, direction, summary, occurred_at,
            thread_id, body_text, rfc_message_id
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            conversation.job_key,
            conversation.contact_id,
            conversation.message_id,
            conversation.channel,
            conversation.direction,
            conversation.summary,
            conversation.occurred_at,
            conversation.thread_id,
            conversation.body_text,
            _conversation_rfc_id(conversation),
        ),
    )

    if awaiting_response is True:
        waiting_since: str | None = conversation.occurred_at
    elif awaiting_response is False:
        waiting_since = None
    elif conversation.direction not in ("outbound", "inbound"):
        waiting_since = "__unchanged__"
    elif _newer_conversation_logged(conn, conversation.job_key, conversation.occurred_at, cursor.lastrowid):
        # A message logged late (an older email found by a later scan, an
        # older InMail attached when a thread is matched) does not decide
        # whose turn it is: the newer message already logged does.
        waiting_since = "__unchanged__"
    elif conversation.direction == "outbound":
        waiting_since = conversation.occurred_at
    else:
        waiting_since = None

    if waiting_since != "__unchanged__":
        conn.execute(
            "UPDATE job_leads SET awaiting_response_since = ? WHERE normalized_key = ?",
            (waiting_since, conversation.job_key),
        )

    conn.commit()
    return cursor.lastrowid


def _newer_conversation_logged(conn: sqlite3.Connection, job_key: str, occurred_at: str | None, own_id: int) -> bool:
    """Whether the lead already has an inbound or outbound message later than
    `occurred_at` (the row just inserted, `own_id`, aside)."""
    when = _parse_iso(occurred_at)
    if when is None:
        return False
    for (other,) in conn.execute(
        "SELECT occurred_at FROM job_conversations WHERE job_key = ? AND id != ? "
        "AND direction IN ('inbound', 'outbound')",
        (job_key, own_id),
    ):
        other_when = _parse_iso(other)
        if other_when is not None and other_when > when:
            return True
    return False


_DUPLICATE_INBOUND_SIMILARITY = 0.85


def _whole_text(text: str | None) -> str:
    return re.sub(r"\W+", " ", (text or "").lower()).strip()


def _comparable_text(text: str | None) -> str:
    return _whole_text(text)[:2000]


def find_duplicate_inbound(conn: sqlite3.Connection, conversation: JobConversation) -> int | None:
    """Id of an inbound row on the same lead that is this same message: the
    same message id, or the same subject logged within `_SAME_EMAIL_WINDOW`
    with a near-identical body. The Gmail-API and IMAP readers ingest one
    email under different ids, stamp it at scan time, and wrap the body
    slightly differently, so neither id nor time nor exact text matches."""
    if conversation.message_id:
        row = conn.execute(
            "SELECT id FROM job_conversations WHERE job_key = ? AND direction = 'inbound' AND message_id = ?",
            (conversation.job_key, conversation.message_id),
        ).fetchone()
        if row is not None:
            return row["id"]
    rfc_id = _conversation_rfc_id(conversation)
    if rfc_id:
        row = conn.execute(
            "SELECT id FROM job_conversations WHERE job_key = ? AND direction = 'inbound' "
            "AND (rfc_message_id = ? OR message_id = ?)",
            (conversation.job_key, rfc_id, f"imap:{rfc_id}"),
        ).fetchone()
        if row is not None:
            return row["id"]
    for row in conn.execute(
        "SELECT id, summary, body_text, occurred_at FROM job_conversations "
        "WHERE job_key = ? AND direction = 'inbound' ORDER BY id DESC",
        (conversation.job_key,),
    ):
        if is_same_inbound_message(
            (conversation.summary, conversation.body_text, conversation.occurred_at),
            (row["summary"], row["body_text"], row["occurred_at"]),
        ):
            return row["id"]
    return None


MARKED_SENT_PREFIX = "status-sent:"
# Rows the tracker logs from a draft before the real send is seen: "Message
# sent?" (status-sent:) and a decline letter logged by decline_lead
# (decline:). Either one and the real Sent copy of it are one message.
_LOGGED_FROM_DRAFT_PREFIXES = (MARKED_SENT_PREFIX, "decline:")
_SAME_SEND_WINDOW = timedelta(minutes=5)
_MARKED_SENT_WINDOW = timedelta(hours=2)


def find_duplicate_outbound(conn: sqlite3.Connection, conversation: JobConversation) -> int | None:
    """Id of an outbound row on the same lead that is this same sent message
    (see `is_same_sent_message`)."""
    new = (conversation.message_id, conversation.body_text, conversation.occurred_at)
    for row in conn.execute(
        "SELECT id, message_id, body_text, occurred_at FROM job_conversations "
        "WHERE job_key = ? AND direction = 'outbound' ORDER BY id DESC",
        (conversation.job_key,),
    ):
        if is_same_sent_message(new, (row["message_id"], row["body_text"], row["occurred_at"])):
            return row["id"]
    return None


_COPY_CONTAINED = 0.95
_COPY_EXTRA_CHARS = 400


def _same_send_two_copies(a: str | None, b: str | None) -> bool:
    shorter, longer = sorted(
        (_whole_text(html.unescape(a or "")), _whole_text(html.unescape(b or ""))), key=len
    )
    if len(shorter) < 40 or len(longer) - len(shorter) > _COPY_EXTRA_CHARS:
        return False
    blocks = SequenceMatcher(None, shorter, longer, autojunk=False).get_matching_blocks()
    return sum(block.size for block in blocks) >= _COPY_CONTAINED * len(shorter)


def is_same_sent_message(
    a: tuple[str | None, str | None, str | None], b: tuple[str | None, str | None, str | None]
) -> bool:
    """Two (message_id, body, occurred_at) outbound rows are one send: the same
    id and text (synthetic ids can repeat within a second); the same text
    within `_SAME_SEND_WINDOW` (one send copied into two mailboxes); or a
    "Mark sent" or decline-letter row (`_LOGGED_FROM_DRAFT_PREFIXES`, draft
    text) and the Gmail or Spexture Sent copy of it, whose body contains that draft plus the subject and quoted
    thread. Two different replies quoting one thread are not the same."""
    body, other = _comparable_text(a[1]), _comparable_text(b[1])
    same_text = _whole_text(a[1]) == _whole_text(b[1])
    if a[0] and a[0] == b[0] and same_text:
        return True
    ta, tb = _parse_iso(a[2]), _parse_iso(b[2])
    if ta is None or tb is None or not body or not other:
        return False
    gap = abs(ta - tb)
    if same_text and gap <= _SAME_SEND_WINDOW:
        return True
    a_marked_any = (a[0] or "").startswith(_LOGGED_FROM_DRAFT_PREFIXES)
    b_marked_any = (b[0] or "").startswith(_LOGGED_FROM_DRAFT_PREFIXES)
    if not a_marked_any and not b_marked_any and gap <= _SAME_SEND_WINDOW:
        # One send, two mailboxes (LOG-7): the Spexture Sent copy and the
        # Gmail copy differ in wrapping, HTML entities (&#39;) and Gmail's
        # leading subject + snippet lines. Same send when the shorter decoded
        # text sits almost whole inside the longer, and the longer adds no
        # more than a snippet's worth of text.
        if _same_send_two_copies(a[1], b[1]):
            return True
    a_marked = (a[0] or "").startswith(_LOGGED_FROM_DRAFT_PREFIXES)
    b_marked = (b[0] or "").startswith(_LOGGED_FROM_DRAFT_PREFIXES)
    if a_marked == b_marked or gap > _MARKED_SENT_WINDOW:
        return False
    draft, sent = (body, other) if a_marked else (other, body)
    return draft[:200] in sent


def _upgrade_marked_sent_row(conn: sqlite3.Connection, row_id: int, conversation: JobConversation) -> None:
    """Give a "Mark sent" row the real Gmail id and body once the Sent copy arrives."""
    if (conversation.message_id or "").startswith(MARKED_SENT_PREFIX) or not conversation.message_id:
        return
    row = conn.execute("SELECT message_id FROM job_conversations WHERE id = ?", (row_id,)).fetchone()
    if row is None or not (row["message_id"] or "").startswith(MARKED_SENT_PREFIX):
        return
    conn.execute(
        "UPDATE job_conversations SET message_id = ?, body_text = ?, thread_id = COALESCE(?, thread_id) WHERE id = ?",
        (conversation.message_id, conversation.body_text, conversation.thread_id, row_id),
    )
    conn.commit()


def is_same_inbound_message(
    a: tuple[str | None, str | None, str | None], b: tuple[str | None, str | None, str | None]
) -> bool:
    """Two (subject, body, occurred_at) rows are one email read twice: same
    subject within `_SAME_EMAIL_WINDOW`, and identical or ≥ 85 %-similar bodies."""
    subject = _comparable_text(a[0])
    if not subject or subject != _comparable_text(b[0]):
        return False
    ta, tb = _parse_iso(a[2]), _parse_iso(b[2])
    if ta is None or tb is None or abs(ta - tb) > _SAME_EMAIL_WINDOW:
        return False
    body, other_body = _comparable_text(a[1]), _comparable_text(b[1])
    return body == other_body or (
        bool(body and other_body)
        and SequenceMatcher(None, body, other_body, autojunk=False).ratio() >= _DUPLICATE_INBOUND_SIMILARITY
    )


def set_awaiting_response(
    conn: sqlite3.Connection, normalized_key: str, waiting: bool, *, when: str | None = None
) -> None:
    """Directly set/clear a job's `awaiting_response_since` — the standalone
    escape hatch for callers that aren't logging a conversation at the same
    time (e.g. `log_contact.py --meeting` recording a completed interview:
    no new JobConversation row, but you're now waiting on feedback)."""
    conn.execute(
        "UPDATE job_leads SET awaiting_response_since = ? WHERE normalized_key = ?",
        (when or utc_now_iso() if waiting else None, normalized_key),
    )
    conn.commit()


def set_direct_recruiter_outreach(conn: sqlite3.Connection, normalized_key: str, value: bool | None) -> None:
    """The only writer of `job_leads.direct_recruiter_outreach` (2026-07-21
    redesign — see models.JobLead's docstring): a human's explicit
    yes/no/undecided, from `cli/review_direct_recruiter_outreach.py`'s
    interactive prompt (`True`/`False` only) or `cli/set_direct_recruiter_
    outreach.py`'s one-shot CLI (all three, incl. `None` to explicitly
    reset back to undecided — added 2026-07-21 for the dashboard's inline
    tri-state selector; see `directRecruiterCellHtml()` in
    render_pending_actions.py). Deliberately not reachable from the
    ingestion pipeline itself."""
    conn.execute(
        "UPDATE job_leads SET direct_recruiter_outreach = ? WHERE normalized_key = ?",
        (None if value is None else int(value), normalized_key),
    )
    conn.commit()


def list_undecided_direct_recruiter_outreach(conn: sqlite3.Connection) -> list[sqlite3.Row]:
    """Every lead a human hasn't yet reviewed for `direct_recruiter_outreach`
    — the review queue `scripts/review_direct_recruiter_outreach.py` walks,
    oldest-first (see `first_seen`)."""
    return list(
        conn.execute(
            "SELECT normalized_key, company, title, status, source_label, jd_text, first_seen FROM job_leads "
            "WHERE direct_recruiter_outreach IS NULL ORDER BY first_seen ASC"
        )
    )


def list_all_inbound_conversations_with_body(conn: sqlite3.Connection) -> list[sqlite3.Row]:
    """Every inbound `job_conversations` row that has `body_text` on file,
    across all jobs, oldest first. Added 2026-07-22 for
    `cli/backfill_post_application_signals.py` — the only caller that needs
    to rescan the FULL communications history rather than one job's, so it's
    kept separate from `list_job_conversations` rather than adding an
    optional `job_key=None` there."""
    return list(
        conn.execute(
            "SELECT * FROM job_conversations WHERE direction = 'inbound' AND body_text IS NOT NULL "
            "AND body_text != '' ORDER BY occurred_at ASC"
        )
    )


def update_job_conversation_summary(conn: sqlite3.Connection, conversation_id: int, summary: str) -> None:
    """Rewrite one `job_conversations.summary` in place — used by the
    post-application backfill (2026-07-22) to replace a plain message
    subject with a richer, LLM-extracted interview-detail summary once
    detected, after the conversation row already exists."""
    conn.execute("UPDATE job_conversations SET summary = ? WHERE id = ?", (summary, conversation_id))
    conn.commit()


def list_job_conversations(conn: sqlite3.Connection, job_key: str) -> list[sqlite3.Row]:
    return list(
        conn.execute(
            "SELECT * FROM job_conversations WHERE job_key = ? ORDER BY occurred_at ASC",
            (job_key,),
        )
    )


def latest_conversation_at(
    conn: sqlite3.Connection, job_key: str, *, direction: str | None = None
) -> str | None:
    """Most recent `occurred_at` for a job — the basis for UC-6 follow-up
    nudges ("this job has gone quiet since <date>"). `direction` ("inbound" /
    "outbound") limits it to messages going that way."""
    sql = "SELECT MAX(occurred_at) AS latest FROM job_conversations WHERE job_key = ?"
    params: tuple[str, ...] = (job_key,)
    if direction:
        sql += " AND direction = ?"
        params += (direction,)
    row = conn.execute(sql, params).fetchone()
    return row["latest"] if row else None


def add_job_document(conn: sqlite3.Connection, document: JobDocument) -> int:
    """Insert a JobDocument. If `version` wasn't set explicitly (still the
    dataclass default of 1) and this job already has a document of the same
    `doc_type`, auto-increment instead of colliding — e.g. a second résumé
    revision for the same job becomes version 2, not another version 1."""
    version = document.version
    if version == 1:
        row = conn.execute(
            "SELECT MAX(version) AS max_version FROM job_documents WHERE job_key = ? AND doc_type = ?",
            (document.job_key, document.doc_type),
        ).fetchone()
        if row and row["max_version"]:
            version = row["max_version"] + 1

    cursor = conn.execute(
        """
        INSERT INTO job_documents (job_key, doc_type, path_or_url, version, created_at)
        VALUES (?, ?, ?, ?, ?)
        """,
        (document.job_key, document.doc_type, document.path_or_url, version, document.created_at),
    )
    conn.commit()
    return cursor.lastrowid


def list_job_documents(conn: sqlite3.Connection, job_key: str) -> list[sqlite3.Row]:
    return list(
        conn.execute(
            "SELECT * FROM job_documents WHERE job_key = ? ORDER BY doc_type ASC, version ASC",
            (job_key,),
        )
    )


def add_job_meeting(conn: sqlite3.Connection, meeting: JobMeeting) -> int:
    cursor = conn.execute(
        """
        INSERT INTO job_meetings (job_key, contact_id, scheduled_at, kind, status, notes)
        VALUES (?, ?, ?, ?, ?, ?)
        """,
        (meeting.job_key, meeting.contact_id, meeting.scheduled_at, meeting.kind, meeting.status, meeting.notes),
    )
    conn.commit()
    return cursor.lastrowid


def list_job_meetings(conn: sqlite3.Connection, job_key: str) -> list[sqlite3.Row]:
    return list(
        conn.execute(
            "SELECT * FROM job_meetings WHERE job_key = ? ORDER BY scheduled_at ASC",
            (job_key,),
        )
    )


def add_job_offer(conn: sqlite3.Connection, offer: JobOffer) -> int:
    cursor = conn.execute(
        """
        INSERT INTO job_offers (
            job_key, base_salary, bonus, equity, benefits_notes, deadline, received_at, decision
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            offer.job_key,
            offer.base_salary,
            offer.bonus,
            offer.equity,
            offer.benefits_notes,
            offer.deadline,
            offer.received_at,
            offer.decision,
        ),
    )
    conn.commit()
    return cursor.lastrowid


def list_job_offers(conn: sqlite3.Connection, job_key: str | None = None) -> list[sqlite3.Row]:
    """All offers, or just those for one job. UC-7 (offer comparison) calls
    this once per job in `offered` status and renders them side by side."""
    if job_key:
        return list(
            conn.execute(
                "SELECT * FROM job_offers WHERE job_key = ? ORDER BY received_at ASC", (job_key,)
            )
        )
    return list(conn.execute("SELECT * FROM job_offers ORDER BY received_at ASC"))


# --- UC-2: "multiple recruiters, same job" dedupe --------------------------
# Proposed default from docs/JOB_CRM_VISION.md §6: fuzzy-match normalized
# (company, title) using the same SequenceMatcher approach
# contacts/store.py already uses for organization-name dedup
# (organizations_match_for_dedup, ratio >= 0.92 = confident match).

AUTO_MATCH_THRESHOLD = 0.92
AMBIGUOUS_THRESHOLD = 0.75


@dataclass
class JobMatch:
    normalized_key: str
    company: str
    title: str
    company_ratio: float
    title_ratio: float
    combined_score: float


def _ratio(a: str, b: str) -> float:
    a, b = (a or "").strip().lower(), (b or "").strip().lower()
    if not a or not b:
        return 0.0
    if a == b:
        return 1.0
    return SequenceMatcher(None, a, b).ratio()


def _company_ratio(a: str, b: str) -> float:
    """`_ratio` for two company names; names that differ only by a corporate
    suffix (`company_identity`, MAT-8) are the same company."""
    identity = company_identity(a or "")
    if identity and identity == company_identity(b or ""):
        return 1.0
    return _ratio(a, b)


def find_similar_jobs(conn: sqlite3.Connection, company: str, title: str) -> list[JobMatch]:
    """Every existing job_leads row that's at least AMBIGUOUS_THRESHOLD
    similar on both company and title, sorted best match first. An exact
    normalized_key match (identical after normalize_key's punctuation/case
    stripping) is always included first with a perfect score."""
    exact_key = normalize_key(company, title)
    matches: list[JobMatch] = []
    for row in conn.execute("SELECT normalized_key, company, title FROM job_leads"):
        if row["normalized_key"] == exact_key:
            matches.append(JobMatch(row["normalized_key"], row["company"], row["title"], 1.0, 1.0, 1.0))
            continue
        company_ratio = _company_ratio(company, row["company"])
        title_ratio = _ratio(title, row["title"])
        combined = min(company_ratio, title_ratio)
        if combined >= AMBIGUOUS_THRESHOLD:
            matches.append(JobMatch(row["normalized_key"], row["company"], row["title"], company_ratio, title_ratio, combined))
    matches.sort(key=lambda m: m.combined_score, reverse=True)
    return matches


def find_matching_job(conn: sqlite3.Connection, company: str, title: str) -> JobMatch | None:
    """The single best match, only if it clears AUTO_MATCH_THRESHOLD — safe
    to auto-merge a new contact/conversation onto. Callers should use
    `find_similar_jobs` directly if they want to surface AMBIGUOUS_THRESHOLD
    candidates for manual confirmation instead of ignoring them (see
    JOB_CRM_VISION.md UC-2)."""
    candidates = find_similar_jobs(conn, company, title)
    if candidates and candidates[0].combined_score >= AUTO_MATCH_THRESHOLD:
        return candidates[0]
    return None


def same_role(company: str, title: str, other_company: str, other_title: str) -> bool:
    """The same posting by `find_matching_job`'s bar: one key, or company and
    title both at AUTO_MATCH_THRESHOLD."""
    if normalize_key(company, title) == normalize_key(other_company, other_title):
        return True
    return min(_company_ratio(company, other_company), _ratio(title, other_title)) >= AUTO_MATCH_THRESHOLD


def find_company_only_matches(conn: sqlite3.Connection, company: str) -> list[JobMatch]:
    """Every job_leads row whose company fuzzy-matches `company` at
    AUTO_MATCH_THRESHOLD, ignoring title entirely — the fallback for
    `pipeline/comms_match.py`'s Tier 2 when a reply names an employer
    (e.g. "GE health care") but no title (a bare `find_similar_jobs` call
    would score title_ratio against an empty string and never clear
    AMBIGUOUS_THRESHOLD, even for the right company). Callers should only
    auto-attach on exactly one match; more than one is genuinely ambiguous
    (which of this company's tracked roles is this about?) and belongs in
    the unmatched queue for a human to pick."""
    matches: list[JobMatch] = []
    for row in conn.execute("SELECT normalized_key, company, title FROM job_leads"):
        company_ratio = _company_ratio(company, row["company"])
        if company_ratio >= AUTO_MATCH_THRESHOLD:
            matches.append(JobMatch(row["normalized_key"], row["company"], row["title"], company_ratio, 0.0, company_ratio))
    matches.sort(key=lambda m: m.combined_score, reverse=True)
    return matches


def get_lead_labeling_info(conn: sqlite3.Connection, keys: list[str]) -> dict[str, sqlite3.Row]:
    """`{normalized_key: row}` for every key in `keys` that still exists,
    with just the columns `cli/resync_labels.py` needs (`llm_verdict`,
    `verdict`, `status`) to re-derive a message's CURRENT outcome. A lead
    can vanish between initial triage and a later resync (e.g. `delete_lead.py`)
    — silently dropped from the result rather than raising, so one deleted
    sibling in a multi-role digest doesn't block resyncing the rest."""
    if not keys:
        return {}
    placeholders = ",".join("?" for _ in keys)
    rows = conn.execute(
        f"SELECT normalized_key, llm_verdict, verdict, status FROM job_leads "
        f"WHERE normalized_key IN ({placeholders})",
        keys,
    ).fetchall()
    return {row["normalized_key"]: row for row in rows}


# --- Communications archival (pipeline/comms_match.py, 2026-07-17) --------
# Tier-1 matching: once any message on a thread, or from a known contact's
# address, has been linked to a job once, every later message on that same
# thread/address attaches for free — no fuzzy-matching or LLM call needed.

# LinkedIn's own relay addresses — every InMail/message-reply notification
# comes FROM one of these regardless of which actual recruiter sent it.
# Found live 2026-07-17: an earlier job_contacts row had one of these on
# file as "the contact," which made comms_match's Tier 2 spuriously match
# EVERY unrelated LinkedIn message onto that one job. Never store one of
# these as a job_contacts.email (scan_communications.py,
# resolve_unmatched_message below), and never let a match against one count
# as a real contact-identity match (comms_match.match_message_to_job).
GENERIC_RELAY_ADDRESSES = frozenset(
    {
        "hit-reply@linkedin.com",
        "inmail-hit-reply@linkedin.com",
        "messaging-digest-noreply@linkedin.com",
        # Found live 2026-07-22 dry-running triage_imap_inbox.py against
        # shawn.becker@spexture.com's real inbox: these two LinkedIn digest
        # senders and Jobcase's own digest sender reproduced the exact same
        # bug this frozenset exists to prevent — a prior job_contacts row
        # had one of these on file from a single lead, and Tier 2 matched
        # every subsequent unrelated job-alert digest onto that one job.
        "jobs-noreply@linkedin.com",
        "jobalerts-noreply@linkedin.com",
        "updates@pmail.jobcase.com",
        # Jobcase's "job searches for you" recommendations (2026-12-25).
        "email@umail.jobcase.com",
    }
)


FRAMEWORK_PATH = Path(__file__).resolve().parents[3] / "config" / "framework.yaml"


@functools.lru_cache(maxsize=1)
def own_mailboxes() -> tuple[frozenset[str], tuple[str, ...]]:
    """Shawn's own addresses and domains (REQUIREMENTS ING-1, ING-6), from
    `candidate.own_addresses` / `own_domains` in config/framework.yaml. Mail
    from these is his own — outbound, never a recruiter reply — and never
    becomes a contact. An empty list is refused: every message of his would
    then read as a recruiter's."""
    candidate = (yaml.safe_load(FRAMEWORK_PATH.read_text(encoding="utf-8")) or {}).get("candidate") or {}
    addresses = frozenset(str(a).strip().lower() for a in candidate.get("own_addresses") or [] if str(a).strip())
    domains = tuple(
        "@" + str(d).strip().lower().lstrip("@") for d in candidate.get("own_domains") or [] if str(d).strip()
    )
    if not addresses:
        raise RuntimeError(f"{FRAMEWORK_PATH}: candidate.own_addresses is empty")
    return addresses, domains


def bare_address(address: str) -> str:
    """'a@b.com' from 'Name <a@b.com>' (or a bare address), lowercased."""
    a = (address or "").strip().lower()
    if "<" in a and ">" in a:
        a = a[a.rindex("<") + 1 : a.rindex(">")].strip()
    return a


def is_own_address(address: str) -> bool:
    """True for any of Shawn's own addresses (bare or "Name <addr>")."""
    a = bare_address(address)
    addresses, domains = own_mailboxes()
    return a in addresses or (bool(domains) and a.endswith(domains))


_FORWARD_SUBJECT_RE = re.compile(r"^\s*(?:fwd?|fw)\s*:", re.I)


def is_own_sent_message(from_address: str, subject: str) -> bool:
    """Shawn's own reply/new message — not a forward. Forwards ("Fwd:", "FW:")
    are how he feeds job alerts in, so they're triaged on their content."""
    return is_own_address(from_address) and not _FORWARD_SUBJECT_RE.match(subject or "")


# Hub plus-address tags that mark a forward as NOT a job lead (2026-12-18):
# Mail ⌃⌥⌘P -> +political (classifier feedback), ⌃⌥⌘G -> +github, and the
# GitHub-failure sinks. comms-migration files these outside recruiter_job;
# job-tracker refuses them too, so a forward the hub mislabels (as the first
# +political batch was, before its rule existed) never becomes a lead or card.
NON_LEAD_TAGS = ("+political@", "+github@", "+errormessages@", "+runfailures@")


def is_non_lead_forward(to_address: str) -> bool:
    """True for mail sent to one of the hub's non-lead plus-address tags."""
    to = (to_address or "").lower()
    return any(tag in to for tag in NON_LEAD_TAGS)


# Hub plus-address tag for a posting Shawn sends in himself (2026-12-24).
# Mail to it is his pick even without a "Fwd:" subject: a posting pasted
# into a new message has no forward prefix, and was being skipped as his
# own outbound mail.
LEAD_PICK_TAG = "+leads@"


def is_lead_pick(to_address: str) -> bool:
    """True for mail sent to the hub's +leads tag (REQUIREMENTS ING-1f)."""
    return LEAD_PICK_TAG in (to_address or "").lower()


def is_self_forward(from_address: str, subject: str) -> bool:
    """A posting Shawn forwarded to himself ("Fwd:", "FW:") — his pick
    (REQUIREMENTS ING-1c), never a reply."""
    return is_own_address(from_address) and bool(_FORWARD_SUBJECT_RE.match(subject or ""))


_EMAIL_FORMAT_RE = re.compile(r"^[\w.+'-]+@[\w-]+(?:\.[\w-]+)+$")
_NOT_A_PERSON_RE = re.compile(
    r"(?i)(?:^|[._-])(press|media|careers?|jobs?|hr|info|support|help|privacy|legal|accommodations?|"
    r"schedul(?:e|er|ing)|calendar|interviews?|"
    r"talent|recruiting|recruitment|hiring|apply|admin|contact|hello|sales|team|alerts?|"
    r"notifications?|updates|no-?reply|donotreply|mailer-daemon)@|"
    r"no[._-]?reply|marketing|@(?:[\w-]+\.)*linkedin\.com$|@(alerts\.)?talent\.com$|@(mail\.)?greenhouse(-mail)?\.io$|"
    r"@ashbyhq\.com$|@googlegroups\.com$"
)


def is_person_email(email: str) -> bool:
    """A real address for a person you can write to (REQUIREMENTS CON-2):
    well-formed, and not a relay, job board, role mailbox, ATS sender, or
    Shawn's own."""
    e = (email or "").strip().lower()
    return (
        bool(_EMAIL_FORMAT_RE.match(e))
        and e not in GENERIC_RELAY_ADDRESSES
        and not is_own_address(e)
        and not _NOT_A_PERSON_RE.search(e)
    )


# Wording of an automated job-alert digest, looked for in the subject and the
# first lines of the body. One copy: pending_workflow reads it for TURN-2.
JOB_ALERT_DIGEST_RE = re.compile(
    r"(?i)("
    r"jobs you don.?t want to miss|"
    r"more jobs like|"
    r"job alert|"
    r"jobs? digest|"
    r"new jobs for you|"
    r"jobs matching your|"
    r"recommended jobs|"
    r"job searches (for you|near)|"
    r"talent\.com|"
    # beBee (2026-12-28): "30 jobs matched to you", "20 new roles on your
    # “Software Engineer” alert", "a new role just matched your … alert",
    # "there's a role that matches 100 %".
    r"jobs? matched to you|"
    r"new roles? on your|"
    r"roles? (?:just )?matched your|"
    r"role that matches \d+ ?%"
    r")"
)

# Senders that only ever send automated job alerts or account notices, so
# their mail is never a person's message, whatever its wording (beBee's
# single-job alerts are titled "<Title> in <Place> · <Company>"; Jobcase's
# company blasts read "<Name>, <Company> has open roles that may interest you").
_ALERT_ONLY_SENDER_DOMAINS = ("notification.bebee.com", "jobcase.com")

# LinkedIn relays that carry a person's message: there is someone to answer
# even though the From address is shared.
_PERSON_MESSAGE_RELAYS = frozenset(
    {"hit-reply@linkedin.com", "inmail-hit-reply@linkedin.com", "messaging-digest-noreply@linkedin.com"}
)


def is_job_alert_digest(from_address: str, subject: str, body_text: str) -> bool:
    """Automated job-alert mail that nobody can answer (REQUIREMENTS MAT-9):
    digest wording in the subject or the first 800 characters of the body,
    from a sender that is not a person (`is_person_email`) and not a
    LinkedIn relay carrying a person's message. Both must hold, so a
    recruiter whose address failed to parse is still parked. Mail from an
    alert-only sender (`_ALERT_ONLY_SENDER_DOMAINS`, beBee) is a digest
    whatever its wording."""
    sender = parseaddr(from_address or "")[1].strip().lower()
    if is_person_email(sender) or sender in _PERSON_MESSAGE_RELAYS or is_linkedin_thread_reply_address(sender):
        return False
    domain = sender.rsplit("@", 1)[-1] if "@" in sender else ""
    if any(domain == d or domain.endswith("." + d) for d in _ALERT_ONLY_SENDER_DOMAINS):
        return True
    return bool(JOB_ALERT_DIGEST_RE.search(f"{subject or ''}\n{(body_text or '')[:800]}"))


def name_from_email(email: str) -> str:
    """'Aman Mishra' from aman.mishra@…, 'Tanmay' from tanmay.v@…; '' when the
    local part isn't clearly first[.last] (vinayv@…), so a name is never
    guessed (REQUIREMENTS CON-1)."""
    if not is_person_email(email):
        return ""
    parts = [p for p in re.split(r"[._-]", email.split("@", 1)[0]) if p]
    if len(parts) < 2 or not all(p.isalpha() for p in parts) or len(parts[0]) < 2:
        return ""
    parts = [p for p in parts if len(p) > 1][:2]
    return " ".join(p.capitalize() for p in parts)


def sender_name(email: str, body: str = "") -> str:
    """The sender's display name from a 'From: Name <email>' line in `body`
    (forwards and quoted replies carry one), else `name_from_email`."""
    e = (email or "").strip()
    if body and is_person_email(e):
        m = re.search(
            rf'From:\s*"?([^"<>&\n@]+?)"?\s*(?:<|&lt;){re.escape(e)}(?:>|&gt;)', body, re.I
        )
        if m and re.search(r"[A-Za-z]{2}", m.group(1)):
            return m.group(1).strip()
    return name_from_email(e)


def is_linkedin_thread_reply_address(email: str) -> bool:
    """True for LinkedIn's per-thread email bridge (uuid@reply.linkedin.com).

    Distinct from GENERIC_RELAY_ADDRESSES (shared From: relays). Safe to use
    as a mailto / outbound To: match key; never store as job_contacts.email.
    """
    return (email or "").strip().lower().endswith("@reply.linkedin.com")


def linkedin_reply_to_from_header(raw: str) -> str:
    """Normalize a Reply-To header value to a bare uuid@reply.linkedin.com, or ''."""
    from email.utils import parseaddr

    _, addr = parseaddr(raw or "")
    addr = (addr or "").strip().lower()
    if is_linkedin_thread_reply_address(addr):
        return addr
    # Bare address without angle brackets / display name
    bare = (raw or "").strip().lower()
    return bare if is_linkedin_thread_reply_address(bare) else ""


def contact_addresses_from_inbound(
    *,
    from_address: str,
    reply_to: str = "",
    signature_email: str = "",
) -> tuple[str, str]:
    """Pick (real_email, linkedin_reply_to) for an inbound recruiting message.

    Prefer a signature / non-relay From for `email`. Capture Reply-To
    uuid@reply.linkedin.com separately so mailto can fall back without
    poisoning Tier-2 identity matching.
    """
    li_reply = linkedin_reply_to_from_header(reply_to)
    email = (signature_email or "").strip()
    # An address found in the body is the contact only when it is a person's
    # (CON-2): a footer's accommodations@ or privacy@ line is not the sender.
    if email and not (is_person_email(email) or is_linkedin_thread_reply_address(email)):
        email = ""
    if email and is_linkedin_thread_reply_address(email):
        li_reply = li_reply or email.lower()
        email = ""
    if not email:
        other = (from_address or "").strip()
        other_l = other.lower()
        if other and other_l not in GENERIC_RELAY_ADDRESSES:
            if is_linkedin_thread_reply_address(other_l):
                li_reply = li_reply or other_l
            else:
                email = other
    return email, li_reply


# REQUIREMENTS CON-6: "the recruiter" for a lead is the role-`recruiter`
# contact first, then whoever was in touch most recently. Every picker uses
# this order; SQL callers that batch many leads splice it into ORDER BY.
RECRUITER_ORDER_SQL = (
    "CASE WHEN COALESCE(role, '') = 'recruiter' THEN 0 ELSE 1 END, "
    "COALESCE(NULLIF(last_contacted_at, ''), first_contacted_at, '') DESC, id DESC"
)


def recruiter_contacts(conn: sqlite3.Connection, job_key: str) -> list[sqlite3.Row]:
    """A lead's human contacts (never role `company`), best recruiter first."""
    return conn.execute(
        f"SELECT * FROM job_contacts WHERE job_key = ? AND COALESCE(role, '') != 'company' "
        f"ORDER BY {RECRUITER_ORDER_SQL}",
        (job_key,),
    ).fetchall()


def _conversation_rfc_id(conversation: JobConversation) -> str:
    """Stored Message-Id: the explicit one, else the one inside an IMAP id."""
    if conversation.rfc_message_id:
        return normalize_rfc_id(conversation.rfc_message_id)
    mid = conversation.message_id or ""
    if mid.startswith("imap:<"):
        return normalize_rfc_id(mid[len("imap:"):])
    return ""


def find_job_by_rfc_ids(conn: sqlite3.Connection, rfc_message_id: str, references: list[str]) -> str | None:
    """The job a message belongs to by Message-Id rather than mailbox thread id.

    Gmail and IMAP give one thread different thread ids, but the Message-Ids
    match. A hit is any logged conversation that this message replies to
    (its id is in `references`), that replies to this message (references it
    via its own thread), or that is this very message from the other mailbox.
    Rows logged before the rfc_message_id column existed still match through
    their `imap:<Message-Id>` message id. Returns None when the hits point at
    more than one job."""
    ids = [normalize_rfc_id(x) for x in [rfc_message_id, *references]]
    ids = [x for x in dict.fromkeys(ids) if x]
    if not ids:
        return None
    marks = ",".join("?" for _ in ids)
    imap_ids = [f"imap:{x}" for x in ids]
    rows = conn.execute(
        f"""
        SELECT job_key FROM job_conversations
        WHERE rfc_message_id IN ({marks}) OR message_id IN ({marks}) OR thread_id IN ({marks})
        ORDER BY occurred_at DESC
        """,
        (*ids, *imap_ids, *imap_ids),
    ).fetchall()
    keys = list(dict.fromkeys(r["job_key"] for r in rows))
    return keys[0] if len(keys) == 1 else None


def find_job_by_thread_id(conn: sqlite3.Connection, thread_id: str) -> str | None:
    """The job_key of the most recent job_conversations row already using
    this thread_id, if any. Empty/blank thread_id never matches (some
    senders omit it) — deliberately not treated as a wildcard."""
    if not thread_id:
        return None
    row = conn.execute(
        "SELECT job_key FROM job_conversations WHERE thread_id = ? ORDER BY occurred_at DESC LIMIT 1",
        (thread_id,),
    ).fetchone()
    return row["job_key"] if row else None


# Multi-tenant ATS transactional-email domains: `no-reply@ashbyhq.com` and
# `no-reply@us.greenhouse-mail.io` send "thank you for applying"/"application
# update" receipts on behalf of MANY unrelated employers using that ATS —
# unlike a company's own custom-domain ATS sender (e.g. a Workday instance
# at a specific employer's own domain), which legitimately stays 1:1 with
# one job forever. Found live 2026-07-22: both were still under
# `_BROADCAST_SENDER_JOB_COUNT_THRESHOLD` (only 1 distinct job on file so
# far each) yet already mismatched a real "Thank you for applying to Valon"
# receipt onto an unrelated NextPatient lead purely because NextPatient's
# receipt from the same shared address happened to be filed first — the
# count-based guard alone can't catch a multi-tenant domain before it's
# accumulated enough distinct jobs to cross the threshold. Checked by exact
# domain suffix, not substring, so this can never over-match a company's own
# subdomain that merely contains one of these as a substring.
# LinkedIn and the job boards are multi-tenant the same way: every
# notification, digest and alert comes from a shared address, and one stub
# lead holding e.g. messages-noreply@linkedin.com caught every later LinkedIn
# notification (2026-10-22). LinkedIn's per-thread uuid@reply.linkedin.com is
# matched before this check.
_GENERIC_RELAY_DOMAINS = frozenset(
    {
        "ashbyhq.com",
        "greenhouse-mail.io",
        "linkedin.com",
        "talent.com",
        "adzuna.com",
        "adzunajobs.com",
        "jobcase.com",
        # JobHat (2026-12-15): jobs@pmail.jobhat.com sat on one "Marriott /
        # Stay At Home Position" stub, and 199 unrelated JobHat/Jobcase
        # alerts (BYU, the Church, Intermountain …) were matched onto it.
        "jobhat.com",
        "joblookup.com",
        "ziprecruiter.com",
        "glassdoor.com",
        "theladders.com",
    }
)


def _is_generic_relay_domain(email: str) -> bool:
    domain = email.rsplit("@", 1)[-1] if "@" in email else ""
    return any(domain == d or domain.endswith(f".{d}") for d in _GENERIC_RELAY_DOMAINS)


# Threshold for `find_job_by_contact_email`'s broadcast-sender guard below.
# Found live 2026-07-22 dry-running triage_imap_inbox.py against
# shawn.becker@spexture.com's real inbox: `GENERIC_RELAY_ADDRESSES` only ever
# covered 3 known LinkedIn addresses by hand, but the exact same failure mode
# (one address on file as "the contact" for an old lead, then matching EVERY
# later unrelated message onto that one job — see GENERIC_RELAY_ADDRESSES'
# own docstring) turned out to be much more widespread: `jobalerts-
# noreply@linkedin.com` alone was already a job_contacts.email on 478
# distinct jobs, `jobs@my.theladders.com` on 109, etc. — every one of them a
# bulk job-board/ATS notification sender, not a real recruiter. A real human
# recruiter pitching the same candidate for a second or even third distinct
# role is plausible; a query confirmed a clean gap in the real data between
# genuine recruiters (max 2 distinct jobs for any human-looking address) and
# every bulk sender (6 and climbing, most in the dozens-to-hundreds). This
# threshold check makes the guard self-maintaining — it does not need a new
# address added to GENERIC_RELAY_ADDRESSES by hand every time a new job board
# starts emailing job alerts.
_BROADCAST_SENDER_JOB_COUNT_THRESHOLD = 3


def find_job_by_contact_email(conn: sqlite3.Connection, email: str) -> str | None:
    """The job_key of a job_contacts row already on file for this email
    address, across ALL jobs (unlike add_job_contact's dedupe check, which
    is scoped to one job_key). If the same address is a contact on more
    than one job (e.g. a recruiter who's pitched you twice for different
    roles), the most recently contacted one wins — better than refusing to
    guess, since Tier 2/3 would have even less to go on.

    Returns None without matching at all if this address is already on file
    across `_BROADCAST_SENDER_JOB_COUNT_THRESHOLD`+ distinct jobs — see that
    constant's docstring. A real recruiter's own address should never
    accumulate that many distinct jobs; only a shared bulk-sender address
    does, and matching one of those to "whichever job was most recently
    contacted" is close to a random guess.
    """
    email = (email or "").strip().lower()
    if not email or is_own_address(email):
        return None
    if is_linkedin_thread_reply_address(email):
        # Per-thread bridge — unique, match via linkedin_reply_to only.
        row = conn.execute(
            "SELECT job_key FROM job_contacts WHERE lower(linkedin_reply_to) = ? "
            "ORDER BY last_contacted_at DESC LIMIT 1",
            (email,),
        ).fetchone()
        return row["job_key"] if row else None
    if _is_generic_relay_domain(email):
        return None
    distinct_jobs = conn.execute(
        "SELECT COUNT(DISTINCT job_key) AS n FROM job_contacts WHERE lower(email) = ?", (email,)
    ).fetchone()["n"]
    if distinct_jobs >= _BROADCAST_SENDER_JOB_COUNT_THRESHOLD:
        return None
    row = conn.execute(
        "SELECT job_key FROM job_contacts WHERE lower(email) = ? ORDER BY last_contacted_at DESC LIMIT 1",
        (email,),
    ).fetchone()
    return row["job_key"] if row else None


def is_communication_seen(conn: sqlite3.Connection, message_id: str) -> bool:
    """True if `message_id` has already been handled by any path that
    touches communications: the recruiter-inbox triage flow
    (processed_messages), a resolved-or-unmatched conversation
    (job_conversations.message_id), or a prior comms scan that already
    parked it (unmatched_messages). scripts/scan_communications.py checks
    this before matching so a re-run never double-logs the same message."""
    for table, column in (
        ("processed_messages", "message_id"),
        ("job_conversations", "message_id"),
        ("unmatched_messages", "message_id"),
    ):
        row = conn.execute(f"SELECT 1 FROM {table} WHERE {column} = ?", (message_id,)).fetchone()
        if row is not None:
            return True
    return False


# LinkedIn's per-conversation link, present in nearly every InMail /
# message-reply notification. Stable across every notification about one
# conversation, unlike the email thread id (each notification is its own
# email thread) or the From address (a shared relay).
# LinkedIn's notification emails link through ``linkedin.com/comm/messaging/...``;
# links copied from the site have no ``comm/``. Both name the same conversation.
_LINKEDIN_THREAD_RE = re.compile(r"linkedin\.com/(?:comm/)?messaging/thread/([A-Za-z0-9_\-=%]+)")

# The Gmail-API and IMAP readers both ingest the same notification under
# different ids (hex vs imap:<Message-ID>), and detected_at is scan time, so
# the two copies can land a deferred cycle or two apart.
_SAME_EMAIL_WINDOW = timedelta(hours=3)


def linkedin_thread_key(text: str) -> str:
    """The LinkedIn conversation id named in `text`, or '' if none.

    A notification's message preview can cut its first link short
    ("…thread/2-MzdkOTEx…"); when a later link in the text is the same id in
    full, that full id is returned."""
    ids = _LINKEDIN_THREAD_RE.findall(text or "")
    if not ids:
        return ""
    first = ids[0]
    return max((i for i in ids if i.startswith(first)), key=len)


def _normalized_subject(subject: str) -> str:
    return re.sub(r"\W+", " ", (subject or "").lower()).strip()


def _is_same_email(a: sqlite3.Row | dict, b: sqlite3.Row | dict) -> bool:
    """Same sender, same subject, detected within `_SAME_EMAIL_WINDOW` —
    the fallback for notifications without a LinkedIn conversation link."""
    if (a["from_address"] or "").strip().lower() != (b["from_address"] or "").strip().lower():
        return False
    subject = _normalized_subject(a["subject"])
    if not subject or subject != _normalized_subject(b["subject"]):
        return False
    ta, tb = _parse_iso(a["detected_at"]), _parse_iso(b["detected_at"])
    return ta is not None and tb is not None and abs(ta - tb) <= _SAME_EMAIL_WINDOW


def _same_conversation(a: sqlite3.Row | dict, b: sqlite3.Row | dict) -> bool:
    ka = linkedin_thread_key(a["body_text"])
    if ka and ka == linkedin_thread_key(b["body_text"]):
        return True
    return _is_same_email(a, b)


def find_unmatched_conversation_rows(
    conn: sqlite3.Connection, row: sqlite3.Row | dict, *, open_only: bool = True
) -> list[sqlite3.Row]:
    """Other unmatched_messages rows in the same conversation as `row`: the
    same LinkedIn conversation link, or the same email ingested twice.
    `open_only` limits to rows still in the queue (not resolved, dismissed,
    or superseded)."""
    clauses = ["message_id != ?"]
    if open_only:
        clauses += [
            "resolved_at IS NULL",
            "(dismissed_at IS NULL OR dismissed_at = '')",
            "(superseded_by IS NULL OR superseded_by = '')",
        ]
    candidates = conn.execute(
        f"SELECT * FROM unmatched_messages WHERE {' AND '.join(clauses)}",
        (row["message_id"],),
    ).fetchall()
    return [c for c in candidates if _same_conversation(row, c)]


def linkedin_thread_holders(conn: sqlite3.Connection, thread_key: str = "") -> dict[str, set[str]]:
    """Live leads holding each LinkedIn conversation link, keyed by
    conversation id: a logged conversation or a resolved unmatched message
    whose text carries the link. `thread_key` limits the scan to that one
    conversation. Deleted leads never count."""
    pattern = f"%linkedin.com/%messaging/thread/{thread_key}%"
    holders: dict[str, set[str]] = {}
    for sql in (
        "SELECT job_key, body_text FROM job_conversations WHERE body_text LIKE ?",
        "SELECT resolved_job_key, body_text FROM unmatched_messages "
        "WHERE resolved_job_key IS NOT NULL AND body_text LIKE ?",
    ):
        for (job_key, body) in conn.execute(sql, (pattern,)):
            key = linkedin_thread_key(body)
            if job_key and key and (not thread_key or key == thread_key):
                holders.setdefault(key, set()).add(job_key)
    if not holders:
        return {}
    live = {r[0] for r in conn.execute("SELECT normalized_key FROM job_leads WHERE deleted_at IS NULL")}
    return {key: keys & live for key, keys in holders.items() if keys & live}


def find_job_by_linkedin_thread(conn: sqlite3.Connection, thread_key: str) -> str | None:
    """The job_key already holding this LinkedIn conversation (a logged
    conversation or a resolved unmatched message), only when exactly one
    live job does. A recruiter pitching two roles in one conversation is
    left for a human."""
    if not thread_key:
        return None
    live = linkedin_thread_holders(conn, thread_key).get(thread_key, set())
    return next(iter(live)) if len(live) == 1 else None


def record_unmatched_message(conn: sqlite3.Connection, msg: UnmatchedMessage) -> None:
    """Park a communication that couldn't be matched to any job. Idempotent
    on message_id (INSERT OR IGNORE) — a re-scan that finds the same
    unresolved message again is a no-op rather than an error.

    Keeps one open row per conversation: older open rows in the same
    conversation are marked superseded by this one. A second copy of an
    email that was already dismissed or resolved inherits that outcome
    instead of reopening the queue.

    Never parks mail sent to a non-lead tag (`NON_LEAD_TAGS`), nor an
    automated job-alert digest (`is_job_alert_digest`, MAT-9)."""
    if is_non_lead_forward(getattr(msg, "to_address", "")):
        return
    if is_job_alert_digest(msg.from_address, msg.subject, msg.body_text):
        return
    cur = conn.execute(
        """
        INSERT OR IGNORE INTO unmatched_messages (
            message_id, thread_id, direction, from_address, to_address,
            subject, body_text, detected_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            msg.message_id,
            msg.thread_id,
            msg.direction,
            msg.from_address,
            msg.to_address,
            msg.subject,
            msg.body_text,
            msg.detected_at,
        ),
    )
    if cur.rowcount:
        row = get_unmatched_message(conn, msg.message_id)
        closed_copy = next(
            (
                r
                for r in find_unmatched_conversation_rows(conn, row, open_only=False)
                if _is_same_email(row, r) and (r["resolved_at"] or r["dismissed_at"])
            ),
            None,
        )
        if closed_copy is not None:
            conn.execute(
                """
                UPDATE unmatched_messages
                   SET resolved_job_key = ?, resolved_at = ?, dismissed_at = ?
                 WHERE message_id = ?
                """,
                (
                    closed_copy["resolved_job_key"],
                    closed_copy["resolved_at"],
                    closed_copy["dismissed_at"],
                    msg.message_id,
                ),
            )
        else:
            supersede_unmatched_rows(
                conn,
                [r["message_id"] for r in find_unmatched_conversation_rows(conn, row)],
                by=msg.message_id,
                commit=False,
            )
    conn.commit()


def supersede_unmatched_rows(
    conn: sqlite3.Connection, message_ids: list[str], *, by: str, commit: bool = True
) -> None:
    """Mark `message_ids` superseded by `by`, re-pointing anything that was
    already superseded by one of them so every chain ends at an open row."""
    ids = [m for m in message_ids if m and m != by]
    if not ids:
        return
    placeholders = ",".join("?" for _ in ids)
    conn.execute(
        f"UPDATE unmatched_messages SET superseded_by = ? WHERE superseded_by IN ({placeholders})",
        (by, *ids),
    )
    conn.execute(
        f"UPDATE unmatched_messages SET superseded_by = ? WHERE message_id IN ({placeholders})",
        (by, *ids),
    )
    if commit:
        conn.commit()


def _superseded_ids(conn: sqlite3.Connection, message_id: str) -> list[str]:
    return [
        r[0]
        for r in conn.execute(
            "SELECT message_id FROM unmatched_messages WHERE superseded_by = ?", (message_id,)
        )
    ]


def get_unmatched_message(conn: sqlite3.Connection, message_id: str) -> sqlite3.Row | None:
    return conn.execute(
        "SELECT * FROM unmatched_messages WHERE message_id = ?", (message_id,)
    ).fetchone()


def list_unmatched_messages(
    conn: sqlite3.Connection,
    *,
    include_resolved: bool = False,
    include_dismissed: bool = False,
    include_superseded: bool = False,
) -> list[sqlite3.Row]:
    clauses: list[str] = []
    if not include_resolved:
        clauses.append("resolved_at IS NULL")
    if not include_dismissed:
        # Pre-migration DBs may lack the column briefly; _apply_migrations
        # runs on connect(), so this is safe for callers using connect().
        clauses.append("(dismissed_at IS NULL OR dismissed_at = '')")
    if not include_superseded:
        clauses.append("(superseded_by IS NULL OR superseded_by = '')")
    # Rows parked before NON_LEAD_TAGS existed (the first +political batch).
    clauses.extend(f"COALESCE(to_address, '') NOT LIKE '%{tag}%'" for tag in NON_LEAD_TAGS)
    where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
    return list(
        conn.execute(f"SELECT * FROM unmatched_messages {where} ORDER BY detected_at DESC")
    )


def dismiss_unmatched_message(
    conn: sqlite3.Connection, message_id: str, *, when: str | None = None
) -> None:
    """Park an unmatched InMail as dismissed (LinkedIn reply card), along
    with the rows it superseded. Idempotent."""
    stamp = when or utc_now_iso()
    for mid in [message_id, *_superseded_ids(conn, message_id)]:
        conn.execute(
            """
            UPDATE unmatched_messages
               SET dismissed_at = COALESCE(dismissed_at, ?)
             WHERE message_id = ?
            """,
            (stamp, mid),
        )
    conn.commit()


def dismiss_linkedin_reply(
    conn: sqlite3.Connection,
    *,
    kind: str,
    message_id: str = "",
    normalized_key: str = "",
    when: str | None = None,
) -> str:
    """Record that Shawn replied to (or dismissed) a LinkedIn pitch card.

    - kind=lead: append an outbound `job_conversations` row so the LinkedIn
      reply queue drops the card (it filters out leads with any outbound).
    - kind=unmatched: stamp `dismissed_at` so the unmatched park + queue
      both drop it.

    When a lead dismiss also carries a message_id still sitting unmatched,
    that unmatched row is dismissed too. Returns a short status string.
    """
    stamp = when or utc_now_iso()
    kind = (kind or "").strip().lower()
    if kind == "lead":
        key = (normalized_key or "").strip()
        if not key:
            raise ValueError("normalized_key is required for kind=lead")
        row = conn.execute(
            "SELECT 1 FROM job_leads WHERE normalized_key = ? AND deleted_at IS NULL",
            (key,),
        ).fetchone()
        if row is None:
            raise ValueError(f"Lead not found: {key!r}")
        synthetic_id = f"dismissed:{message_id or key}"
        already = conn.execute(
            "SELECT 1 FROM job_conversations WHERE message_id = ?",
            (synthetic_id,),
        ).fetchone()
        if already is None:
            add_job_conversation(
                conn,
                JobConversation(
                    job_key=key,
                    message_id=synthetic_id,
                    channel="linkedin",
                    direction="outbound",
                    summary="Marked replied (pending-actions)",
                    occurred_at=stamp,
                    body_text=(
                        "Shawn dismissed this LinkedIn reply card from pending-actions "
                        "after sending the qualifying reply (or choosing not to chase)."
                    ),
                ),
            )
        if message_id:
            dismiss_unmatched_message(conn, message_id, when=stamp)
        return f"lead:{key}"
    if kind == "unmatched":
        mid = (message_id or "").strip()
        if not mid:
            raise ValueError("message_id is required for kind=unmatched")
        row = get_unmatched_message(conn, mid)
        if row is not None:
            dismiss_unmatched_message(conn, mid, when=stamp)
            return f"unmatched:{mid}"
        # Card may be a lead whose conversation message_id was never parked
        # unmatched (common after heuristic promote), or the HTML/URL path
        # mangled an imap:<…> id. Prefer lead dismiss over a hard failure.
        lead_row = conn.execute(
            """
            SELECT job_key FROM job_conversations
             WHERE message_id = ?
             ORDER BY id DESC LIMIT 1
            """,
            (mid,),
        ).fetchone()
        if lead_row is not None:
            return dismiss_linkedin_reply(
                conn,
                kind="lead",
                message_id=mid,
                normalized_key=lead_row["job_key"],
                when=stamp,
            )
        if normalized_key:
            return dismiss_linkedin_reply(
                conn,
                kind="lead",
                message_id=mid,
                normalized_key=normalized_key,
                when=stamp,
            )
        # Idempotent no-op: already gone / never stored — don't alert the user.
        return f"unmatched-missing:{mid}"
    raise ValueError(f"kind must be 'lead' or 'unmatched', got {kind!r}")


def mark_package_sent(
    conn: sqlite3.Connection,
    normalized_key: str,
    *,
    when: str | None = None,
    channel: str = "email",
) -> str:
    """Record that Shawn sent the résumé package — moves lead into Wait.

    Logs an outbound `job_conversations` row (idempotent via synthetic
    message_id). That sets `awaiting_response_since`, which is what the
    Contact priority Wait stage reads. Prefer this for LinkedIn sends;
    Gmail Sent-folder scans with `--include-sent` often cover email
    automatically on the next cycle.
    """
    key = (normalized_key or "").strip()
    if not key:
        raise ValueError("normalized_key is required")
    row = conn.execute(
        "SELECT 1 FROM job_leads WHERE normalized_key = ? AND deleted_at IS NULL",
        (key,),
    ).fetchone()
    if row is None:
        raise ValueError(f"Lead not found: {key!r}")
    stamp = when or utc_now_iso()
    synthetic_id = f"package-sent:{key}"
    already = conn.execute(
        "SELECT 1 FROM job_conversations WHERE message_id = ?",
        (synthetic_id,),
    ).fetchone()
    if already is None:
        ch = (channel or "email").strip().lower()
        if ch not in ("email", "linkedin", "other", "call"):
            ch = "email"
        add_job_conversation(
            conn,
            JobConversation(
                job_key=key,
                message_id=synthetic_id,
                channel=ch,
                direction="outbound",
                summary="Sent résumé package (pending-actions Mark sent)",
                occurred_at=stamp,
                body_text=(
                    "Shawn marked the résumé/cover package as sent from pending-actions. "
                    "Awaiting recruiter reply."
                ),
            ),
        )
    else:
        set_awaiting_response(conn, key, True, when=stamp)
    return f"package-sent:{key}"


def resolve_unmatched_message(
    conn: sqlite3.Connection,
    message_id: str,
    job_key: str,
    *,
    contact_name: str = "",
    contact_email: str = "",
    contact_phone: str = "",
    contact_role: str = "recruiter",
    when: str | None = None,
) -> int:
    """Turn a parked `unmatched_messages` row into a real JobContact +
    JobConversation on `job_key` (scripts/resolve_communication.py's write
    side), then stamp resolved_job_key/resolved_at on the original row —
    kept, not deleted, as an audit trail of what was once unmatched and how
    it got resolved. Returns the new JobConversation's id.

    Raises ValueError if `message_id` isn't a known unmatched message (call
    `get_unmatched_message` first if you need to distinguish "already
    resolved" from "never existed")."""
    row = get_unmatched_message(conn, message_id)
    if row is None:
        raise ValueError(f"no unmatched_messages row for message_id={message_id!r}")

    fallback_address = row["from_address"] if row["direction"] == "inbound" else ""
    if fallback_address and fallback_address.strip().lower() in GENERIC_RELAY_ADDRESSES:
        fallback_address = ""
    if not contact_name and (contact_email or fallback_address):
        contact_name = sender_name(contact_email or fallback_address, row["body_text"] or "")
    contact_id = None
    if contact_name or contact_email or contact_phone or fallback_address:
        contact_id = add_job_contact(
            conn,
            JobContact(
                job_key=job_key,
                name=contact_name,
                email=contact_email or fallback_address,
                phone=contact_phone,
                role=contact_role,
                source_message_id=message_id,
            ),
        )

    conversation_id = add_job_conversation(
        conn,
        JobConversation(
            job_key=job_key,
            contact_id=contact_id,
            message_id=message_id,
            channel="email",
            direction=row["direction"],
            summary=row["subject"] or "(resolved communication)",
            occurred_at=row["detected_at"] or utc_now_iso(),
            thread_id=row["thread_id"] or "",
            body_text=row["body_text"] or "",
        ),
    )

    stamp = when or utc_now_iso()
    conn.execute(
        "UPDATE unmatched_messages SET resolved_job_key = ?, resolved_at = ? WHERE message_id = ?",
        (job_key, stamp, message_id),
    )
    for mid in _superseded_ids(conn, message_id):
        conn.execute(
            "UPDATE unmatched_messages SET resolved_job_key = ?, resolved_at = ? "
            "WHERE message_id = ? AND resolved_at IS NULL",
            (job_key, stamp, mid),
        )
    conn.commit()
    return conversation_id


# --- Rejection cooldown / disqualification --------------------------------
# A company that just rejected someone for a specific role re-posting (or a
# different recruiter re-surfacing) that exact same role within a short
# window is, in practice, not worth re-spending an LLM evaluation (or a
# human's attention) on — pipeline/triage.py checks this before running the
# two-tier review pipeline for a role and short-circuits straight to a
# "pass" verdict when it fires.
DEFAULT_REJECTION_COOLDOWN_DAYS = 90


def _parse_iso(ts: str | None) -> datetime | None:
    if not ts:
        return None
    try:
        dt = datetime.fromisoformat(ts)
    except ValueError:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def find_recent_rejection(
    conn: sqlite3.Connection,
    company: str,
    title: str,
    *,
    within_days: int = DEFAULT_REJECTION_COOLDOWN_DAYS,
    now: str | None = None,
) -> sqlite3.Row | None:
    """The most recent `status = 'rejected'` job_leads row fuzzy-matching
    (company, title) whose `rejected_at` falls within the last `within_days`
    days, or None if there isn't one.

    Uses the same AUTO_MATCH_THRESHOLD bar as find_matching_job() (an exact
    normalized_key always wins outright; otherwise both company and title
    similarity must clear 0.92) — deliberately strict, since a false
    positive here silently disqualifies what might be a genuinely new,
    separate opening at the same company rather than a re-post/re-outreach
    for the one that was already declined.
    """
    now_dt = _parse_iso(now) or datetime.now(timezone.utc)
    cutoff = now_dt - timedelta(days=within_days)
    exact_key = normalize_key(company, title)

    best: tuple[float, sqlite3.Row] | None = None
    for row in conn.execute(
        "SELECT * FROM job_leads WHERE status = 'rejected' AND rejected_at IS NOT NULL"
    ):
        rejected_at = _parse_iso(row["rejected_at"])
        if rejected_at is None or rejected_at < cutoff:
            continue
        if row["normalized_key"] == exact_key:
            return row
        combined = min(_company_ratio(company, row["company"]), _ratio(title, row["title"]))
        if combined >= AUTO_MATCH_THRESHOLD and (best is None or combined > best[0]):
            best = (combined, row)
    return best[1] if best else None


def update_llm_evaluation(conn: sqlite3.Connection, normalized_key: str, evaluation) -> None:
    """Persist an llm_apply.EvaluationResult onto a stored lead — including the
    full JD-review data (job_summary/dealbreaker_checks/skills_alignment/flags/
    framing_guidance), not just verdict+rationale, so `render_jd_review()` can
    be reconstructed later purely from the DB (see list_leads.py --show-review)."""
    metrics = evaluation.metrics
    conn.execute(
        """
        UPDATE job_leads
        SET llm_verdict = ?,
            llm_match_pct = ?,
            llm_job_summary = ?,
            llm_dealbreaker_notes = ?,
            llm_skills_alignment = ?,
            llm_flags = ?,
            llm_rationale = ?,
            llm_framing_guidance = ?,
            llm_structural_verdict = ?,
            llm_next_step = ?,
            llm_cover_letter_strategy = ?,
            llm_interview_prep = ?,
            llm_eval_input_tokens = ?,
            llm_eval_output_tokens = ?,
            llm_eval_cost_usd = ?,
            llm_evaluated_at = ?
        WHERE normalized_key = ?
        """,
        (
            evaluation.verdict,
            evaluation.match_pct,
            evaluation.job_summary,
            json.dumps(evaluation.dealbreaker_checks),
            json.dumps(evaluation.skills_alignment),
            json.dumps(evaluation.flags),
            evaluation.rationale,
            json.dumps(evaluation.framing_guidance),
            evaluation.structural_verdict,
            evaluation.next_step,
            evaluation.cover_letter_strategy,
            json.dumps(evaluation.interview_prep),
            metrics.input_tokens if metrics else None,
            metrics.output_tokens if metrics else None,
            metrics.cost_usd if metrics else None,
            utc_now_iso(),
            normalized_key,
        ),
    )
    conn.commit()
