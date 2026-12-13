"""Send this week's recommendation cohort as one batch (NEU-2562).

    python -m tvbf.jobs.recommendations_submit

Walks every user as the weekly pass does, writes one request per user who needs
a call into one file, creates the provider batch, and records it. It calls no
chat model and takes seconds. `recommendations/cohort.py` is the logic; this is
the process around it.

**The weekly row runs it** (`tvbf-weekly-recommendations` in
`orchestration/flows/deployments.py`, NEU-2564), and the flow starts a batch wait
once it ends, whatever its exit. A submit run by hand outside Prefect starts none:
the next daily look, or *Run* on `tvbf-batch-wait`, picks its batch up.

Before the lock, each exiting 1: the revision check, then
`synchronous.provider_refusal` (a known `RECOMMENDATION_PROVIDER`,
`RECOMMENDATION_MODEL` and that provider's key set; NEU-3017). Then it holds the
weekly pass's advisory lock for the whole submit, and only for it: a batch that
is out holds nothing. A lock already held logs and exits 0, as the pass does.

**Exit codes:** 1 when the submit failed (its requests are dropped and the batch
row marked `failed`, so the hash gate sends those users next time), a delete at
the provider failed, or the sweep for unrecorded batches failed (NEU-3017 §7,
only with `ANTHROPIC_BATCH_SWEEP` on); 0 otherwise, including "a batch is already open" and
"nobody needs a call".

## The deadman (NEU-2565)

`HEALTHCHECK_RECOMMENDATIONS_URL` answers one question: did this week's sets get
written. **Collect pings it up**, when it finishes the cohort, so a submit that
creates a batch is **silent**: an up ping here would be green while no user had a
new set, and would stay green if collect never ran.

- **Down when no batch could be created**: the revision check refused, the
  provider is not configured, the submit failed, or the run crashed. Nothing will
  be collected, so nothing else would say so.
- **Up when nobody needs a call** and nobody's payload failed to compile: the
  cohort is empty, so it is finished here, and no collect will ever finish it.
  Down instead when payloads failed and nobody was sent, the pass's rule with
  every user it called for failed.
- **Nothing** when a batch is created or is already open (its collect speaks for
  it), or when the lock is held (as the pass).
- **A failed delete changes no ping.** The exit code and the error tracker carry
  it, and the next collect tries the delete again.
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
        log.exception("recommendations submit: the revision check crashed")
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

    try:
        async with advisory_lock() as held:
            if not held:
                log.info("another recommendations job holds the lock; nothing to do")
                return 0
            result = await cohort.submit(
                provider=settings.recommendation_provider,
                model=model,
                make_client=make_client or cohort.client_factory(settings),
                make_sweeper=make_sweeper or cohort.sweeper_factory(settings),
            )
    except Exception as exc:
        log.exception("recommendations submit crashed")
        record_handled_exception(exc)
        await report_down(healthcheck, failure_message(exc), exc=exc)
        return 1

    if result.submit_failed:
        # Already an error-tracker event, from `cohort.submit`.
        await ping_down(healthcheck, "recommendations submit: the batch could not be created")
    elif result.nobody_sent:
        if result.compile_failed:
            await ping_down(
                healthcheck,
                f"recommendations submit: nobody was sent, and {result.compile_failed} "
                f"payload(s) failed to compile",
            )
        else:
            await ping_up(healthcheck, duration_ms=elapsed_ms(started))
    return 0 if result.ok else 1


def main() -> int:
    settings = get_settings()
    configure_logging(settings.log_level)
    init_sentry(job="recommendations_submit")
    with job_span("recommendations_submit"):
        try:
            return asyncio.run(run(settings))
        finally:
            sentry_sdk.flush()


if __name__ == "__main__":
    sys.exit(main())
