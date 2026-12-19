"""Reading the posting out of a job alert Shawn forwarded to himself (REQUIREMENTS ING-1c)."""

from __future__ import annotations

import base64
import json

import pytest

from job_tracker.email.models import EmailMessage
from job_tracker.pipeline.self_forward import (
    SOURCE,
    SelfForwardError,
    forward_contact,
    forwarded_block,
    pick_posting,
    picked_listing_text,
    posting_url,
    repeat_lead,
)
from job_tracker.pipeline.models import JobContact, JobConversation, JobLead
from job_tracker.pipeline.store import (
    add_job_contact,
    add_job_conversation,
    connect,
    is_own_address,
    own_mailboxes,
    upsert_lead,
)


def _bebee_link(target: str) -> str:
    token = base64.urlsafe_b64encode(json.dumps({"url": target, "p": "cta"}).encode()).decode().rstrip("=")
    return f"https://bebee.com/api/t/c/{token}"


def _forward(body: str, subject: str = "Fwd: alert", sender: str = "Shawn Becker <scbboston@gmail.com>") -> EmailMessage:
    return EmailMessage(id="fwd-1", from_address=sender, subject=subject, body_plain=body)


def _quoted(lines: list[str]) -> str:
    return "\n".join(f"> {ln}" if ln else ">" for ln in lines)


BEBEE = _quoted(
    [
        "Begin forwarded message:",
        "",
        "From: beBee Alerts <noreply@notification.bebee.com>",
        "Subject: Data Engineer — Salt Lake City",
        "Date: December 12, 2026 at 8:52:26 AM MST",
        "To: scbboston@gmail.com",
        "",
        f"beBee <{_bebee_link('https://bebee.com/')}>",
        "Your alert · Data Engineer",
        "There are 18 new postings matching your search today. Here's the strongest fit.",
        "",
        "★ Best match",
        "Northwind Data",
        "Data Engineer",
        "Salt Lake City",
        "",
        f"View role <{_bebee_link('https://bebee.com/us/jobs/data-engineer-northwind-slc?utm_source=bebee')}>",
        "18",
        "The other 17 that match you.",
        "",
        "AData Analytics Engineer",
        "Other Co · Provo",
        f" <{_bebee_link('https://bebee.com/us/jobs/other')}>",
    ]
)

INDEED = "\n".join(
    [
        "Begin forwarded message:",
        "",
        'From: "Indeed" <donotreply@jobalert.indeed.com>',
        "Subject: Staff Full Stack Engineer - Partnerships at Fanfare Inc. 15 more full stack developer jobs in Remote",
        "To: <scbboston@gmail.com>",
        "",
        "Find Jobs <https://www.indeed.com/>",
        "16 new full stack developer jobs (Remote)",
        "Senior Software Engineer — Platform <https://www.indeed.com/rc/clk/dl?jk=aaa111&from=ja>",
        "Blockworks",
        "Remote",
        "\t",
        "Staff Full Stack Engineer - Partnerships <https://www.indeed.com/rc/clk/dl?jk=bbb222&from=ja>",
        "Fanfare Inc.",
        "New York, NY",
        "$144,000 - $237,000 a year",
    ]
)

ZIP_DIGEST = _quoted(
    [
        "---------- Forwarded message ---------",
        "From: ZipRecruiter <alerts@ziprecruiter.com>",
        "Subject: SHAWN, LabelWorks may want to hire you",
        "",
        "Hi SHAWN,",
        "Here are today's jobs recommended for you:",
        "Frontend Engineer (part-time) - AI Trainer  <https://www.ziprecruiter.com/ekm/one>",
        "\t",
        "LabelWorks • West Jordan, UT • On-site +1",
        "$40 - $125/hr",
        "View Details",
        " <https://www.ziprecruiter.com/ekm/one-details>",
        "Data Software Engineer (part-time) - AI Trainer  <https://www.ziprecruiter.com/ekm/two>",
        "\t",
        "LabelWorks • Provo, UT • On-site +1",
    ]
)

