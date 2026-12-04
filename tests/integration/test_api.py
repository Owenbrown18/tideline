"""The API and dashboard, against a real database."""

from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta

import httpx
import pytest
from httpx import ASGITransport

from tests.integration.conftest import DATABASE_URL
from tideline.api.app import create_app
from tideline.config import Settings
from tideline.db.models import Check, CheckResult, Incident, Site

TOKEN = "test-token"
DASH = ("owen", "test-password")


@pytest.fixture
def settings() -> Settings:
    return Settings(
        database_url=DATABASE_URL or "",
        api_token=TOKEN,
        dashboard_user=DASH[0],
        dashboard_password=DASH[1],
    )


@pytest.fixture
async def client(settings: Settings, sessionmaker) -> AsyncIterator[httpx.AsyncClient]:
    app = create_app(settings)
    async with (
        httpx.AsyncClient(
            transport=ASGITransport(app=app), base_url="http://tideline.test"
        ) as client,
        app.router.lifespan_context(app),
    ):
        yield client


def auth() -> dict[str, str]:
    return {"Authorization": f"Bearer {TOKEN}"}


@pytest.fixture
async def data(sessionmaker) -> dict[str, int]:
    """One site, an uptime check, results either side of one resolved incident."""
    now = datetime.now(UTC)
    async with sessionmaker() as session, session.begin():
        site = Site(
            name="Daves' Bakery",
            domain="davesbakery.ca",
            urls=["https://davesbakery.ca/"],
            expected_text="Daves' Bakery",
        )
        session.add(site)
        await session.flush()
        uptime = Check(
            site_id=site.id,
            kind="uptime",
            key="uptime:https://davesbakery.ca/",
            interval_seconds=300,
            config={"url": "https://davesbakery.ca/"},
        )
        tls = Check(
            site_id=site.id,
            kind="tls",
            key="tls:davesbakery.ca",
            interval_seconds=21600,
            config={"hostname": "davesbakery.ca"},
        )
        session.add_all([uptime, tls])
        await session.flush()
        for minutes, status, total_ms in (
            (30, "ok", 100),
            (25, "fail", 0),
            (20, "fail", 0),
            (15, "ok", 300),
            (5, "ok", 200),
        ):
            session.add(
                CheckResult(
                    check_id=uptime.id,
                    started_at=now - timedelta(minutes=minutes),
                    duration_ms=total_ms,
                    status=status,
                    detail={"summary": f"HTTP in {total_ms} ms", "total_ms": total_ms},
                )
            )
        session.add(
            CheckResult(
                check_id=tls.id,
                started_at=now - timedelta(minutes=10),
                duration_ms=120,
                status="warn",
                detail={"summary": "certificate expires in 12 days (2026-09-29)"},
            )
        )
        session.add(
            Incident(
                check_id=uptime.id,
                opened_at=now - timedelta(minutes=25),
                resolved_at=now - timedelta(minutes=15),
                severity="critical",
                summary="https://davesbakery.ca/ is down: HTTP 503",
            )
        )
        session.add(
            Incident(
                check_id=tls.id,
                opened_at=now - timedelta(minutes=10),
                severity="warning",
                summary="certificate expires in 12 days (2026-09-29)",
            )
        )
        await session.flush()
        return {"site": site.id, "uptime": uptime.id, "tls": tls.id}


# --- health and auth ---------------------------------------------------------


async def test_healthz_needs_no_token(client):
    response = await client.get("/healthz")
    assert response.status_code == 200
    assert response.json()["database"] == "ok"


@pytest.mark.parametrize("path", ["/sites", "/sites/1", "/sites/1/uptime", "/incidents"])
async def test_api_requires_a_token(client, path):
    assert (await client.get(path)).status_code == 401


async def test_wrong_token_is_rejected(client):
    response = await client.get("/sites", headers={"Authorization": "Bearer nope"})
    assert response.status_code == 401


async def test_dashboard_requires_basic_auth(client):
    anonymous = await client.get("/")
    assert anonymous.status_code == 401
    assert "Basic" in anonymous.headers["www-authenticate"]
    assert (await client.get("/", auth=("owen", "wrong"))).status_code == 401


