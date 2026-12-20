"""The image job's scheduled entrypoint (NEU-3282).

What the run does is covered in `tests/integration/images/test_refresh.py`; what is
here is the contract the scheduler and Uptime Kuma read: the refusal without
credentials, the run kind, the exit code and the pings to its own check.
"""

import logging

import httpx
import pytest
import respx
from sqlalchemy import select

from tvbf.catalog import models as m
from tvbf.catalog.runs import finalize_run
from tvbf.config import get_settings
from tvbf.db import SessionLocal
from tvbf.jobs import images_refresh

HEALTHCHECK = "https://hc.example.com/images"
CATALOG_HEALTHCHECK = "https://hc.example.com/catalog"

CREDENTIALS = {
    "images_s3_endpoint": "https://example.r2.cloudflarestorage.com",
    "images_access_key_id": "id",
    "images_secret_access_key": "secret",
}


def _settings(**overrides):
    return get_settings().model_copy(update=overrides)


def _install(monkeypatch, status: str):
    async def _fake(run_id, settings):
        async with SessionLocal() as s:
            await finalize_run(s, run_id, status=status)
            await s.commit()

    monkeypatch.setattr(images_refresh, "run_images_refresh_job", _fake)


@respx.mock
async def test_without_credentials_it_refuses_pings_down_and_writes_no_run_row(
    session, monkeypatch
):
    _install(monkeypatch, "succeeded")
    down = respx.get(HEALTHCHECK, params={"status": "down"}).mock(return_value=httpx.Response(200))

    ok = await images_refresh.run_images_daily(
        _settings(
            healthcheck_images_url=HEALTHCHECK,
            images_s3_endpoint=None,
            images_access_key_id=None,
            images_secret_access_key=None,
        )
    )

    assert ok is False
    assert down.call_count == 1
    assert (await session.execute(select(m.IngestRun))).scalars().all() == []


@respx.mock
async def test_one_missing_credential_is_enough_to_refuse(session, monkeypatch):
    _install(monkeypatch, "succeeded")
    respx.get(HEALTHCHECK).mock(return_value=httpx.Response(200))

    ok = await images_refresh.run_images_daily(
        _settings(
            healthcheck_images_url=HEALTHCHECK,
            **(CREDENTIALS | {"images_secret_access_key": None}),
        )
    )

    assert ok is False
    assert (await session.execute(select(m.IngestRun))).scalars().all() == []


@respx.mock
async def test_a_successful_run_exits_zero_and_pings_its_own_check(session, monkeypatch):
    _install(monkeypatch, "succeeded")
    up = respx.get(HEALTHCHECK, params={"status": "up"}).mock(return_value=httpx.Response(200))
    catalog = respx.get(CATALOG_HEALTHCHECK).mock(return_value=httpx.Response(200))

    assert (
        await images_refresh.run_images_daily(
            _settings(
                healthcheck_images_url=HEALTHCHECK,
                healthcheck_catalog_url=CATALOG_HEALTHCHECK,
                **CREDENTIALS,
            )
        )
        is True
    )
    assert up.call_count == 1
    assert len(respx.calls) == 1
    assert not catalog.called


@respx.mock
async def test_a_failed_run_reports_false_and_pings_down(session, monkeypatch):
    _install(monkeypatch, "failed")
    down = respx.get(HEALTHCHECK, params={"status": "down"}).mock(return_value=httpx.Response(200))

    assert (
        await images_refresh.run_images_daily(
            _settings(healthcheck_images_url=HEALTHCHECK, **CREDENTIALS)
        )
        is False
    )
    assert down.call_count == 1


async def test_the_run_it_creates_carries_its_own_kind(session, monkeypatch):
    """What would fail if the migration and the model disagreed about the kind."""
    _install(monkeypatch, "succeeded")

    assert await images_refresh.run_images_daily(_settings(**CREDENTIALS)) is True

    kinds = (await session.execute(select(m.IngestRun.kind))).scalars().all()
    assert kinds == ["images_refresh"]


@pytest.fixture
def httpx_log(monkeypatch):
    """`main()` sets a process-wide logger level; give it back after the test."""
    log = logging.getLogger("httpx")
    monkeypatch.setattr(log, "level", logging.NOTSET)
    return log


def test_main_exits_zero_on_a_successful_run(monkeypatch, httpx_log):
    async def _ok(settings):
        return True

    monkeypatch.setattr(images_refresh, "run_images_daily", _ok)
    assert images_refresh.main() == 0


def test_main_stops_httpx_logging_a_line_per_image(monkeypatch, httpx_log):
    """One request per image would be tens of thousands of INFO lines a day."""

    async def _ok(settings):
        return True

    monkeypatch.setattr(images_refresh, "run_images_daily", _ok)

    images_refresh.main()

    assert not httpx_log.isEnabledFor(logging.INFO)
    assert httpx_log.isEnabledFor(logging.WARNING)