ZIP_SINGLE = _quoted(
    [
        "Begin forwarded message:",
        "",
        'From: "Phil @ ZipRecruiter" <phil@ziprecruiter.com>',
        "Subject: Gauss Research & Engineering is looking for candidates like you!",
        "",
        "Hi SHAWN,",
        "I recently found a job at Gauss Research & Engineering for you!",
        "Web Application Developer Intern <https://www.ziprecruiter.com/km/abc>",
        "Gauss Research & Engineering",
        "South Ogden, UT",
    ]
)


def test_bebee_best_match_takes_company_from_the_listing_not_the_subject():
    role = pick_posting(_forward(BEBEE, subject="Fwd: Data Engineer — Salt Lake City"))
    assert (role.company, role.title) == ("Northwind Data", "Data Engineer")
    assert role.apply_url == "https://bebee.com/us/jobs/data-engineer-northwind-slc"
    assert role.source == SOURCE
    assert "Salt Lake City" in role.snippet
    assert "beBee Alerts" in role.snippet


def test_indeed_digest_picks_the_listing_the_subject_names():
    role = pick_posting(_forward(INDEED))
    assert (role.company, role.title) == ("Fanfare Inc.", "Staff Full Stack Engineer - Partnerships")
    assert role.apply_url == "https://www.indeed.com/viewjob?jk=bbb222"
    assert role.confidence == 0.9


def test_ziprecruiter_digest_picks_the_named_company_first_listing():
    role = pick_posting(_forward(ZIP_DIGEST))
    assert (role.company, role.title) == ("LabelWorks", "Frontend Engineer (part-time) - AI Trainer")
    assert role.apply_url == "https://www.ziprecruiter.com/ekm/one"


def test_company_whose_name_contains_engineering_is_still_the_company():
    role = pick_posting(_forward(ZIP_SINGLE))
    assert (role.company, role.title) == ("Gauss Research & Engineering", "Web Application Developer Intern")


def test_first_listing_when_the_subject_names_none():
    body = INDEED.replace(
        "Subject: Staff Full Stack Engineer - Partnerships at Fanfare Inc. 15 more full stack developer jobs in Remote",
        "Subject: Your daily job alert",
    )
    role = pick_posting(_forward(body))
    assert (role.company, role.title) == ("Blockworks", "Senior Software Engineer — Platform")
    assert role.confidence == 0.7


def test_html_only_forward_is_refused():
    message = EmailMessage(id="h", from_address="scbboston@gmail.com", subject="Fwd: x", body_html="<p>hi</p>")
    with pytest.raises(SelfForwardError, match="no plain-text body"):
        pick_posting(message)


def test_subject_falls_back_to_the_outer_subject():
    body = "Begin forwarded message:\nFrom: Alerts <alerts@board.example>\n\nData Engineer <https://x.example/1>\nAcme\n"
    block = forwarded_block(_forward(body, subject="FW: Data Engineer at Acme"))
    assert block.subject == "Data Engineer at Acme"
    assert block.sender == "Alerts <alerts@board.example>"


@pytest.mark.parametrize(
    "body, reason",
    [
        ("Just a note, nothing forwarded here.", "no forwarded-message block"),
        ("Begin forwarded message:\nSubject: hi\n\nbody", "no From: line"),
        ("Begin forwarded message:\nFrom: Someone\n\nbody", "has no address"),
        ("Begin forwarded message:\nFrom: Me <shawn.becker@spexture.com>\n\nbody", "Shawn's own addresses"),
        (
            "---------- Forwarded message ---------\nFrom: Me <sbecker11@icloud.com>\n\n"
            "---------- Forwarded message ---------\nFrom: Me <scb_boston@yahoo.com>\n\nbody",
            "no poster to read",
        ),
        ("Begin forwarded message:\nFrom: A <a@board.example>\n\nNothing to see <https://x.example>\n", "no job listing"),
    ],
)
def test_unreadable_forward_says_why(body, reason):
    with pytest.raises(SelfForwardError, match=reason):
        pick_posting(_forward(body))


def test_title_with_no_company_line_is_not_a_listing():
    body = "Begin forwarded message:\nFrom: A <a@board.example>\n\nData Engineer <https://x.example/1>\n"
    with pytest.raises(SelfForwardError, match="no job listing"):
        pick_posting(_forward(body))


