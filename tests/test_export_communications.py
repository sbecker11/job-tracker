"""Tests for the on-demand communications text export CLI."""

from __future__ import annotations

import os
import zipfile
from pathlib import Path

import pytest

from job_tracker.cli.export_communications import (
    clean_body_for_history,
    collapse_conversations_for_history,
    collect_tracking_log_lines,
    omit_empty_email_husk,
    replace_duplicate_bodies,
    replace_duplicate_job_descriptions,
    convert_rich_histories,
    odt_to_text,
    rtf_to_text,
    main as export_main,
)
from job_tracker.pipeline.models import JobConversation, JobLead
from job_tracker.pipeline.store import add_job_conversation, connect, upsert_lead


@pytest.fixture()
def seeded_db(tmp_path: Path) -> Path:
    db_path = tmp_path / "leads.db"
    conn = connect(db_path)
    lead = JobLead(company="Acme", title="Engineer", source_message_id="m1", source_label="single-jd")
    upsert_lead(conn, lead)
    add_job_conversation(
        conn,
        JobConversation(
            job_key=lead.normalized_key,
            direction="inbound",
            summary="They reached out",
            body_text="Hi Shawn, we'd love to chat about a role. \u2014 Recruiter",
        ),
    )
    conn.close()
    return db_path


def test_export_writes_txt(seeded_db: Path, tmp_path: Path, capsys):
    out_root = tmp_path / "out"
    rc = export_main(
        ["--db", str(seeded_db), "--company", "Acme", "--title", "Engineer", "--output-root", str(out_root)]
    )
    assert rc == 0

    txt_path = out_root / "Acme" / "Engineer" / "communications" / "Communications_Engineer.txt"
    assert txt_path.is_file()
    assert txt_path.stat().st_size > 0
    assert "Exported 1 conversation" in capsys.readouterr().out
    assert txt_path.suffix == ".txt"
    txt_path.with_suffix(".odt").write_bytes(b"old libreoffice file")
    txt_path.with_suffix(".rtf").write_text("{\\rtf1 old rich text}", encoding="utf-8")

    from job_tracker.cli.export_communications import export_job_history

    result = export_job_history(
        company="Acme", title="Engineer", db_path=seeded_db, output_root=out_root
    )
    assert result["ok"] is True
    assert result["count"] == 1
    assert Path(result["path"]) == txt_path
    assert not txt_path.with_suffix(".odt").exists()
    assert not txt_path.with_suffix(".rtf").exists()

    content = txt_path.read_text(encoding="utf-8")
    assert content.startswith("Engineer @ Acme\n")
    assert "{\\rtf1" not in content
    assert "Hi Shawn" in content
    assert "\u2014" in content or "—" in content  # curly em dash preserved
    log_path = txt_path.with_suffix(".log")
    assert log_path.is_file()
    assert "No non-human tracking data extracted." in log_path.read_text(encoding="utf-8")


def test_export_by_key_finds_a_lead_whose_names_changed_after_it_was_stored(tmp_path: Path):
    from job_tracker.cli.export_communications import export_job_history

    db_path = tmp_path / "leads.db"
    conn = connect(db_path)
    lead = JobLead(company="CompanyTBD", title="Role TBD", source_message_id="m1", source_label="single-jd")
    upsert_lead(conn, lead)
    add_job_conversation(
        conn, JobConversation(
            job_key=lead.normalized_key, direction="inbound", summary="Role details", body_text="Hi, a role for you."
        )
    )
    conn.execute(
        "UPDATE job_leads SET company = 'Acme', title = 'Engineer' WHERE normalized_key = ?",
        (lead.normalized_key,),
    )
    conn.commit()
    conn.close()
    out_root = tmp_path / "out"

    by_names = export_job_history(company="Acme", title="Engineer", db_path=db_path, output_root=out_root)
    by_key = export_job_history(
        company="Acme", title="Engineer", job_key=lead.normalized_key, db_path=db_path, output_root=out_root
    )
    wrong_key = export_job_history(
        company="Acme", title="Engineer", job_key="nobody::nothing", db_path=db_path, output_root=out_root
    )

    assert by_names == {"ok": False, "error": "not found", "company": "Acme", "title": "Engineer"}
    assert by_key["ok"] is True and by_key["count"] == 1
    assert Path(by_key["path"]) == out_root / "Acme" / "Engineer" / "communications" / "Communications_Engineer.txt"
    # A key that finds nothing falls back to company and title.
    assert wrong_key["error"] == "not found"


