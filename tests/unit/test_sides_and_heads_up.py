"""Whose side a problem is on, and the heads-up Owen can send (decision 6, Dec 3 2026)."""

from datetime import UTC, datetime, timedelta

import pytest

from tests.unit.test_notify_sites_logging import message
from tideline.heads_up import HeadsUp, draft, registrar_brand
from tideline.notify.base import describe, render_body, render_html
from tideline.notify.digest import Digest, RunSummary, StillOpen, render_text
from tideline.notify.digest import render_html as render_summary_html
from tideline.sides import handling, side_of

WHEN = datetime(2026, 12, 15, 14, 0, tzinfo=UTC)

# What a domain result's detail holds (tideline.checks.domain.evaluate).
RENEWS_IN_20 = {
    "domain": "drumkeeran.ca",
    "registrar": "Webnames.ca Inc.",
    "expiry": "2027-01-04",
    "days_left": 20,
    "statuses": ["active"],
}


def every_heads_up() -> list[HeadsUp]:
    """One of each kind of heads-up Tideline can draft."""
    domain = "example.ca"
    details = [
        ("domain", "warn", "", RENEWS_IN_20),
        ("domain", "warn", "", {**RENEWS_IN_20, "registrar": "Open Provider Inc."}),
        ("domain", "fail", "", {**RENEWS_IN_20, "days_left": 3, "expiry": "2026-12-18"}),
        ("domain", "fail", "", {**RENEWS_IN_20, "days_left": 1}),
        ("domain", "fail", "", {**RENEWS_IN_20, "days_left": 0}),
        ("domain", "fail", "", {**RENEWS_IN_20, "days_left": -2, "expiry": "2026-12-13"}),
        ("domain", "fail", "", {**RENEWS_IN_20, "statuses": ["redemption period"]}),
        ("domain", "fail", "", {**RENEWS_IN_20, "statuses": ["pending delete"]}),
        ("domain", "fail", "", {**RENEWS_IN_20, "statuses": ["client hold"]}),
        ("email_auth", "fail", "", {"spf_records": ["v=spf1 a", "v=spf1 include:x"]}),
        (
            "email_auth",
            "fail",
            "SPF needs 12 DNS lookups, over the limit of 10",
            {"spf_records": ["v=spf1 include:a"], "spf_lookups": 12},
        ),
        (
            "links",
            "warn",
            "",
            {"external_broken": [{"url": "https://a.com/x", "found_on": "https://example.ca/"}]},
        ),
        (
            "links",
            "warn",
            "",
            {
                "external_broken": [
                    {"url": f"https://a.com/{n}", "found_on": "https://example.ca/about"}
                    for n in range(7)
                ]
            },
        ),
    ]
    drafts = [
        draft(kind, status, domain=domain, summary=summary, detail=detail)
        for kind, status, summary, detail in details
    ]
    drafts.append(draft("links", "warn", domain=domain, detail=details[-1][3], site_editor=False))
    assert all(d is not None for d in drafts)
    return [d for d in drafts if d is not None]


# --- whose side --------------------------------------------------------------------


@pytest.mark.parametrize(
    ("kind", "status", "side"),
    [
        ("uptime", "fail", "owen"),
        ("content", "fail", "owen"),
        ("tls", "warn", "owen"),
        ("form", "fail", "owen"),
        ("domain", "warn", "client"),
        ("domain", "critical", "client"),
        ("dns", "fail", "client"),
        ("email_auth", "warning", "client"),
        # A broken link to one of the site's own pages is in the site Owen built...
        ("links", "fail", "owen"),
        ("links", "critical", "owen"),
        # ...one only to another website is the client's.
        ("links", "warn", "client"),
        ("links", "warning", "client"),
        # With nothing to go on, Owen looks first.
        ("links", None, "owen"),
    ],
)
def test_every_problem_is_on_one_side(kind, status, side):
    assert side_of(kind, status) == side


def test_owens_side_is_fixed_free_for_everyone():
    for care_plan in (True, False):
        h = handling("form", "fail", care_plan=care_plan, domain="example.ca")
        assert (h.side, h.label, h.heads_up) == ("owen", "Your side", None)
        assert h.note == "Yours to fix, free, care plan or not."


def test_on_the_care_plan_their_side_is_fixed_not_headed_up():
    h = handling("domain", "warn", care_plan=True, domain="drumkeeran.ca", detail=RENEWS_IN_20)
    assert (h.side, h.label, h.heads_up) == ("client", "Their side", None)
    assert h.note == "They're on the care plan, so sort it for them. It's included."


def test_without_the_plan_their_side_gets_a_heads_up():
    h = handling("domain", "warn", care_plan=False, domain="drumkeeran.ca", detail=RENEWS_IN_20)
    assert h.side == "client"
    assert h.area == "their domain"
    assert h.note.startswith("Not on the care plan: send them the heads-up.")
    assert "$40 an hour" in h.note
    assert h.heads_up is not None
    assert h.owen_facts == ("Registrar on record: Webnames.ca Inc.",)


