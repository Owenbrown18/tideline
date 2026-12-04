"""End to end through the runner: real HTTP server, real SQLite, incident lifecycle.

A site goes down, an incident opens on the first failed run, alerts are
recorded, and it resolves on recovery. Then the same through a whole scheduled
run (tideline.worker.run), including the one summary email it sends.
"""

import asyncio
from collections.abc import AsyncIterator
from datetime import timedelta

import httpx
import pytest
import respx
from sqlalchemy import select

from tests.conftest import FakeClock
from tideline.checks import REGISTRY, Clients
from tideline.checks.http import PageFetcher
from tideline.db.models import Alert, Check, CheckResult, Incident
from tideline.notify.base import AlertMessage
from tideline.sites import SitesFile, seed
from tideline.worker.runner import Runner


class RecordingNotifier:
    channel = "test"

    def __init__(self) -> None:
        self.sent: list[AlertMessage] = []
        self.reports: list[str] = []
        self.fail_next = 0

    async def send_report(self, subject: str, text: str, html: str) -> str:
        if self.fail_next:
            self.fail_next -= 1
            raise RuntimeError("email provider down")
        self.reports.append(subject)
        return "test"

    async def send(self, msg: AlertMessage) -> None:
        if self.fail_next:
            self.fail_next -= 1
            raise RuntimeError("email provider down")
        self.sent.append(msg)


class FakeSite:
    """A minimal HTTP server on localhost that can be stopped and started."""

    def __init__(self, body: str = "<title>Fake Bakery</title>") -> None:
        self.body = body
        self.port = 0
        self._server: asyncio.Server | None = None

    async def _handle(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        await reader.readuntil(b"\r\n\r\n")
        payload = self.body.encode()
        writer.write(
            b"HTTP/1.1 200 OK\r\nContent-Type: text/html\r\nConnection: close\r\n"
            + f"Content-Length: {len(payload)}\r\n\r\n".encode()
            + payload
        )
        await writer.drain()
        writer.close()

    async def start(self) -> None:
        self._server = await asyncio.start_server(self._handle, "127.0.0.1", self.port)
        self.port = self._server.sockets[0].getsockname()[1]

    async def stop(self) -> None:
        assert self._server
        self._server.close()
        await self._server.wait_closed()

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.port}/"


@pytest.fixture
async def fake_site() -> AsyncIterator[FakeSite]:
    site = FakeSite()
    await site.start()
    yield site


@pytest.fixture
def notifier() -> RecordingNotifier:
    return RecordingNotifier()


@pytest.fixture
async def runner(sessionmaker, notifier, clock, sleeps) -> AsyncIterator[Runner]:
    async with httpx.AsyncClient() as http:
        clients = Clients(
            http=http, pages=PageFetcher(http, cache_seconds=0), now=clock, sleep=sleeps
        )
        yield Runner(sessionmaker, clients, notifier)


async def seed_fake(sessionmaker, url: str) -> dict[str, int]:
    async with sessionmaker() as session, session.begin():
        await seed(
            session,
            SitesFile.model_validate(
                {
                    "sites": [
                        {
                            "name": "Fake Bakery",
                            "domain": "fakesite.test",
                            "expected_text": "Fake Bakery",
                            "urls": [url],
                            "checks": {
                                "tls": False,
                                "domain": False,
                                "dns": False,
                                "email_auth": False,
                                "links": False,
                                "form": False,
                            },
                        }
                    ]
                }
            ),
        )
    async with sessionmaker() as session:
        return {c.kind: c.id for c in await session.scalars(select(Check))}


async def incidents(sessionmaker) -> list[Incident]:
    async with sessionmaker() as session:
        return list(await session.scalars(select(Incident).order_by(Incident.id)))


async def alert_kinds(sessionmaker) -> list[str]:
    async with sessionmaker() as session:
        return list(await session.scalars(select(Alert.kind).order_by(Alert.id)))


async def tick(runner: Runner, clock: FakeClock, check_id: int, minutes: int = 5):
    clock.current += timedelta(minutes=minutes)
    return await runner.run_check(check_id)