def test_clean_body_strips_quoted_thread_and_vendor_footer():
    body = """Invitation to Your Screening with W3R
Hi Shawn,

You may access the assessment here: https://w3r.ropes.ai/interview/e5e90c

Thanks & Regards
Ramdas Sakthivel | Sr.Technical Recruiter
Arthur Grand Technologies Inc
E: ramdas@arthurgrand.com<mailto:ramdas@arthurgrand.com>

This e-mail is intended solely for the person or entity to which it is addressed.

From: Shawn Becker <shawn.becker@spexture.com>
Sent: Tuesday, September 29, 2026 4:03 PM
To: Ramdas Sakthivel
Subject: Re: Rate Confirmation

confirmed
"""
    cleaned = clean_body_for_history(body, summary="Invitation to Your Screening with W3R")
    assert "https://w3r.ropes.ai/interview/e5e90c" in cleaned
    assert "From: Shawn Becker" not in cleaned
    assert "confirmed" not in cleaned
    assert "mailto:" not in cleaned
    assert "intended solely" not in cleaned


def test_collapse_drops_imap_and_gmail_twins():
    rows = [
        {
            "channel": "email",
            "direction": "inbound",
            "summary": "Reminder from W3R on your screening",
            "body_text": "Reminder from W3R on your screening\nHi Shawn, complete https://w3r.ropes.ai/interview/e5e90c",
            "occurred_at": "2026-09-26T14:37:46+00:00",
            "message_id": "1a0de24e2d9302d9",
            "contact_id": 1,
        },
        {
            "channel": "email",
            "direction": "inbound",
            "summary": "Reminder from W3R on your screening",
            "body_text": "Reminder from W3R on your screening\nHi Shawn,\n\ncomplete https://w3r.ropes.ai/interview/e5e90c",
            "occurred_at": "2026-09-26T14:37:49+00:00",
            "message_id": "imap:<010001a0de24ce94-eb7c4d7d@ropes.ai>",
            "contact_id": 1,
        },
        {
            "channel": "call",
            "direction": "inbound",
            "summary": "Inbound call from Ramdas",
            "body_text": "",
            "occurred_at": "2026-09-24T16:29:40+00:00",
            "message_id": "",
            "contact_id": 1,
        },
    ]
    kept = collapse_conversations_for_history(rows)
    assert len(kept) == 2
    assert kept[0]["message_id"] == "1a0de24e2d9302d9"
    assert kept[1]["channel"] == "call"


def test_collapse_keeps_two_rate_confirmations_hours_apart():
    rows = [
        {
            "channel": "email",
            "summary": "Rate Confirmation",
            "body_text": "Hi Shawn, confirm $65/Hour on W2 for Full Stack Engineer. Right To Represent...",
            "occurred_at": "2026-09-24T16:03:14+00:00",
            "message_id": "imap:<one>",
            "contact_id": 1,
            "direction": "inbound",
        },
        {
            "channel": "email",
            "summary": "Rate Confirmation",
            "body_text": "Hi Shawn, confirm $68/Hour on W2 for Full Stack Engineer. Right To Represent...",
            "occurred_at": "2026-09-24T18:16:45+00:00",
            "message_id": "imap:<two>",
            "contact_id": 1,
            "direction": "inbound",
        },
    ]
    kept = collapse_conversations_for_history(rows)
    assert len(kept) == 2


def test_omit_empty_email_husk_drops_quote_only_replies():
    husk = {
        "channel": "email",
        "summary": "Re: Rate Confirmation",
        "body_text": "On Fri, Sep 25, 2026 at 8:34 AM Richard wrote:\n> Hi Shawn\n",
        "direction": "outbound",
        "occurred_at": "2026-09-24T17:45:20+00:00",
        "message_id": "x",
    }
    note = {
        "channel": "email",
        "summary": "Shawn replied to ramdas@arthurgrand.com that his minimum consulting fee is $75/hr.",
        "body_text": "",
        "direction": "outbound",
        "occurred_at": "2026-09-24T17:51:21+00:00",
        "message_id": "",
    }
    assert omit_empty_email_husk(husk) is True
    assert omit_empty_email_husk(note) is False