@pytest.mark.parametrize(
    ("kind", "status", "care_plan", "heading"),
    [
        ("domain", "warn", False, "The fix, if you do it"),
        ("email_auth", "warn", False, "The fix, if you do it"),
        ("links", "warn", False, "The fix, if you do it"),
        ("dns", "fail", False, "What to do"),  # Owen's call first: accept it, or ask
        ("domain", "warn", True, "What to do"),  # on the plan, the fix is his
        ("uptime", "fail", False, "What to do"),
    ],
)
def test_the_checks_advice_is_headed_for_whoever_fixes_it(kind, status, care_plan, heading):
    h = handling(kind, status, care_plan=care_plan, domain="drumkeeran.ca", detail=RENEWS_IN_20)
    assert h.fix_label == heading


@pytest.mark.parametrize(
    ("kind", "status", "summary", "says"),
    [
        # Most DNS changes are meant, including Owen's own (giauto.ca, Nov 15).
        ("dns", "fail", "DNS changed: example.ca TXT added", "Look first."),
        # Ten client domains have had these since September with no complaint.
        ("email_auth", "warn", "No DMARC record", "A gap that breaks nothing today"),
        ("email_auth", "fail", "The domain does not resolve: NXDOMAIN", "The domain check says"),
        # The registry's answer can have gaps: Owen checks before telling anyone.
        ("domain", "warn", "No registration record found (RDAP 404)", "Look it up yourself"),
    ],
)
def test_their_side_with_nothing_worth_sending(kind, status, summary, says):
    h = handling(kind, status, care_plan=False, domain="example.ca", summary=summary)
    assert h.side == "client"
    assert h.heads_up is None
    assert h.note.startswith(says)


def test_a_links_problem_follows_its_latest_result():
    """Owen fixed the broken link to the site's own page; one to another site is left."""
    detail = {"external_broken": [{"url": "https://a.com/x", "found_on": "https://e.ca/"}]}
    assert handling("links", "fail", care_plan=False, domain="e.ca").side == "owen"
    after = handling("links", "warn", care_plan=False, domain="e.ca", detail=detail)
    assert after.side == "client"
    assert after.heads_up is not None


# --- registrars -------------------------------------------------------------------


@pytest.mark.parametrize(
    ("rdap", "brand"),
    [
        # Every registrar name Tideline's database held on Dec 3 2026.
        ("Webnames.ca Inc.", "Webnames"),
        ("Go Daddy Domains Canada, Inc", "GoDaddy"),
        ("GoDaddy.com, LLC", "GoDaddy"),
        ("HOSTINGER operations, UAB", "Hostinger"),
        ("BareMetal.com inc", "BareMetal"),
        # Wholesalers: a .ca bought at Hostinger shows Open Provider, so never name them.
        ("Open Provider Inc.", None),
        ("CENTRALNIC CANADA INC", None),
        ("Tucows Domains Inc.", None),
        # And the registrars of the three sites added on Dec 3.
        ("FastDomain Inc.", "Bluehost"),
        ("Automattic Inc.", "WordPress.com"),
    ],
)
def test_registrar_names_a_client_would_recognise(rdap, brand):
    assert registrar_brand(rdap) == brand


def test_a_wholesale_registrar_is_left_out_of_the_heads_up_but_told_to_owen():
    detail = {**RENEWS_IN_20, "registrar": "Open Provider Inc."}
    h = handling("domain", "warn", care_plan=False, domain="giauto.ca", detail=detail)
    assert h.heads_up is not None
    assert "Open Provider" not in h.heads_up.text
    assert "sign in wherever you registered it" in h.heads_up.body
    assert h.owen_facts[0].startswith("Registrar on record: Open Provider Inc, a wholesaler")


# --- the heads-up's words -----------------------------------------------------------


def test_the_renewal_heads_up_in_full():
    """The example from the plan: a domain renewing in 20 days on a card that may have expired."""
    h = draft("domain", "warn", domain="drumkeeran.ca", detail=RENEWS_IN_20)
    assert h is not None
    assert h.subject == "Your domain renews on 4 January"
    assert h.body == (
        "Hi,\n\n"
        "A quick heads-up from the check I run on your website twice a month.\n\n"
        "Your domain, drumkeeran.ca, is due to renew on 4 January 2027, in 20 days. "
        "It's registered with Webnames.\n\n"
        "If the card on your Webnames account has expired or changed since it last renewed, "
        "the renewal won't go through, and if the domain lapses, your website and any email "
        "addresses on it stop working. It's worth taking a minute to sign in to Webnames and "
        "check the card, or to renew it early.\n\n"
        "If you'd rather I take care of it, I'm happy to, at $40 an hour.\n\n"
        "Thanks,\nOwen"
    )
    assert h.text.startswith("Subject: Your domain renews on 4 January\n\nHi,")


