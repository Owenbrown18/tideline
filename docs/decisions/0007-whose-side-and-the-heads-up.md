# 0007: Whose side a problem is on, and the heads-up Owen sends

**Date:** 2026-12-03.

**Context.** The Hosting & Handover Plan (vault, `OBDesign/Business/Hosting &
Handover Plan.md`) settled what Owen does for a client with and without the
care plan. Decision 6 (Owen, Dec 3 2026): Tideline watches every site Owen
hosts, care plan or not, because "it costs us virtually nothing". Its table
"With and without the care plan" splits problems in two:

- **Owen's side**: the hosting, his accounts, an update, the site he built.
  Fixed free for every client.
- **The client's side**: their domain renewal, their email or DNS, links to
  other sites. On the care plan Owen fixes it for them. Without the plan, the
  client gets a short heads-up from Owen: they fix it, or he does at $40 an hour.

Until now Tideline only said what was wrong. Watching sites whose owners pay
nothing for it means every alert has to say whose job it is, or Owen ends up
doing unpaid work for the client's side by default, or forgets to tell them.

**Decision.**
- **The side is a rule on the check, not a setting.** `src/tideline/sides.py`:
  uptime, content, the certificate and the contact form are Owen's; domain,
  DNS and email authentication are the client's. Links split by severity: a
  broken link to one of the site's own pages (`fail`) is in what Owen built; a
  broken link only to another website (`warn`) is the client's. Nothing is
  stored: the side is worked out wherever a problem is shown, so changing a
  rule changes every page and email at once.
- **Two facts per site, in `sites.yaml`:** `care_plan` (default false) and
  `site_editor` (default true; false for sites with no editor of their own, so
  a links heads-up never tells them to use one). Stored on `sites` (migration
  b08081ac5a41) so the dashboard and API can read them.
- **A heads-up only when it is worth the client's time.** `src/tideline/heads_up.py`
  drafts one for a domain renewing within 30 days, about to lapse or lapsed;
  for email failing authentication (two SPF records, over the lookup limit);
  for links to other sites that no longer work. Not for a gap that breaks
  nothing today (no DMARC, no SPF: ten of the sixteen sites had one on Dec 3,
  and ten emails nobody asked for would bury the one that matters), and not
  for a DNS change (most are meant; Owen looks first).
- **Owen's voice, no pitch.** Plain text: what it is, what to do, and that Owen
  can sort it at $40 an hour. Never the care plan, never an em dash, jargon
  only with a few words saying what it is. The registrar is named only when it
  is the company the client signs in to; RDAP often names a wholesaler (a .ca
  bought at Hostinger shows Open Provider), which is told to Owen and left out.
- **Tideline tells Owen; Owen sends it.** The heads-up goes in his run summary
  (its subject counts them) and on the site's page with a Copy button. On the
  overview a warning with a heads-up waits under "Needs you", not in the bundle
  of warnings for "when you have time". Tideline still holds no client address
  and sends nothing to a client.

**Alternatives considered.**
- *Draft each heads-up into Owen's Gmail.* Saves a copy and paste, and is still
  Owen's to send. It needs each client's address and name, which live in the
  vault, not in Tideline, and a Gmail token in AWS. If Owen wants it, the right
  shape is a command on his Mac that reads Tideline's API and drafts through the
  Gmail API as `client-news` does, so AWS still holds no client address. Left
  open for Owen (README, section 9).
- *A side per incident, stored.* It would freeze a rule into old rows and need
  a migration to change. Working it out on display costs nothing.
- *A heads-up for every client-side problem.* Rejected above: the email gaps
  alone would send ten.

**Consequences.**
- Every page and email that shows a problem says "Your side" or "Their side",
  and, for their side, either "sort it for them, it's included" (care plan), the
  heads-up, or why there is nothing to send.
- The check's advice keeps its words but, for the client's side without the
  plan, is headed "The fix, if you do it".
- The API gains `side` on checks and incidents and `care_plan` on sites, for
  scripts such as the client dashboard's "Your numbers".
- The site list could carry the new fields only once this code was deployed,
  because the previous code refuses unknown fields. Deployed Dec 4 2026
  (b42e805); the list pushed that night marks the four sites with no editor
  (docs/runbook.md, "Change the site list").
