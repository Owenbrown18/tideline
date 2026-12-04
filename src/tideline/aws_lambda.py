"""AWS Lambda entry points: the scheduled run, and the dashboard.

One container image, two functions (infra/lambda.tf):

- `run_handler`: started by EventBridge Scheduler on the 1st and 15th. Downloads
  the database from S3, migrates it, loads the site list, checks every site,
  uploads the database back. It can also be invoked by hand with a task:
  {"task": "run"} (the default; "kind" and "site" narrow it, e.g.
  {"task": "run", "kind": "dns", "site": "davesbakery.ca"}), {"task": "migrate"},
  or {"task": "report", "month": "2026-09"} to resend a month's reports.
- `web_handler`: the dashboard and API, behind CloudFront. Mangum translates
  each Lambda request into an ordinary ASGI request for the FastAPI app.

Secrets (API token, dashboard login, site list) are read from SSM Parameter
Store when a function starts, never stored in its configuration.
"""

import asyncio
import json
import logging
import os
from pathlib import Path
from typing import Any

import boto3

from tideline.config import Settings, get_settings
from tideline.db.store import S3Database, StaleCopy
from tideline.observability.logging import configure_logging, log_event

log = logging.getLogger("tideline.lambda")

# SSM parameter name (under the prefix) -> the setting it fills.
SECRETS = {
    "api_token": "TIDELINE_API_TOKEN",
    "dashboard_user": "TIDELINE_DASHBOARD_USER",
    "dashboard_password": "TIDELINE_DASHBOARD_PASSWORD",
}
SITES_PARAMETER = "sites_yaml"
SITES_PATH = Path("/tmp/sites.yaml")


def load_secrets(prefix: str, region: str, with_sites: bool = False) -> None:
    """Put the secrets into this process's environment, where Settings reads them."""
    names = list(SECRETS) + ([SITES_PARAMETER] if with_sites else [])
    ssm = boto3.client("ssm", region_name=region)
    response = ssm.get_parameters(Names=[prefix + n for n in names], WithDecryption=True)
    found = {p["Name"].removeprefix(prefix): p["Value"] for p in response["Parameters"]}
    if response.get("InvalidParameters"):
        raise RuntimeError(f"missing SSM parameters: {response['InvalidParameters']}")
    for name, env in SECRETS.items():
        os.environ[env] = found[name]
    if with_sites:
        SITES_PATH.write_text(found[SITES_PARAMETER], encoding="utf-8")
    get_settings.cache_clear()


def _store(settings: Settings) -> S3Database:
    path = Path(settings.database_url.split("///", 1)[1])
    return S3Database(settings.db_bucket, settings.db_key, path, settings.aws_region)


# --- the run ---------------------------------------------------------------------


def run_handler(event: dict[str, Any] | None, context: Any) -> dict[str, Any]:
    event = event or {}
    task = event.get("task", "run")
    settings = get_settings()
    configure_logging(settings.log_level)
    load_secrets(settings.secrets_prefix, settings.aws_region, with_sites=task == "run")
    settings = get_settings()

    store = _store(settings)
    store.download()
    _migrate()

    result: dict[str, Any] = {"task": task}
    if task == "run":
        from dataclasses import asdict

        from tideline.worker.run import check_all, deliver

        report, outbox = asyncio.run(
            check_all(
                settings, sites_file=SITES_PATH, kind=event.get("kind"), domain=event.get("site")
            )
        )
        # Save first, then email: if saving fails, nothing has been sent, so
        # running again cannot send anything twice.
        _upload(store)
        report = asyncio.run(deliver(settings, outbox, report))
        _upload(store)  # the alerts, now recorded as sent
        result |= asdict(report)
        if report.email_failed:
            # The results are saved; make the failure loud so the alarm fires.
            raise RuntimeError(f"the run's emails did not all send: {result}")
    elif task == "report":
        result["sent"] = asyncio.run(_send_reports(settings, str(event["month"])))
    elif task == "migrate":
        _upload(store)
    else:
        raise ValueError(f"unknown task {task!r}")

    log_event(log, "lambda_task_done", **result)
    return result


def _upload(store: S3Database) -> None:
    try:
        store.upload()
    except StaleCopy:
        # Someone changed the database meanwhile (the dashboard's DNS button).
        # Fail loudly: the "run failed" alarm emails Owen, and nothing has been
        # silently overwritten.
        log.exception("database_upload_refused")
        raise