@pytest.mark.parametrize(
    ("days", "subject", "phrase"),
    [
        (3, "Your domain expires on 18 December", "expires on 18 December 2026, in 3 days"),
        (1, "Your domain expires on 18 December", "18 December 2026, tomorrow"),
        (0, "Your domain expires on 18 December", "18 December 2026, today"),
    ],
)
def test_a_domain_about_to_lapse_says_today(days, subject, phrase):
    detail = {**RENEWS_IN_20, "days_left": days, "expiry": "2026-12-18"}
    h = draft("domain", "fail", domain="drumkeeran.ca", detail=detail)
    assert h is not None
    assert h.subject == subject
    assert phrase in h.body
    assert "Please sign in to Webnames today and renew it" in h.body


@pytest.mark.parametrize(
    ("status", "subject", "phrase"),
    [
        ("redemption period", "Your domain has expired", "redemption period"),
        ("pendingDelete", "Your domain is about to be deleted", "contact Webnames today"),
        ("client hold", "Your domain has been put on hold", "confirm your contact details"),
        ("server hold", "Your domain has been put on hold", "have stopped working"),
    ],
)
def test_a_lapsed_domain_says_what_happened(status, subject, phrase):
    h = draft("domain", "fail", domain="x.ca", detail={**RENEWS_IN_20, "statuses": [status]})
    assert h is not None
    assert (h.subject, phrase in h.body) == (subject, True)


def test_an_expired_domain():
    detail = {**RENEWS_IN_20, "days_left": -2, "expiry": "2026-12-13"}
    h = draft("domain", "fail", domain="x.ca", detail=detail)
    assert h is not None
    assert h.subject == "Your domain has expired"
    assert "expired on 13 December 2026" in h.body


def test_no_heads_up_without_a_date_to_quote():
    assert draft("domain", "warn", domain="x.ca", detail={"registrar": "GoDaddy.com, LLC"}) is None


def test_two_spf_records():
    detail = {"spf_records": ["v=spf1 a", "v=spf1 include:x"]}
    h = draft("email_auth", "fail", domain="davesbakery.ca", detail=detail)
    assert h is not None
    assert h.subject == "Email from davesbakery.ca may be going to spam"
    assert "has two SPF records" in h.body
    assert "SPF is a setting on your domain" in h.body  # what it is, in a few words
    assert "merge them into one" in h.body


def test_too_many_spf_lookups():
    h = draft(
        "email_auth",
        "critical",
        domain="x.ca",
        summary="SPF needs 13 DNS lookups, over the limit of 10",
        detail={"spf_records": ["v=spf1 include:a"]},
    )
    assert h is not None
    assert "now needs 13 lookups to check, over the limit of 10" in h.body


def test_one_broken_link_to_another_site():
    detail = {
        "external_broken": [
            {
                "url": "https://www.saltspringseeds.com/lettuce?utm_source=x",
                "found_on": "https://www.southridgeonpenderisland.com/in-the-store",
            }
        ]
    }
    h = draft("links", "warn", domain="southridgeonpenderisland.com", detail=detail)
    assert h is not None
    assert h.subject == "A link on your website no longer works"
    assert "saltspringseeds.com/lettuce, on southridgeonpenderisland.com/in-the-store." in h.body
    assert "yourself in your site editor" in h.body
    assert "where it should go now, and I'll change it for you" in h.body


def test_several_links_are_listed_and_counted():
    h = every_heads_up()[-2]  # seven broken links, with a site editor
    assert h.subject == "Seven links on your website no longer work"
    assert h.body.count("\n- a.com/") == 5
    assert "- and 2 more" in h.body
    assert "where they should go now, and I'll change them" in h.body


def test_a_site_without_an_editor_is_not_sent_to_one():
    h = every_heads_up()[-1]
    assert "site editor" not in h.body
    assert "or if they should come out" in h.body


def test_every_heads_up_keeps_owens_rules():
    for h in every_heads_up():
        text = h.text
        assert "—" not in text, text  # no em dashes, ever
        assert "care plan" not in text.lower(), text  # no sales pitch
        assert "$40 an hour" in text, text
        assert text.count("\n\nThanks,\nOwen") == 1 and text.endswith("Owen")
        assert h.body.startswith("Hi,\n\nA quick heads-up from the check I run")


# --- in Owen's email ------------------------------------------------------------------


def domain_message(**overrides):
    values = dict(
        site_name="Drumkeeran House",
        domain="drumkeeran.ca",
        check_kind="domain",
        check_key="domain:drumkeeran.ca",
        severity="warning",
        summary="Registration expires in 20 days, on 4 January 2027",
        detail=RENEWS_IN_20,
    )
    return message(**(values | overrides))