def test_api_refuses_to_start_without_credentials():
    with pytest.raises(RuntimeError, match="TIDELINE_API_TOKEN"):
        create_app(Settings(api_token="", dashboard_password="x"))
    with pytest.raises(RuntimeError, match="TIDELINE_DASHBOARD_PASSWORD"):
        create_app(Settings(api_token="x", dashboard_password=""))


# --- JSON endpoints -----------------------------------------------------------


async def test_list_sites_shows_the_worst_check_status(client, data):
    response = await client.get("/sites", headers=auth())
    assert response.status_code == 200
    [site] = response.json()
    assert site["domain"] == "davesbakery.ca"
    assert site["status"] == "warn"  # uptime ok, TLS warning
    assert site["open_incidents"] == 1


async def test_site_detail_lists_checks_and_open_incidents(client, data):
    site = (await client.get(f"/sites/{data['site']}", headers=auth())).json()
    assert {c["kind"] for c in site["checks"]} == {"uptime", "tls"}
    uptime = next(c for c in site["checks"] if c["kind"] == "uptime")
    assert uptime["status"] == "ok"  # the newest result, not the older failures
    assert uptime["summary"] == "HTTP in 200 ms"
    [incident] = site["open_incident_list"]
    assert incident["check_kind"] == "tls"
    assert incident["resolved_at"] is None


async def test_uptime_window(client, data):
    stats = (await client.get(f"/sites/{data['site']}/uptime?days=30", headers=auth())).json()
    assert stats["results"] == 5
    assert stats["ok"] == 3
    assert stats["uptime_percent"] == 60.0
    assert stats["p50_ms"] == 100
    assert stats["p95_ms"] == 280
    assert stats["incidents"] == 1
    assert 595 <= stats["downtime_seconds"] <= 605  # the 10-minute outage


async def test_uptime_rejects_silly_windows(client, data):
    assert (
        await client.get(f"/sites/{data['site']}/uptime?days=0", headers=auth())
    ).status_code == 422
    assert (
        await client.get(f"/sites/{data['site']}/uptime?days=999", headers=auth())
    ).status_code == 422


async def test_incidents_filtering(client, data):
    everything = (await client.get("/incidents", headers=auth())).json()
    assert len(everything) == 2
    assert everything[0]["opened_at"] > everything[1]["opened_at"]  # newest first

    open_only = (await client.get("/incidents?open=true", headers=auth())).json()
    assert [i["check_kind"] for i in open_only] == ["tls"]
    assert open_only[0]["duration_seconds"] > 0

    resolved = next(i for i in everything if i["resolved_at"])
    assert 595 <= resolved["duration_seconds"] <= 605


async def test_unknown_site_is_404(client):
    assert (await client.get("/sites/9999", headers=auth())).status_code == 404
    assert (await client.get("/sites/9999/uptime", headers=auth())).status_code == 404


async def test_no_public_api_docs(client):
    # They listed every route and loaded third-party JavaScript (security review).
    for path in ("/docs", "/redoc", "/openapi.json"):
        assert (await client.get(path)).status_code in (401, 404)


# --- dashboard ----------------------------------------------------------------


async def test_dashboard_lists_sites_and_incidents(client, data):
    page = await client.get("/", auth=DASH)
    assert page.status_code == 200
    body = page.text
    # Jinja escapes the apostrophe, which is exactly what should happen to any
    # site name that reaches the page.
    assert "Daves&#39; Bakery" in body
    assert "davesbakery.ca" in body
    # The outage is resolved; the certificate warning is still open.
    assert "The site is up" in body
    assert "One warning to look at when you have time." in body
    assert "1 warning" in body  # the "Needs you" row
    assert "Certificate" in body  # which check the warning is on
    assert "never to clients" in body


async def test_dashboard_site_page(client, data):
    page = await client.get(f"/sites/{data['site']}/view", auth=DASH)
    assert page.status_code == 200
    assert "davesbakery.ca" in page.text
    assert "HTTP in 200 ms" in page.text  # recent results table
    assert "10 min" in page.text  # the resolved incident's duration


async def test_dashboard_empty_state(client):
    page = await client.get("/", auth=DASH)
    assert page.status_code == 200
    assert "Waiting for the first checks" in page.text
    assert "No sites yet" in page.text


async def test_incidents_page_lists_open_and_resolved(client, data):
    page = await client.get("/incidents/view", auth=DASH)
    assert page.status_code == 200
    assert "certificate expires in 12 days" in page.text  # open warning
    assert "is down: HTTP 503" in page.text  # resolved outage
    # The JSON API keeps its own /incidents, behind the token.
    assert (await client.get("/incidents", auth=DASH)).status_code == 401


