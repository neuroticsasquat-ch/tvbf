"""The deployments table: one row per scheduled job (project spec §4.5).

Standard library only. The app's suite loads this file by its path and checks that
every row's module imports and has a `main` (`tests/unit/test_orchestration_deployments.py`),
and the app's environment has no Prefect.

This table is the one place in the repository a job's schedule is written. Every job is
cut over from Coolify's scheduled tasks: the trending snapshot (NEU-2556), the catalog
delta and the airdate reconcile (NEU-2557), the two push tasks (NEU-2559) and the weekly
pass (NEU-2561), so every row is active. The watch-provider refresh (NEU-2963) was
never on Coolify and started here. Ported
from ss.fm's `orchestration/flows/deployments.py` (NEU-2531). Each row is a job's
existing command, `python -m <module>` behind the OpenTelemetry wrapper (spec §4.3);
no tvbf deployment takes a parameter (§4.9), so there is nothing to validate here.

One row is not a job's own schedule: `tvbf-batch-wait` (NEU-2564). Its flow runs two
commands, `outstanding` and then collect (its row's module), and schedules its own
next run while a batch is outstanding; its cron is the daily look behind that chain.

`active` defaults to False, so a row added later registers paused until it is set. The
timeouts are the ones Coolify's tasks had, as read on 2026-11-27, trending's 10 hours for
a 7-second job included: the port moves where a number lives, not what it is. A timeout
covers the command, not the wait before it. `runs_after` is recorded here and acted on by
the wait (§4.6).
"""

from collections.abc import Mapping
from dataclasses import dataclass

# The one work pool every tvbf deployment is on.
POOL = "tvbf-jobs"

# A scheduled run that starts later than this is a missed run (spec §4.4).
DEFAULT_TOLERANCE_MINUTES = 30


@dataclass(frozen=True)
class Deployment:
    """One deployment of one job's flow."""

    flow: str
    # The job's module, after `python -m`.
    module: str
    # UTC.
    cron: str
    timeout_seconds: int
    # The environment variable that holds the job's deadman URL.
    deadman_env: str
    # The flows this one waits for (spec §4.6), by flow name.
    runs_after: tuple[str, ...] = ()
    active: bool = False
    tolerance_minutes: int | None = DEFAULT_TOLERANCE_MINUTES
    pool: str = POOL
    deployment: str = "scheduled"
    # The file that defines the row's flow, relative to orchestration/. The flow's
    # function is its name with `-` as `_`.
    file: str = "flows/jobs.py"

    @property
    def name(self) -> str:
        return f"{self.flow}/{self.deployment}"

    @property
    def entrypoint(self) -> str:
        """Where Prefect finds the flow: `<file>:<function>` (spec §4.7)."""
        return f"{self.file}:{self.flow.replace('-', '_')}"

    @property
    def job(self) -> str:
        """The name the job gives itself (`tvbf/jobs/scheduled.py`), for a deadman message."""
        return self.module.rsplit(".", 1)[-1]