def test_view_role_with_only_title_and_company_above():
    body = (
        "Begin forwarded message:\nFrom: A <a@board.example>\nSubject: Platform Engineer\n\n"
        "Contoso\nPlatform Engineer\nView role <https://x.example/role>\n"
    )
    role = pick_posting(_forward(body))
    assert (role.company, role.title) == ("Contoso", "Platform Engineer")


def test_view_role_without_a_title_above_is_skipped():
    body = "Begin forwarded message:\nFrom: A <a@board.example>\n\nContoso\nView role <https://x.example/role>\n"
    with pytest.raises(SelfForwardError, match="no job listing"):
        pick_posting(_forward(body))


def test_posting_url_leaves_unknown_and_malformed_links_alone():
    assert posting_url("https://www.ziprecruiter.com/ekm/abc") == "https://www.ziprecruiter.com/ekm/abc"
    assert posting_url("https://bebee.com/api/t/c/%%%") == "https://bebee.com/api/t/c/%%%"
    not_json = base64.urlsafe_b64encode(b"[1, 2]").decode()
    assert posting_url(f"https://bebee.com/api/t/c/{not_json}") == f"https://bebee.com/api/t/c/{not_json}"
    assert posting_url("https://www.indeed.com/rc/clk/dl?from=ja") == "https://www.indeed.com/rc/clk/dl?from=ja"


# --- nested forwards and threads (ING-1c) -----------------------------------

RECRUITER_PITCH = [
    "Hi Shawn,",
    "",
    "I have a W2 role you may like.",
    "",
    "Position: Senior Data Engineer",
    "Location: Remote",
    "Apply: https://careers.northwinddata.example/jobs/123",
    "",
    "Thanks,",
    "Jane Doe",
    "Technical Recruiter",
    "Northwind Data Inc.",
    "jane.doe@northwinddata.com",
]


def _nested_pitch(pitch: list[str] = RECRUITER_PITCH, subject: str = "Senior Data Engineer - remote W2") -> str:
    """Jane wrote to Shawn's iCloud address; he forwarded it to his Gmail,
    then from there to the recruiting inbox."""
    return "\n".join(
        [
            "Sending this one along.",
            "",
            "---------- Forwarded message ---------",
            "From: Shawn Becker <sbecker11@icloud.com>",
            "Date: Sun, Dec 13, 2026 at 3:40 PM",
            f"Subject: Fwd: {subject}",
            "To: <scbboston@gmail.com>",
            "",
            "",
            "Begin forwarded message:",
            "",
            "From: Jane Doe <jane.doe@northwinddata.com>",
            f"Subject: {subject}",
            "Date: December 13, 2026 at 9:02:11 AM MST",
            "To: sbecker11@icloud.com",
            "",
            *pitch,
        ]
    )


def test_own_addresses_come_from_config():
    addresses, domains = own_mailboxes()
    assert "scb_boston@yahoo.com" in addresses and "sbecker11@icloud.com" in addresses
    assert domains == ("@spexture.com",)
    assert is_own_address("Shawn <SBECKER11@ME.COM>")
    assert not is_own_address("jane.doe@northwinddata.com")


def test_two_level_nested_forward_reads_the_innermost_poster():
    message = _forward(_nested_pitch(), subject="Fwd: Fwd: Senior Data Engineer - remote W2")
    block = forwarded_block(message)
    assert block.address == "jane.doe@northwinddata.com"
    assert block.subject == "Senior Data Engineer - remote W2"
    assert "Sending this one along." not in block.lines

    role = pick_posting(message)
    assert (role.company, role.title) == ("Northwind Data Inc", "Senior Data Engineer")
    assert role.apply_url == "https://careers.northwinddata.example/jobs/123"
    assert role.snippet.startswith("Forwarded by Shawn from Jane Doe <jane.doe@northwinddata.com>")

    contact = forward_contact("northwind data::senior data engineer", message)
    assert contact is not None
    assert (contact.name, contact.email, contact.source_message_id) == ("Jane Doe", "jane.doe@northwinddata.com", "fwd-1")


