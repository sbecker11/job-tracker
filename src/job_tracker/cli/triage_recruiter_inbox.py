"""CLI: triage the recruiter-inbox — classify, extract, resolve JD, LLM-score
(+ auto-generate a résumé/cover letter on a "pursue" verdict), then relabel
the source Gmail message PURSUE / SKIP / NEEDS_REVIEW and archive it.

This is a different, higher-stakes command than `run_pipeline.py`: it
requires the `gmail.modify` OAuth scope (one-time consent — see
`job_tracker.email.gmail_reader.get_gmail_service_writable`) and, unless
`--dry-run` is given, both spends money on the Anthropic API for every
message it touches and mutates the mailbox (label + archive). It only ever
looks at mail comms-migration has already labeled `Category/recruiter_job`
on the default recruiting-funnel account, and skips anything this repo has
already triaged (tracked in `processed_messages` and by the `JobTracker/*`
labels themselves, so a message is never double-billed or double-labeled)
unless `--force` is given — e.g. re-running everything already parked in
`JobTracker/NEEDS_REVIEW` after a classifier fix, in which case the stale
outcome label is replaced rather than stacked.

`DEFAULT_QUERY` deliberately does NOT require `in:inbox` (2026-07-18 fix —
before this, it did). Root-cause investigation that day found 374
`Category/recruiter_job`-labeled messages on this account, 100% already
archived (0 in the inbox) — comms-migration's own archive-safeguard for
this account (`classifier.actions.NEVER_ARCHIVE_CATEGORIES_BY_ACCOUNT`) was
verified working correctly end-to-end via a live test, so the archiving
isn't coming from any code in this pipeline; most likely cause is ordinary
inbox triage (skimming/bulk-archiving job-alert digest mail before this
script ever sees it). Whatever the cause, an `in:inbox`-scoped query turns
that into a silent, permanent dead end — this repo's own `-label:JobTracker/*`
exclusions already prevent reprocessing already-triaged mail, so dropping
`in:inbox` costs nothing and closes the gap. This makes the default query's
behavior consistent with other archived-mail pickup; the default query already
does not require `in:inbox` for that reason.

Every triaged message gets a JobTracker/* outcome label, but archiving
(removing INBOX) is conditional for one case: a message that also carries
the recruiting account's own Gmail-filter "Job-Digests" label only gets
archived if extraction was judged complete (see
`pipeline.triage.MessageTriageResult.extraction_complete`) — otherwise it's
labeled but left visible in the inbox, since silently filing away a digest
that wasn't fully picked apart is worse than a bit of inbox clutter.

Existing-lead short-circuit (2026-07-22): comms-migration can re-label a
*reply* within an ongoing recruiter conversation `Category/recruiter_job`
just as readily as a brand-new job alert (e.g. a scheduling note or a
follow-up question quoting the original JD) — before this fix, such a
reply went through the exact same fresh classify -> extract -> LLM-score
path as a brand-new posting, and a plain-text reply with no JD in it
usually extracted nothing, landing on SKIP (job-tracker's own classifier
reading it as NOISE) or NEEDS_REVIEW — either way, stamping a fresh,
unrelated outcome onto an already-tracked lead's ongoing thread instead of
recording it as what it actually is: another message in a conversation
that's already being tracked. Real example: a DIRECTV thread via recruiter
Cole Keener ended up carrying both JobTracker/NEEDS_REVIEW *and*
JobTracker/SKIP simultaneously, from two different messages in the same
thread triaged independently on two different runs.

The fix: before running the fresh triage pipeline on a message, check
`pipeline.comms_match.match_message_to_job`'s free Tier-1/Tier-2 matches
(thread id or sender email already on file for a tracked job — no LLM
spend). A match means this is a continuation of an existing, already-
tracked lead, whatever its current status/verdict — it gets recorded as a
`JobContact`/`JobConversation` against that lead (same mechanics
`cli/scan_communications.py` already uses for LinkedIn replies) and
labeled `JobTracker/Linked` + archived, without ever touching that lead's
verdict or running a fresh classify/extract/LLM-score pass. Only messages
with no thread/contact match at all — genuinely new, independent content —
go through the normal PURSUE/SKIP/NEEDS_REVIEW triage below. `DEFAULT_QUERY`
excludes `JobTracker/Linked` for the same reason it excludes the three
outcome labels: once a message is linked, there's nothing left to redo.

LinkedIn personal-reply routing (2026-08-01): `hit-reply@` /
`inmail-hit-reply@` messages that land on `Category/recruiter_job` (via
comms-migration subject heuristics) must NOT run through `triage_message`.
That path often extracts nothing → NEEDS_REVIEW with empty `lead_keys`,
records `processed_messages`, and permanently blocks
`scan_communications` via `is_communication_seen`. Instead, those senders
are handed to `scan_communications._scan_one` (same stub-lead / park /
link path IMAP already uses). `DEFAULT_QUERY` also excludes
`JobTracker/NeedsFollowup` so parked InMails aren't re-listed forever.
"""