def test_replace_duplicate_job_descriptions_keeps_first_only():
    jd = (
        "Job role: Full Stack Engineer\n"
        "Location: Bloomfield, CT - Remote\n"
        "Duration: 6 months+\n\n"
        "Job Description:\n\n"
        "  *   Provides counsel and advice to top management on significant Application Development matters.\n"
        "  *   Acts as the principal designer for complex major systems.\n"
        "  *   Python FastAPI React PostgreSQL AWS Docker Kubernetes LangChain OpenAI embeddings.\n"
        "  *   " + ("x" * 350)
    )
    first = "Please find the Job Description attached.\n\n" + jd
    second = (
        "Hi Shawn, confirm $68/Hour on W2.\n\n"
        "Right To Represent\n\n"
        + jd
    )
    out = replace_duplicate_job_descriptions([first, second])
    assert "Provides counsel" in out[0]
    assert "see first JD above (or below)" in out[1]
    assert "confirm $68/Hour" in out[1]
    assert "Provides counsel" not in out[1]


def test_clean_body_strips_linkedin_inmail_chrome_and_zwsp():
    body = (
        "AI Engineer Salt Lake City\n"
        "I hope you are well. I'm Stephen, Director at PCC ... "
        + ("͏ " * 40)
        + "\nAI Engineer Salt Lake City\n\n"
        "        Stephen Gordon Joughin\n\n"
        "        Reply\n"
        "        https://www.linkedin.com/messaging/thread/2-abc/\n\n"
        "I hope you are well. I'm Stephen, Director at PCC Recruitment.\n"
        "Would you be open to a confidential chat?\n\n"
        "Kind regards,\nStephen\n"
        "----------------------------------------\n"
        "This email was intended for Shawn Becker (Open to Senior Software)\n"
        "Unsubscribe: https://www.linkedin.com/comm/mypreferences\n"
    )
    cleaned = clean_body_for_history(body, summary="AI Engineer Salt Lake City")
    assert "I hope you are well. I'm Stephen, Director at PCC Recruitment." in cleaned
    assert "confidential chat" in cleaned
    assert "intended for Shawn" not in cleaned
    assert "Unsubscribe" not in cleaned
    assert "͏" not in cleaned
    assert "midToken" not in cleaned
    assert "linkedin.com/messaging/thread/" not in cleaned


def test_collect_tracking_log_lines_captures_pixel_and_tokens():
    raw = (
        "Hello" + ("͏" * 12) + "\n"
        "https://www.linkedin.com/help/linkedin/answer/4788?midToken=AQHN1hl0Di2vzA&lipi=urn\n"
        "https://www.linkedin.com/messaging/thread/2-N2UzNDQ3NTgtZjVlMS00YWZh/\n"
        "https://meet.google.com/urm-tesc-nfw?hs=224\n"
        "https://calendar.app.google/5UNV51VEuuNKxwkM8\n"
    )
    lines = collect_tracking_log_lines(raw)
    joined = "\n".join(lines)
    assert "invisible_padding_chars: 12" in joined
    assert "midToken=AQHN1hl0Di2vzA" in joined
    assert "linkedin_thread:" in joined
    assert "meet_tracking_url:" in joined
    assert "calendar.app.google" not in joined
    cleaned = clean_body_for_history(raw, summary="")
    assert "Hello" in cleaned
    assert "meet.google.com/urm-tesc-nfw" in cleaned
    assert "hs=224" not in cleaned
    assert "midToken" not in cleaned
    assert "calendar.app.google/5UNV51VEuuNKxwkM8" in cleaned