async def test_reports_page_before_any_rollups(client, data):
    page = await client.get("/reports", auth=DASH)
    assert page.status_code == 200
    assert "No reports yet" in page.text


@pytest.mark.parametrize(
    ("status", "shape"),
    [("fail", "<rect x="), ("warn", 'd="M50 38'), ("ok", '<circle cx="49.5" cy="45.5" r="6"')],
)
async def test_favicon_shows_the_worst_status(client, sessionmaker, status, shape):
    async with sessionmaker() as session, session.begin():
        site = Site(name="One", domain="one.ca", urls=["https://one.ca/"])
        session.add(site)
        await session.flush()
        check = Check(site_id=site.id, kind="uptime", key="u", interval_seconds=300, config={})
        session.add(check)
        await session.flush()
        session.add(
            CheckResult(
                check_id=check.id,
                started_at=datetime.now(UTC),
                duration_ms=1,
                status=status,
                detail={},
            )
        )
    icon = await client.get("/favicon.svg")  # browsers ask for it without credentials
    assert icon.status_code in (200, 401)
    icon = await client.get("/favicon.svg", auth=DASH)
    assert icon.headers["content-type"] == "image/svg+xml"
    assert icon.headers["cache-control"] == "no-cache"
    assert shape in icon.text


async def test_favicon_before_any_checks_is_a_hollow_ring(client):
    icon = await client.get("/favicon.svg", auth=DASH)
    assert 'fill="none"' in icon.text


# --- signing in ---------------------------------------------------------------

HTML = {"accept": "text/html"}


async def test_a_browser_is_sent_to_the_sign_in_page_and_back(client, data):
    page = await client.get("/sites/1/view?x=1", headers=HTML)
    assert page.status_code == 303
    assert page.headers["location"] == "/login?next=/sites/1/view%3Fx%3D1"

    form = await client.get("/login", params={"next": "/sites/1/view"})
    assert form.status_code == 200
    assert 'name="password"' in form.text

    wrong = await client.post(
        "/login", data={"username": "owen", "password": "nope", "next": "/sites/1/view"}
    )
    assert wrong.status_code == 401
    assert "didn't match" in wrong.text
    assert "tideline_session" not in wrong.headers.get("set-cookie", "")

    right = await client.post(
        "/login", data={"username": DASH[0], "password": DASH[1], "next": "/sites/1/view"}
    )
    assert right.status_code == 303
    assert right.headers["location"] == "/sites/1/view"
    cookie = right.headers["set-cookie"]
    assert "HttpOnly" in cookie
    assert "SameSite=lax" in cookie

    signed_in = await client.get("/", headers=HTML)  # the client kept the cookie
    assert signed_in.status_code == 200
    assert "Sign out" in signed_in.text

    out = await client.post("/logout")
    assert out.status_code == 303
    assert (await client.get("/", headers=HTML)).status_code == 303


async def test_scripts_still_get_a_401_not_a_redirect(client):
    assert (await client.get("/")).status_code == 401


@pytest.mark.parametrize(
    "target",
    ["https://evil.example/", "//evil.example/", "/\\evil.example", "javascript:alert(1)"],
)
async def test_sign_in_never_redirects_off_the_site(client, target):
    right = await client.post(
        "/login", data={"username": DASH[0], "password": DASH[1], "next": target}
    )
    assert right.headers["location"] == "/"


def test_session_cookies_cannot_be_forged_or_outlive_the_password():
    from tideline.api.auth import make_session, valid_session

    settings = Settings(dashboard_password="one")
    cookie = make_session(settings, now=1_000)
    assert valid_session(settings, cookie, now=1_001)

    expires, signature = cookie.split(".")
    assert not valid_session(settings, f"{int(expires) + 999}.{signature}", now=1_001)
    assert not valid_session(settings, "garbage", now=1_001)
    assert not valid_session(settings, None, now=1_001)
    # Expired after 30 days.
    assert not valid_session(settings, cookie, now=1_000 + 31 * 24 * 3600)
    # Changing the password signs every browser out.
    assert not valid_session(Settings(dashboard_password="two"), cookie, now=1_001)