from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path

from job_tracker.cli.scan_communications import (
    _scan_one as _scan_linkedin_message,
    is_linkedin_personal_reply_sender,
    is_reclaimable_linkedin_poison,
)
from job_tracker.email import gmail_writer
from job_tracker.email.gmail_reader import (
    KNOWN_ACCOUNTS,
    GmailQuotaExceeded,
    default_credentials_path,
    default_token_path,
    defer_gmail_quota,
    fetch_message,
    get_gmail_service,
    get_gmail_service_writable,
    list_message_ids,
)
from job_tracker.pipeline.comms_match import MatchOutcome, match_message_to_job
from job_tracker.pipeline.llm_apply import DEFAULT_MODEL, DEFAULT_OUTPUT_ROOT
from job_tracker.pipeline.llm_extract import DEFAULT_MODEL as DEFAULT_LLM_EXTRACT_MODEL
from job_tracker.pipeline.llm_interview import extract_interview_details_llm
from job_tracker.pipeline.contact_intake import record_message_contact
from job_tracker.pipeline.models import JobConversation, UnmatchedMessage
from job_tracker.pipeline.pending_workflow import skip_on_pass_verdict
from job_tracker.pipeline.self_forward import picked_listing_text, repeat_lead
from job_tracker.pipeline.post_application import (
    PostApplicationLabel,
    apply_post_application_signal,
    classify_post_application,
)
from job_tracker.pipeline.store import (
    DEFAULT_DB_PATH,
    DEFAULT_REJECTION_COOLDOWN_DAYS,
    add_job_conversation,
    advance_status,
    connect,
    find_matching_job,
    is_communication_seen,
    is_lead_pick,
    is_job_alert_digest,
    is_own_sent_message,
    is_non_lead_forward,
    is_self_forward,
    processed_at,
    record_message_processed,
    record_unmatched_message,
    update_llm_evaluation,
    upsert_lead,
)
from job_tracker.pipeline.triage import (
    DEFAULT_MAX_LLM_EXTRACTED_ROLES,
    NEEDS_REVIEW,
    PURSUE,
    SKIP,
    effective_verdict,
    triage_message,
    triage_self_forward,
)

DEFAULT_QUERY = (
    "label:Category/recruiter_job -label:Category/political -label:Category/github_error "
    "-label:JobTracker/PURSUE -label:JobTracker/SKIP -label:JobTracker/NEEDS_REVIEW "
    "-label:JobTracker/Linked -label:JobTracker/NeedsFollowup"
)

# The recruiting account's own Gmail filter (not this repo) stamps this
# label on LinkedIn/job-board digest mail (see comms-migration's
# routing-inventory.md). For a message that also carries it, archiving is
# gated on `MessageTriageResult.extraction_complete` (2026-07-07 fix): a
# digest that wasn't fully picked apart should stay visible in the inbox
# rather than silently disappearing as if it had been fully handled — see
# chat history for the incident that prompted this (3 job-alert messages
# found archived by something other than this repo, having never actually
# been triaged at all).
JOB_DIGESTS_LABEL_NAME = "Job-Digests"

_OUTCOME_LABELS = {
    PURSUE: gmail_writer.PURSUE_LABEL,
    SKIP: gmail_writer.SKIP_LABEL,
    NEEDS_REVIEW: gmail_writer.NEEDS_REVIEW_LABEL,
}


def _link_existing_conversation(
    conn,
    service,
    message,
    outcome,
    linked_label_id: str | None,
    *,
    dry_run: bool,
    use_llm_fallback: bool = False,
    llm_extraction_model: str = DEFAULT_LLM_EXTRACT_MODEL,
    llm_extract_client=None,
) -> None:
    """A message matched (via `pipeline.comms_match`) to an existing,
    already-tracked job by thread id or contact email — record it as
    another `JobContact`/`JobConversation` against that job (mirroring
    `cli/scan_communications.py`'s inbound handling) and label it
    `JobTracker/Linked`, without touching the lead's verdict or spending
    anything on a fresh classify/extract/LLM-score pass. See module
    docstring's "Existing-lead short-circuit" section for why this exists."""
    print(f"\n[LINKED] {message.subject}  <{message.from_address}>  ({message.id})")
    print(f"  matched an existing job via {outcome.tier}: {outcome.reason}")
    if dry_run:
        print("  (dry run — no Gmail label/archive applied, no conversation stored)")
        return

    # Real recruiter name/email/phone often sit in the message's own
    # signature block even though `From:` is frequently a generic relay
    # address — see pipeline/signature.py. Never record a generic relay
    # address as *the* contact (poisons future thread/contact matching).
    contact_id = record_message_contact(conn, outcome.job_key, message)
    # Post-application signal detection (2026-07-22): this reply may itself
    # be a rejection, an application-received confirmation, or an interview
    # invite for the lead it's linked to — see pipeline/post_application.py.
    post_app = classify_post_application(message.combined_text)
    conversation_summary = message.subject
    if post_app.label == PostApplicationLabel.INTERVIEW_INVITE and use_llm_fallback:
        details = extract_interview_details_llm(message, model=llm_extraction_model, client=llm_extract_client)
        if details is not None and not details.is_empty:
            conversation_summary = details.as_summary()
    post_app_action = apply_post_application_signal(
        conn, outcome.job_key, post_app, message_id=message.id, email_text=message.combined_text
    )
    if post_app_action:
        print(f"  post-application signal: {post_app_action}")

    add_job_conversation(
        conn,
        JobConversation(
            job_key=outcome.job_key,
            contact_id=contact_id,
            message_id=message.id,
            channel="email",
            direction="inbound",
            summary=conversation_summary,
            thread_id=message.thread_id,
            rfc_message_id=message.rfc_message_id,
            body_text=_stored_body(message),
        ),
    )
    if linked_label_id is not None:
        gmail_writer.label_and_archive(service, message.id, linked_label_id, archive=True)