def test_export_diverts_tracking_to_log(tmp_path: Path):
    db_path = tmp_path / "leads.db"
    conn = connect(db_path)
    lead = JobLead(company="PCC", title="Staff AI", source_message_id="m1", source_label="single-jd")
    upsert_lead(conn, lead)
    add_job_conversation(
        conn,
        JobConversation(
            job_key=lead.normalized_key,
            direction="inbound",
            summary="AI Engineer Salt Lake City",
            body_text=(
                "I hope you are well. Join https://meet.google.com/urm-tesc-nfw?hs=224 "
                "https://www.linkedin.com/help/linkedin/answer/4788?midToken=AQHN1hl0Di2vzA"
                + ("͏" * 8)
            ),
            message_id="1a0e77c8d70a70ba",
        ),
    )
    conn.close()
    out_root = tmp_path / "out"
    rc = export_main(
        ["--db", str(db_path), "--company", "PCC", "--title", "Staff AI", "--output-root", str(out_root)]
    )
    assert rc == 0
    txt_path = out_root / "PCC" / "Staff_AI" / "communications" / "Communications_Staff_AI.txt"
    log_path = txt_path.with_suffix(".log")
    content = txt_path.read_text(encoding="utf-8")
    assert "midToken" not in content
    assert "AQHN1hl0Di2vzA" not in content
    assert "͏" not in content
    assert "meet.google.com/urm-tesc-nfw" in content
    assert "hs=224" not in content
    log_text = log_path.read_text(encoding="utf-8")
    assert "midToken=AQHN1hl0Di2vzA" in log_text
    assert "invisible_padding_chars: 8" in log_text
    assert "meet_tracking_url:" in log_text


def test_collapse_drops_linkedin_gmail_imap_twins_with_chrome():
    gmail = {
        "channel": "email",
        "direction": "inbound",
        "summary": "AI Engineer Salt Lake City",
        "body_text": (
            "I hope you are well. I'm Stephen, Director at PCC ... "
            + ("͏ " * 30)
            + "\nI hope you are well. I'm Stephen, Director at PCC Recruitment. "
            "They are looking for a Staff AI Engineer. Would you be open to a confidential chat?"
        ),
        "occurred_at": "2026-09-29T19:19:07+00:00",
        "message_id": "1a0e77c8d70a70ba",
        "contact_id": 1,
    }
    imap = {
        "channel": "email",
        "direction": "inbound",
        "summary": "AI Engineer Salt Lake City",
        "body_text": (
            "AI Engineer Salt Lake City\n\n        Stephen Gordon Joughin\n"
            "        Reply\n        https://www.linkedin.com/messaging/thread/2-abc/\n\n"
            "I hope you are well. I'm Stephen, Director at PCC Recruitment. "
            "They are looking for a Staff AI Engineer. Would you be open to a confidential chat?\n\n"
            "----------------------------------------\n"
            "This email was intended for Shawn Becker\n"
        ),
        "occurred_at": "2026-09-29T19:19:07+00:00",
        "message_id": "imap:<1420268410.17219714.1790590089512@ltx1-app86696.prod.linkedin.com>",
        "contact_id": 1,
    }
    kept = collapse_conversations_for_history([gmail, imap])
    assert len(kept) == 1
    assert kept[0]["message_id"] == "1a0e77c8d70a70ba"


def test_replace_duplicate_bodies_points_at_first_instance():
    body = (
        "I hope you are well. I'm Stephen, Director at PCC Recruitment. "
        "They are looking for a Staff AI Engineer to set architecture. "
        "Would you be open to a confidential chat about the role?"
    )
    out = replace_duplicate_bodies(
        [body, "prefix\n\n" + body],
        occurred_at=["2026-09-29T19:19:07+00:00", "2026-09-29T19:19:07+00:00"],
        summaries=["AI Engineer Salt Lake City", "AI Engineer Salt Lake City"],
    )
    assert "confidential chat" in out[0]
    assert out[1].startswith("see first instance above (2026-09-29T19:19:07+00:00")
    assert "AI Engineer Salt Lake City" in out[1]


def test_replace_duplicate_bodies_points_appointment_twins():
    invite = (
        "Stephen Gordon Joughin has invited you to a Google Meet.\n"
        "Join: https://meet.google.com/abc-defg-hij\n"
        "When: Thursday, October 1, 2026 2:00 PM Mountain Time\n"
        "Staff AI Engineer — confidential chat with PCC Recruitment."
    )
    out = replace_duplicate_bodies(
        [invite, "You have accepted this invitation.\n\n" + invite],
        occurred_at=["2026-09-30T18:00:00+00:00", "2026-09-30T18:05:00+00:00"],
        summaries=["Invitation: Google Meet", "Accepted: Google Meet"],
    )
    assert "meet.google.com" in out[0]
    assert out[1].startswith("see first instance above (2026-09-30T18:00:00+00:00")


