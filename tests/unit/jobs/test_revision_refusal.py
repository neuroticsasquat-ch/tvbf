"""`scheduled_main` refuses a run on an image the database has been migrated past (NEU-2548).

The check's database read is tested in `tests/integration/jobs/test_revision_check.py`.
This is the entrypoint's half: the exit code, the one ping, and the runner left alone.
"""

import httpx
import pytest
import respx

from tvbf.config import get_settings
from tvbf.jobs import scheduled
from tvbf.jobs.scheduled import MIGRATIONS_DIR, REVISION_MISMATCH, image_heads, scheduled_main

PUSH = "https://kuma.example.com/api/push/abc123"


@pytest.fixture
def settings_without_sentry(monkeypatch):
    monkeypatch.delenv("SENTRY_DSN", raising=False)
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


@respx.mock
def test_a_mismatch_exits_1_with_one_down_and_never_awaits_the_runner(
    monkeypatch, settings_without_sentry
):
    async def _mismatch() -> str:
        return f"{REVISION_MISMATCH} (image b, database a)"

    monkeypatch.setattr(scheduled, "revision_mismatch", _mismatch)
    route = respx.get(PUSH).mock(return_value=httpx.Response(200))
    awaited = []

    async def _runner(settings):
        awaited.append(settings)
        return True

    assert (
        scheduled_main(
            runner=_runner, healthcheck_url=lambda s: PUSH, name="test job", job="test_job"
        )
        == 1
    )

    assert awaited == []
    assert route.call_count == 1
    assert dict(route.calls.last.request.url.params) == {
        "status": "down",
        "msg": f"{REVISION_MISMATCH} (image b, database a)",
    }


def test_the_image_carries_exactly_one_head():
    """`MIGRATIONS_DIR` is found from this file's path; a wrong `parents[...]` lands here."""
    assert MIGRATIONS_DIR.is_dir()
    assert len(image_heads()) == 1