async def test_every_page_shares_the_hero_and_the_script(client, data):
    from tideline.api.app import ASSETS

    for path in ("/", f"/sites/{data['site']}/view", "/incidents/view", "/reports"):
        page = await client.get(path, auth=DASH)
        assert page.status_code == 200
        assert '<section class="hero"' in page.text
        assert '<dl class="stats">' in page.text
        # Asset URLs carry a fingerprint of the files, so deploys are never cached away.
        assert f"/static/tideline.js?v={ASSETS}" in page.text


async def test_site_rows_open_their_page(client, data):
    page = await client.get("/", auth=DASH)
    assert f'<tr data-href="/sites/{data["site"]}/view">' in page.text


# --- hardening (security and correctness reviews, 2026-09-18) ----------------------


async def test_every_response_carries_the_security_headers(client, data):
    for path, auth in (("/", DASH), ("/login", None), ("/healthz", None)):
        response = await client.get(path, auth=auth)
        assert "frame-ancestors 'self'" in response.headers["content-security-policy"]
        assert response.headers["x-frame-options"] == "SAMEORIGIN"
        assert response.headers["x-content-type-options"] == "nosniff"
        assert response.headers["strict-transport-security"].startswith("max-age=")
    page = await client.get("/", auth=DASH)
    assert page.headers["cache-control"] == "no-store"


async def test_errors_are_pages_for_people_and_json_for_scripts(client, data):
    page = await client.get("/sites/9999/view", auth=DASH, headers={"accept": "text/html"})
    assert page.status_code == 404
    assert "Nothing here" in page.text
    assert "Back to the overview" in page.text
    script = await client.get("/sites/9999", headers=auth())
    assert script.status_code == 404
    assert script.json()["detail"]


@pytest.mark.parametrize(
    "month", ["2026-9", "+2026-09", "0000-01", "10000-01", "9999-12", "2026-00", "2026-13"]
)
async def test_odd_report_months_are_refused_not_crashed(client, data, month):
    response = await client.get(f"/reports/{data['site']}/{month}", auth=DASH)
    assert response.status_code in (404, 422)


async def test_site_zero_is_not_found(client, data):
    assert (await client.get("/sites/0", headers=auth())).status_code == 404
    assert (await client.get("/sites/0/view", auth=DASH)).status_code == 404


async def test_any_characters_in_a_login_are_refused_not_crashed(client):
    wrong = await client.post("/login", data={"username": "owen", "password": "pässwörd"})
    assert wrong.status_code == 401
    bad_bytes = await client.post(
        "/login",
        content=b"username=owen&password=\xff\xfe",
        headers={"content-type": "application/x-www-form-urlencoded"},
    )
    assert bad_bytes.status_code == 401
    token = {"Authorization": "Bearer dév".encode()}  # raw bytes, as any client could send
    assert (await client.get("/sites", headers=token)).status_code == 401
    cookie = {"Cookie": "tideline_session=1.é".encode(), "Accept": b"text/html"}
    assert (await client.get("/", headers=cookie)).status_code == 303


async def test_sign_out_is_a_post(client):
    assert (await client.get("/logout")).status_code in (404, 405)


# --- whose side (decision 6, Dec 3 2026) ------------------------------------------


async def sided(sessionmaker, care_plan: bool = False) -> int:
    """A site with a problem on each side: its domain renews in 20 days (theirs)
    and its contact form's endpoint is gone (Owen's)."""
    now = datetime.now(UTC)
    async with sessionmaker() as session, session.begin():
        site = Site(
            name="Drumkeeran House",
            domain="drumkeeran.ca",
            urls=["https://drumkeeran.ca/"],
            expected_text="Drumkeeran House",
            care_plan=care_plan,
        )
        session.add(site)
        await session.flush()
        checks = {
            kind: Check(site_id=site.id, kind=kind, key=f"{kind}:drumkeeran.ca", interval_seconds=1)
            for kind in ("uptime", "domain", "form")
        }
        session.add_all(checks.values())
        await session.flush()
        results = {
            "uptime": ("ok", {"summary": "Up, HTTP 200 in 210 ms", "total_ms": 210}),
            "domain": (
                "warn",
                {
                    "summary": "Registration expires in 20 days, on 4 January 2027",
                    "registrar": "Webnames.ca Inc.",
                    "expiry": "2027-01-04",
                    "days_left": 20,
                    "statuses": ["active"],
                },
            ),
            "form": ("fail", {"summary": "The form posts to /api/enquiry, which returns 404"}),
        }
        for kind, (status, detail) in results.items():
            session.add(
                CheckResult(
                    check_id=checks[kind].id,
                    started_at=now - timedelta(minutes=5),
                    duration_ms=100,
                    status=status,
                    detail=detail,
                )
            )
            if status != "ok":
                session.add(
                    Incident(
                        check_id=checks[kind].id,
                        opened_at=now - timedelta(minutes=5),
                        severity="warning" if status == "warn" else "critical",
                        summary=str(detail["summary"]),
                        last_alerted_at=now,
                    )
                )
    return site.id