def test_export_no_conversations_is_a_noop(tmp_path: Path, capsys):
    db_path = tmp_path / "leads.db"
    conn = connect(db_path)
    upsert_lead(conn, JobLead(company="NoConvos", title="Role", source_message_id="m1", source_label="single-jd"))
    conn.close()

    rc = export_main(
        ["--db", str(db_path), "--company", "NoConvos", "--title", "Role", "--output-root", str(tmp_path / "out")]
    )
    assert rc == 0
    assert "nothing to export" in capsys.readouterr().out
    assert not (tmp_path / "out").exists()


def test_export_unknown_job_errors(tmp_path: Path, capsys):
    db_path = tmp_path / "leads.db"
    connect(db_path).close()
    rc = export_main(
        ["--db", str(db_path), "--company", "Nope", "--title", "Nope", "--output-root", str(tmp_path / "out")]
    )
    assert rc == 1
    assert "No job found" in capsys.readouterr().err


def test_all_on_disk_reexports_every_odt(tmp_path: Path, capsys):
    db_path = tmp_path / "leads.db"
    conn = connect(db_path)
    for company, title, body in (
        ("Acme", "Engineer", "Hi Shawn, we'd love to chat about a role."),
        ("Beta Inc", "Staff AI", "Join https://meet.google.com/abc-defg-hij?hs=224 https://www.linkedin.com/help/x?midToken=ABC"),
    ):
        lead = JobLead(company=company, title=title, source_message_id=title, source_label="single-jd")
        upsert_lead(conn, lead)
        add_job_conversation(
            conn,
            JobConversation(
                job_key=lead.normalized_key,
                direction="inbound",
                summary=title,
                body_text=body,
            ),
        )
    conn.close()
    out_root = tmp_path / "out"
    assert (
        export_main(
            ["--db", str(db_path), "--company", "Acme", "--title", "Engineer", "--output-root", str(out_root)]
        )
        == 0
    )
    assert (
        export_main(
            ["--db", str(db_path), "--company", "Beta Inc", "--title", "Staff AI", "--output-root", str(out_root)]
        )
        == 0
    )
    capsys.readouterr()
    rc = export_main(["--db", str(db_path), "--all-on-disk", "--output-root", str(out_root)])
    captured = capsys.readouterr()
    assert rc == 0
    assert "Batch: 2 exported, 0 failed, 0 skipped (2 on-disk history file(s))." in captured.out
    beta_txt = out_root / "Beta_Inc" / "Staff_AI" / "communications" / "Communications_Staff_AI.txt"
    beta_log = beta_txt.with_suffix(".log")
    content = beta_txt.read_text(encoding="utf-8")
    assert "hs=224" not in content
    assert "Non-human mailer tracking was moved" in content
    assert "midToken=ABC" in beta_log.read_text(encoding="utf-8")


def test_rtf_and_odt_histories_convert_to_txt(tmp_path: Path):
    raw = (
        "{\\rtf1\\ansi{\\fonttbl{\\f0\\fswiss Helvetica;}}\n"
        "\\pard\\plain\\f0\\fs32\\b Engineer @ Acme\\b0\\par\n"
        "\\pard\\plain\\f0\\fs22 Hello \\u8212? there\\par\n"
        "}"
    )
    assert rtf_to_text(raw).splitlines() == ["Engineer @ Acme", "Hello \u2014 there"]

    folder = tmp_path / "Acme" / "Engineer" / "communications"
    folder.mkdir(parents=True)
    rtf = folder / "Communications_Engineer.rtf"
    rtf.write_text(raw, encoding="utf-8")
    odt = folder / "Communications_Engineer.odt"
    with zipfile.ZipFile(odt, "w") as zf:
        zf.writestr(
            "content.xml",
            "<office:text><text:p>Engineer @ Acme</text:p><text:p>from odt</text:p></office:text>",
        )
    os.utime(odt, (1, 1))
    os.utime(rtf, (2, 2))
    assert odt_to_text(odt).splitlines()[0] == "Engineer @ Acme"

    result = convert_rich_histories(tmp_path)
    txt = folder / "Communications_Engineer.txt"
    assert result["converted"] == 1
    assert result["failed"] == []
    assert "Hello \u2014 there" in txt.read_text(encoding="utf-8")
    assert not rtf.exists()
    assert not odt.exists()
    assert "from odt" not in txt.read_text(encoding="utf-8")

    kept = folder / "Communications_Kept.txt"
    kept.write_text("Kept @ Acme\ncurrent\n", encoding="utf-8")
    old = folder / "Communications_Kept.odt"
    with zipfile.ZipFile(old, "w") as zf:
        zf.writestr(
            "content.xml",
            "<office:text><text:p>Kept @ Acme</text:p><text:p>old odt</text:p></office:text>",
        )
    os.utime(old, (1, 1))
    os.utime(kept, (2, 2))
    again = convert_rich_histories(tmp_path)
    assert again["kept_existing_txt"] == 1
    assert kept.read_text(encoding="utf-8") == "Kept @ Acme\ncurrent\n"
    assert not old.exists()


