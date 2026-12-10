"""Import the messages from LinkedIn's own data export (REQUIREMENTS LOG-3,
LOG-6, MAT-7).

The pipeline sees LinkedIn only through notification emails, so it never sees
what Shawn sends there. LinkedIn's export (Settings → Data privacy → Get a
copy of your data → Messages) is the one complete, permitted record of both
sides. This module reads the `messages.csv` Shawn downloaded and nothing
else: it never requests an export and never reads linkedin.com.

Two steps, so a dry run can show everything a write would do:
`plan_import` reads the file and the database and decides; `apply_plan`
writes that decision in one transaction.
"""

from __future__ import annotations

import csv
import hashlib
import io
import re
import sqlite3
import unicodedata
import zipfile
from collections import Counter
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from difflib import SequenceMatcher
from pathlib import Path
from urllib.parse import unquote

from job_tracker.htmltext import html_to_text
from job_tracker.pipeline.qualifying_reply import extract_linkedin_thread_url
from job_tracker.pipeline.store import (
    INFERRED_REPLY_PREFIX,
    _parse_iso,
    _whole_text,
    linkedin_thread_holders,
    linkedin_thread_key,
)

EXPORT_ID_PREFIX = "linkedin-export:"
# Stored on `job_conversations.thread_id`, so a LinkedIn conversation id can
# never be taken for a Gmail or IMAP thread id.
EXPORT_THREAD_PREFIX = "linkedin:"

# Read by header name. The list is what LinkedIn's export is documented to
# hold; it has not been checked against a real file (none was available when
# this was written), so a missing required column stops the run with the
# header that was found.
REQUIRED_COLUMNS = ("CONVERSATION ID", "FROM", "TO", "DATE", "CONTENT")
OPTIONAL_COLUMNS = (
    "CONVERSATION TITLE",
    "SENDER PROFILE URL",
    "RECIPIENT PROFILE URLS",
    "SUBJECT",
    "FOLDER",
    "IS MESSAGE DRAFT",
)
_HEADER_SEARCH_ROWS = 10

# Stored rows are stamped when the pipeline scanned them, not when the message
# was sent (ING-5): in the real database only half of the LinkedIn notices sit
# within 5 minutes of their arrival and one in ten is over a week late. So a
# stored copy may be stamped well after the real time, and barely before it.
_STAMP_EARLY = timedelta(hours=2)
_STAMP_LATE = timedelta(days=30)
_NOTICE_SLACK = timedelta(minutes=10)
_SAME_TEXT_SIMILARITY = 0.85
_SIMILAR_MIN_CHARS = 40
_SUMMARY_CHARS = 80

_PROFILE_SLUG_RE = re.compile(r"linkedin\.com/in/([^/?#\s]+)", re.I)
_HTML_TAG_RE = re.compile(r"</?(?:p|br|div|span|a|ul|ol|li|strong|em|b|i)\b[^>]*>", re.I)
_URL_SPLIT_RE = re.compile(r"[\s,;]+")


class ExportFormatError(ValueError):
    """The file is not a LinkedIn messages export this importer can read."""


@dataclass(frozen=True)
class ExportMessage:
    conversation_id: str
    sender: str
    sender_url: str
    recipients: str
    recipient_urls: tuple[str, ...]
    sent_at: datetime
    subject: str
    content: str
    title: str = ""
    folder: str = ""

    @property
    def text(self) -> str:
        """The message as plain text. Some InMail content is exported as HTML."""
        content = self.content.strip()
        return html_to_text(content).strip() if _HTML_TAG_RE.search(content) else content


@dataclass
class ExportFile:
    messages: list[ExportMessage]
    missing_optional: tuple[str, ...] = ()
    drafts: int = 0
    unreadable_rows: int = 0


@dataclass(frozen=True)
class Owner:
    """The account the export belongs to: Shawn."""

    name: str
    slug: str = ""

    def wrote(self, message: ExportMessage) -> bool:
        slug = profile_slug(message.sender_url)
        if self.slug and slug:
            return slug == self.slug
        return bool(self.name) and name_key(message.sender) == self.name