async def test_the_api_says_whose_side_each_problem_is_on(client, sessionmaker):
    site_id = await sided(sessionmaker)
    [listed] = (await client.get("/sites", headers=auth())).json()
    assert listed["care_plan"] is False

    site = (await client.get(f"/sites/{site_id}", headers=auth())).json()
    sides = {c["kind"]: c["side"] for c in site["checks"]}
    assert sides == {"uptime": None, "domain": "client", "form": "owen"}
    assert {i["check_kind"]: i["side"] for i in site["open_incident_list"]} == {
        "domain": "client",
        "form": "owen",
    }
    incidents = (await client.get("/incidents?open=true", headers=auth())).json()
    assert sorted(i["side"] for i in incidents) == ["client", "owen"]


async def test_the_site_page_shows_the_heads_up_to_send(client, sessionmaker):
    site_id = await sided(sessionmaker)
    page = (await client.get(f"/sites/{site_id}/view", auth=DASH)).text
    assert 'Their side <span class="muted">· their domain</span>' in page
    assert "Not on the care plan: send them the heads-up." in page
    assert "Registrar on record: Webnames.ca Inc." in page
    assert 'Your side <span class="muted">· the contact form</span>' in page
    assert "Yours to fix, free, care plan or not." in page
    # The heads-up, readable on the page and whole in the box the Copy button copies.
    assert "Heads-up to send" in page
    assert "<strong>Subject:</strong> Your domain renews on 4 January" in page
    assert "Your domain, drumkeeran.ca, is due to renew on 4 January 2027, in 20 days." in page
    assert 'data-copy="hu-text-' in page and " hidden>Copy</button>" in page
    assert "Subject: Your domain renews on 4 January\n\nHi,\n\n" in page
    assert "on the care plan" not in page.split("</h1>")[1].split("</p>")[0]
    # The check's own advice is headed for whoever fixes it: the client, or Owen if asked.
    assert "<strong>The fix, if you do it</strong>" in page
    assert "<strong>What to do</strong>" in page  # the contact form: his


async def test_a_care_plan_site_page_has_no_heads_up(client, sessionmaker):
    site_id = await sided(sessionmaker, care_plan=True)
    page = (await client.get(f"/sites/{site_id}/view", auth=DASH)).text
    assert "drumkeeran.ca  ·  watched since " in page
    assert "  ·  on the care plan</p>" in page
    assert "They&#39;re on the care plan, so sort it for them. It&#39;s included." in page
    assert "Heads-up to send" not in page
    assert "The fix, if you do it" not in page


async def test_the_overview_and_incidents_say_whose_side(client, sessionmaker):
    await sided(sessionmaker)
    overview = (await client.get("/", auth=DASH)).text
    assert "Contact form · your side · found" in overview
    incidents = (await client.get("/incidents/view", auth=DASH)).text
    assert "their side · found" in incidents and "your side · found" in incidents


async def test_a_heads_up_to_send_is_listed_under_needs_you(client, sessionmaker):
    """A renewal in 20 days is only a warning, but the heads-up can't wait for
    "when you have time": it is listed with the critical problems."""
    await sided(sessionmaker)
    overview = (await client.get("/", auth=DASH)).text
    assert "Domain · their side, heads-up to send · found" in overview
    assert "One heads-up to send." in overview
    assert "warning to look at when you have time" not in overview  # nothing else waits


async def test_on_the_care_plan_a_renewal_stays_a_warning(client, sessionmaker):
    await sided(sessionmaker, care_plan=True)
    overview = (await client.get("/", auth=DASH)).text
    assert "heads-up to send" not in overview
    assert "1 warning" in overview  # bundled: Owen renews it when he has time