def test_status_timeline_lists_stages_oldest_first_and_folds_decline():
    from job_tracker.cli.export_communications import status_timeline

    job = {
        "first_seen": "2026-07-01T10:00:00+00:00",
        "pursued_at": "2026-07-02T10:00:00+00:00",
        "applied_at": "2026-07-03T10:00:00Z",
        "skipped_at": "2026-07-05T10:00:00+00:00",
        "declined_at": "2026-07-05T10:00:00+00:00",
        "decline_reason": "rate_too_low",
        "rejected_at": None,
    }
    labels = [label for _when, label in status_timeline(job)]
    assert labels[:3] == ["Found", "Pursued", "Applied"]
    assert labels[3].startswith("Declined — ")
    assert "Closed - skipped" not in labels


def test_linkedin_footer_is_removed_where_it_sits_and_later_text_is_kept():
    """CARD-20: the export uses the shared footer stripper, so a line written
    after the footer is no longer cut away with it."""
    body = (
        "Thanks for the details, a few questions before we talk.\n"
        "Is the role fully remote, and is it W2 or 1099?\n\n"
        "----------------------------------------\n"
        "This email was intended for Shawn Becker (Senior Software & Data Engineer)\n"
        "Learn why we included this: https://www.linkedin.com/help/linkedin/answer/4788?midToken=AAAA1111\n"
        "You are receiving LinkedIn notification emails.\n"
        "Unsubscribe: https://www.linkedin.com/comm/mypreferences/u/emailunsub?midToken=AAAA1111\n"
        "Help: https://www.linkedin.com/help/linkedin/answer/67?midToken=AAAA1111\n"
        "© 2026 LinkedIn Corporation, 1000 West Maude Avenue, Sunnyvale, CA 94085.\n"
        "LinkedIn and the LinkedIn logo are registered trademarks of LinkedIn.\n"
        "Weekends are fine for a call.\n"
    )
    cleaned = clean_body_for_history(body, summary="")
    assert cleaned.endswith("Weekends are fine for a call.")
    assert "fully remote" in cleaned
    for gone in ("intended for", "Learn why", "Unsubscribe", "Help:", "LinkedIn Corporation", "midToken"):
        assert gone not in cleaned



# --- a forwarded job alert shows only the picked job (ING-1e) ---------------

_DIGEST_SUMMARY = "Fwd: Staff Engineer at Fanfare Inc. 1 more job in Remote"
_DIGEST_BODY = "\n".join(
    [
        _DIGEST_SUMMARY,
        'Begin forwarded message: From: "Indeed" Subject: Staff Engineer at Fanfare Inc.',
        "> Begin forwarded message:",
        ">",
        '> From: "Indeed" <donotreply@jobalert.indeed.com>',
        "> Subject: Staff Engineer at Fanfare Inc. 1 more job in Remote",
        ">",
        "> Senior Software Engineer <https://www.indeed.com/rc/clk/dl?jk=aaa111&from=ja>",
        "> Blockworks",
        "> Remote",
        "> Staff Engineer <https://www.indeed.com/rc/clk/dl?jk=bbb222&from=ja>",
        "> Fanfare Inc.",
        "> New York, NY",
        "> $144,000 - $237,000 a year",
        "> Unsubscribe <https://subscriptions.indeed.com/x>",
    ]
)