@dataclass
class Conversation:
    conversation_id: str
    messages: list[ExportMessage]  # oldest first
    outbound: list[bool]  # per message: Shawn wrote it
    other_names: frozenset[str]
    other_slugs: frozenset[str]

    @property
    def is_group(self) -> bool:
        return len(self.other_names) > 1 or len(self.other_slugs) > 1


@dataclass
class LeadIndex:
    """How leads hold a LinkedIn identity today, read once per run."""

    threads: dict[str, set[str]]
    profiles: dict[str, set[str]]
    names: dict[str, set[str]]
    duplicate_of: dict[str, str]


@dataclass(frozen=True)
class LeadMatch:
    outcome: str  # matched | ambiguous | unmatched
    how: str = ""  # thread | profile | name
    job_key: str = ""
    candidates: tuple[str, ...] = ()


@dataclass
class PlannedRow:
    job_key: str
    contact_id: int | None
    message_id: str
    direction: str
    summary: str
    body_text: str
    occurred_at: str
    thread_id: str


@dataclass
class ConversationResult:
    conversation_id: str
    match: LeadMatch
    messages: int
    others: tuple[str, ...] = ()
    new_rows: list[PlannedRow] = field(default_factory=list)
    already_imported: int = 0
    already_present: int = 0
    replaced_inferred: list[int] = field(default_factory=list)


@dataclass
class ImportPlan:
    export: ExportFile
    results: list[ConversationResult]
    # job_key -> the new `awaiting_response_since` (None clears it); only
    # leads whose value changes are listed.
    turns: dict[str, str | None] = field(default_factory=dict)

    @property
    def new_rows(self) -> list[PlannedRow]:
        return [row for r in self.results for row in r.new_rows]

    @property
    def replaced_inferred(self) -> list[int]:
        return [i for r in self.results for i in r.replaced_inferred]

    def counts(self) -> dict[str, int]:
        outcome = Counter(r.match.outcome for r in self.results)
        how = Counter(r.match.how for r in self.results if r.match.outcome == "matched")
        direction = Counter(row.direction for row in self.new_rows)
        return {
            "messages": len(self.export.messages),
            "drafts_skipped": self.export.drafts,
            "unreadable_rows": self.export.unreadable_rows,
            "conversations": len(self.results),
            "matched": outcome["matched"],
            "matched_by_thread": how["thread"],
            "matched_by_profile": how["profile"],
            "matched_by_name": how["name"],
            "ambiguous": outcome["ambiguous"],
            "unmatched": outcome["unmatched"],
            "already_imported": sum(r.already_imported for r in self.results),
            "already_present": sum(r.already_present for r in self.results),
            "outbound_to_add": direction["outbound"],
            "inbound_to_add": direction["inbound"],
            "inferred_replies_replaced": len(self.replaced_inferred),
            "turn_changes": len(self.turns),
        }


# --- reading the file -------------------------------------------------------


def _column_key(cell: str) -> str:
    return re.sub(r"\s+", " ", (cell or "").replace("﻿", "").strip()).upper()


def parse_export_date(raw: str) -> datetime | None:
    """LinkedIn writes `2026-01-05 17:35:02 UTC`. ISO forms are accepted too;
    a time with no zone is UTC."""
    text = (raw or "").strip()
    if not text:
        return None
    text = re.sub(r"\s*(?:UTC|Z)$", "", text, flags=re.I)
    try:
        when = datetime.fromisoformat(text)
    except ValueError:
        return None
    if when.tzinfo is None:
        return when.replace(tzinfo=timezone.utc)
    return when.astimezone(timezone.utc)


def read_export(path: Path) -> ExportFile:
    """Read `messages.csv`, the export zip that holds it, or the unzipped
    export folder."""
    path = Path(path).expanduser()
    if path.is_dir():
        path = path / "messages.csv"
    if not path.is_file():
        raise ExportFormatError(f"No such file: {path}")
    if zipfile.is_zipfile(path):
        with zipfile.ZipFile(path) as archive:
            members = [n for n in archive.namelist() if Path(n).name.lower() == "messages.csv"]
            if not members:
                raise ExportFormatError(
                    f"{path.name} holds no messages.csv. LinkedIn only includes it when "
                    "Messages is ticked on the 'Get a copy of your data' page."
                )
            raw = archive.read(members[0])
    else:
        raw = path.read_bytes()
    return parse_export(raw.decode("utf-8-sig", errors="replace"))


