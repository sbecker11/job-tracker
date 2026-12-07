"""CARD-20: LinkedIn's notification footer is not shown with a message."""

from __future__ import annotations

from job_tracker.pipeline.pending_workflow import clean_message_body_for_display, strip_linkedin_footer

# Made-up tracking values in the shape LinkedIn uses.
TRACK = (
    "lang=en&lipi=urn%3Ali%3Apage%3Aemail_email_hire_inmail_initial_single_01%3BAAAAbbbbCCCC%3D%3D"
    "&midToken=AAAA1111bbbb&midSig=0aaaa_BBBB&trk=eml-email_hire_inmail_initial_single_01-footer"
    "&trkEmail=eml-email_hire_inmail_initial_single_01-footer-null-aaaa~bbbb~cc-null-null&eid=aaaa-bbbb-cc"
)
LEARN = f"Learn why we included this: https://www.linkedin.com/help/linkedin/answer/4788?{TRACK}"
UNSUB = f"Unsubscribe: https://www.linkedin.com/comm/mypreferences/u/emailunsub?action=updateEmailSubscription&{TRACK}"
HELP = f"Help: https://www.linkedin.com/help/linkedin/answer/67?{TRACK}"
COPYRIGHT = "© 2026 LinkedIn Corporation, 1‌000 West Maude Avenue, Sunnyvale, CA 94085."
TRADEMARK = "LinkedIn and the LinkedIn logo are registered trademarks of LinkedIn."
MESSAGE = "Hi Shawn,\n\nI have a Data Engineer role with a client of ours. Are you open to a quick chat?\n\nPat"

FOOTER = "\n".join(
    [
        "----------------------------------------",
        "",
        "This email was intended for Shawn Becker (Senior Software & Data Engineer)",
        LEARN,
        "You are receiving LinkedIn notification emails.",
        "",
        "",
        UNSUB,
        HELP,
        "",
        COPYRIGHT,
        TRADEMARK,
    ]
)


def test_the_footer_block_is_removed_and_the_message_is_kept():
    cleaned = clean_message_body_for_display(f"{MESSAGE}\n\n    \n\n{FOOTER}")
    assert cleaned == MESSAGE


def test_windows_line_endings_are_handled():
    body = f"{MESSAGE}\n\n{FOOTER}".replace("\n", "\r\n")
    cleaned = clean_message_body_for_display(body)
    assert cleaned == MESSAGE.replace("\n", "\r\n")


def test_the_job_alert_footer_is_removed_too():
    footer = "\n".join(
        [
            "----------------------------------------",
            "This email was intended for Shawn Becker (Senior Software & Data Engineer)",
            LEARN,
            "You are receiving Job Alert emails.",
            f"Manage your job alerts: https://www.linkedin.com/comm/jobs/alerts?{TRACK}",
            f"{UNSUB} · {HELP}",
            COPYRIGHT,
            TRADEMARK,
        ]
    )
    body = f"Data Engineer\nAcme\nView job: https://www.linkedin.com/comm/jobs/view/123\n\n{footer}"
    cleaned = clean_message_body_for_display(body)
    assert cleaned == "Data Engineer\nAcme\nView job: https://www.linkedin.com/comm/jobs/view/123"


def test_a_quoted_footer_is_removed_and_the_text_around_it_stays():
    """A reply that quotes the notification: the mail client re-wraps the footer
    and puts its links on their own lines."""
    quoted = "\n".join(
        [
            "> Pat",
            ">",
            "> This email was intended for Shawn Becker (Senior Software, Full",
            "> Stack, & Data Engineer · AI/ML Engineer)",
            "> Learn why we included this.",
            f"> <https://www.linkedin.com/help/linkedin/answer/4788?{TRACK}>",
            "> You are receiving LinkedIn notification emails.",
            "> Unsubscribe",
            f"> <https://www.linkedin.com/comm/mypreferences/u/emailunsub?{TRACK}>",
            ">    ·   Help",
            f"> <https://www.linkedin.com/help/linkedin/answer/67?{TRACK}>",
            "> [image: LinkedIn]",
            "> <https://www.linkedin.com/comm/feed/>",
            f"> {COPYRIGHT} Li",
            "> nkedIn and the LinkedIn logo are registered trademarks of LinkedIn.",
            ">",
        ]
    )
    body = f"Thanks Pat, can you send the description?\n\nBest, Shawn\n\n> Hi Shawn,\n{quoted}\nSent from my phone"
    cleaned = clean_message_body_for_display(body)
    assert cleaned == (
        "Thanks Pat, can you send the description?\n\nBest, Shawn\n\n> Hi Shawn,\n> Pat\n>\n>\nSent from my phone"
    )


def test_two_footers_in_one_mail_are_removed_separately():
    body = f"{MESSAGE}\n\n{FOOTER}\n\nOn Monday Pat wrote:\nSecond message, still wanted.\n\n{FOOTER}"
    cleaned = clean_message_body_for_display(body)
    assert "Second message, still wanted." in cleaned
    assert cleaned.startswith(MESSAGE)
    for gone in ("intended for", "Learn why", "Unsubscribe", "Help:", "LinkedIn Corporation", "trademarks", "-----"):
        assert gone not in cleaned


def test_a_footer_line_left_on_its_own_is_removed():
    body = f"{MESSAGE}\n{LEARN}\n{UNSUB}\n{HELP}\n"
    assert clean_message_body_for_display(body) == MESSAGE


def test_another_senders_notice_and_links_are_left_alone():
    body = (
        f"{MESSAGE}\n\n"
        "----------------------------------------\n"
        "This email was intended for pat@example.com\n"
        "Unsubscribe: https://example.com/unsubscribe?id=1\n"
        "Help: https://example.com/help\n"
        "Example Jobs · 1 Main Street, Springfield\n"
    )
    assert clean_message_body_for_display(body) == body


def test_a_recruiter_writing_about_linkedin_is_left_alone():
    body = (
        "Hi Shawn,\n\nI found you on LinkedIn. Help me understand what you are looking for.\n"
        "Unsubscribe from my list any time.\n-----\nPat  \n\n"
    )
    assert clean_message_body_for_display(body) == body
    assert strip_linkedin_footer(body) is body


def test_the_rule_stays_when_no_footer_follows_it():
    body = "Role details\n----------------------------------------\nRemote, W2\n"
    assert clean_message_body_for_display(body) == body


def test_strip_keeps_blank_lines_for_callers_that_trim_themselves():
    """The communications export measures what is left, so the stripper removes
    the footer only; the page's cleaner trims the end."""
    body = f"{MESSAGE}\n\n    \n\n{FOOTER}"
    assert strip_linkedin_footer(body) == f"{MESSAGE}\n\n    \n"
    assert strip_linkedin_footer("") == "" and strip_linkedin_footer(None) == ""
