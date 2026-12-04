"""Whose side a problem is on, and what Owen does about it.

Decision 6 of the Hosting & Handover Plan (Owen, Dec 3 2026): Tideline checks
every site Owen hosts, care plan or not ("it costs us virtually nothing"), and
every problem it finds is on one of two sides.

- **Owen's side**: the hosting, his accounts, an update, anything in the site
  he built. He fixes it free, for every client.
- **The client's side**: their domain renewal, their email or DNS, a link to
  another website. On the care plan, Owen fixes it for them and it's included.
  Without the plan, Owen sends them a short heads-up (drafted by
  `tideline.heads_up`): they fix it, or he does at $40 an hour.

Tideline never contacts a client. It tells Owen which side a problem is on,
and for the client's side drafts what he could send. He decides.
"""

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any, Literal

from tideline.heads_up import HeadsUp, draft, registrar_brand

Side = Literal["owen", "client"]

# The checks that watch something the client owns: the registration at their
# registrar, the records at their DNS host, their email.
CLIENT_KINDS = frozenset({"domain", "dns", "email_auth"})

# A word or two for what the problem is about, inside a sentence.
AREAS: dict[str, str] = {
    "uptime": "hosting",
    "content": "the site itself",
    "tls": "hosting",
    "form": "the contact form",
    "domain": "their domain",
    "dns": "their DNS",
    "email_auth": "their email",
}

LABELS: dict[Side, str] = {"owen": "Your side", "client": "Their side"}

# Over the check's advice when the client, not Owen, is the one to fix it.
FIX_IF_YOU_DO_IT = "The fix, if you do it"

# How the JSON API names a side, for scripts (the dashboard's "Your numbers").
API_NAMES: dict[Side, str] = {"owen": "owen", "client": "client"}


def side_of(kind: str, status: str | None = None) -> Side:
    """Whose side a problem from this check is on.

    `status` is a result's status (ok, warn, fail) or an incident's severity
    (warning, critical), and only matters for broken links: a broken link to
    one of the site's own pages (fail) is in the site Owen built, so it is his;
    a broken link only to another website (warn) is the client's. With no
    status, a links problem counts as Owen's: he looks first.
    """
    if kind == "links":
        return "client" if status in ("warn", "warning") else "owen"
    return "client" if kind in CLIENT_KINDS else "owen"


def area_of(kind: str, status: str | None = None) -> str:
    if kind == "links":
        return (
            "a link to another website"
            if side_of(kind, status) == "client"
            else "the site's own pages"
        )
    return AREAS.get(kind, "the site")


@dataclass(frozen=True)
class Handling:
    """What happens about one problem: whose side, what Owen does, and the
    heads-up to send, if there is one to send."""

    side: Side
    label: str
    area: str
    note: str
    heads_up: HeadsUp | None = None
    # Facts for Owen only, never in the heads-up (the registrar on record).
    owen_facts: tuple[str, ...] = ()
    # The heading over the check's own advice (brand.GUIDANCE). When the client
    # fixes it themselves, that advice is only Owen's if he does it for them.
    fix_label: str = "What to do"

    @property
    def api_name(self) -> str:
        return API_NAMES[self.side]


def handling(
    kind: str,
    status: str | None,
    *,
    care_plan: bool,
    domain: str,
    summary: str = "",
    detail: Mapping[str, Any] | None = None,
    site_editor: bool = True,
) -> Handling:
    """Sort one problem and say what Owen does about it.

    `status` as for `side_of`; `detail` is the latest result's detail, which the
    heads-up needs for its facts (the expiry date, the registrar, the links).
    """
    side = side_of(kind, status)
    area = area_of(kind, status)
    label = LABELS[side]
    detail = detail or {}
    facts = _owen_facts(kind, detail)

    if side == "owen":
        return Handling(
            side, label, area, "Yours to fix, free, care plan or not.", owen_facts=facts
        )

    if care_plan:
        return Handling(
            side,
            label,
            area,
            "They're on the care plan, so sort it for them. It's included.",
            owen_facts=facts,
        )

    # A DNS change is Owen's call first (accept it, or find out who made it).
    fix_label = "What to do" if kind == "dns" else FIX_IF_YOU_DO_IT
    heads_up = draft(
        kind, status, domain=domain, summary=summary, detail=detail, site_editor=site_editor
    )
    if heads_up is not None:
        return Handling(
            side,
            label,
            area,
            "Not on the care plan: send them the heads-up. They fix it, or you do at $40 an hour.",
            heads_up,
            facts,
            fix_label,
        )
    return Handling(
        side, label, area, _nothing_to_send(kind, summary), owen_facts=facts, fix_label=fix_label
    )


def _nothing_to_send(kind: str, summary: str) -> str:
    """Their side, no care plan, and no heads-up: say why there is nothing to send."""
    if kind == "dns":
        return (
            "Look first. If they, their email provider or you changed it on purpose, "
            "accept it. If it broke the site or their email, the other checks say so."
        )
    if kind == "email_auth" and summary.startswith("The domain does not resolve"):
        return "The domain check says why. Nothing more to send."
    if kind == "email_auth":
        return (
            "A gap that breaks nothing today, so nothing to send. "
            "Worth mentioning if they ever say their email lands in spam."
        )
    if kind == "domain":
        return (
            "Look it up yourself before telling them: the registry's answer can have gaps. "
            "If it really has lapsed, a heads-up follows at the next check."
        )
    return "Nothing to send yet."


def _owen_facts(kind: str, detail: Mapping[str, Any]) -> tuple[str, ...]:
    if kind == "domain" and detail.get("registrar"):
        registrar = str(detail["registrar"]).rstrip(".")
        if registrar_brand(registrar) is None:
            return (
                f"Registrar on record: {registrar}, a wholesaler, so the heads-up doesn't name "
                "it. Add where they sign in, if you know it.",
            )
        return (f"Registrar on record: {registrar}.",)
    return ()