def parse_export(text: str) -> ExportFile:
    csv.field_size_limit(max(csv.field_size_limit(), 10_000_000))
    reader = csv.reader(io.StringIO(text, newline=""))
    header: list[str] | None = None
    seen: list[list[str]] = []
    for index, row in enumerate(reader):
        cells = [_column_key(c) for c in row]
        if "CONVERSATION ID" in cells:
            header = cells
            break
        seen.append(cells)
        if index + 1 >= _HEADER_SEARCH_ROWS:
            break
    found = header if header is not None else next((r for r in seen if any(r)), [])
    missing = [c for c in REQUIRED_COLUMNS if c not in found]
    if header is None or missing:
        raise ExportFormatError(
            "This is not a LinkedIn messages.csv the importer can read. Missing column(s): "
            f"{', '.join(missing)}. Columns found: {', '.join(c for c in found if c) or '(none)'}."
        )

    column = {name: header.index(name) for name in (*REQUIRED_COLUMNS, *OPTIONAL_COLUMNS) if name in header}

    def cell(row: list[str], name: str) -> str:
        index = column.get(name)
        return row[index].strip() if index is not None and index < len(row) else ""

    export = ExportFile(messages=[], missing_optional=tuple(c for c in OPTIONAL_COLUMNS if c not in column))
    for row in reader:
        if not any(c.strip() for c in row):
            continue
        if cell(row, "IS MESSAGE DRAFT").lower() in {"yes", "true", "1"}:
            export.drafts += 1
            continue
        conversation_id = unquote(cell(row, "CONVERSATION ID"))
        sent_at = parse_export_date(cell(row, "DATE"))
        if not conversation_id or sent_at is None:
            export.unreadable_rows += 1
            continue
        export.messages.append(
            ExportMessage(
                conversation_id=conversation_id,
                sender=cell(row, "FROM"),
                sender_url=cell(row, "SENDER PROFILE URL"),
                recipients=cell(row, "TO"),
                recipient_urls=tuple(u for u in _URL_SPLIT_RE.split(cell(row, "RECIPIENT PROFILE URLS")) if u),
                sent_at=sent_at,
                subject=cell(row, "SUBJECT"),
                content=cell(row, "CONTENT"),
                title=cell(row, "CONVERSATION TITLE"),
                folder=cell(row, "FOLDER"),
            )
        )
    return export


# --- who is who -------------------------------------------------------------


def name_key(name: str) -> str:
    """A person's name for comparison: accents, case, punctuation and anything
    after a comma (", PhD") are ignored."""
    text = unicodedata.normalize("NFKD", (name or "").split(",")[0])
    text = "".join(ch for ch in text if not unicodedata.combining(ch))
    return re.sub(r"\s+", " ", re.sub(r"[^\w\s]", " ", text.casefold())).strip()


def profile_slug(url: str) -> str:
    """`pat-example` from any form of `linkedin.com/in/pat-example/`."""
    m = _PROFILE_SLUG_RE.search(url or "")
    return unquote(m.group(1)).strip().lower() if m else ""


def find_owner(messages: list[ExportMessage], me: str = "") -> Owner:
    """The export's own account: the one person in every conversation. `me`
    (a name or a profile link) overrides the guess, and is needed when a file
    holds a single conversation."""
    if me.strip():
        slug = profile_slug(me)
        if slug:
            names = Counter(name_key(m.sender) for m in messages if profile_slug(m.sender_url) == slug)
            names.pop("", None)
            return Owner(name=names.most_common(1)[0][0] if names else "", slug=slug)
        return Owner(name=name_key(me), slug=_owner_slug(messages, name_key(me)))
    present: dict[str, set[str]] = {}
    for m in messages:
        for key in (name_key(m.sender), name_key(m.recipients)):
            if key:
                present.setdefault(key, set()).add(m.conversation_id)
    ranked = sorted(present.items(), key=lambda item: len(item[1]), reverse=True)
    if not ranked or (len(ranked) > 1 and len(ranked[0][1]) == len(ranked[1][1])):
        raise ExportFormatError(
            "Cannot tell which participant is the account owner. Run again with "
            "--me \"<your name as LinkedIn shows it>\" or --me <your profile link>."
        )
    name = ranked[0][0]
    return Owner(name=name, slug=_owner_slug(messages, name))