async def test_site_down_opens_then_recovery_resolves(
    sessionmaker, runner, notifier, clock, fake_site
):
    ids = await seed_fake(sessionmaker, fake_site.url)
    uptime = ids["uptime"]

    assert (await tick(runner, clock, uptime)).status == "ok"
    assert await incidents(sessionmaker) == []

    await fake_site.stop()
    failed_at = clock.current + timedelta(days=14)
    assert (await tick(runner, clock, uptime, minutes=14 * 24 * 60)).status == "fail"
    # Runs are two weeks apart, so the first failed run opens the incident
    # (the check itself already retried once before failing).
    [incident] = await incidents(sessionmaker)
    assert incident.resolved_at is None
    assert incident.severity == "critical"
    assert incident.opened_at == failed_at
    assert [m.kind for m in notifier.sent] == ["open"]

    # Still down at the next run: no reminder, the run summary lists it instead.
    await tick(runner, clock, uptime, minutes=14 * 24 * 60)
    assert [m.kind for m in notifier.sent] == ["open"]

    await fake_site.start()  # same port
    assert (await tick(runner, clock, uptime, minutes=14 * 24 * 60)).status == "ok"
    [incident] = await incidents(sessionmaker)
    assert incident.resolved_at == clock.current
    assert [m.kind for m in notifier.sent] == ["open", "resolved"]
    assert notifier.sent[-1].duration == incident.resolved_at - incident.opened_at
    assert await alert_kinds(sessionmaker) == ["open", "resolved"]


async def test_content_failure_opens_immediately(sessionmaker, runner, notifier, clock, fake_site):
    ids = await seed_fake(sessionmaker, fake_site.url)
    fake_site.body = "<h1>This account has been suspended</h1>"
    result = await tick(runner, clock, ids["content"])
    assert result.status == "fail"
    [incident] = await incidents(sessionmaker)
    assert incident.summary == 'The page no longer shows "Fake Bakery"'
    assert notifier.sent[0].check_kind == "content"


async def test_content_check_stays_quiet_when_site_is_down(sessionmaker, runner, clock, fake_site):
    ids = await seed_fake(sessionmaker, fake_site.url)
    await fake_site.stop()
    assert await tick(runner, clock, ids["content"]) is None
    async with sessionmaker() as session:
        assert list(await session.scalars(select(CheckResult))) == []


async def test_failed_alert_is_retried_on_the_next_run(
    sessionmaker, runner, notifier, clock, fake_site
):
    ids = await seed_fake(sessionmaker, fake_site.url)
    await fake_site.stop()
    notifier.fail_next = 1

    await tick(runner, clock, ids["uptime"])  # opens, but the send fails
    [incident] = await incidents(sessionmaker)
    assert incident.last_alerted_at is None
    assert await alert_kinds(sessionmaker) == []

    await tick(runner, clock, ids["uptime"])  # retried
    assert [m.kind for m in notifier.sent] == ["open"]
    assert await alert_kinds(sessionmaker) == ["open"]


@respx.mock
async def test_crashing_check_records_nothing_and_counts_an_error(
    sessionmaker, runner, clock, monkeypatch
):
    ids = await seed_fake(sessionmaker, "https://fakesite.test/")

    async def broken(config, clients):
        raise KeyError("bug")

    monkeypatch.setitem(REGISTRY, "uptime", broken)
    assert await tick(runner, clock, ids["uptime"]) is None
    assert runner.stats["check_errors"] == 1
    assert await incidents(sessionmaker) == []


# --- a whole run --------------------------------------------------------------------


def run_settings():
    from tests.integration.conftest import DATABASE_URL
    from tideline.config import Settings

    # The fake site is on 127.0.0.1, which real runs refuse to check.
    return Settings(
        database_url=DATABASE_URL, uptime_retry_delay_seconds=0, allow_private_addresses=True
    )


