"""CLI: archive recruiter communications the main triage flow never sees.

Background (2026-07-17): `triage_recruiter_inbox.py` only ever reads mail
comms-migration has labeled `Category/recruiter_job`. LinkedIn "Message
replied: ..." notifications — the actual back-and-forth on an existing
recruiter conversation — are deliberately routed to `Category/social`
instead (a standing rule in comms-migration/rules/rules.yaml, kept that way
on purpose so ordinary InMail traffic doesn't clutter the job funnel). The
side effect: those replies were invisible to job-tracker entirely — no
JobContact, no JobConversation, nothing — even when they contained real
signal (e.g. a recruiter confirming W2 and naming the end client). This
command is the fix: it scans specifically for that traffic (plus your own
outgoing replies, once they're linkable) and archives it against the right
job using `pipeline/comms_match.py`'s tiered matching, without touching
Gmail labels or the recruiter_job funnel at all.

Scope, deliberately conservative:
  - Inbound: only `hit-reply@linkedin.com` / `inmail-hit-reply@linkedin.com`
    — the two LinkedIn addresses that carry the actual message text (unlike
    `messaging-digest-noreply@`'s "X just messaged you" stubs, which have
    nothing to match or archive beyond a first name).
  - Outbound (`--include-sent`, opt-in): Sent-folder messages that match
    Tier 1 (thread id or recipient already known) ONLY. An unmatched
    outbound message is not parked in the unmatched queue — Sent folders
    carry plenty of non-recruiting mail, and parking every unrecognized
    outgoing email would flood the review queue with noise. It is also not
    marked seen, so every run retries it and logs it as soon as its thread
    or recipient is known, until it ages out of `--newer-than`. Inbound unmatched mail IS parked, since the sender
    addresses above are unambiguously recruiting-related by construction.

Writes to Gmail too, as of 2026-07-19 — see "Gmail labeling" below. Before
that this command was read-only against Gmail entirely; it still writes
nothing to a message's *content*, only two new labels distinct from
`gmail_writer`'s PURSUE/SKIP/NEEDS_REVIEW trio, and only ever to the exact
messages this scan itself touches. Besides that, this only ever writes to
`var/leads.db` (and, for the two cases described below, the matching job's
folder under `--output-root`).

Gmail labeling (2026-07-19): the whole point of `triage_recruiter_inbox.py`
relabeling `Category/recruiter_job` mail is so the mailbox owner can
eventually trust Gmail's own label state enough to stop reviewing recruiting
mail directly — but that only works end-to-end if EVERY category of
recruiting traffic gets a trustworthy label, and this command's traffic
(`Category/social` LinkedIn replies) previously got none at all: a fully
archived, perfectly-linked reply looked identical in the inbox to one still
sitting unprocessed. Now, every inbound message this scan can actually
resolve gets `JobTracker/Linked` and is archived (INBOX removed) — fully
captured, nothing left to do via Gmail. Every inbound message that gets
parked in the unmatched queue instead gets `JobTracker/NeedsFollowup` and is
deliberately left in the inbox (not archived) — it's exactly the traffic
still worth a human's attention, either directly or via
`resolve_communication.py`. Outbound (Sent-folder) messages are never
labeled — Sent isn't something the owner reviews for "still needs my
attention." `--dry-run` skips Gmail writes exactly like it already skips DB
writes.

"No happy path" for extracted leads (2026-07-17 refinement): when Tier 3
extraction (`pipeline/comms_match.py`) finds BOTH a company and a title —
whether it matches an existing job or is brand new — this command:
  1. Saves the raw message as a `.txt` document into that job's folder
     (`communications/Email_<message_id>.txt`) and records it as a
     `JobDocument` (`doc_type="email_txt"`), same convention as
     `export_communications.py`'s ODT export.
  2. Updates the job lead's `jd_text` with whatever the message added — for
     a brand-new lead, that's `role.snippet` (falling back to the whole
     message body); for an existing `status="new"` lead, the excerpt is
     appended if it isn't already in there. A lead a human has already
     triaged (`status` past `"new"`) is left alone, same guard
     `store.upsert_lead` already applies everywhere else.
It deliberately stops there — no ATS lookup, no `no-LLM-review`/
`full-LLM-review` docx, no résumé/cover-letter generation. Those stay a
separate, explicit step (`apply_package.py`, or the next
`render_pending_actions.py` rescore for the free score) so a vague LinkedIn
pitch never silently turns into a fully-reviewed, packaged lead with nobody
having read it.

Contact enrichment (2026-07-17): every matched/linked inbound message also
runs `pipeline/signature.py` against the body to pull a real recruiter
name/email/phone out of the sign-off block, if one's there — the `From:`
header alone is useless for this (always a generic LinkedIn relay
address), and this is the difference between a contact record you can
actually use to follow up and one that's empty.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from job_tracker.email import gmail_writer
from job_tracker.email.gmail_reader import (
    GmailQuotaExceeded,
    default_credentials_path,
    default_token_path,
    defer_gmail_quota,
    fetch_message,
    get_gmail_service,
    get_gmail_service_writable,
    list_message_ids,
    reject_blocked_account,
)
from job_tracker.email.models import EmailMessage, ExtractedRole
from job_tracker.pipeline.comms_match import match_message_to_job
from job_tracker.pipeline.llm_apply import DEFAULT_OUTPUT_ROOT, _job_folder, _safe_filename
from job_tracker.pipeline.llm_extract import DEFAULT_MODEL as DEFAULT_LLM_EXTRACT_MODEL
from job_tracker.pipeline.llm_interview import extract_interview_details_llm
from job_tracker.pipeline.contact_intake import record_message_contact
from job_tracker.pipeline.pitch_match import absorb_linked_copy
from job_tracker.pipeline.models import JobConversation, JobDocument, JobLead, UnmatchedMessage
from job_tracker.pipeline.post_application import (
    PostApplicationLabel,
    apply_post_application_signal,
    classify_post_application,
)
from job_tracker.pipeline.store import (
    DEFAULT_DB_PATH,
    add_job_conversation,
    add_job_document,
    connect,
    get_sibling_titles,
    is_communication_seen,
    is_self_forward,
    record_message_processed,
    record_unmatched_message,
    upsert_lead,
)
from job_tracker.scoring.scorer import score_jd

# The two LinkedIn sender addresses that carry actual message text (a
# fresh InMail, or a "Message replied: ..." notification quoting the
# reply) rather than just a name + a link to go read it on-site.
LINKEDIN_PERSONAL_REPLY_SENDERS = frozenset(
    {"hit-reply@linkedin.com", "inmail-hit-reply@linkedin.com"}
)
DEFAULT_INBOUND_QUERY = "(from:hit-reply@linkedin.com OR from:inmail-hit-reply@linkedin.com)"
# Also Shawn's BCC copies: mail he sends outside the pipeline is BCC'd to the
# recruiting Gmail, where it lands in the inbox rather than Sent.
DEFAULT_SENT_QUERY = "{in:sent from:shawn.becker@spexture.com from:scbboston@gmail.com}"
SELF_FORWARD_ACTION = "skipped (self-forward; triage reads it as a new posting)"


def is_linkedin_personal_reply_sender(address: str) -> bool:
    return (address or "").strip().lower() in LINKEDIN_PERSONAL_REPLY_SENDERS


def is_reclaimable_linkedin_poison(conn, message_id: str) -> bool:
    """True when `triage_recruiter_inbox` already stamped this LinkedIn
    personal-reply message NEEDS_REVIEW with zero leads — the wrong path —
    so this scan should reclaim it. A message already in job_conversations
    or unmatched_messages was handled correctly and must not be reclaimed."""
    if conn.execute("SELECT 1 FROM job_conversations WHERE message_id = ?", (message_id,)).fetchone():
        return False
    if conn.execute("SELECT 1 FROM unmatched_messages WHERE message_id = ?", (message_id,)).fetchone():
        return False
    row = conn.execute(
        "SELECT outcome, from_address, lead_keys FROM processed_messages WHERE message_id = ?",
        (message_id,),
    ).fetchone()
    if row is None:
        return False
    if not is_linkedin_personal_reply_sender(row["from_address"] or ""):
        return False
    if (row["outcome"] or "").upper() != "NEEDS_REVIEW":
        return False
    try:
        keys = json.loads(row["lead_keys"] or "[]")
    except (TypeError, json.JSONDecodeError):
        keys = []
    return not keys


def _save_message_txt(
    conn, *, job_key: str, company: str, title: str, message: EmailMessage, message_id: str, output_root: Path
) -> Path:
    """Archive the raw message as a `.txt` `JobDocument` under this job's
    folder — the filesystem-side half of "save the email as a txt file and
    add it as a new document for that company+title" (2026-07-17). Mirrors
    `export_communications.py`'s ODT export, just per-message and plain text
    instead of one consolidated on-demand ODT."""
    multi_lead = len(get_sibling_titles(conn, company, exclude_title=title)) > 0
    job_dir = _job_folder(output_root, company=company, title=title, multi_lead=multi_lead)
    out_path = job_dir / "communications" / f"Email_{_safe_filename(message_id)}.txt"
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(
        "\n".join(
            [
                f"Message-Id: {message_id}",
                f"Thread-Id: {message.thread_id}",
                f"Subject: {message.subject}",
                f"From: {message.from_address}",
                f"To: {message.to_address}",
                "",
                message.combined_text,
            ]
        ),
        encoding="utf-8",
    )
    add_job_document(conn, JobDocument(job_key=job_key, doc_type="email_txt", path_or_url=str(out_path)))
    return out_path


def _update_lead_jd_text(conn, job_key: str, role: ExtractedRole, message: EmailMessage) -> bool:
    """"Attempt to extract job-lead data from the follow-up message and
    update the job-lead as needed" (2026-07-17), for a message that matched
    an EXISTING lead via LLM extraction. Only touches `status="new"` leads —
    identical guard to `store.upsert_lead`'s own "once a human has triaged
    it, stop silently rewriting it" rule. Returns True if the lead was
    actually updated."""
    row = conn.execute(
        "SELECT company, title, status, jd_text FROM job_leads WHERE normalized_key = ?", (job_key,)
    ).fetchone()
    if row is None or row["status"] != "new":
        return False
    excerpt = (role.snippet or message.combined_text or "").strip()
    existing = row["jd_text"] or ""
    if not excerpt or excerpt in existing:
        return False
    merged = f"{existing}\n\n--- Follow-up message excerpt ({message.subject}) ---\n{excerpt}" if existing else excerpt
    score = score_jd(merged)
    upsert_lead(
        conn,
        JobLead(
            company=row["company"],
            title=row["title"],
            source_message_id="",
            source_label="",
            jd_resolved=True,
            jd_source="email_body",
            jd_text=merged,
            match_pct=score.match_pct,
            matched_skills=list(score.matched_skills),
            verdict=score.verdict,
            rationale=list(score.rationale),
            status="new",
        ),
    )
    return True


def _create_lead_from_extraction(conn, role: ExtractedRole, message: EmailMessage, message_id: str) -> str:
    """"If the company and title can be extracted... add it as a new
    document for that company+title - in the DB" (2026-07-17): a brand-new
    stub lead for an `MatchOutcome.is_new_lead_candidate` message —
    deliberately NOT the full "magic path" (no ATS lookup, no LLM review, no
    package) per the same instruction's "no need to go off the happy path."
    Scored with the free rule-based pass only so it shows up honestly in the
    funnel dashboard rather than sitting at the 0.0/"review" defaults until
    the next `render_pending_actions.py` rescore. Returns the new job_key."""
    jd_text = (role.snippet or message.combined_text or "").strip()
    score = score_jd(jd_text) if jd_text else None
    lead = JobLead(
        company=role.company,
        title=role.title,
        source_message_id=message_id,
        source_label="linkedin_message",
        apply_url=role.apply_url,
        extraction_confidence=role.confidence,
        jd_resolved=bool(jd_text),
        jd_source="email_body" if jd_text else "",
        jd_text=jd_text,
        match_pct=score.match_pct if score else 0.0,
        matched_skills=list(score.matched_skills) if score else [],
        verdict=score.verdict if score else "review",
        rationale=list(score.rationale) if score else [f"Created from a LinkedIn message ({message_id}); no JD text yet"],
    )
    upsert_lead(conn, lead)
    return lead.normalized_key


def _header_time(date_header: str) -> str:
    """The Date header as UTC ISO, or "" when missing or unparseable."""
    from datetime import timezone
    from email.utils import parsedate_to_datetime

    try:
        parsed = parsedate_to_datetime(date_header)
    except (TypeError, ValueError, IndexError):
        return ""
    if parsed is None or parsed.tzinfo is None:
        return ""
    return parsed.astimezone(timezone.utc).isoformat(timespec="seconds")


def _scan_one(
    conn,
    service,
    message_id: str,
    *,
    direction: str,
    use_llm_fallback: bool,
    llm_model: str,
    dry_run: bool,
    output_root: Path,
    label_ids: dict[str, str] | None = None,
    llm_extract_client=None,
) -> dict:
    message = fetch_message(service, message_id)
    return scan_message(
        conn,
        message,
        message_id,
        direction=direction,
        use_llm_fallback=use_llm_fallback,
        llm_model=llm_model,
        dry_run=dry_run,
        output_root=output_root,
        label_ids=label_ids,
        llm_extract_client=llm_extract_client,
        service=service,
    )


def scan_message(
    conn,
    message: EmailMessage,
    message_id: str,
    *,
    direction: str,
    use_llm_fallback: bool,
    llm_model: str,
    dry_run: bool,
    output_root: Path,
    label_ids: dict[str, str] | None = None,
    llm_extract_client=None,
    service=None,
) -> dict:
    """Match one already-fetched message to a lead and log it. Shared by the
    Gmail scan above and `scan_spexture_sent` (the Spexture mailbox's Sent
    folder over IMAP). `service` is the Gmail API client and is only used for
    Gmail labeling, which needs `label_ids` too; IMAP callers pass neither."""
    if direction == "outbound" and is_self_forward(message.from_address, message.subject):
        # A posting Shawn forwarded to himself is not a reply (ING-1c);
        # triage_recruiter_inbox makes it a lead.
        return {
            "message_id": message_id,
            "direction": direction,
            "subject": message.subject,
            "from": message.from_address,
            "to": message.to_address,
            "tier": "self_forward",
            "reason": "Shawn's own forward",
            "job_key": None,
            "action": SELF_FORWARD_ACTION,
        }
    outcome = match_message_to_job(
        conn, message, direction=direction, use_llm_fallback=use_llm_fallback, llm_model=llm_model
    )
    result = {
        "message_id": message_id,
        "direction": direction,
        "subject": message.subject,
        "from": message.from_address,
        "to": message.to_address,
        "tier": outcome.tier,
        "reason": outcome.reason,
        "job_key": outcome.job_key,
        "action": "skipped (dry run)" if dry_run else "",
    }
    if dry_run:
        return result

    job_key = outcome.job_key
    if outcome.is_new_lead_candidate:
        job_key = _create_lead_from_extraction(conn, outcome.extracted_role, message, message_id)
        result["job_key"] = job_key
        result["action"] = "new lead created"
    elif (
        outcome.matched
        and outcome.tier in ("llm_company_title", "heuristic_company_title")
        and outcome.extracted_role is not None
    ):
        if _update_lead_jd_text(conn, job_key, outcome.extracted_role, message):
            result["action"] = "linked (+ jd_text updated)"

    if job_key is not None and outcome.tier == "same_pitch":
        absorb_linked_copy(
            conn,
            job_key,
            message_id,
            message.combined_text or "",
            subject=message.subject,
            from_address=message.from_address,
            channel="email",
            output_root=output_root,
        )
        record_message_contact(conn, job_key, message, direction=direction, message_id=message_id)
        result["action"] = "same pasted thread"
    elif job_key is not None:
        contact_id = record_message_contact(conn, job_key, message, direction=direction, message_id=message_id)

        # Post-application signal detection (2026-07-22): a message matched
        # to an existing lead may itself be a rejection, an application-
        # received confirmation, or an interview invite — see
        # pipeline/post_application.py. Inbound only; direction == "outbound"
        # (Shawn's own Sent-folder replies) never carries one of these.
        conversation_summary = message.subject
        post_app_action = ""
        if direction == "inbound":
            post_app = classify_post_application(message.combined_text)
            if post_app.label == PostApplicationLabel.INTERVIEW_INVITE and use_llm_fallback:
                details = extract_interview_details_llm(message, model=llm_model, client=llm_extract_client)
                if details is not None and not details.is_empty:
                    conversation_summary = details.as_summary()
            post_app_action = apply_post_application_signal(
                conn, job_key, post_app, message_id=message_id, email_text=message.combined_text
            )

        conversation = JobConversation(
            job_key=job_key,
            contact_id=contact_id,
            message_id=message_id,
            channel="email",
            direction=direction,
            summary=conversation_summary,
            thread_id=message.thread_id,
            rfc_message_id=message.rfc_message_id,
            body_text=message.combined_text,
        )
        sent_at = _header_time(message.date)
        if sent_at:
            conversation.occurred_at = sent_at
        add_job_conversation(conn, conversation)
        if not result["action"]:
            result["action"] = "linked"
        if post_app_action:
            result["action"] += f" ({post_app_action})"

        # "save the email as a txt file... for that company+title" only
        # applies once BOTH company and title were extracted — a bare
        # thread-id/contact-email match (no fresh extraction) has nothing
        # new to archive beyond what's already in job_conversations.body_text.
        if outcome.tier in (
            "llm_company_title",
            "llm_new_lead",
            "heuristic_company_title",
            "heuristic_new_lead",
        ):
            # Use the lead's own canonical company/title, not the LLM's raw
            # extracted text — for a fuzzy Tier-3a match those can differ
            # slightly (e.g. "Clevanoo" vs. "Clevanoo LLC"), and `_job_folder`
            # derives its path from the string given, so anything but the
            # canonical value would archive this .txt into a NEW, wrong
            # folder disconnected from that job's existing JD/résumé/review.
            job_row = conn.execute(
                "SELECT company, title FROM job_leads WHERE normalized_key = ?", (job_key,)
            ).fetchone()
            txt_path = _save_message_txt(
                conn, job_key=job_key, company=job_row["company"], title=job_row["title"],
                message=message, message_id=message_id, output_root=output_root,
            )
            result["action"] += f" (+ archived {txt_path.name})"
    elif direction == "inbound":
        record_unmatched_message(
            conn,
            UnmatchedMessage(
                message_id=message_id,
                thread_id=message.thread_id,
                direction=direction,
                from_address=message.from_address,
                to_address=message.to_address,
                subject=message.subject,
                body_text=message.combined_text,
            ),
        )
        result["action"] = "parked (unmatched)"
    else:
        result["action"] = "deferred (unmatched outbound; retried next run)"

    # Gmail labeling (2026-07-19) — see module docstring. Inbound only:
    # Sent-folder messages are never labeled, and `label_ids` is None
    # entirely in `--dry-run` (see `main()`), so this whole block is a
    # no-op there, matching the DB writes it's already skipping.
    #
    # Strip any stale JobTracker/PURSUE|SKIP|NEEDS_REVIEW ids when present
    # (2026-08-01): reclaiming a LinkedIn InMail that the recruiter-job
    # triage path wrongly parked as NEEDS_REVIEW would otherwise leave both
    # labels stacked.
    if direction == "inbound" and label_ids:
        remove_ids = list(label_ids.get("remove") or [])
        if job_key is not None:
            gmail_writer.label_and_archive(
                service, message_id, label_ids["linked"], remove_label_ids=remove_ids, archive=True
            )
            record_message_processed(
                conn,
                message_id,
                outcome="LINKED",
                subject=message.subject,
                from_address=message.from_address,
                lead_keys=[job_key],
                label_applied=gmail_writer.LINKED_LABEL,
                archived=True,
            )
        else:
            gmail_writer.label_and_archive(
                service,
                message_id,
                label_ids["needs_followup"],
                remove_label_ids=remove_ids,
                archive=False,
            )
            record_message_processed(
                conn,
                message_id,
                outcome="NEEDS_FOLLOWUP",
                subject=message.subject,
                from_address=message.from_address,
                lead_keys=[],
                label_applied=gmail_writer.NEEDS_FOLLOWUP_LABEL,
                archived=False,
            )
    return result


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(
        description="Archive recruiter communications (LinkedIn message replies, and optionally your own "
        "Sent-folder replies) against the right tracked job — see module docstring for why this exists "
        "as a separate command from triage_recruiter_inbox.py."
    )
    ap.add_argument("--db", type=Path, default=DEFAULT_DB_PATH)
    ap.add_argument("--inbound-query", default=DEFAULT_INBOUND_QUERY)
    ap.add_argument("--newer-than", type=int, default=14, metavar="DAYS", help="Default: 14")
    ap.add_argument("--limit", type=int, help="Max messages to scan per direction")
    ap.add_argument(
        "--include-sent",
        action="store_true",
        help="Also scan the Sent folder for outbound replies (Tier-1 thread/contact match only — see module docstring)",
    )
    ap.add_argument("--sent-query", default=DEFAULT_SENT_QUERY)
    ap.add_argument(
        "--llm-fallback",
        action="store_true",
        help="For inbound mail with no thread/contact match, fall back to one cached LLM call per message "
        "to extract a company/title and fuzzy-match it against existing jobs before giving up to the "
        "unmatched queue. Costs real money per message (haiku-tier, cached by message_id).",
    )
    ap.add_argument("--llm-extraction-model", default=DEFAULT_LLM_EXTRACT_MODEL)
    ap.add_argument(
        "--output-root",
        type=Path,
        default=DEFAULT_OUTPUT_ROOT,
        help="Where a new lead's/matched lead's archived .txt message and folder live (default: "
        f"{DEFAULT_OUTPUT_ROOT}) — only touched when a company+title pair is actually extracted",
    )
    ap.add_argument("--account", default=None)
    ap.add_argument("--credentials", type=Path, default=None)
    ap.add_argument("--token", type=Path, default=None)
    ap.add_argument(
        "--dry-run",
        action="store_true",
        help="Print what would happen; never write to the DB or to Gmail (no labels/archiving)",
    )
    ap.add_argument("--json", action="store_true")
    args = ap.parse_args(argv)

    try:
        reject_blocked_account(args.account)
    except ValueError as exc:
        print(str(exc), file=sys.stderr)
        return 2

    credentials_path = args.credentials or default_credentials_path(args.account)
    label_ids: dict[str, str] | None = None
    if args.dry_run:
        # Scoring-only preview never mutates the mailbox — no reason to force
        # the separate, one-time-consent write token just to look.
        token_path = args.token or default_token_path(args.account)
        service = get_gmail_service(credentials_path, token_path, account=args.account)
    else:
        token_path = args.token or default_token_path(args.account, writable=True)
        service = get_gmail_service_writable(credentials_path, token_path, account=args.account)
        try:
            label_ids = {
                "linked": gmail_writer.get_or_create_label(service, gmail_writer.LINKED_LABEL),
                "needs_followup": gmail_writer.get_or_create_label(service, gmail_writer.NEEDS_FOLLOWUP_LABEL),
                "remove": [
                    gmail_writer.get_or_create_label(service, gmail_writer.PURSUE_LABEL),
                    gmail_writer.get_or_create_label(service, gmail_writer.SKIP_LABEL),
                    gmail_writer.get_or_create_label(service, gmail_writer.NEEDS_REVIEW_LABEL),
                ],
            }
        except GmailQuotaExceeded as exc:
            return defer_gmail_quota("scan_communications labels", exc=exc)

    conn = connect(args.db)
    results: list[dict] = []
    try:
        if not args.dry_run:
            from job_tracker.pipeline.pitch_match import link_historic_same_pitches

            historic = link_historic_same_pitches(conn)
            for item in historic:
                print(f"[same pitch] {item}", file=sys.stderr)
        inbound_ids = list_message_ids(
            service, query=args.inbound_query, limit=args.limit, newer_than_days=args.newer_than
        )
        for message_id in inbound_ids:
            # Skip already-handled mail, except LinkedIn InMails that
            # triage_recruiter_inbox wrongly stamped NEEDS_REVIEW with no
            # leads (2026-08-01 reclaim) — is_communication_seen alone would
            # leave those permanently invisible.
            if is_communication_seen(conn, message_id) and not is_reclaimable_linkedin_poison(
                conn, message_id
            ):
                continue
            results.append(
                _scan_one(
                    conn,
                    service,
                    message_id,
                    direction="inbound",
                    use_llm_fallback=args.llm_fallback,
                    llm_model=args.llm_extraction_model,
                    dry_run=args.dry_run,
                    output_root=args.output_root,
                    label_ids=label_ids,
                )
            )

        if args.include_sent:
            sent_ids = list_message_ids(
                service, query=args.sent_query, limit=args.limit, newer_than_days=args.newer_than
            )
            for message_id in sent_ids:
                if is_communication_seen(conn, message_id):
                    continue
                results.append(
                    _scan_one(
                        conn,
                        service,
                        message_id,
                        direction="outbound",
                        # Sent mail never gets the LLM fallback in v1 (see module
                        # docstring) — Tier 1 only, to keep Sent-folder scanning cheap
                        # and to avoid billing an LLM call on ordinary personal mail.
                        use_llm_fallback=False,
                        llm_model=args.llm_extraction_model,
                        dry_run=args.dry_run,
                        output_root=args.output_root,
                    )
                )
    except GmailQuotaExceeded as exc:
        defer_gmail_quota("scan_communications", processed=len(results), exc=exc)
    finally:
        conn.close()

    if args.json:
        print(json.dumps(results, indent=2))
    else:
        forwards = sum(1 for r in results if r["action"] == SELF_FORWARD_ACTION)
        for r in results:
            if r["action"] == SELF_FORWARD_ACTION:
                continue
            print(f"[{r['action'] or r['tier']}] {r['direction']}  {r['subject'][:70]!r}  <{r['from'] or r['to']}>")
            print(f"    tier={r['tier']}  job_key={r['job_key']}")
            print(f"    {r['reason']}")
        linked = sum(1 for r in results if r["action"].startswith("linked"))
        new_leads = sum(1 for r in results if r["action"].startswith("new lead created"))
        parked = sum(1 for r in results if r["action"] == "parked (unmatched)")
        print(
            f"\nScanned {len(results)} new message(s): {linked} linked, {new_leads} new lead(s) created, "
            f"{parked} parked as unmatched, {forwards} self-forward(s) left to triage, "
            f"{len(results) - linked - new_leads - parked - forwards} skipped.",
            file=sys.stderr,
        )

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
