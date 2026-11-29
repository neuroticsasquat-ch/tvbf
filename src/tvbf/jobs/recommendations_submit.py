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

Before the lock, each exiting 1: the revision check, then `RECOMMENDATION_MODEL`
and `DEEPINFRA_API_KEY` both set. Then it holds the weekly pass's advisory lock
for the whole submit, and only for it: a batch that is out holds nothing. A lock
already held logs and exits 0, as the pass does.

**Exit codes:** 1 when the submit failed (its requests are dropped and the batch
row marked `failed`, so the hash gate sends those users next time) or a delete of
a provider file failed; 0 otherwise, including "a batch is already open" and
"nobody needs a call". It pings nothing: the deadman moves in NEU-2565.
"""

import asyncio
import logging
import sys

import sentry_sdk

from tvbf.config import Settings, get_settings
from tvbf.jobs.scheduled import job_span, refuse_on_revision_mismatch
from tvbf.jobs.weekly_recommendations import advisory_lock
from tvbf.logging_config import configure_logging
from tvbf.recommendations import cohort
from tvbf.telemetry import init_sentry, record_handled_exception

log = logging.getLogger(__name__)


async def run(settings: Settings, make_client: cohort.ClientFactory | None = None) -> int:
    """The whole job. Returns the exit code. `make_client` is the tests' seam."""
    try:
        if await refuse_on_revision_mismatch(None):
            return 1
    except Exception as exc:
        log.exception("recommendations submit: the revision check crashed")
        record_handled_exception(exc)
        return 1
    model = settings.recommendation_model
    if not model or not settings.deepinfra_api_key:
        log.error("RECOMMENDATION_MODEL and DEEPINFRA_API_KEY must both be set")
        return 1

    try:
        async with advisory_lock() as held:
            if not held:
                log.info("another recommendations job holds the lock; nothing to do")
                return 0
            result = await cohort.submit(
                model=model, make_client=make_client or cohort.client_factory(settings)
            )
    except Exception as exc:
        log.exception("recommendations submit crashed")
        record_handled_exception(exc)
        return 1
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