def test_forward_of_a_thread_reads_the_poster_and_drops_shawns_replies():
    body = _quoted(
        [
            "---------- Forwarded message ---------",
            "From: Jane Doe <jane.doe@northwinddata.com>",
            "Date: Fri, Dec 11, 2026 at 10:15 AM",
            "Subject: Re: Senior Data Engineer - remote W2",
            "To: Shawn Becker <shawn.becker@spexture.com>",
            "",
            "Following up: the team can talk Tuesday.",
            "",
            "On Thu, Dec 10, 2026 at 4:01 PM Shawn Becker <",
            "shawn.becker@spexture.com> wrote:",
            "> Thanks Jane, what is the interview loop?",
            ">",
            "> On Wed, Dec 9, 2026 at 9:00 AM Jane Doe <jane.doe@northwinddata.com> wrote:",
            *(f">> {ln}" for ln in RECRUITER_PITCH),
        ]
    )
    message = _forward(body, subject="Fwd: Re: Senior Data Engineer - remote W2")
    block = forwarded_block(message)
    assert block.address == "jane.doe@northwinddata.com"
    assert block.messages == 2
    assert block.subject == "Re: Senior Data Engineer - remote W2"
    assert not any("interview loop" in ln for ln in block.lines)
    assert "Position: Senior Data Engineer" in block.lines
    role = pick_posting(message)
    assert (role.company, role.title) == ("Northwind Data Inc", "Senior Data Engineer")


def test_outlook_style_quote_counts_as_a_layer():
    body = "\n".join(
        [
            "FYI",
            "",
            "From: Shawn Becker <sbecker@alum.mit.edu>",
            "Sent: Saturday, December 12, 2026 8:00 PM",
            "To: scbboston@gmail.com",
            "Subject: FW: Senior Data Engineer - remote W2",
            "",
            "From: Jane Doe <jane.doe@northwinddata.com>",
            "Sent: Saturday, December 12, 2026 9:00 AM",
            "Subject: Senior Data Engineer - remote W2",
            "",
            *RECRUITER_PITCH,
        ]
    )
    assert forwarded_block(_forward(body)).address == "jane.doe@northwinddata.com"


def test_a_job_board_sender_is_never_stored_as_a_contact():
    assert forward_contact("acme::data engineer", _forward(BEBEE)) is None
    # Signed by a person, but it is an alert: its listings say so.
    assert forward_contact("gauss::intern", _forward(ZIP_SINGLE)) is None
    assert forward_contact("acme::data engineer", _forward("nothing forwarded")) is None


def test_contact_name_falls_back_to_the_address():
    body = _nested_pitch().replace("From: Jane Doe <jane.doe@northwinddata.com>", "From: jane.doe@northwinddata.com")
    contact = forward_contact("k", _forward(body))
    assert contact is not None and (contact.name, contact.email) == ("Jane Doe", "jane.doe@northwinddata.com")


# --- repeat messages from the same poster -----------------------------------


def _store_pick(conn, message: EmailMessage, *, status: str = "new") -> str:
    role = pick_posting(message)
    lead = JobLead(
        company=role.company,
        title=role.title,
        source_message_id=message.id,
        source_label="self-forward",
        apply_url=role.apply_url,
        extraction_confidence=role.confidence,
        jd_resolved=True,
        jd_source="ats_api",
        jd_text="JD",
        match_pct=81.0,
        matched_skills=["python"],
        verdict="pursue",
        rationale=["scored"],
        status=status,
    )
    upsert_lead(conn, lead)
    key = lead.normalized_key
    contact = forward_contact(key, message)
    contact_id = add_job_contact(conn, contact) if contact else None
    add_job_conversation(
        conn,
        JobConversation(
            job_key=key, contact_id=contact_id, message_id=message.id, direction="inbound",
            summary=message.subject, body_text=message.combined_text,
        ),
    )
    return key


def _again(message: EmailMessage, new_id: str, body: str | None = None) -> EmailMessage:
    return EmailMessage(id=new_id, from_address=message.from_address, subject=message.subject, body_plain=body or message.body_plain)