def _migrate() -> None:
    from alembic import command
    from alembic.config import Config

    config = Config(os.environ.get("TIDELINE_ALEMBIC_INI", "alembic.ini"))
    config.attributes["configure_logger"] = False
    command.upgrade(config, "head")


async def _send_reports(settings: Settings, month: str) -> int:
    from tideline.db.session import make_engine, make_sessionmaker
    from tideline.notify import build_notifier
    from tideline.reports.monthly import send_month

    year, number = (int(part) for part in month.split("-"))
    engine = make_engine(settings.database_url)
    try:
        return await send_month(make_sessionmaker(engine), build_notifier(settings), year, number)
    finally:
        await engine.dispose()


# --- the dashboard -------------------------------------------------------------------

_web: dict[str, Any] = {}


def _web_app() -> tuple[Any, S3Database]:
    """Built once per Lambda container, on its first request."""
    if not _web:
        from mangum import Mangum

        from tideline.api.app import create_app

        settings = get_settings()
        configure_logging(settings.log_level)
        if not settings.demo_mode:  # the demo has no secrets, and no access to any
            load_secrets(settings.secrets_prefix, settings.aws_region)
            settings = get_settings()
        _web["handler"] = Mangum(create_app(settings), lifespan="auto")
        _web["store"] = _store(settings)
    return _web["handler"], _web["store"]


def _fingerprint(path: Path) -> tuple[int, int] | None:
    """Size and modification time: enough to tell whether SQLite wrote to the file."""
    try:
        stat = path.stat()
    except FileNotFoundError:
        return None
    return stat.st_size, stat.st_mtime_ns


def _ensure_event_loop() -> None:
    """Give the thread an event loop again if asyncio.run has taken it away.

    Mangum runs every request on the thread's current loop, which it sets up
    once, when the container builds the app. asyncio.run closes its own loop and
    leaves the thread with none, so in the demo, a warm container that had
    served a page and then ran the daily rebuild failed every page after it
    ("There is no current event loop", a 502) until AWS recycled the container.
    Seen on Dec 4 2026, right after a rebuild.
    """
    try:
        loop = asyncio.get_event_loop()
    except RuntimeError:
        loop = None
    if loop is None or loop.is_closed():
        asyncio.set_event_loop(asyncio.new_event_loop())


def web_handler(event: dict[str, Any], context: Any) -> dict[str, Any]:
    handler, store = _web_app()
    _ensure_event_loop()
    store.download()  # only transfers anything when the file changed
    before = _fingerprint(store.path)
    response: dict[str, Any] = handler(event, context)

    # Only a request that changed an existing database is saved back. (Before
    # the first run there is no file in S3, and SQLite creating an empty one on
    # a page view is not worth keeping.)
    if store.etag is not None and _fingerprint(store.path) != before:
        # The request wrote to the database (accepting a DNS change): save it back.
        try:
            store.upload()
        except StaleCopy:
            log.exception("database_upload_refused")
            store.etag = None
            store.download()  # drop the local change; the page is reloaded fresh
            return {
                "statusCode": 409,
                "headers": {"content-type": "application/json"},
                "body": json.dumps({"detail": "a check run finished meanwhile; try again"}),
            }
    return response


# --- the public demo -------------------------------------------------------------------


def demo_handler(event: dict[str, Any], context: Any) -> dict[str, Any]:
    """The public demo (infra/demo.tf): the dashboard, read-only, over invented data.

    Once a day the scheduler sends {"task": "showcase"}: the showcase database is
    rebuilt by running the real product against a simulated web (tideline.showcase),
    so its dates stay current, and uploaded for the dashboard to read.
    """
    if event.get("task") == "showcase":
        return _rebuild_showcase()
    return web_handler(event, context)


def _rebuild_showcase() -> dict[str, Any]:
    from tideline.showcase import build

    settings = get_settings()
    configure_logging(settings.log_level)
    out = Path("/tmp/showcase-build.db")
    out.unlink(missing_ok=True)
    emails = build(out, pace=settings.showcase_pace)
    boto3.client("s3", region_name=settings.aws_region).upload_file(
        str(out), settings.db_bucket, settings.db_key
    )
    result: dict[str, Any] = {
        "task": "showcase",
        "bytes": out.stat().st_size,
        "emails": len(emails),
    }
    log_event(log, "showcase_rebuilt", bytes=result["bytes"], emails=result["emails"])
    return result
