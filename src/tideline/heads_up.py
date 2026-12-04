"""The heads-up Owen can send a client about a problem on their side.

Only for a client without the care plan (on the plan, Owen just fixes it), and
only for a problem worth their time: a domain about to lapse or lapsed, email
that is failing authentication, a link to another website that no longer
works. A gap that breaks nothing (no DMARC record) and a DNS change (most are
meant) get no draft: Owen looks first (`tideline.sides`).

**Tideline never sends one.** It drafts the words into Owen's run summary and
onto the site's page in the dashboard; Owen reads it, adds the name, and sends
it himself, or doesn't. Tideline holds no client email address, so it could
not send one even by mistake (README, "Incident rules").

The voice is Owen's (docs/brand.md, "A heads-up to a client"): plain words,
what it is, what to do, and that Owen can sort it at $40 an hour. No sales
pitch (never the care plan), no jargon without a few words saying what it is,
and no em dashes.
"""

import re
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import date
from typing import Any
from urllib.parse import urlparse

from tideline.brand import human_date, number_word, short_url

RATE = "$40 an hour"
OPENING = "A quick heads-up from the check I run on your website twice a month."
SIGN_OFF = "Thanks,\nOwen"

# Links listed by name in one heads-up; any more are counted.
MAX_LINKS_LISTED = 5

# RDAP's registrar name, to the name a client signs in to. Only names that are
# the same company the client deals with: Open Provider, CentralNic and Tucows
# sell through resellers (a .ca bought at Hostinger shows Open Provider), so
# those are left unnamed rather than send a client to the wrong company.
REGISTRAR_BRANDS: tuple[tuple[str, str], ...] = (
    ("godaddy", "GoDaddy"),
    ("go daddy", "GoDaddy"),
    ("hostinger", "Hostinger"),
    ("webnames", "Webnames"),
    ("automattic", "WordPress.com"),
    ("wordpress", "WordPress.com"),
    ("fastdomain", "Bluehost"),
    ("bluehost", "Bluehost"),
    ("squarespace", "Squarespace"),
    ("namecheap", "Namecheap"),
    ("wix.com", "Wix"),
    ("baremetal", "BareMetal"),
    ("cloudflare", "Cloudflare"),
    ("porkbun", "Porkbun"),
    ("ionos", "IONOS"),
    ("network solutions", "Network Solutions"),
    ("rebel", "Rebel"),
    ("canspace", "CanSpace"),
    ("easydns", "easyDNS"),
    ("dynadot", "Dynadot"),
    ("gandi", "Gandi"),
    ("namesilo", "NameSilo"),
    ("shopify", "Shopify"),
)


@dataclass(frozen=True)
class HeadsUp:
    """An email for Owen to send, or not: a subject and a plain-text body."""

    subject: str
    body: str

    @property
    def text(self) -> str:
        """The whole thing, the way it is shown for copying."""
        return f"Subject: {self.subject}\n\n{self.body}"

    @property
    def paragraphs(self) -> list[list[str]]:
        """The body as paragraphs of lines, for HTML (an email or the dashboard),
        where a line break has to be written as one."""
        return [paragraph.split("\n") for paragraph in self.body.split("\n\n")]


def registrar_brand(registrar: str) -> str | None:
    """The company a client signs in to, from RDAP's registrar name, or None
    when the name is a wholesaler's (or unknown)."""
    lowered = registrar.lower()
    for needle, brand in REGISTRAR_BRANDS:
        if needle in lowered:
            return brand
    return None


def draft(
    kind: str,
    status: str | None,
    *,
    domain: str,
    summary: str = "",
    detail: Mapping[str, Any] | None = None,
    site_editor: bool = True,
) -> HeadsUp | None:
    """The heads-up for one problem on the client's side, or None when there
    is nothing worth sending them (see the module's docstring)."""
    detail = detail or {}
    if kind == "domain":
        return _domain(domain, detail)
    if kind == "email_auth" and status in ("fail", "critical"):
        return _email(domain, summary, detail)
    if kind == "links" and status in ("warn", "warning"):
        return _links(detail, site_editor)
    return None