class Inbox:
    channel = "test"

    def __init__(self) -> None:
        self.sent: list[tuple[str, str, str]] = []

    async def send(self, msg) -> None:  # pragma: no cover - the digest never forwards alerts
        raise AssertionError

    async def send_report(self, subject: str, text: str, html: str) -> str:
        self.sent.append((subject, text, html))
        return "id"


async def test_the_summary_carries_the_heads_up_to_send():
    inbox = Inbox()
    digest = Digest(inbox)
    await digest.send(domain_message())
    await digest.send(message(check_kind="form", summary="The form posts to /api, which 404s"))
    assert await digest.flush(WHEN, still_open=[]) == "id"

    [(subject, text, html)] = inbox.sent
    assert subject == "Tideline check: 2 new problems, 1 heads-up to send"
    assert "Their side (their domain). Not on the care plan: send them the heads-up." in text
    assert "Registrar on record: Webnames.ca Inc." in text
    assert "Your side (the contact form). Yours to fix, free, care plan or not." in text
    assert "Heads-up to send (copy it, add their name; Tideline never sends it):" in text
    assert "    Subject: Your domain renews on 4 January" in text
    assert "    Your domain, drumkeeran.ca, is due to renew on 4 January 2027" in text
    assert "Heads-up to send · copy it, add their name" in html
    assert "Your domain, drumkeeran.ca, is due to renew on 4 January 2027" in html
    assert "—" not in text + html


async def test_a_care_plan_client_gets_a_fix_not_a_heads_up():
    inbox = Inbox()
    digest = Digest(inbox)
    await digest.send(domain_message(care_plan=True))
    await digest.flush(WHEN, still_open=[])
    [(subject, text, html)] = inbox.sent
    assert subject == "Tideline check: 1 new problem"
    assert "They're on the care plan, so sort it for them. It's included." in text
    assert "Heads-up to send" not in text + html


def test_a_fix_has_no_side_to_act_on():
    view = describe(domain_message(kind="resolved", resolved_at=WHEN))
    assert view.handling is None


def test_still_open_problems_say_whose_side():
    still = [
        StillOpen("Figs & Honey", "links", "critical", "Broken link: /testimonials", WHEN),
        StillOpen("Daves' Bakery", "dns", "critical", "DNS changed", WHEN),
    ]
    summary = RunSummary.of([message(kind="resolved", resolved_at=WHEN)], still, WHEN)
    text = render_text(summary)
    assert "Figs & Honey, links (your side): Broken link: /testimonials" in text
    assert "Daves' Bakery, DNS (their side): DNS changed" in text
    assert "· their side" in render_summary_html(summary)


def test_a_single_alert_email_says_whose_side_and_carries_the_heads_up():
    msg = domain_message(site_id=4)
    body = render_body(msg)
    assert "Their side (their domain). Not on the care plan" in body
    assert "Subject: Your domain renews on 4 January" in body
    assert "Heads-up to send · copy it, add their name" in render_html(msg)


def test_a_heads_up_for_a_link_quotes_the_result_not_the_incident():
    msg = message(
        check_kind="links",
        check_key="links:https://example.ca/",
        severity="warning",
        summary="Broken link to another site: a.com/x returns 404",
        opened_at=WHEN - timedelta(days=14),
        detail={"external_broken": [{"url": "https://a.com/x", "found_on": "https://example.ca/"}]},
    )
    view = describe(msg)
    assert view.handling is not None and view.handling.heads_up is not None
    assert "a.com/x, on your home page." in view.handling.heads_up.body


def test_the_alert_heads_the_advice_for_whoever_fixes_it():
    body = render_body(domain_message())
    assert "The fix, if you do it: Renew the domain at its registrar" in body
    assert "What to do:" not in body
    assert "The fix, if you do it.</strong>" in render_html(domain_message())
    on_the_plan = render_body(domain_message(care_plan=True))
    assert "What to do: Renew the domain" in on_the_plan


async def test_a_renewal_that_turns_urgent_sends_a_sharper_heads_up():
    """Open at 20 days (a warning), escalated under 7 (critical): the escalation
    is news in the summary, and its heads-up says to renew today."""
    inbox = Inbox()
    digest = Digest(inbox)
    five_days = RENEWS_IN_20 | {"expiry": "2026-12-20", "days_left": 5}
    await digest.send(
        domain_message(
            kind="escalated",
            severity="critical",
            summary="Registration expires in 5 days, on 20 December 2026",
            detail=five_days,
        )
    )
    await digest.flush(WHEN, still_open=[])
    [(subject, text, _)] = inbox.sent
    assert subject.endswith("1 heads-up to send")
    assert "Subject: Your domain expires on 20 December" in text
    assert "Please sign in to Webnames today and renew it" in text