def _owner_slug(messages: list[ExportMessage], name: str) -> str:
    """The owner's profile link: on the messages they sent, and on the
    messages sent to them alone."""
    slugs: Counter[str] = Counter()
    for m in messages:
        if name_key(m.sender) == name:
            slugs[profile_slug(m.sender_url)] += 1
        elif name_key(m.recipients) == name and len(m.recipient_urls) == 1:
            slugs[profile_slug(m.recipient_urls[0])] += 1
    slugs.pop("", None)
    return slugs.most_common(1)[0][0] if slugs else ""


def group_conversations(messages: list[ExportMessage], owner: Owner) -> list[Conversation]:
    by_id: dict[str, list[ExportMessage]] = {}
    for m in messages:
        by_id.setdefault(m.conversation_id, []).append(m)
    conversations = []
    for conversation_id, items in by_id.items():
        items.sort(key=lambda m: m.sent_at)
        outbound = [owner.wrote(m) for m in items]
        names: set[str] = set()
        slugs: set[str] = set()
        for message, mine in zip(items, outbound):
            if mine:
                slugs.update(s for s in map(profile_slug, message.recipient_urls) if s)
                if len(message.recipient_urls) <= 1:
                    names.add(name_key(message.recipients))
            else:
                names.add(name_key(message.sender))
                slugs.add(profile_slug(message.sender_url))
                slugs.update(s for s in map(profile_slug, message.recipient_urls) if s)
        slugs.discard("")
        slugs.discard(owner.slug)
        names.discard("")
        names.discard(owner.name)
        conversations.append(
            Conversation(
                conversation_id=conversation_id,
                messages=items,
                outbound=outbound,
                other_names=frozenset(names),
                other_slugs=frozenset(slugs),
            )
        )
    return conversations


# --- matching a conversation to a lead (MAT-7) ------------------------------


def build_lead_index(conn: sqlite3.Connection) -> LeadIndex:
    duplicate_of = {
        r["normalized_key"]: r["duplicate_of_key"] or ""
        for r in conn.execute("SELECT normalized_key, duplicate_of_key FROM job_leads WHERE deleted_at IS NULL")
    }
    profiles: dict[str, set[str]] = {}
    names: dict[str, set[str]] = {}
    for contact in conn.execute("SELECT * FROM job_contacts"):
        if contact["job_key"] not in duplicate_of or not _is_person_contact(contact):
            continue
        slug = profile_slug(contact["linkedin_url"] or "")
        if slug:
            profiles.setdefault(slug, set()).add(contact["job_key"])
        key = name_key(contact["name"] or "")
        if len(key.split()) >= 2:
            names.setdefault(key, set()).add(contact["job_key"])
    return LeadIndex(
        threads=linkedin_thread_holders(conn), profiles=profiles, names=names, duplicate_of=duplicate_of
    )


def _is_person_contact(contact: sqlite3.Row) -> bool:
    """A contact that stands for a person: not the company row, not removed."""
    if (contact["role"] or "") == "company":
        return False
    return not ("deleted_at" in contact.keys() and contact["deleted_at"])


def match_conversation_to_lead(index: LeadIndex, conversation: Conversation) -> LeadMatch:
    """Which lead an exported conversation belongs to. The one owner of that
    decision (REQUIREMENTS MAT-7).

    Tried in order, and the first tier that names any lead decides:
    (1) the conversation id is the id in a LinkedIn thread link already on a
    lead; (2) the other person's profile link is saved on a lead's contact;
    (3) the other person's name, two words or more, is a contact's name.
    A lead marked a duplicate of another candidate is dropped. One lead left
    is a match. More than one is ambiguous and none is unmatched: both are
    reported and nothing is written, and no lead is ever created. A group
    conversation matches by thread only.
    """
    tiers: list[tuple[str, set[str]]] = [("thread", set(index.threads.get(conversation.conversation_id, ())))]
    if not conversation.is_group:
        tiers.append(("profile", _union(index.profiles, conversation.other_slugs)))
        tiers.append(("name", _union(index.names, (n for n in conversation.other_names if len(n.split()) >= 2))))
    for how, keys in tiers:
        keys = {k for k in keys if index.duplicate_of.get(k, "") not in keys}
        if len(keys) == 1:
            return LeadMatch("matched", how, next(iter(keys)))
        if keys:
            return LeadMatch("ambiguous", how, candidates=tuple(sorted(keys)))
    return LeadMatch("unmatched")


