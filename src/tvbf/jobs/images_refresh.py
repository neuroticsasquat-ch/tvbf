"""The daily image job, a scheduled job (NEU-3282).

    python -m tvbf.jobs.images_refresh

In prod the Prefect worker runs it, as the `tvbf-images-refresh` deployment; its
schedule is that row of `orchestration/flows/deployments.py`, after the catalog
delta. What the run does is `tvbf.images.refresh`, and the spec is
`docs/specs/tvbf-self-hosted-images-project-spec.md` §6.

Same contract as the scheduled passes beside it: **0 = the run succeeded, 1 = it
failed**, with an Uptime Kuma push deadman for the job never running at all. The
process is the run, so there is no 202 and no status route of its own: poll it
through `task ingest:status -- <uuid>`, whose `detail` carries what it wanted,
stored, did not find and failed on.

**Its own deadman, `HEALTHCHECK_IMAGES_URL`**, never another job's: one check fed
by two jobs lets either keep it alive while the other quietly stops.

**It runs after the catalog delta**, because a show the delta mirrored that
morning is then in the catalog this run reads, and its images are stored the same
day rather than the next.

**Refuses to start without the three bucket credentials** (exit 1, `status=down`,
no run row): a run that could not write a file would otherwise download a day's
worth of them to throw them away.
"""

import logging
import sys

from tvbf.config import Settings
from tvbf.images.refresh import run_images_refresh_job
from tvbf.jobs.scheduled import ping_down, run_scheduled_delta, scheduled_main

log = logging.getLogger(__name__)

KIND = "images_refresh"
NAME = "images refresh"


async def run_images_daily(settings: Settings) -> bool:
    missing = settings.missing_images_settings
    if missing:
        log.error("%s refused: %s must be set", NAME, ", ".join(missing))
        await ping_down(
            settings.healthcheck_images_url, f"image store not configured: {', '.join(missing)}"
        )
        return False
    return await run_scheduled_delta(
        settings=settings,
        kind=KIND,
        worker=run_images_refresh_job,
        healthcheck_url=settings.healthcheck_images_url,
        name=NAME,
    )


def main() -> int:
    # `httpx` logs every request at INFO, and this job makes one per image: about
    # 72,000 lines a day while the bucket fills, ~22,000 a day for renewals after.
    # The run's own summary and its `detail` say what happened, and a failure still
    # logs as a warning of ours. `scheduled_main`'s `configure_logging` resets the
    # root handlers, not a child logger's level, so this survives it.
    logging.getLogger("httpx").setLevel(logging.WARNING)
    return scheduled_main(
        runner=run_images_daily,
        healthcheck_url=lambda s: s.healthcheck_images_url,
        name=NAME,
        job="images_refresh",
    )


if __name__ == "__main__":
    sys.exit(main())