DEPLOYMENTS: tuple[Deployment, ...] = (
    Deployment(
        flow="tvbf-catalog-delta",
        module="tvbf.jobs.catalog_update",
        cron="0 9 * * *",
        timeout_seconds=10800,
        deadman_env="HEALTHCHECK_CATALOG_URL",
        active=True,
    ),
    # Cut over together with the delta (NEU-2557), so its first Prefect run has an
    # upstream to wait on: the wait sees only runs Prefect started.
    Deployment(
        flow="tvbf-airdate-reconcile",
        module="tvbf.jobs.airdate_reconcile",
        cron="0 11 * * *",
        timeout_seconds=10800,
        deadman_env="HEALTHCHECK_AIRDATE_URL",
        runs_after=("tvbf-catalog-delta",),
        active=True,
    ),
    # Cut over after the two it waits for (NEU-2559, spec §4.13 stage 3): the wait sees
    # only runs Prefect started, so the delta and the reconcile had to move first.
    Deployment(
        flow="tvbf-push-airs-today",
        module="tvbf.jobs.push_airs_today",
        cron="0 13 * * *",
        timeout_seconds=900,
        deadman_env="HEALTHCHECK_PUSH_AIRS_TODAY_URL",
        runs_after=("tvbf-catalog-delta", "tvbf-airdate-reconcile"),
        active=True,
    ),
    # After the delta (NEU-2963): both replace a show's offer rows, and a count of
    # changed offers taken after the delta is a count of what the delta missed. Not
    # a Coolify port, so its timeout is its own: ~641 requests, under two minutes.
    Deployment(
        flow="tvbf-watch-providers-refresh",
        module="tvbf.jobs.watch_providers_refresh",
        cron="30 11 * * *",
        timeout_seconds=900,
        deadman_env="HEALTHCHECK_WATCH_PROVIDERS_URL",
        runs_after=("tvbf-catalog-delta",),
        active=True,
    ),
    # After the delta (NEU-3282): a show it mirrored this morning is then in the
    # catalog the run reads, and its images are stored the same day. 5400 s is the
    # 60-minute download budget (`IMAGES_RUN_BUDGET_MINUTES`) plus half an hour to
    # list the bucket and scan the catalog, and the run's live row holds the
    # worker's deploys for as long as it runs (NEU-2548).
    Deployment(
        flow="tvbf-images-refresh",
        module="tvbf.jobs.images_refresh",
        cron="0 14 * * *",
        timeout_seconds=5400,
        deadman_env="HEALTHCHECK_IMAGES_URL",
        runs_after=("tvbf-catalog-delta",),
        active=True,
    ),
    # Follows nothing, deliberately (NEU-1055): an entry TMDB created this morning is
    # dropped from today's snapshot whichever runs first. Cut over first (NEU-2556,
    # spec §4.13 stage 1), because it depends on nothing and a missed day is harmless.
    Deployment(
        flow="tvbf-trending-snapshot",
        module="tvbf.jobs.trending_snapshot",
        cron="15 13 * * *",
        timeout_seconds=36000,
        deadman_env="HEALTHCHECK_TRENDING_URL",
        active=True,
    ),
    Deployment(
        flow="tvbf-push-events",
        module="tvbf.jobs.push_events",
        cron="0 17 * * *",
        timeout_seconds=300,
        deadman_env="HEALTHCHECK_PUSH_EVENTS_URL",
        runs_after=("tvbf-catalog-delta", "tvbf-airdate-reconcile"),
        active=True,
    ),
    # Cut over last (NEU-2561, spec §4.13 stage 4): it runs once a week, so its one
    # green run takes up to seven days. Mondays, not the Sundays older text says.
    # Since NEU-2564 its command is submit, not the synchronous pass: the week goes by
    # batch, and the flow starts a batch wait once the command ends. Submit compiles
    # payloads from the catalog, so it still waits for the delta. An hour is generous
    # for a command that calls no model, and a hung submit holds the lock (and blocks a
    # worker deploy) for no longer than that.
    Deployment(
        flow="tvbf-weekly-recommendations",
        module="tvbf.jobs.recommendations_submit",
        cron="15 12 * * 1",
        timeout_seconds=3600,
        deadman_env="HEALTHCHECK_RECOMMENDATIONS_URL",
        runs_after=("tvbf-catalog-delta",),
        active=True,
    ),
    # The batch wait (NEU-2564): its module is collect, the command its flow runs while
    # a batch is outstanding, so a down ping carries collect's name. The cron is the
    # daily look, about six hours after Monday's submit, and off the 5-minute poll grid
    # so it never shares an instant with a chain run. Exempt from the missed-run rule:
    # a late poll is still wanted. Collect's 10 hours covers a whole cohort's rescue.
    Deployment(
        flow="tvbf-batch-wait",
        module="tvbf.jobs.recommendations_collect",
        cron="7 18 * * *",
        timeout_seconds=36000,
        deadman_env="HEALTHCHECK_RECOMMENDATIONS_URL",
        active=True,
        tolerance_minutes=None,
        file="flows/batch_wait.py",
    ),
)

# The command the batch wait asks before and after collect. It has no row, because
# nothing schedules it; it is here so the app's suite checks it imports and has a main.
OUTSTANDING_MODULE = "tvbf.jobs.recommendations_outstanding"

BY_FLOW: Mapping[str, Deployment] = {row.flow: row for row in DEPLOYMENTS}