def _single_role_thread_fields(message, result) -> dict:
    """Thread id, Message-Id and body for a new lead's first conversation, so
    a reply on that thread finds it (MAT-4). Left off for a digest that names
    several roles: one thread can't point at all of them."""
    if len(result.roles) != 1:
        return {}
    return {
        "thread_id": message.thread_id,
        "rfc_message_id": message.rfc_message_id,
        "body_text": _stored_body(message),
    }


def _stored_body(message) -> str:
    """What a conversation keeps of a message: a forwarded job alert keeps
    only the picked job's lines (ING-1e), anything else its full text."""
    if is_self_forward(message.from_address, message.subject):
        picked = picked_listing_text(message)
        if picked:
            return picked
    return message.combined_text


def _print_result(result, *, dry_run: bool) -> None:
    print(f"\n[{result.outcome}] {result.subject}  <{result.from_address}>  ({result.message_id})")
    print(f"  classifier: {result.classifier_label}  —  {result.reason}")
    for role_outcome in result.roles:
        # `evaluation` (the full LLM review) is only populated once the free
        # rule-based pass clears `should_run_llm_review`'s gate — a role can
        # still reach a PURSUE/SKIP verdict on the rule-based score alone
        # (see triage.effective_verdict), so fall back to `no_llm_score`
        # here rather than assuming `evaluation` is always set. Bug found
        # 2026-07-18 running a backfill triage over previously-archived
        # recruiter_job mail: crashed on the first LLM-fallback-scored digest
        # role that never cleared the LLM-review gate.
        ev = role_outcome.package.evaluation or role_outcome.package.no_llm_score
        print(f"    {role_outcome.lead.title} @ {role_outcome.lead.company}: {ev.verdict.upper()} ({ev.match_pct:.0f}%)")
        if role_outcome.package.jd_path:
            print(f"      folder:       {role_outcome.package.jd_path.parent}")
        review = role_outcome.package.full_llm_review_path or role_outcome.package.no_llm_review_path
        if review:
            print(f"      review:       {review}")
        if role_outcome.package.resume_path:
            print(f"      resume:       {role_outcome.package.resume_path}")
            print(f"      cover letter: {role_outcome.package.cover_letter_path}")
        if role_outcome.package.warnings:
            print(f"      \u26a0 warnings: {role_outcome.package.warnings}")
    if dry_run:
        print("  (dry run — no Gmail label/archive applied, no lead stored)")


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(
        description="Triage Category/recruiter_job mail: LLM-score each JD, auto-generate a "
        "résumé/cover letter on 'pursue', then relabel PURSUE/SKIP/NEEDS_REVIEW and archive."
    )
    ap.add_argument("--query", default=DEFAULT_QUERY, help=f"Gmail search query (default: {DEFAULT_QUERY!r})")
    ap.add_argument(
        "--inbox-batch-message-cap",
        type=int,
        default=None,
        help=(
            "Max messages to start this run (Gmail list fetch + loop cap). "
            "Combined with --inbox-batch-wall-budget-secs: stop when either bound is hit."
        ),
    )
    ap.add_argument(
        "--inbox-batch-wall-budget-secs",
        type=int,
        default=None,
        help=(
            "Soft wall-clock budget for this run (seconds). Before each new message, if "
            "elapsed time has reached this budget, stop cleanly (exit 0) and leave remaining "
            "mail for the next cycle. Does not HALT the schedule. Omit for no time budget."
        ),
    )
    ap.add_argument("--newer-than", type=int, metavar="DAYS")
    ap.add_argument("--db", type=Path, default=DEFAULT_DB_PATH)
    ap.add_argument("--model", default=DEFAULT_MODEL, help=f"Anthropic model id/alias (default: {DEFAULT_MODEL})")
    ap.add_argument(
        "--output-root",
        type=Path,
        default=DEFAULT_OUTPUT_ROOT,
        help=f"Résumé/cover-letter output root (default: {DEFAULT_OUTPUT_ROOT})",
    )
    ap.add_argument(
        "--no-generate",
        action="store_true",
        help="Score with the LLM but never generate a résumé/cover letter, even on a pursue verdict",
    )
    ap.add_argument("--offline", action="store_true", help="Skip live ATS lookups; score against email body text only")
    ap.add_argument(
        "--llm-fallback",
        action="store_true",
        help=(
            "For link-only-digest mail (and any SINGLE_JD/MULTI_JD_IN_BODY message the regex "
            "extractor can't parse), fall back to one cheap, cached LLM call per message to pull "
            "out every job listing before giving up to NEEDS_REVIEW. Costs real money per digest "
            "(capped per-message extraction call, cached by message_id) and, for however many "
            "roles it finds (up to --max-llm-extracted-roles), one additional full JD Match "
            "Framework evaluation each — same as any other extracted role."
        ),
    )
    ap.add_argument(
        "--llm-extraction-model",
        default=DEFAULT_LLM_EXTRACT_MODEL,
        help=f"Anthropic model id/alias for the extraction fallback (default: {DEFAULT_LLM_EXTRACT_MODEL})",
    )
    ap.add_argument(
        "--max-llm-extracted-roles",
        type=int,
        default=DEFAULT_MAX_LLM_EXTRACTED_ROLES,
        help=(
            "Cap on how many LLM-extracted roles from one digest get evaluated (top N by "
            f"extraction confidence) — bounds worst-case Sonnet spend on one email (default: "
            f"{DEFAULT_MAX_LLM_EXTRACTED_ROLES})"
        ),
    )
    ap.add_argument(
        "--rejection-cooldown-days",
        type=int,
        default=DEFAULT_REJECTION_COOLDOWN_DAYS,
        help=(
            "Auto-disqualify (skip straight to a 'pass' verdict, no LLM spend) a role whose "
            "exact (company, title) was already confirmed rejected (status='rejected') within "
            f"this many days (default: {DEFAULT_REJECTION_COOLDOWN_DAYS}). Set to 0 to disable."
        ),
    )
    ap.add_argument(
        "--dry-run",
        action="store_true",
        help="Score and print what would happen, but never touch Gmail (no label/archive) or write to the DB",
    )
    ap.add_argument(
        "--force",
        action="store_true",
        help=(
            "Re-triage messages even if processed_messages already has a row for them "
            "(e.g. re-running NEEDS_REVIEW mail — label:JobTracker/NEEDS_REVIEW, since it's "
            "already archived — after a classifier fix). Replaces any stale JobTracker/* "
            "outcome label with the freshly computed one instead of stacking both."
        ),
    )
    ap.add_argument(
        "--force-since",
        metavar="ISO8601_TIMESTAMP",
        help=(
            "Resume an interrupted --force batch (e.g. after killing a hung run) without "
            "re-billing whatever it already got through: reprocess a message unless its "
            "processed_messages row's processed_at is already >= this timestamp. Must match "
            "the stored format exactly (UTC with +00:00 offset, e.g. 2026-07-07T03:09:17+00:00 "
            "— models.utc_now_iso()'s output). Implies --force; use instead of --force, not with it."
        ),
    )
    ap.add_argument(
        "--account",
        choices=KNOWN_ACCOUNTS,
        help="Triage a named account other than the default recruiting funnel "
        "(credentials/token under ~/.config/job-tracker/<account>/). "
        "No extra accounts are registered — personal_hub / scbboston@gmail.com "
        "is left untouched. The default query already does not require "
        "`in:inbox` (see DEFAULT_QUERY).",
    )
    ap.add_argument("--credentials", type=Path, default=None)
    ap.add_argument("--token", type=Path, default=None)
    ap.add_argument("--json", action="store_true", help="Emit machine-readable JSON instead of a report")
    args = ap.parse_args(argv)

    credentials_path = args.credentials or default_credentials_path(args.account)
    if args.dry_run:
        # Scoring-only preview never mutates the mailbox — no reason to force
        # the separate, one-time-consent write token just to look.
        token_path = args.token or default_token_path(args.account)
        service = get_gmail_service(credentials_path, token_path, account=args.account)
    else:
        token_path = args.token or default_token_path(args.account, writable=True)
        service = get_gmail_service_writable(credentials_path, token_path, account=args.account)

    query = args.query
    if args.newer_than:
        query = f"{query} newer_than:{args.newer_than}d"
    try:
        message_ids = list_message_ids(service, query=query, limit=args.inbox_batch_message_cap)
    except GmailQuotaExceeded as exc:
        return defer_gmail_quota("triage_recruiter_inbox list", exc=exc)

    if not message_ids:
        print("No messages matched the query.", file=sys.stderr)
        return 0

    conn = connect(args.db)
    postings_cache: dict[str, list] = {}
    results = []
    skipped_already_processed = 0
    linked_to_existing_count = 0
    errored_message_ids: list[str] = []
    stopped_for_wall_budget = False
    batch_started_at = time.monotonic()

    # Resolve every outcome label id once up front (not just the one this
    # message ends up with) so a --force re-triage can strip a stale
    # JobTracker/* label left over from a prior run instead of stacking a
    # second outcome label alongside it.
    outcome_label_ids: dict[str, str] = {}
    job_digests_label_id: str | None = None
    linked_label_id: str | None = None
    linkedin_label_ids: dict[str, str] | None = None
    linkedin_handled_count = 0
    deferred_forward_ids: list[str] = []
    try:
        if not args.dry_run:
            outcome_label_ids = {
                outcome: gmail_writer.get_or_create_label(service, label) for outcome, label in _OUTCOME_LABELS.items()
            }
            job_digests_label_id = gmail_writer.find_label_id(service, JOB_DIGESTS_LABEL_NAME)
            linked_label_id = gmail_writer.get_or_create_label(service, gmail_writer.LINKED_LABEL)
            linkedin_label_ids = {
                "linked": linked_label_id,
                "needs_followup": gmail_writer.get_or_create_label(service, gmail_writer.NEEDS_FOLLOWUP_LABEL),
                "remove": list(outcome_label_ids.values()),
            }

        # Dual bound: message list is already capped by inbox_batch_message_cap;
        # wall budget stops mid-list cleanly so a heavy LLM batch does not trip
        # recruiting-automation's hard step_stall_kill (HALT).
        for message_id in message_ids:
            if args.inbox_batch_wall_budget_secs is not None:
                elapsed = time.monotonic() - batch_started_at
                if elapsed >= args.inbox_batch_wall_budget_secs:
                    print(
                        f"Stopping: inbox_batch_wall_budget_secs "
                        f"({args.inbox_batch_wall_budget_secs}s) reached after {elapsed:.0f}s; "
                        f"remaining messages deferred to next run.",
                        file=sys.stderr,
                    )
                    stopped_for_wall_budget = True
                    break
            if not args.dry_run:
                if args.force_since:
                    last_processed = processed_at(conn, message_id)
                    if last_processed is not None and last_processed >= args.force_since:
                        skipped_already_processed += 1
                        continue
                elif not args.force and is_communication_seen(conn, message_id):
                    # Allow reclaim of LinkedIn InMails wrongly parked as
                    # NEEDS_REVIEW with empty lead_keys (see module docstring).
                    if not is_reclaimable_linkedin_poison(conn, message_id):
                        skipped_already_processed += 1
                        continue

            try:
                message = fetch_message(service, message_id)

                # Shawn's own sent mail (Sent copies share the thread's
                # Category label). scan_communications --include-sent logs it
                # as outbound; it is never a recruiter reply (REQUIREMENTS ING-1).
                # His forwards still go through triage.
                # A posting he pasted into mail to +leads is input (ING-1f).
                if is_own_sent_message(message.from_address, message.subject) and not is_lead_pick(
                    message.to_address
                ):
                    print(f"\n[OWN] {message.subject}  <{message.from_address}>  ({message_id}) — your own message, skipped")
                    skipped_already_processed += 1
                    continue

                # Forwards to a non-lead tag (+political, +github, ...) are
                # classifier feedback or GitHub mail, never a lead (2026-12-18).
                if is_non_lead_forward(message.to_address):
                    print(f"\n[NOT A LEAD] {message.subject}  ({message_id}) — sent to a non-lead tag, skipped")
                    skipped_already_processed += 1
                    continue

                # A posting Shawn forwarded to himself is his pick (ING-1c).
                # It needs a live JD lookup, so --offline leaves it untouched
                # (no label, no processed row) for the next live run.
                self_forward = is_self_forward(message.from_address, message.subject)
                if self_forward and args.offline:
                    print(f"\n[FORWARD] {message.subject}  ({message_id}) — Shawn's pick; left for the next live run")
                    deferred_forward_ids.append(message_id)
                    continue

                # LinkedIn personal-reply path (2026-08-01) — never run
                # triage_message on hit-reply@ / inmail-hit-reply@. See
                # module docstring. Skips when scan/comms already handled it
                # (conversation or unmatched park), unless reclaimable poison.
                if is_linkedin_personal_reply_sender(message.from_address):
                    if (
                        not args.dry_run
                        and not args.force
                        and is_communication_seen(conn, message_id)
                        and not is_reclaimable_linkedin_poison(conn, message_id)
                    ):
                        skipped_already_processed += 1
                        continue
                    scan_result = _scan_linkedin_message(
                        conn,
                        service,
                        message_id,
                        direction="inbound",
                        use_llm_fallback=args.llm_fallback,
                        llm_model=args.llm_extraction_model,
                        dry_run=args.dry_run,
                        output_root=args.output_root,
                        label_ids=linkedin_label_ids,
                    )
                    print(
                        f"\n[LINKEDIN] {scan_result.get('subject', message.subject)}  "
                        f"<{message.from_address}>  ({message_id})"
                    )
                    print(f"  {scan_result.get('tier')}: {scan_result.get('reason')}")
                    print(f"  -> {scan_result.get('action') or '(dry run)'}")
                    linkedin_handled_count += 1
                    continue

                # Existing-lead short-circuit — see module docstring. A free
                # (no LLM spend) thread-id/contact-email match means this is
                # a continuation of an already-tracked lead's conversation,
                # not a new posting to independently classify/score/verdict.
                # A self-forward's From is Shawn, so only its poster and
                # role can say which lead it repeats (ING-1c).
                if self_forward:
                    repeat = repeat_lead(conn, message)
                    link_outcome = (
                        MatchOutcome(repeat[0], "self_forward_repeat", repeat[1])
                        if repeat
                        else MatchOutcome(None, "unmatched")
                    )
                else:
                    link_outcome = match_message_to_job(conn, message, direction="inbound")
                if link_outcome.matched:
                    _link_existing_conversation(
                        conn,
                        service,
                        message,
                        link_outcome,
                        linked_label_id,
                        dry_run=args.dry_run,
                        use_llm_fallback=args.llm_fallback,
                        llm_extraction_model=args.llm_extraction_model,
                    )
                    linked_to_existing_count += 1
                    continue

                if self_forward:
                    result = triage_self_forward(
                        message,
                        model=args.model,
                        generate=not args.no_generate,
                        output_root=args.output_root,
                        postings_cache=postings_cache,
                        conn=conn,
                        rejection_cooldown_days=args.rejection_cooldown_days,
                    )
                    if result.extraction_issue:
                        print(f"\n[ERROR] {message_id}: {result.extraction_issue}", file=sys.stderr)
                    # No posting in it, but still a person's message (ING-1d):
                    # match it to a lead as the poster's own mail, else park it
                    # as unmatched so it becomes a Clarify card.
                    poster = result.forwarded_message
                    if poster is not None:
                        poster_outcome = match_message_to_job(conn, poster, direction="inbound")
                        if poster_outcome.matched:
                            _link_existing_conversation(
                                conn,
                                service,
                                poster,
                                poster_outcome,
                                linked_label_id,
                                dry_run=args.dry_run,
                                use_llm_fallback=args.llm_fallback,
                                llm_extraction_model=args.llm_extraction_model,
                            )
                            linked_to_existing_count += 1
                            continue
                        if is_job_alert_digest(poster.from_address, poster.subject, poster.combined_text):
                            # A job alert with no picked job and nobody to
                            # answer is not a card (MAT-9).
                            print(f"  [DIGEST] forwarded job alert from {poster.from_address} not parked (MAT-9)")
                        else:
                            if not args.dry_run:
                                record_unmatched_message(
                                    conn,
                                    UnmatchedMessage(
                                        message_id=poster.id,
                                        thread_id=poster.thread_id,
                                        direction="inbound",
                                        from_address=poster.from_address,
                                        to_address=poster.to_address,
                                        subject=poster.subject,
                                        body_text=poster.combined_text,
                                    ),
                                )
                            print(f"  [UNMATCHED] forward from {poster.from_address} parked for Clarify (ING-1d)")
                else:
                    result = triage_message(
                        message,
                        model=args.model,
                        generate=not args.no_generate,
                        output_root=args.output_root,
                        resolve_full_jd=not args.offline,
                        postings_cache=postings_cache,
                        use_llm_extraction_fallback=args.llm_fallback,
                        llm_extraction_model=args.llm_extraction_model,
                        max_llm_extracted_roles=args.max_llm_extracted_roles,
                        conn=conn,
                        rejection_cooldown_days=args.rejection_cooldown_days,
                    )
            except GmailQuotaExceeded as exc:
                # Do not skip-and-continue: every remaining messages.get
                # would 403 too. Break the batch; next hour retries.
                raise
            except Exception as exc:
                # One bad message (a timed-out API call, a transient Gmail
                # 5xx, ...) must not take the whole batch down with it —
                # there's no cheap way to resume mid-batch otherwise, and a
                # large --force re-triage run can take hours. Left off
                # JobTracker/* and processed_messages entirely (unlike a
                # normal NEEDS_REVIEW outcome) so the next run — with or
                # without --force — picks it back up automatically.
                print(f"\n[ERROR] {message_id}: {exc!r} — skipping, will retry next run", file=sys.stderr)
                errored_message_ids.append(message_id)
                continue

            results.append(result)
            _print_result(result, dry_run=args.dry_run)

            if args.dry_run:
                continue

            lead_keys = []

            # Rejection-for-an-untracked-thread fallback (2026-07-31):
            # Label.REJECTION always short-circuits pipeline.triage._decide()
            # straight to SKIP with no lead-matching at all (see triage.py's
            # _SKIP_LABELS) — correct for a genuinely content-free rejection,
            # but wrong when the free Tier-1/2 match above already failed
            # (no thread/contact on file — the common case for an ATS-only
            # relationship where the candidate never emailed anyone directly)
            # even though a real, already-applied lead exists for it. Verified
            # live 2026-07-31: Pattern, Solace, Lightspeed DMS, Kiddom, and
            # OpenTeams rejections all sat silently unprocessed for exactly
            # this reason until backfilled by hand. Worth one paid LLM
            # extraction call here specifically — rejections are rare enough,
            # and each one is a real lifecycle event worth spending on, unlike
            # the free-only match attempted for every message above.
            if result.classifier_label == "rejection" and args.llm_fallback:
                fallback_outcome = match_message_to_job(
                    conn, message, direction="inbound", use_llm_fallback=True, llm_model=args.llm_extraction_model
                )
                if fallback_outcome.matched:
                    post_app = classify_post_application(message.combined_text)
                    post_app_action = apply_post_application_signal(
                        conn, fallback_outcome.job_key, post_app, message_id=message.id, email_text=message.combined_text
                    )
                    if post_app_action:
                        print(f"    post-application signal (rejection fallback match): {post_app_action}")
                    add_job_conversation(
                        conn,
                        JobConversation(
                            job_key=fallback_outcome.job_key,
                            message_id=message.id,
                            channel="email",
                            direction="inbound",
                            summary=result.subject,
                            thread_id=message.thread_id,
                            rfc_message_id=message.rfc_message_id,
                            body_text=message.combined_text,
                        ),
                    )
                    lead_keys.append(fallback_outcome.job_key)

            for role_outcome in result.roles:
                upsert_lead(conn, role_outcome.lead)
                key = role_outcome.lead.normalized_key
                lead_keys.append(key)
                # Bug fix (2026-07-07): upsert_lead() only writes the base
                # verdict/rationale columns — without this, the full JD
                # review (match_pct, dealbreaker checks, skills alignment,
                # flags, framing guidance) computed by generate_package()
                # above was silently discarded instead of landing in the
                # llm_* columns update_llm_evaluation() exists precisely to
                # fill in.
                #
                # Bug fix (2026-07-18): a role can reach its verdict on the
                # free rule-based score alone without ever clearing
                # `should_run_llm_review`'s gate (see triage.effective_verdict)
                # — `evaluation` stays None for those, and update_llm_evaluation
                # unconditionally dereferences `evaluation.metrics`, which
                # crashed the *entire* batch (not just one message) partway
                # through a 176-message backfill over previously archived
                # mail. upsert_lead() above already persisted the rule-based
                # verdict/rationale, so there's nothing left to backfill here.
                if role_outcome.package.evaluation is not None:
                    update_llm_evaluation(conn, key, role_outcome.package.evaluation)

                # UC-2 (docs/JOB_CRM_VISION.md): does this (company, title)
                # fuzzy-match a *different* job we already track? If so, this
                # is likely the same role via a second recruiter — attach the
                # contact/conversation there instead of only under the new
                # lead's own key, so "multiple recruiters, same job" shows up
                # as one job with several contacts rather than looking like
                # two unrelated leads.
                job_key = key
                match = find_matching_job(conn, role_outcome.lead.company, role_outcome.lead.title)
                if match and match.normalized_key != key:
                    job_key = match.normalized_key
                    print(
                        f"    \u26a0 looks like the same role as an existing job "
                        f"({match.company} / {match.title}, already tracked) — "
                        f"linking this contact there instead of a new job"
                    )

                contact_id = record_message_contact(
                    conn,
                    job_key,
                    message,
                    message_id=message_id,
                    read_signature=len(result.roles) == 1,
                )
                add_job_conversation(
                    conn,
                    JobConversation(
                        job_key=job_key,
                        contact_id=contact_id,
                        message_id=message_id,
                        direction="inbound",
                        summary=result.subject,
                        **_single_role_thread_fields(message, result),
                    ),
                )

                # Advance the lead's lifecycle stage (models.LEAD_STAGES) —
                # "package_generated" implies "pursued" already happened,
                # so it's the only stamp needed on a pursue-and-generated
                # lead; everything past this point (applied, interviewing,
                # offered, ...) is a human reporting real-world progress via
                # `list_leads.py --set-status`, not something triage infers.
                #
                # Bug fix (2026-07-07): a digest fans out into multiple roles,
                # each independently LLM-scored, but `result.outcome` is the
                # *message*-level decision ("at least one role scored
                # pursue" per triage._decide_outcome) — using it here stamped
                # EVERY role from a pursue-worthy digest as "pursued", even
                # siblings whose own verdict was "pass". Each lead's own
                # per-role verdict is the correct signal. A "review" verdict
                # here deliberately leaves the lead at "new" — that specific
                # role wasn't confidently decided either way, even though a
                # sibling role's "pursue" may have earned the message
                # JobTracker/PURSUE.
                #
                # Bug fix (2026-07-18): `role_outcome.package.evaluation` is
                # None for a role that never cleared the LLM-review gate —
                # use triage.effective_verdict's rule-based fallback instead
                # of dereferencing `.evaluation.verdict` directly (this was
                # the third of three crashes from the same root cause found
                # in one 176-message backfill run).
                role_verdict = effective_verdict(role_outcome.package)
                if role_outcome.package.resume_path is not None:
                    advance_status(conn, key, "package_generated")
                elif role_verdict == "pursue":
                    advance_status(conn, key, "pursued")
                elif role_verdict == "pass" and result.is_pick:
                    print("    kept open: Shawn forwarded this posting himself")
                elif role_verdict == "pass":
                    # LIFE-8: a lead with an unanswered personal recruiter
                    # message keeps its status and stays in Clarify.
                    if not skip_on_pass_verdict(conn, key):
                        print("    kept open as a low match: a recruiter's personal message is unanswered")

            label_id = outcome_label_ids[result.outcome]
            stale_label_ids = [lid for outcome, lid in outcome_label_ids.items() if outcome != result.outcome]
            is_job_digest = job_digests_label_id is not None and job_digests_label_id in message.label_ids
            should_archive = result.extraction_complete or not is_job_digest
            gmail_writer.label_and_archive(
                service, message_id, label_id, remove_label_ids=stale_label_ids, archive=should_archive
            )
            if is_job_digest and not should_archive:
                print(
                    f"    \u26a0 Job-Digests message left in the inbox — extraction wasn't complete "
                    f"({result.extraction_issue or 'possible truncation'}); labeled "
                    f"{_OUTCOME_LABELS[result.outcome]} but not archived"
                )
            record_message_processed(
                conn,
                message_id,
                outcome=result.outcome,
                subject=result.subject,
                from_address=result.from_address,
                lead_keys=lead_keys,
                label_applied=_OUTCOME_LABELS[result.outcome],
                archived=should_archive,
            )
    except GmailQuotaExceeded as exc:
        remaining = max(0, len(message_ids) - skipped_already_processed - linked_to_existing_count - linkedin_handled_count - len(results) - len(errored_message_ids))
        defer_gmail_quota(
            "triage_recruiter_inbox",
            processed=len(results),
            remaining=remaining,
            exc=exc,
        )
    finally:
        conn.close()

    if skipped_already_processed:
        print(f"\n(skipped {skipped_already_processed} message(s) already triaged in a prior run)", file=sys.stderr)

    if stopped_for_wall_budget:
        print(
            "\n(stopped early for inbox_batch_wall_budget_secs — exit 0; schedule should keep running)",
            file=sys.stderr,
        )

    if linked_to_existing_count:
        print(
            f"\n(linked {linked_to_existing_count} message(s) to an existing tracked lead via thread/contact "
            "match — recorded as a conversation, not re-triaged)",
            file=sys.stderr,
        )

    if linkedin_handled_count:
        print(
            f"\n(routed {linkedin_handled_count} LinkedIn hit-reply/inmail message(s) through "
            "scan_communications — never through triage_message)",
            file=sys.stderr,
        )

    if deferred_forward_ids:
        print(
            f"\n({len(deferred_forward_ids)} forward(s) from Shawn left for the next live run — "
            "they need a live JD lookup): " + ", ".join(deferred_forward_ids),
            file=sys.stderr,
        )

    if errored_message_ids:
        print(
            f"\n({len(errored_message_ids)} message(s) errored and were left untouched — "
            f"re-run (no --force needed) to retry just these): {', '.join(errored_message_ids)}",
            file=sys.stderr,
        )

    if args.json:
        print(
            json.dumps(
                [
                    {
                        "message_id": r.message_id,
                        "subject": r.subject,
                        "from": r.from_address,
                        "outcome": r.outcome,
                        "reason": r.reason,
                        "classifier_label": r.classifier_label,
                        "roles": [
                            {
                                "company": ro.lead.company,
                                "title": ro.lead.title,
                                # Bug fix (2026-07-18): the fourth spot this exact
                                # session found the same `evaluation is None` crash
                                # (a role can reach its verdict on the rule-based
                                # score alone — see triage.effective_verdict) —
                                # this one only fires with --json, so it slipped
                                # past everything upstream and blew up only after
                                # the entire real batch had already finished.
                                "verdict": effective_verdict(ro.package),
                                "match_pct": ro.package.evaluation.match_pct
                                if ro.package.evaluation is not None
                                else ro.package.no_llm_score.match_pct,
                                "jd_path": str(ro.package.jd_path) if ro.package.jd_path else None,
                                "review_path": str(
                                    ro.package.full_llm_review_path or ro.package.no_llm_review_path
                                )
                                if (ro.package.full_llm_review_path or ro.package.no_llm_review_path)
                                else None,
                                "resume_path": str(ro.package.resume_path) if ro.package.resume_path else None,
                                "cover_letter_path": str(ro.package.cover_letter_path)
                                if ro.package.cover_letter_path
                                else None,
                                "warnings": ro.package.warnings,
                            }
                            for ro in r.roles
                        ],
                    }
                    for r in results
                ],
                indent=2,
            )
        )

    counts = {PURSUE: 0, SKIP: 0, NEEDS_REVIEW: 0}
    for r in results:
        counts[r.outcome] += 1
    print(
        f"\nProcessed {len(results)} message(s): "
        f"{counts[PURSUE]} PURSUE, {counts[SKIP]} SKIP, {counts[NEEDS_REVIEW]} NEEDS_REVIEW",
        file=sys.stderr,
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
