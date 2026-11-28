"""The daily catalog-event push, a scheduled job (NEU-1540, spec §1).

    python -m tvbf.jobs.push_events

In prod the Prefect worker runs it, as the `tvbf-push-events` deployment
(NEU-2559); its schedule is that row of `orchestration/flows/deployments.py`.

One of the two push delivery tasks, and the same contract as the run-row passes
beside it: **0 = the run succeeded, 1 = it failed**, with its own
`HEALTHCHECK_PUSH_EVENTS_URL` deadman for the case the scheduler cannot report,
which is the job never running at all. Poll a run through the unfiltered
`GET /admin/ingest/{run_id}`; `shows_processed` / `shows_failed` carry the
sent / failed counts.

**It runs after the catalog delta and the airdate reconcile** — it reads the
events the delta detected. Its row's *Runs after* column names both, so the
flow waits while a run of either that Prefect started is pending, running or
late, for at most 45 minutes, then starts this command whatever happened
upstream (`orchestration/flows/wait.py`). A run that starts first anyway misses
the night's events, a notification a day late. It sends every fresh, still-current
premiere-set, premiere-moved, ended and revived event, capped per user by
`PUSH_EVENTS_DAILY_CAP` (default `0`, no cap), then purges `catalog.show_event`
and `app.push_delivery` rows older than 90 days.

**Refuses to start without VAPID keys** (exit 1, `status=down`, no run row) and
**exits 1 only when every send failed** — both `push.delivery.run_delivery_task`'s
rules, shared with `jobs/push_airs_today.py`.
"""

import sys

from tvbf.config import Settings
from tvbf.jobs.scheduled import scheduled_main
from tvbf.push.delivery import EVENTS, run_delivery_task


async def run_push_events(settings: Settings) -> bool:
    return await run_delivery_task(EVENTS, settings)


def main() -> int:
    return scheduled_main(
        runner=run_push_events,
        healthcheck_url=EVENTS.healthcheck_url,
        name=EVENTS.name,
        job="push_events",
    )


if __name__ == "__main__":
    sys.exit(main())