def _export_one(tmp_path: Path, summary: str, body: str) -> str:
    from job_tracker.cli.export_communications import export_job_history

    db_path = tmp_path / "leads.db"
    conn = connect(db_path)
    lead = JobLead(company="Fanfare Inc.", title="Staff Engineer", source_message_id="m1", source_label="self-forward")
    upsert_lead(conn, lead)
    add_job_conversation(
        conn, JobConversation(job_key=lead.normalized_key, direction="inbound", summary=summary, body_text=body)
    )
    conn.close()
    result = export_job_history(
        company="Fanfare Inc.", title="Staff Engineer", job_key=lead.normalized_key,
        db_path=db_path, output_root=tmp_path / "out",
    )
    return Path(result["path"]).read_text(encoding="utf-8")


def test_history_shows_only_the_picked_job_of_a_stored_digest(tmp_path: Path):
    text = _export_one(tmp_path, _DIGEST_SUMMARY, _DIGEST_BODY)

    assert "Title: Staff Engineer\nCompany: Fanfare Inc.\nLocation: New York, NY" in text
    assert "Pay: $144,000 - $237,000 a year" in text
    assert "Link: https://www.indeed.com/viewjob?jk=bbb222" in text
    assert "Blockworks" not in text and "Unsubscribe" not in text


def test_history_keeps_a_forwarded_recruiter_email_in_full(tmp_path: Path):
    body = (
        "Fwd: Checking in\n> Begin forwarded message:\n>\n> From: Jane Doe <jane@northwind.example>\n"
        "> Subject: Checking in\n>\n> Hi Shawn, are you free for a quick call this week?\n"
    )
    text = _export_one(tmp_path, "Fwd: Checking in", body)
    assert "quick call" in text
    assert "Title:" not in text


# --- --all-on-disk finds a renamed lead by the key in its header -------------


def test_on_disk_rebuild_uses_the_header_key_of_a_renamed_lead(tmp_path: Path):
    from job_tracker.cli.export_communications import _history_job_key, export_on_disk_histories

    db_path = tmp_path / "leads.db"
    out_root = tmp_path / "out"
    conn = connect(db_path)
    lead = JobLead(company="End-client TBD via Ben Jones", title="Role TBD", source_message_id="m1", source_label="x")
    upsert_lead(conn, lead)
    add_job_conversation(
        conn, JobConversation(job_key=lead.normalized_key, direction="inbound", summary="Hi", body_text="A role.")
    )
    conn.execute(
        "UPDATE job_leads SET company = 'Fidelity Investments', title = 'Full Stack Engineer' WHERE normalized_key = ?",
        (lead.normalized_key,),
    )
    conn.commit()
    conn.close()
    history = out_root / "Fidelity_Investments" / "Full_Stack_Engineer" / "communications" / "Communications_Full_Stack_Engineer.txt"
    history.parent.mkdir(parents=True)
    history.write_text(
        f"Full Stack Engineer @ Fidelity Investments\nCommunications history — 1 entries — job_key: {lead.normalized_key}\n",
        encoding="utf-8",
    )
    assert _history_job_key(history) == lead.normalized_key

    batch = export_on_disk_histories(db_path=db_path, output_root=out_root)

    assert batch["failed"] == 0 and batch["exported"] == 1


def test_history_job_key_is_empty_without_a_header(tmp_path: Path):
    from job_tracker.cli.export_communications import _history_job_key

    plain = tmp_path / "Communications_X.txt"
    plain.write_text("no header here\n", encoding="utf-8")
    assert _history_job_key(plain) == ""
    assert _history_job_key(tmp_path / "missing.txt") == ""
    assert _history_job_key(tmp_path / "Communications_X.odt") == ""