def test_repeat_forward_of_the_same_email_is_the_same_lead(tmp_path):
    conn = connect(tmp_path / "leads.db")
    first = _forward(_nested_pitch(), subject="Fwd: Fwd: Senior Data Engineer - remote W2")
    key = _store_pick(conn, first)

    assert repeat_lead(conn, first) == (key, repeat_lead(conn, first)[1])
    found = repeat_lead(conn, _again(first, "fwd-2"))
    assert found is not None and found[0] == key
    assert "jane.doe@northwinddata.com is a contact on it" in found[1]


def test_a_job_board_alert_forwarded_twice_matches_through_its_earlier_forward(tmp_path):
    conn = connect(tmp_path / "leads.db")
    first = _forward(BEBEE, subject="Fwd: Data Engineer — Salt Lake City")
    key = _store_pick(conn, first)
    found = repeat_lead(conn, _again(first, "fwd-2"))
    assert found is not None and found[0] == key and "sent mail already on it" in found[1]


def test_same_poster_on_a_different_role_is_not_a_repeat(tmp_path):
    conn = connect(tmp_path / "leads.db")
    first = _forward(_nested_pitch())
    _store_pick(conn, first)
    other_pitch = [ln.replace("Senior Data Engineer", "Staff Platform Engineer") for ln in RECRUITER_PITCH]
    other = _forward(_nested_pitch(other_pitch, subject="Staff Platform Engineer - remote"))
    other.id = "fwd-3"
    assert pick_posting(other).title == "Staff Platform Engineer"
    assert repeat_lead(conn, other) is None


def test_a_colleague_at_the_same_company_domain_on_the_same_role_is_a_repeat(tmp_path):
    conn = connect(tmp_path / "leads.db")
    key = _store_pick(conn, _forward(_nested_pitch()))
    colleague = _nested_pitch().replace("Jane Doe <jane.doe@northwinddata.com>", "Bob Roe <bob.roe@northwinddata.com>")
    found = repeat_lead(conn, _again(_forward(colleague), "fwd-4"))
    assert found is not None and found[0] == key and "@northwinddata.com domain" in found[1]


def test_a_shared_mail_domain_is_not_a_company_match(tmp_path):
    conn = connect(tmp_path / "leads.db")
    jane = _nested_pitch().replace("jane.doe@northwinddata.com>", "jane.doe@gmail.com>")
    _store_pick(conn, _forward(jane))
    bob = _nested_pitch().replace("Jane Doe <jane.doe@northwinddata.com>", "Bob Roe <bob.roe@gmail.com>")
    assert repeat_lead(conn, _again(_forward(bob), "fwd-5")) is None


def test_a_deleted_lead_is_never_a_repeat_target(tmp_path):
    conn = connect(tmp_path / "leads.db")
    first = _forward(_nested_pitch())
    key = _store_pick(conn, first)
    conn.execute("UPDATE job_leads SET status = 'deleted' WHERE normalized_key = ?", (key,))
    assert repeat_lead(conn, _again(first, "fwd-6")) is None


def test_an_unreadable_forward_is_never_a_repeat(tmp_path):
    conn = connect(tmp_path / "leads.db")
    assert repeat_lead(conn, _forward("nothing forwarded")) is None


# --- the picked job's own lines (ING-1e) -------------------------------------


def test_picked_listing_text_keeps_only_the_picked_jobs_fields():
    text = picked_listing_text(_forward(INDEED))
    assert text == "\n".join(
        [
            'Forwarded by Shawn from "Indeed" <donotreply@jobalert.indeed.com> — Staff Full Stack Engineer - '
            "Partnerships at Fanfare Inc. 15 more full stack developer jobs in Remote",
            "Title: Staff Full Stack Engineer - Partnerships",
            "Company: Fanfare Inc.",
            "Location: New York, NY",
            "Pay: $144,000 - $237,000 a year",
            "Link: https://www.indeed.com/viewjob?jk=bbb222",
        ]
    )
    assert "Blockworks" not in text


