"""The worker's pre-deployment command refuses a deploy while a job runs (NEU-2548)."""

import logging
from datetime import UTC, datetime, timedelta

from sqlalchemy import func, select, text, update

from tvbf.catalog import models as m
from tvbf.catalog.runs import create_run
from tvbf.config import get_settings
from tvbf.jobs import deploy_gate
from tvbf.jobs.weekly_recommendations import ADVISORY_LOCK_KEY


async def _advisory_locks(test_engine) -> int:
    """Advisory locks held by anyone in this database, read off `pg_locks`.

    Not with `pg_try_advisory_lock`, which succeeds on a connection that already
    holds the lock and so cannot tell a leaked lock on a pooled connection from
    a free one.
    """
    async with test_engine.connect() as conn:
        return (
            await conn.execute(
                text(
                    "SELECT count(*) FROM pg_locks "
                    "WHERE locktype = 'advisory' AND database = "
                    "(SELECT oid FROM pg_database WHERE datname = current_database())"
                )
            )
        ).scalar_one()


async def test_a_live_run_refuses_the_deploy_and_names_its_kind(session, caplog):
    run_id = await create_run(session, kind="catalog_update")
    await session.commit()

    with caplog.at_level(logging.ERROR, logger=deploy_gate.__name__):
        assert await deploy_gate.run(get_settings()) == 1

    assert f"a catalog_update run is in flight ({run_id})" in caplog.text


async def test_a_run_that_stopped_making_progress_does_not_refuse_it(session):
    """Its process is gone already: there is nothing left for a deploy to end."""
    run_id = await create_run(session, kind="catalog_update")
    await session.execute(
        update(m.IngestRun)
        .where(m.IngestRun.id == run_id)
        .values(started_at=datetime.now(UTC) - timedelta(hours=3))
    )
    await session.commit()

    assert await deploy_gate.run(get_settings()) == 0


async def test_a_held_weekly_lock_refuses_the_deploy(session, test_engine, caplog):
    async with test_engine.connect() as holder:
        assert (
            await holder.execute(select(func.pg_try_advisory_lock(ADVISORY_LOCK_KEY)))
        ).scalar_one()
        try:
            with caplog.at_level(logging.ERROR, logger=deploy_gate.__name__):
                assert await deploy_gate.run(get_settings()) == 1
        finally:
            await holder.execute(select(func.pg_advisory_unlock(ADVISORY_LOCK_KEY)))

    assert "the weekly recommendations pass holds its advisory lock" in caplog.text


async def test_with_nothing_in_flight_it_passes_and_leaves_the_lock_free(session, test_engine):
    assert await deploy_gate.run(get_settings()) == 0

    assert await _advisory_locks(test_engine) == 0