def _letter(subject: str, *paragraphs: str) -> HeadsUp:
    body = "\n\n".join(("Hi,", OPENING, *paragraphs, SIGN_OFF))
    return HeadsUp(subject, body)


def _today(sign_in: str) -> str:
    """ "sign in to GoDaddy today", but "sign in today wherever you registered it"."""
    if sign_in.startswith("sign in to "):
        return f"{sign_in} today"
    return sign_in.replace("sign in ", "sign in today ", 1)


def _in_days(days: int) -> str:
    if days <= 0:
        return "today"
    if days == 1:
        return "tomorrow"
    return f"in {days} days"


# --- the domain -------------------------------------------------------------------

# EPP statuses (as RDAP writes them) that mean the registration has lapsed.
_REDEMPTION = ("redemptionperiod", "redemption period")
_PENDING_DELETE = ("pendingdelete", "pending delete")
_HOLD = ("clienthold", "client hold", "serverhold", "server hold")


def _domain(domain: str, detail: Mapping[str, Any]) -> HeadsUp | None:
    statuses = {str(s).lower().replace("_", " ").strip() for s in detail.get("statuses") or []}
    registrar = str(detail.get("registrar") or "")
    brand = registrar_brand(registrar) if registrar else None
    # Where they sign in: the company by name when it's one they deal with.
    at = brand or "the company you registered it with"
    sign_in = f"sign in to {brand}" if brand else "sign in wherever you registered it"

    if statuses & set(_REDEMPTION):
        return _letter(
            "Your domain has expired",
            f"Your domain, {domain}, has expired and is in its redemption period, so your "
            "website and any email addresses on it have stopped working.",
            "It can still be recovered for a short time, usually for a fee, by renewing it. "
            f"Please {_today(sign_in)} and renew it. Once that window closes, anyone can "
            "register it.",
            f"If you'd rather I take care of it, I'm happy to, at {RATE}.",
        )
    if statuses & set(_PENDING_DELETE):
        return _letter(
            "Your domain is about to be deleted",
            f"Your domain, {domain}, has expired and is about to be deleted from the registry, "
            "so your website and any email addresses on it have stopped working.",
            f"It may still be possible to save it. Please contact {at} today and ask.",
            f"If you'd rather I take care of it, I'm happy to, at {RATE}.",
        )
    if statuses & set(_HOLD):
        return _letter(
            "Your domain has been put on hold",
            f"Your domain, {domain}, has been put on hold, so your website and any email "
            "addresses on it have stopped working.",
            "A hold usually means a renewal payment didn't go through, or an email asking you "
            f"to confirm your contact details wasn't answered. Please {_today(sign_in)}, and "
            "look in your inbox for an email from them.",
            f"If you'd rather I take care of it, I'm happy to, at {RATE}.",
        )

    expiry_text = detail.get("expiry")
    days_left = detail.get("days_left")
    if not expiry_text or days_left is None:
        return None  # no date, and nothing lapsed: nothing true to say yet
    expiry_day = date.fromisoformat(str(expiry_text))
    expiry = human_date(expiry_day)
    days = int(days_left)

    if days < 0:
        return _letter(
            "Your domain has expired",
            f"Your domain, {domain}, expired on {expiry}, so your website and any email "
            "addresses on it will stop working, if they haven't already.",
            f"Most registrars let you renew for a short time after it expires. Please "
            f"{_today(sign_in)} and renew it.",
            f"If you'd rather I take care of it, I'm happy to, at {RATE}.",
        )
    if days < 7:
        return _letter(
            f"Your domain expires on {human_date(expiry_day, year=False)}",
            f"Your domain, {domain}, expires on {expiry}, {_in_days(days)}, and hasn't renewed "
            "yet. If it lapses, your website and any email addresses on it stop working.",
            f"Please {_today(sign_in)} and renew it, and check the card on file while you're "
            "there.",
            f"If you'd rather I take care of it, I'm happy to, at {RATE}.",
        )
    where = f" It's registered with {brand}." if brand else ""
    account = f"your {brand} account" if brand else "the account you registered it with"
    return _letter(
        f"Your domain renews on {human_date(expiry_day, year=False)}",
        f"Your domain, {domain}, is due to renew on {expiry}, {_in_days(days)}.{where}",
        f"If the card on {account} has expired or changed since it last renewed, the renewal "
        "won't go through, and if the domain lapses, your website and any email addresses on "
        f"it stop working. It's worth taking a minute to {sign_in} and check the card, or to "
        "renew it early.",
        f"If you'd rather I take care of it, I'm happy to, at {RATE}.",
    )