def test_picked_listing_text_leaves_out_missing_fields():
    text = picked_listing_text(_forward(BEBEE, subject="Fwd: Data Engineer — Salt Lake City"))
    assert "Title: Data Engineer" in text and "Company: Northwind Data" in text
    assert "Location: Salt Lake City" in text
    assert "Pay:" not in text
    assert "Link: https://bebee.com/us/jobs/data-engineer-northwind-slc" in text
    assert "Other Co" not in text


def test_picked_listing_text_reads_hourly_pay():
    text = picked_listing_text(_forward(ZIP_DIGEST))
    assert "Pay: $40 - $125/hr" in text


@pytest.mark.parametrize("body", ["", "FYI", _nested_pitch()])
def test_no_listing_means_no_picked_text(body):
    assert picked_listing_text(_forward(body, subject="Fwd: Senior Data Engineer - remote W2")) is None


ALKU = _quoted(
    [
        "Begin forwarded message:",
        "",
        "From: Molly Tyle <mtyle@alku.com>",
        "Subject: Software Development Contract Opportunity",
        "Date: December 17, 2026 at 3:41:02 PM MST",
        "To: scbboston@gmail.com",
        "",
        "Hi Shawn,",
        "",
        "I'm reaching out because a new project has just come across my desk, and your background caught "
        "my eye at first glance. A client of mine is looking for a Software Developer to support them for an "
        "onsite contract in Pleasont Grove, UT. If you're interested in learning more and seeing if you could "
        "be the candidate their looking for, feel free to book a time with me directly using the link here! "
        "<http://calendly.com/mtyle-alku/30min>",
        "",
        "Best Regards,",
        "Molly Tyle | Semiconductor Recruiter",
        "ALKU",
    ]
)


def test_recruiter_email_with_a_booking_link_is_not_a_job_listing():
    # 2026-12-18: the Calendly link made her opening sentence the title and
    # "Best Regards," the company. It's a recruiter's own email, not an alert.
    message = _forward(ALKU, subject="Fwd: Software Development Contract Opportunity")
    assert picked_listing_text(message) is None
    role = pick_posting(message)
    assert (role.company, role.title) == ("ALKU", "Software Developer")
    assert role.apply_url == ""  # the Calendly link is not a posting


@pytest.mark.parametrize(
    "line",
    [
        "Senior Data Engineer <https://www.calendly.com/someone/15min>",
        "Data Engineer — let's talk <https://meetings.hubspot.com/someone>",
    ],
)
def test_booking_links_never_make_a_listing(line):
    body = _quoted(["Begin forwarded message:", "", "From: R <r@agency.com>", "Subject: Hi", "", line, "Agency Inc"])
    assert picked_listing_text(_forward(body)) is None


def test_recruiter_email_unsubscribe_link_is_not_the_apply_link():
    # 2026-12-18: the real ALKU email ends with Bullhorn's unsubscribe link,
    # which became the lead's apply link.
    body = ALKU.replace(
        "> ALKU",
        "> ALKU\n>\n> Unsubscribe <https://public-rest42.bullhornstaffing.com/rest-services/email/"
        "unsubscribe?privateLabelID=1869&updKey=abc>",
    )
    assert body != ALKU
    role = pick_posting(_forward(body, subject="Fwd: Software Development Contract Opportunity"))
    assert (role.company, role.title) == ("ALKU", "Software Developer")
    assert role.apply_url == ""


@pytest.mark.parametrize(
    "line",
    [
        "Data Engineer <https://mail.agency.com/email/unsubscribe?id=1>",
        "Data Engineer <https://agency.com/manage-preferences?u=1>",
    ],
)
def test_mail_system_links_never_make_a_listing(line):
    body = _quoted(["Begin forwarded message:", "", "From: R <r@agency.com>", "Subject: Hi", "", line, "Agency Inc"])
    assert picked_listing_text(_forward(body)) is None


def test_a_sign_off_is_never_a_listings_company():
    body = _quoted(
        ["Begin forwarded message:", "", "From: R <r@agency.com>", "Subject: Hi", "",
         "Data Engineer <https://jobs.example.com/1>", "Thanks,", "Remote"]
    )
    assert picked_listing_text(_forward(body)) is None