def test_on_disk_rebuild_skips_deleted_leads_set_aside_folders_and_redirect_notes(tmp_path: Path):
    from job_tracker.cli.export_communications import export_on_disk_histories

    db_path = tmp_path / "leads.db"
    out_root = tmp_path / "out"
    conn = connect(db_path)
    junk = JobLead(company="Marriott", title="Stay At Home Position", source_message_id="m1", source_label="x")
    live = JobLead(company="Acme", title="Engineer", source_message_id="m2", source_label="x")
    for lead in (junk, live):
        upsert_lead(conn, lead)
        add_job_conversation(
            conn, JobConversation(job_key=lead.normalized_key, direction="inbound", summary="Hi", body_text="Text.")
        )
    conn.execute("UPDATE job_leads SET status = 'deleted' WHERE normalized_key = ?", (junk.normalized_key,))
    conn.commit()
    conn.close()

    def history(rel: str, first: str) -> Path:
        p = out_root / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(first + "\n", encoding="utf-8")
        return p

    history("Marriott/Stay_At_Home_Position/communications/Communications_Stay_At_Home_Position.txt",
            "Stay At Home Position @ Marriott")
    history("_to_delete_2026-12-15/Acme/Engineer/communications/Communications_Engineer.txt", "Engineer @ Acme")
    history("Acme/Old_Title/communications/Communications_Old_Title.txt",
            "This lead was changed on 2026-11-12 to Engineer @ Acme.")
    history("Acme/Engineer/communications/Communications_Engineer.txt", "Engineer @ Acme")

    batch = export_on_disk_histories(db_path=db_path, output_root=out_root)

    assert (batch["exported"], batch["failed"], batch["skipped"]) == (1, 0, 3)
    # The deleted lead's history was not rewritten.
    assert (out_root / "Marriott/Stay_At_Home_Position/communications/Communications_Stay_At_Home_Position.txt"
            ).read_text(encoding="utf-8") == "Stay At Home Position @ Marriott\n"


def test_outbound_sign_off_keeps_name_and_email():
    body = "Hi Pallavi,\n\nHappy to send my résumé now.\n\nBest,\nShawn\nshawn.becker@spexture.com"
    cleaned = clean_body_for_history(body, summary="RE: Cognizant AWS Architect", direction="outbound")
    assert cleaned.endswith("Best,\nShawn\nshawn.becker@spexture.com")


def test_inbound_signature_block_still_trimmed_to_closing():
    body = "Hi Shawn,\n\nAre you open to this role?\n\nBest,\nJane Doe\njane@example.com"
    cleaned = clean_body_for_history(body, summary="", direction="inbound")
    assert cleaned.endswith("Best,")
    assert "jane@example.com" not in cleaned


def test_each_message_is_preceded_by_a_dated_full_line_separator(seeded_db: Path, tmp_path: Path):
    from job_tracker.cli.export_communications import SEPARATOR_WIDTH

    conn = connect(seeded_db)
    lead = JobLead(company="Acme", title="Engineer", source_message_id="m1", source_label="single-jd")
    add_job_conversation(
        conn,
        JobConversation(
            job_key=lead.normalized_key,
            direction="outbound",
            summary="RE: role",
            body_text="Hi, happy to chat.\n\nBest,\nShawn\nshawn.becker@spexture.com",
            occurred_at="2027-01-01T20:05:14+00:00",
        ),
    )
    conn.close()
    out_root = tmp_path / "out"
    export_main(["--db", str(seeded_db), "--company", "Acme", "--title", "Engineer", "--output-root", str(out_root)])
    lines = (out_root / "Acme" / "Engineer" / "communications" / "Communications_Engineer.txt").read_text(
        encoding="utf-8"
    ).splitlines()
    headers = [i for i, line in enumerate(lines) if " — INBOUND (" in line or " — OUTBOUND (" in line]
    assert len(headers) == 2
    for i in headers:
        sep = lines[i - 1]
        assert sep.startswith("── ") and sep.endswith("───")
        assert len(sep) == SEPARATOR_WIDTH
    outbound = next(i for i in headers if "OUTBOUND" in lines[i])
    assert lines[outbound - 1].startswith("── Fri 2027-01-01 1:05 PM MST ")


def test_message_separator_falls_back_for_missing_or_odd_dates():
    from job_tracker.cli.export_communications import SEPARATOR_WIDTH, message_separator

    assert message_separator("") == "─" * SEPARATOR_WIDTH
    assert message_separator("sometime in May").startswith("── sometime in May ─")
    assert message_separator("2026-07-04T18:00:00+00:00").startswith("── Sat 2026-07-04 12:00 PM MDT ")