def _union(table: dict[str, set[str]], keys) -> set[str]:
    found: set[str] = set()
    for key in keys:
        found |= table.get(key, set())
    return found


# --- planning ---------------------------------------------------------------


def export_message_id(message: ExportMessage) -> str:
    """Stable across exports: the same message in a later, overlapping file
    gets the same id, so it is never inserted twice (ING-4)."""
    sender = profile_slug(message.sender_url) or name_key(message.sender)
    parts = (message.conversation_id, message.sent_at.isoformat(), sender, message.content.strip())
    return EXPORT_ID_PREFIX + hashlib.sha256("\x1f".join(parts).encode("utf-8")).hexdigest()


def is_same_logged_text(message_text: str, stored_text: str) -> bool:
    """A stored row holds this message: the same words, the message inside a
    longer stored text (a notification email wraps it in LinkedIn's own
    lines, a paste holds the whole thread), or a near-identical text (a draft
    logged with **Message sent?** and then edited before sending). Case,
    whitespace and punctuation are ignored."""
    message, stored = _whole_text(message_text), _whole_text(stored_text)
    if not message or not stored:
        return False
    if message == stored or f" {message} " in f" {stored} ":
        return True
    if len(message) >= 200 and f" {message[:200]}" in f" {stored}":
        return True
    if len(message) < _SIMILAR_MIN_CHARS:
        return False
    matcher = SequenceMatcher(None, message[:2000], stored[:2000], autojunk=False)
    return (
        matcher.real_quick_ratio() >= _SAME_TEXT_SIMILARITY
        and matcher.quick_ratio() >= _SAME_TEXT_SIMILARITY
        and matcher.ratio() >= _SAME_TEXT_SIMILARITY
    )


def plan_import(conn: sqlite3.Connection, export: ExportFile, *, me: str = "") -> ImportPlan:
    """Decide everything a write would do, without writing."""
    owner = find_owner(export.messages, me) if export.messages else Owner(name="")
    index = build_lead_index(conn)
    known_ids = {
        r[0]
        for r in conn.execute(
            "SELECT message_id FROM job_conversations WHERE message_id LIKE ?", (EXPORT_ID_PREFIX + "%",)
        )
    }
    plan = ImportPlan(export=export, results=[])
    effects: dict[str, _LeadEffect] = {}
    for conversation in group_conversations(export.messages, owner):
        result = ConversationResult(
            conversation_id=conversation.conversation_id,
            match=match_conversation_to_lead(index, conversation),
            messages=len(conversation.messages),
            others=tuple(
                sorted(
                    {
                        (m.recipients if mine else m.sender)
                        for m, mine in zip(conversation.messages, conversation.outbound)
                    }
                    - {""}
                )
            ),
        )
        plan.results.append(result)
        if result.match.outcome == "matched":
            effect = effects.setdefault(result.match.job_key, _LeadEffect())
            _plan_conversation(conn, conversation, result, known_ids, effect)
    for job_key, effect in effects.items():
        _plan_turn(conn, job_key, effect, plan)
    return plan


@dataclass
class _LeadEffect:
    """What the run does to one lead, across its conversations."""

    inserts: list[PlannedRow] = field(default_factory=list)
    deleted: set[int] = field(default_factory=set)
    # Stored row id -> the real send time of the message it turned out to be.
    real_time: dict[int, datetime] = field(default_factory=dict)


