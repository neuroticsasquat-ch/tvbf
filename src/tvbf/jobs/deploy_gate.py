"""`python -m tvbf.jobs.deploy_gate` — refuse a worker deploy while a job runs (NEU-2548).

The Prefect worker's **pre-deployment command** in Coolify. A deploy replaces the
container a job's command runs in, so a deploy mid-run ends that run. Coolify
stops a deploy whose pre-deployment command fails, so this exits **1**, naming
what it found, while either of these holds:

- any `catalog.ingest_run` row is live, of any kind, by `find_live_run`'s rule
  (running, and recently active). Every scheduled job but one writes a run row;
- the weekly recommendations pass's advisory lock is held. It is the one job
  with no run row, and the lock is how its own second run knows it is running.

It exits **0** otherwise. An error, a database that does not answer included,
escapes as a traceback and a non-zero exit, so the gate fails closed: a deploy
it could not vouch for waits for one it can.

The lock is tested with `pg_try_advisory_lock` and released at once if taken, on
a connection of its own. Released explicitly, because a pooled connection keeps
a session-level lock after it is returned to the pool. For the instant it is
held, a weekly pass starting at that moment would find it taken and exit 0 as
if another pass were running. That window is one round trip wide, and both the
deploy and the pass would have to land in it.

Nothing here pings a deadman or reports to the error tracker: the gate is not a
job, and a refused deploy is the gate working. Coolify shows its output.
"""

import asyncio
import logging
import sys

from sqlalchemy import func, select

from tvbf.catalog.runs import find_live_runs
from tvbf.config import Settings, get_settings
from tvbf.db import SessionLocal, engine
from tvbf.jobs.weekly_recommendations import ADVISORY_LOCK_KEY
from tvbf.logging_config import configure_logging

log = logging.getLogger(__name__)


async def _weekly_lock_held() -> bool:
    async with engine.connect() as conn:
        taken = bool(
            (await conn.execute(select(func.pg_try_advisory_lock(ADVISORY_LOCK_KEY)))).scalar_one()
        )
        if taken:
            await conn.execute(select(func.pg_advisory_unlock(ADVISORY_LOCK_KEY)))
    return not taken


async def obstacles(settings: Settings) -> list[str]:
    """What a deploy would end right now, one line each. Empty when it is safe."""
    async with SessionLocal() as s:
        runs = await find_live_runs(s, stale_after_minutes=settings.ingest_stale_run_minutes)
    found = [f"a {run.kind} run is in flight ({run.id})" for run in runs]
    if await _weekly_lock_held():
        found.append("the weekly recommendations pass holds its advisory lock")
    return found


async def run(settings: Settings) -> int:
    """The gate, minus logging setup. Returns the process exit code."""
    found = await obstacles(settings)
    for line in found:
        log.error("deploy refused: %s", line)
    if found:
        return 1
    log.info("no job in flight; the deploy may proceed")
    return 0


def main() -> int:
    settings = get_settings()
    configure_logging(settings.log_level)
    return asyncio.run(run(settings))


if __name__ == "__main__":
    sys.exit(main())