# --- email --------------------------------------------------------------------------

_SPF_WHAT = (
    "SPF is a setting on your domain that tells other mail servers which services may "
    "send email for you"
)
_SPAM = (
    "many mail servers treat your email as unverified, so messages you send can land in "
    "people's spam folders without anyone telling you"
)


def _email(domain: str, summary: str, detail: Mapping[str, Any]) -> HeadsUp | None:
    spf = detail.get("spf_records") or []
    lookups = detail.get("spf_lookups")
    subject = f"Email from {domain} may be going to spam"
    fix_by = f"Whoever set up your email can do it, or I'm happy to, at {RATE}."
    if len(spf) > 1:
        count = "two" if len(spf) == 2 else str(len(spf))
        return _letter(
            subject,
            f"Your domain, {domain}, has {count} SPF records. {_SPF_WHAT}, and a domain can "
            f"only have one. With more than one, {_SPAM}.",
            "It usually happens when an email or marketing service adds its own record "
            "instead of adding to the one that's there. The fix is to merge them into one, "
            "wherever your domain's settings (its DNS) are managed. " + fix_by,
        )
    match = re.search(r"needs (\d+) DNS lookups", summary)
    if lookups is not None or match:
        n = int(lookups) if lookups is not None else int(match.group(1))  # type: ignore[union-attr]
        return _letter(
            subject,
            f"Your domain's SPF record now needs {n} lookups to check, over the limit of 10. "
            f"{_SPF_WHAT}, and past that limit {_SPAM}.",
            "It usually happens as email and marketing services are added over the years. "
            "The fix is to trim the record, wherever your domain's settings (its DNS) are "
            "managed. " + fix_by,
        )
    return None


# --- links to other websites --------------------------------------------------------


def _page(found_on: str) -> str:
    """Where a link was found, the way a client would recognise it."""
    path = urlparse(found_on).path.rstrip("/")
    return "your home page" if not path else short_url(found_on)


def _links(detail: Mapping[str, Any], site_editor: bool) -> HeadsUp | None:
    broken = [b for b in detail.get("external_broken") or [] if b.get("url")]
    if not broken:
        return None
    one = len(broken) == 1
    if one:
        b = broken[0]
        intro = (
            "A link on your website goes to a page on another site that no longer works: "
            f"{short_url(str(b['url']))}, on {_page(str(b.get('found_on') or ''))}."
        )
    else:
        listed = broken[:MAX_LINKS_LISTED]
        lines = [
            f"- {short_url(str(b['url']))} (on {_page(str(b.get('found_on') or ''))})"
            for b in listed
        ]
        if len(broken) > len(listed):
            lines.append(f"- and {len(broken) - len(listed)} more")
        intro = (
            f"{number_word(len(broken))} links on your website go to pages on other sites "
            "that no longer work:\n\n" + "\n".join(lines)
        )
    # One link or several: the same sentences, with the pronouns that fit.
    pages, links, they, them = (
        ("that page", "the link", "it", "it")
        if one
        else ("those pages", "the links", "they", "them")
    )
    moved = f"The other {'site has' if one else 'sites have'} probably moved or taken down {pages}."
    if site_editor:
        what = (
            f"{moved} You can change or remove {links} yourself in your site editor. Or tell "
            f"me where {they} should go now, and I'll change {them} for you at {RATE}."
        )
    else:
        what = (
            f"{moved} Tell me where {they} should go now, or if {they} should come out, and "
            f"I'll change {them} for you at {RATE}."
        )
    subject = (
        "A link on your website no longer works"
        if one
        else f"{number_word(len(broken))} links on your website no longer work"
    )
    return _letter(subject, intro, what)
