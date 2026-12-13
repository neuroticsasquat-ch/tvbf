"""Collect the open recommendation batch, and delete the provider's files (NEU-2562).

    python -m tvbf.jobs.recommendations_collect

Reads a finished batch and writes each user's set through the path the weekly
pass's synchronous call uses, then deletes what the batch holds at the provider
(DeepInfra's input, output and error files; at Anthropic, the batch itself,
NEU-3017) and records when. Each batch is collected with the provider its row
records, whatever `RECOMMENDATION_PROVIDER` says now. A delete that fails is tried again on the
next run. `recommendations/cohort.py` is the logic; this is the process around it.

Then it **rescues** (NEU-2563): one real-time call, through the pool the weekly
pass uses, for every request a batch ended without answering or answered with
something that cannot be believed. The rescue is driven by the requests' state,
so any later run finishes one that stopped early; nothing schedules that run.

The batch wait (`tvbf-batch-wait`, NEU-2564) runs it whenever `outstanding` says a
batch has work, which does not count rescuable requests: a rescue left unfinished
is picked up by a collect run by hand.

With nothing open, nothing to delete and nothing rescuable it makes no provider
call (one list call with `ANTHROPIC_BATCH_SWEEP` on) and writes nothing, so
running it again on a collected batch is a no-op. A batch still running is left
for the next run. At 48 hours after submit a batch is given up: its requests
that were not answered are left `unanswered`, and rescued.

Before the lock, each exiting 1: the revision check, then
`synchronous.provider_refusal` (a known `RECOMMENDATION_PROVIDER`,
`RECOMMENDATION_MODEL` and that provider's key set; NEU-3017), then
`RECOMMENDATION_CONCURRENCY` within its cap. It holds the weekly pass's advisory
lock for the run, rescue included; a lock already held logs and exits 0.

**Exit codes** (NEU-2562 §6.6, NEU-2563 S8, NEU-2565): 1 when a failure left
work undone (the batch's state or results could not be read before 48 hours, a
delete failed, the sweep for unrecorded batches failed (NEU-3017 §7, only with
`ANTHROPIC_BATCH_SWEEP` on), the provider answered that it no longer serves the
model, a request's failure could not even be recorded so it stays `pending`, a
request is still rescuable as the run ends, or the run crashed), and 1 when the
run finished a cohort in which more than a fifth of its users failed
(`TOLERATED_FAILURE_FRACTION`, the pass's rule); 0 otherwise.

## The deadman (NEU-2565)

`HEALTHCHECK_RECOMMENDATIONS_URL` answers one question: did this week's sets get
written. **The run that finishes a cohort pings it, once**: every request
answered by the batch or settled by the rescue, none `pending` and none
rescuable (`CollectResult.cohort_finished`). Up, or down when more than a fifth
of the cohort's requests ended `failed`. Submit is silent once its batch is out,
so a collect that never runs is a monitor that hears nothing, and fires.

- **Down, as the pass pings down:** the revision check refused, the provider is
  not configured, `RECOMMENDATION_CONCURRENCY` is over its cap, the provider no
  longer serves the model, the rescue was abandoned after three failures in a
  row, or the run crashed.
- **Nothing** from a run that finished no cohort: a batch still running, a run
  with nothing to do (a collect run again on a finished cohort), the lock held.
  Nor for a failure the batch wait retries in minutes (a state or a download that
  could not be read before 48 hours, a request left `pending`) or a failed
  delete, which the next run tries again: each is exit 1 and an error-tracker
  event, and a down ping would outlast it until the cohort's own ping.
- **A failed delete does not hold back the up ping.** The sets are written, which
  is the monitor's question; the delete is retried while `outstanding` counts it.
"""

import asyncio
import logging
import sys
import time

import sentry_sdk

from tvbf.config import Settings, get_settings
from tvbf.jobs.scheduled import (
    elapsed_ms,
    failure_message,
    job_span,
    ping_down,
    ping_up,
    refuse_on_revision_mismatch,
    report_down,
)
from tvbf.jobs.weekly_recommendations import advisory_lock
from tvbf.logging_config import configure_logging
from tvbf.recommendations import cohort, synchronous
from tvbf.telemetry import init_sentry, record_handled_exception

log = logging.getLogger(__name__)


async def run(
    settings: Settings,
    make_client: cohort.ClientFactory | None = None,
    make_sweeper: cohort.SweeperFactory | None = None,
) -> int:
    """The whole job. Returns the exit code. `make_client` and `make_sweeper` are the
    tests' seams; without them, both are built from settings (the sweeper only when
    `ANTHROPIC_BATCH_SWEEP` is on)."""
    healthcheck = settings.healthcheck_recommendations_url
    started = time.monotonic()
    try:
        if await refuse_on_revision_mismatch(healthcheck):
            return 1
    except Exception as exc:
        log.exception("recommendations collect: the revision check crashed")
        record_handled_exception(exc)
        await report_down(healthcheck, failure_message(exc), exc=exc)
        return 1
    model = settings.recommendation_model
    refusal = synchronous.provider_refusal(settings)
    if refusal is not None or not model:
        message = refusal or "RECOMMENDATION_MODEL is not set"
        log.error(message)
        await ping_down(healthcheck, message)
        return 1
    refusal = synchronous.concurrency_refusal(settings)
    if refusal is not None:
        # Before the lock, as the pass does: refused, never clamped.
        log.error(refusal)
        await ping_down(healthcheck, refusal)
        return 1

    try:
        async with advisory_lock() as held:
            if not held:
                log.info("another recommendations job holds the lock; nothing to do")
                return 0
            result = await cohort.collect(
                make_client=make_client or cohort.client_factory(settings),
                settings=settings,
                make_sweeper=make_sweeper or cohort.sweeper_factory(settings),
            )
    except Exception as exc:
        log.exception("recommendations collect crashed")
        record_handled_exception(exc)
        await report_down(healthcheck, failure_message(exc), exc=exc)
        return 1

    # Each already an error-tracker event, from `cohort.collect`: only the ping here.
    if result.model_not_found:
        await ping_down(healthcheck, "LLMModelNotFound: the provider no longer serves the model")
    elif result.rescue_aborted:
        await ping_down(
            healthcheck,
            f"recommendations collect: the rescue was abandoned, {result.rescue_failed} of "
            f"{result.rescue_called} failed, {result.left_rescuable} left",
        )
    elif result.too_many_failed:
        await ping_down(
            healthcheck,
            f"recommendations collect: {result.cohort_failed} of {result.cohort_requests} failed",
        )
    elif result.cohort_finished:
        await ping_up(healthcheck, duration_ms=elapsed_ms(started))
    return 0 if result.ok else 1


def main() -> int:
    settings = get_settings()
    configure_logging(settings.log_level)
    init_sentry(job="recommendations_collect")
    with job_span("recommendations_collect"):
        try:
            return asyncio.run(run(settings))
        finally:
            sentry_sdk.flush()


if __name__ == "__main__":
    sys.exit(main())
