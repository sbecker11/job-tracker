"""Reading the posting out of a job alert Shawn forwarded to himself (REQUIREMENTS ING-1c)."""

from __future__ import annotations

import base64
import json

import pytest

from job_tracker.email.models import EmailMessage
from job_tracker.pipeline.self_forward import (
    SOURCE,
    SelfForwardError,
    forwarded_block,
    pick_posting,
    posting_url,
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