def _plan_conversation(
    conn: sqlite3.Connection,
    conversation: Conversation,
    result: ConversationResult,
    known_ids: set[str],
    effect: _LeadEffect,
) -> None:
    job_key = result.match.job_key
    stored = conn.execute(
        "SELECT id, message_id, direction, summary, body_text, occurred_at FROM job_conversations "
        "WHERE job_key = ? AND direction IN ('inbound', 'outbound')",
        (job_key,),
    ).fetchall()
    contacts = [
        c
        for c in conn.execute("SELECT * FROM job_contacts WHERE job_key = ? ORDER BY id", (job_key,))
        if _is_person_contact(c)
    ]

    # Per message: "imported" (an earlier run wrote it), "present" (a stored
    # row already holds it), or "new".
    state: list[str] = []
    stored_copy: dict[int, int] = {}  # message index -> stored row id
    for message in conversation.messages:
        message_id = export_message_id(message)
        state.append("imported" if message_id in known_ids else "new")
        known_ids.add(message_id)

    # A stored row holds at most one exported message. Longest text first, so
    # a short "Thanks" cannot claim the notice of a longer message that
    # happens to contain it.
    candidates = [
        r
        for r in stored
        if not (r["message_id"] or "").startswith(INFERRED_REPLY_PREFIX) and r["id"] not in effect.real_time
    ]
    order = sorted(
        (i for i, s in enumerate(state) if s == "new"),
        key=lambda i: len(_whole_text(conversation.messages[i].text)),
        reverse=True,
    )
    for i in order:
        message = conversation.messages[i]
        direction = "outbound" if conversation.outbound[i] else "inbound"
        hits = []
        for row in candidates:
            if row["id"] in effect.real_time or row["direction"] != direction:
                continue
            stamped = _parse_iso(row["occurred_at"])
            if stamped is None or not (-_STAMP_EARLY <= stamped - message.sent_at <= _STAMP_LATE):
                continue
            # A row an earlier import wrote carries the real send time, so it
            # is this message only at that exact time (the id would differ if
            # LinkedIn changed how it writes the sender between two exports).
            if (row["message_id"] or "").startswith(EXPORT_ID_PREFIX) and stamped != message.sent_at:
                continue
            if is_same_logged_text(message.text, row["body_text"] or row["summary"] or ""):
                hits.append((abs(stamped - message.sent_at), row["id"]))
        if hits:
            _, row_id = min(hits)
            effect.real_time[row_id] = message.sent_at
            stored_copy[i] = row_id
            state[i] = "present"

    result.already_imported = state.count("imported")
    result.already_present = state.count("present")

    # TURN-6 left a text-less outbound row where it could only infer a reply.
    # Once the real reply is on the lead that row would be a second outbound
    # for the same turn, and nothing that reads conversations tells the two
    # apart, so it is removed (replaced by the real message).
    copy_of = {row_id: i for i, row_id in stored_copy.items()}
    for row in stored:
        if not (row["message_id"] or "").startswith(INFERRED_REPLY_PREFIX) or row["id"] in effect.deleted:
            continue
        reply = _inferred_reply_message(conversation, row, stored, copy_of)
        if reply is not None:
            effect.deleted.add(row["id"])
            result.replaced_inferred.append(row["id"])

    for i, message in enumerate(conversation.messages):
        if state[i] != "new":
            continue
        mine = conversation.outbound[i]
        text = message.text
        planned = PlannedRow(
            job_key=job_key,
            contact_id=None if mine and conversation.is_group else _contact_id(contacts, message, mine, conversation),
            message_id=export_message_id(message),
            direction="outbound" if mine else "inbound",
            summary=_summary(message, text),
            body_text=text,
            occurred_at=message.sent_at.isoformat(),
            thread_id=EXPORT_THREAD_PREFIX + conversation.conversation_id,
        )
        result.new_rows.append(planned)
        effect.inserts.append(planned)


def _inferred_reply_message(
    conversation: Conversation, inferred: sqlite3.Row, stored: list[sqlite3.Row], copy_of: dict[int, int]
) -> int | None:
    """Index of the exported message that is the reply TURN-6 inferred, or
    None when this conversation does not show it.

    The inferred row is named after the "Message replied" notice that caused
    it. When that notice is one of this conversation's messages (its text
    matched), the reply is Shawn's last message before it. Failing that, when
    the notice carries this conversation's thread link, the reply is Shawn's
    last message before the recruiter's newest message at or before the
    notice's stamp."""
    notice_id = (inferred["message_id"] or "")[len(INFERRED_REPLY_PREFIX):]
    notice = next((r for r in stored if r["direction"] == "inbound" and r["message_id"] == notice_id), None)
    if notice is None:
        return None
    trigger = copy_of.get(notice["id"])
    if trigger is None:
        link = extract_linkedin_thread_url(notice["body_text"] or "")
        stamped = _parse_iso(notice["occurred_at"])
        if stamped is None or linkedin_thread_key(link) != conversation.conversation_id:
            return None
        theirs = [
            i
            for i, m in enumerate(conversation.messages)
            if not conversation.outbound[i] and m.sent_at <= stamped + _NOTICE_SLACK
        ]
        if not theirs:
            return None
        trigger = theirs[-1]
    for i in range(trigger - 1, -1, -1):
        if conversation.outbound[i]:
            return i
    return None


