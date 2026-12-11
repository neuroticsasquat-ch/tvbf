"""The nightly refresh of tracked shows' watch-provider offers, a scheduled job (NEU-2963).

    python -m tvbf.jobs.watch_providers_refresh

In prod the Prefect worker runs it, as the `tvbf-watch-providers-refresh`
deployment; its schedule is that row of `orchestration/flows/deployments.py`,
after the catalog delta. What the pass does is `tvbf.tmdb.watch_providers`.

Same contract as the scheduled passes beside it: **0 = the refresh ran and
succeeded, 1 = it failed**, with an Uptime Kuma push deadman for the job never
running at all. The process is the run, so there is no 202 and no status route
of its own: poll it through `task ingest:status -- <uuid>`.

**Its own deadman, `HEALTHCHECK_WATCH_PROVIDERS_URL`**, never another job's:
one check fed by two jobs lets either keep it alive while the other quietly
stops.

**It runs after the catalog delta**, for two reasons. Both replace a show's
offer rows by delete-then-insert, and two transactions doing that for one show
at once can collide on the primary key. And the count of changed shows it logs,
taken after the delta, is the count of what the delta missed.

The shared mechanics live in `tvbf.jobs.scheduled`; what varies is here.
"""

import sys

from tvbf.config import Settings
from tvbf.jobs.scheduled import run_scheduled_delta, scheduled_main
from tvbf.tmdb.watch_providers import run_watch_providers_refresh_job

KIND = "watch_providers_refresh"
NAME = "watch providers refresh"


async def run_watch_providers_daily(settings: Settings) -> bool:
    return await run_scheduled_delta(
        settings=settings,
        kind=KIND,
        worker=run_watch_providers_refresh_job,
        healthcheck_url=settings.healthcheck_watch_providers_url,
        name=NAME,
    )


def main() -> int:
    return scheduled_main(
        runner=run_watch_providers_daily,
        healthcheck_url=lambda s: s.healthcheck_watch_providers_url,
        name=NAME,
        job="watch_providers_refresh",
    )


if __name__ == "__main__":
    sys.exit(main())