async def test_a_run_emails_only_when_something_changes(sessionmaker, fake_site):
    from tideline.db.models import DailyRollup
    from tideline.worker.run import run

    await seed_fake(sessionmaker, fake_site.url)
    notifier = RecordingNotifier()
    settings = run_settings()

    first = await run(settings, notifier, reports=False)
    assert (first.checks, first.failures, first.summary_emailed) == (2, 0, False)
    assert notifier.reports == []  # all fine: no email at all

    await fake_site.stop()
    down = await run(settings, notifier, reports=False)
    assert down.summary_emailed
    assert notifier.reports == ["Tideline check: 1 new problem"]
    assert down.open_incidents == 1

    still_down = await run(settings, notifier, reports=False)
    assert not still_down.summary_emailed  # nothing new: no second email
    assert len(notifier.reports) == 1

    await fake_site.start()
    fixed = await run(settings, notifier, reports=False)
    assert fixed.summary_emailed
    assert notifier.reports[-1] == "Tideline check: 1 fixed"
    assert fixed.open_incidents == 0

    async with sessionmaker() as session:
        [rollup] = list(await session.scalars(select(DailyRollup)))
    assert rollup.uptime_checks == 4  # every run on the same test day, one row


async def test_a_run_on_the_first_sends_the_monthly_reports(sessionmaker, fake_site):
    from datetime import UTC, datetime

    from tideline.worker.run import run

    await seed_fake(sessionmaker, fake_site.url)
    notifier = RecordingNotifier()
    today = datetime.now(UTC)
    await run(run_settings(), notifier, reports=False)  # a check this month
    # The 1st of next month, 07:00 in Vancouver: reports go out for this month.
    first = datetime(today.year + today.month // 12, today.month % 12 + 1, 1, 14, 0, tzinfo=UTC)
    report = await run(run_settings(), notifier, now=first)
    assert report.reports_sent == 1
    assert notifier.reports[-1] == f"{today:%B %Y} report: Fake Bakery"


async def test_a_site_not_checked_that_month_gets_no_report(sessionmaker, fake_site):
    from datetime import UTC, datetime

    from tideline.worker.run import run

    await seed_fake(sessionmaker, fake_site.url)
    notifier = RecordingNotifier()
    # Its very first run is on the 1st: last month it was not watched yet.
    report = await run(run_settings(), notifier, now=datetime(2026, 10, 1, 14, 0, tzinfo=UTC))
    assert report.reports_sent == 0
    assert not any("report:" in subject for subject in notifier.reports)


async def test_a_run_loads_the_site_list_first(sessionmaker, tmp_path, fake_site):
    from tideline.worker.run import run

    sites = tmp_path / "sites.yaml"
    sites.write_text(
        f"""
sites:
  - name: Fake Bakery
    domain: fakesite.test
    expected_text: Fake Bakery
    urls: ["{fake_site.url}"]
    checks: {{tls: false, domain: false, dns: false, email_auth: false, links: false, form: false}}
"""
    )
    report = await run(run_settings(), RecordingNotifier(), sites_file=sites, reports=False)
    assert report.checks == 2


async def test_a_run_can_be_narrowed_to_one_kind(sessionmaker, fake_site):
    from tideline.worker.run import run

    await seed_fake(sessionmaker, fake_site.url)
    report = await run(run_settings(), RecordingNotifier(), kind="content", reports=False)
    assert report.checks == 1


async def test_a_summary_that_fails_to_send_is_not_recorded_and_goes_next_run(
    sessionmaker, fake_site
):
    """Found by the correctness review: the alert used to be marked sent anyway."""
    from tideline.worker.run import run

    await seed_fake(sessionmaker, fake_site.url)
    await fake_site.stop()
    notifier = RecordingNotifier()
    notifier.fail_next = 1  # the email provider is down for this run

    first = await run(run_settings(), notifier, reports=False)
    assert first.email_failed and not first.summary_emailed
    [incident] = await incidents(sessionmaker)
    assert incident.last_alerted_at is None
    assert await alert_kinds(sessionmaker) == []  # nothing claims it was sent

    second = await run(run_settings(), notifier, reports=False)  # still down, email works
    assert second.summary_emailed
    assert notifier.reports == ["Tideline check: 1 new problem"]
    assert await alert_kinds(sessionmaker) == ["open"]


async def test_a_narrowed_run_on_the_first_sends_no_reports(sessionmaker, fake_site):
    from datetime import UTC, datetime

    from tideline.worker.run import run

    await seed_fake(sessionmaker, fake_site.url)
    notifier = RecordingNotifier()
    first = datetime(2026, 10, 1, 14, 0, tzinfo=UTC)
    report = await run(run_settings(), notifier, kind="content", now=first)
    assert report.reports_sent == 0


async def test_retiring_a_site_closes_its_open_incidents(sessionmaker, fake_site):
    """Found by review: they stayed open for ever, and in every summary."""
    from tideline.sites import SitesFile, seed
    from tideline.worker.run import run

    await seed_fake(sessionmaker, fake_site.url)
    await fake_site.stop()
    await run(run_settings(), RecordingNotifier(), reports=False)
    [incident] = await incidents(sessionmaker)
    assert incident.resolved_at is None

    async with sessionmaker() as session, session.begin():
        report = await seed(session, SitesFile.model_validate({"sites": []}))
    assert report.sites_deactivated == 1
    [incident] = await incidents(sessionmaker)
    assert incident.resolved_at is not None


async def test_a_check_that_runs_too_long_is_stopped(sessionmaker, runner, clock, monkeypatch):
    import asyncio

    from tideline.worker import runner as runner_module

    ids = await seed_fake(sessionmaker, "https://fakesite.test/")

    async def hangs(config, clients):
        await asyncio.sleep(60)

    monkeypatch.setitem(REGISTRY, "uptime", hangs)
    monkeypatch.setitem(runner_module.DEADLINE_SECONDS, "uptime", 0.05)
    assert await tick(runner, clock, ids["uptime"]) is None
    assert runner.stats["check_errors"] == 1


@pytest.mark.parametrize("care_plan", [False, True])
@respx.mock
async def test_a_problem_on_the_clients_side_reaches_owen_sorted(
    sessionmaker, notifier, clock, sleeps, care_plan
):
    """A domain renewing in 20 days: the alert carries the site's plan and the
    result's facts, so the summary can say whose side it is and draft the heads-up."""
    from tests.unit.test_domain import RDAP, rdap_payload
    from tideline.notify.base import describe

    async with sessionmaker() as session, session.begin():
        await seed(
            session,
            SitesFile.model_validate(
                {
                    "sites": [
                        {
                            "name": "Drumkeeran House",
                            "domain": "drumkeeran.ca",
                            "care_plan": care_plan,
                            "checks": {
                                kind: False
                                for kind in (
                                    "uptime",
                                    "content",
                                    "tls",
                                    "dns",
                                    "email_auth",
                                    "links",
                                    "form",
                                )
                            },
                        }
                    ]
                }
            ),
        )
        domain_check = await session.scalar(select(Check).where(Check.kind == "domain"))
    expiry = (clock.current + timedelta(days=20)).strftime("%Y-%m-%dT%H:%M:%SZ")
    respx.get(RDAP + "drumkeeran.ca").respond(200, json=rdap_payload(expiry))

    async with httpx.AsyncClient() as http:
        clients = Clients(
            http=http,
            pages=PageFetcher(http, cache_seconds=0),
            now=clock,
            sleep=sleeps,
            rdap_base_url=RDAP,
        )
        result = await Runner(sessionmaker, clients, notifier).run_check(domain_check.id)
    assert result is not None and result.status == "warn"

    [msg] = notifier.sent
    assert (msg.kind, msg.care_plan, msg.site_editor) == ("open", care_plan, True)
    assert msg.detail is not None and msg.detail["registrar"] == "Webnames.ca Inc."
    handling = describe(msg).handling
    assert handling is not None and handling.side == "client"
    if care_plan:
        assert handling.heads_up is None
        assert "care plan" in handling.note
    else:
        assert handling.heads_up is not None
        assert "Your domain, drumkeeran.ca, is due to renew on 7 October 2026, in 20 days." in (
            handling.heads_up.body
        )
