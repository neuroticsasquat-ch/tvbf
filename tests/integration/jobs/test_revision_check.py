"""A job refuses to run on an image the database has been migrated past (NEU-2548).

The suite's databases are built by `create_all`, so `tests/conftest.py` stubs
the check for every other test. These ask for the real one back and give it a
real `app.alembic_version` to read.
"""

import httpx
import pytest
import respx
from sqlalchemy import text

from tvbf.config import get_settings
from tvbf.jobs import scheduled, weekly_recommendations
from tvbf.jobs.scheduled import REVISION_MISMATCH, image_heads, run_checked
from tvbf.jobs.weekly_recommendations import _parse_args

PUSH = "https://kuma.example.com/api/push/abc123"
STALE = "0123456789ab"
"""A revision this image does not have: the database as a newer image left it."""


@pytest.fixture
def revision_check(_database_at_head):
    """The real check, in place of the suite's stub, which `_database_at_head` yields.

    Its teardown restores the real one too, so there is nothing to undo here.
    """
    scheduled.revision_mismatch = _database_at_head


@pytest.fixture
async def alembic_version(session, revision_check):
    """Set what `app.alembic_version` holds, as `alembic upgrade` would leave it."""

    async def _set(*revisions: str) -> None:
        await session.execute(text("DROP TABLE IF EXISTS app.alembic_version"))
        await session.execute(
            text("CREATE TABLE app.alembic_version (version_num varchar(32) PRIMARY KEY)")
        )
        for revision in revisions:
            await session.execute(
                text("INSERT INTO app.alembic_version VALUES (:r)"), {"r": revision}
            )
        await session.commit()

    yield _set
    await session.execute(text("DROP TABLE IF EXISTS app.alembic_version"))
    await session.commit()


class TestTheCheck:
    async def test_a_database_at_the_images_head_passes(self, alembic_version):
        await alembic_version(*image_heads())

        assert await scheduled.revision_mismatch() is None

    async def test_a_database_at_another_revision_names_both(self, alembic_version):
        await alembic_version(STALE)

        mismatch = await scheduled.revision_mismatch()

        assert mismatch is not None
        assert mismatch.startswith(REVISION_MISMATCH)
        assert f"database {STALE}" in mismatch
        assert f"image {next(iter(image_heads()))}" in mismatch

    async def test_a_database_alembic_never_touched_is_a_mismatch_not_a_crash(
        self, session, revision_check
    ):
        assert await scheduled.revision_mismatch() == (
            f"{REVISION_MISMATCH} (image {next(iter(image_heads()))}, database none)"
        )


class TestAScheduledJob:
    @respx.mock
    async def test_a_mismatch_pings_down_once_and_never_awaits_the_runner(self, alembic_version):
        await alembic_version(STALE)
        route = respx.get(PUSH).mock(return_value=httpx.Response(200))
        awaited = []

        async def _runner(settings):
            awaited.append(settings)
            return True

        assert await run_checked(_runner, get_settings(), PUSH) is False

        assert awaited == []
        assert route.call_count == 1
        params = route.calls.last.request.url.params
        assert params["status"] == "down"
        assert params["msg"].startswith(REVISION_MISMATCH)

    @respx.mock
    async def test_at_head_it_runs_the_runner_and_pings_nothing_itself(self, alembic_version):
        await alembic_version(*image_heads())
        route = respx.get(PUSH).mock(return_value=httpx.Response(200))

        async def _runner(settings):
            return False

        assert await run_checked(_runner, get_settings(), PUSH) is False
        assert route.call_count == 0


class TestTheWeeklyPass:
    @pytest.fixture
    def deadman(self, monkeypatch):
        monkeypatch.setenv("HEALTHCHECK_RECOMMENDATIONS_URL", PUSH)
        get_settings.cache_clear()
        yield
        get_settings.cache_clear()

    @respx.mock
    async def test_a_mismatch_exits_1_with_one_down_and_takes_no_lock(
        self, alembic_version, deadman, monkeypatch
    ):
        await alembic_version(STALE)
        route = respx.get(PUSH).mock(return_value=httpx.Response(200))
        started = []

        async def _pass(settings, *, user_id=None):
            started.append(user_id)

        monkeypatch.setattr(weekly_recommendations, "run_pass_if_free", _pass)

        assert await weekly_recommendations.run(_parse_args([])) == 1

        assert started == []
        assert route.call_count == 1
        params = route.calls.last.request.url.params
        assert params["status"] == "down"
        assert params["msg"].startswith(REVISION_MISMATCH)
