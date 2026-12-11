"""The watch-provider refresh's scheduled entrypoint (NEU-2963).

What the pass does is covered in `tests/integration/tmdb/test_watch_providers.py`;
what is here is the contract the scheduler and Uptime Kuma read — the run kind,
the exit code and the pings to its own check.
"""

import httpx
import respx
from sqlalchemy import select

from tvbf.catalog import models as m
from tvbf.catalog.runs import finalize_run
from tvbf.config import get_settings
from tvbf.db import SessionLocal
from tvbf.jobs import watch_providers_refresh

HEALTHCHECK = "https://hc.example.com/watch-providers"
CATALOG_HEALTHCHECK = "https://hc.example.com/catalog"


def _settings(**overrides):
    return get_settings().model_copy(update=overrides)


def _install(monkeypatch, status: str):
    async def _fake(run_id, settings):
        async with SessionLocal() as s:
            await finalize_run(s, run_id, status=status)
            await s.commit()

    monkeypatch.setattr(watch_providers_refresh, "run_watch_providers_refresh_job", _fake)


@respx.mock
async def test_a_successful_run_exits_zero_and_pings_its_own_check(session, monkeypatch):
    _install(monkeypatch, "succeeded")
    up = respx.get(HEALTHCHECK, params={"status": "up"}).mock(return_value=httpx.Response(200))
    catalog = respx.get(CATALOG_HEALTHCHECK).mock(return_value=httpx.Response(200))

    assert (
        await watch_providers_refresh.run_watch_providers_daily(
            _settings(
                healthcheck_watch_providers_url=HEALTHCHECK,
                healthcheck_catalog_url=CATALOG_HEALTHCHECK,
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
        await watch_providers_refresh.run_watch_providers_daily(
            _settings(healthcheck_watch_providers_url=HEALTHCHECK)
        )
        is False
    )
    assert down.call_count == 1


async def test_the_run_it_creates_carries_its_own_kind(session, monkeypatch):
    """What would fail if the migration and the model disagreed about the kind."""
    _install(monkeypatch, "succeeded")

    assert await watch_providers_refresh.run_watch_providers_daily(_settings()) is True

    kinds = (await session.execute(select(m.IngestRun.kind))).scalars().all()
    assert kinds == ["watch_providers_refresh"]


def test_main_exits_zero_on_a_successful_run(monkeypatch):
    async def _ok(settings):
        return True

    monkeypatch.setattr(watch_providers_refresh, "run_watch_providers_daily", _ok)
    assert watch_providers_refresh.main() == 0