def _contact_id(
    contacts: list[sqlite3.Row], message: ExportMessage, mine: bool, conversation: Conversation
) -> int | None:
    """The lead's contact this message was from or to, when one is on file."""
    if mine:
        slugs, names = conversation.other_slugs, conversation.other_names
    else:
        slugs, names = {profile_slug(message.sender_url)} - {""}, {name_key(message.sender)} - {""}
    for contact in contacts:
        if profile_slug(contact["linkedin_url"] or "") in slugs:
            return contact["id"]
    for contact in contacts:
        if name_key(contact["name"] or "") in names:
            return contact["id"]
    return None


def _summary(message: ExportMessage, text: str) -> str:
    label = message.subject or message.title
    if not label:
        first_line = next((line.strip() for line in text.splitlines() if line.strip()), "")
        label = first_line[:_SUMMARY_CHARS] or "LinkedIn message (no text)"
    return label


def _plan_turn(conn: sqlite3.Connection, job_key: str, effect: _LeadEffect, plan: ImportPlan) -> None:
    """TURN-1 for a backfill: the wait clock follows the newest message on the
    lead. It moves only when that newest message is one this run adds, so an
    old imported message never undoes a newer reply or a manual override.
    Times are compared as datetimes (TURN-3), and a stored row that turned
    out to be an exported message is placed at its real send time."""
    if not effect.inserts:
        return
    timeline: list[tuple[datetime, int, str, str]] = []
    for row in conn.execute(
        "SELECT id, direction, occurred_at FROM job_conversations "
        "WHERE job_key = ? AND direction IN ('inbound', 'outbound')",
        (job_key,),
    ):
        if row["id"] in effect.deleted:
            continue
        when = effect.real_time.get(row["id"]) or _parse_iso(row["occurred_at"])
        if when is not None:
            timeline.append((when, 1, row["direction"], ""))
    for planned in effect.inserts:
        timeline.append((datetime.fromisoformat(planned.occurred_at), 0, planned.direction, planned.occurred_at))
    _, stored_row, direction, occurred_at = max(timeline)
    if stored_row:
        return
    wanted = occurred_at if direction == "outbound" else None
    lead = conn.execute(
        "SELECT awaiting_response_since FROM job_leads WHERE normalized_key = ?", (job_key,)
    ).fetchone()
    if lead is not None and lead["awaiting_response_since"] != wanted:
        plan.turns[job_key] = wanted


# --- writing ----------------------------------------------------------------


def apply_plan(conn: sqlite3.Connection, plan: ImportPlan) -> None:
    """Write the plan in one transaction: all of it, or none of it."""
    with conn:
        for row_id in plan.replaced_inferred:
            conn.execute(
                "DELETE FROM job_conversations WHERE id = ? AND message_id LIKE ?",
                (row_id, INFERRED_REPLY_PREFIX + "%"),
            )
        for row in plan.new_rows:
            conn.execute(
                """
                INSERT INTO job_conversations (
                    job_key, contact_id, message_id, channel, direction, summary, occurred_at,
                    thread_id, body_text
                ) VALUES (?, ?, ?, 'linkedin', ?, ?, ?, ?, ?)
                """,
                (
                    row.job_key,
                    row.contact_id,
                    row.message_id,
                    row.direction,
                    row.summary,
                    row.occurred_at,
                    row.thread_id,
                    row.body_text,
                ),
            )
        for job_key, waiting_since in plan.turns.items():
            conn.execute(
                "UPDATE job_leads SET awaiting_response_since = ? WHERE normalized_key = ?",
                (waiting_since, job_key),
            )
