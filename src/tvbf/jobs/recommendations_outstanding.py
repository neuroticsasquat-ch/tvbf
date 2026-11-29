"""Print whether the recommendation batch has work for collect (NEU-2562).

    python -m tvbf.jobs.recommendations_outstanding

One JSON object on stdout and nothing else there; logs go to stderr:

    {"outstanding": true, "open_batches": 1, "undeleted_batches": 0, "next_poll_at": "..."}

`outstanding` is true exactly when a collect run would have work: a batch
submitting or open, or a closed one whose provider files are not all deleted.
`next_poll_at` is the next point of the poll grid (`cohort.next_poll`), or null.
The line holds counts and a time, never a user, batch or file id. This is what
the batch wait (`orchestration/flows/batch_wait.py`, NEU-2564) reads, because a
flow never reads the app's tables.

**Read-only**: it takes no lock, makes no provider call, writes nothing, and
needs no `DEEPINFRA_API_KEY`. It runs the revision check first. A non-zero exit
(the revision check, a database that does not answer) prints no line.
"""

import asyncio
import logging
import sys

import sentry_sdk

from tvbf.config import get_settings
from tvbf.jobs.scheduled import job_span, refuse_on_revision_mismatch
from tvbf.logging_config import configure_logging
from tvbf.recommendations import cohort
from tvbf.telemetry import init_sentry, record_handled_exception

log = logging.getLogger(__name__)


async def run() -> int:
    """The whole job. Returns the exit code."""
    try:
        if await refuse_on_revision_mismatch(None):
            return 1
        line = (await cohort.read_outstanding()).line()
    except Exception as exc:
        log.exception("recommendations outstanding could not be read")
        record_handled_exception(exc)
        return 1
    sys.stdout.write(line + "\n")
    return 0


def main() -> int:
    settings = get_settings()
    configure_logging(settings.log_level)
    init_sentry(job="recommendations_outstanding")
    with job_span("recommendations_outstanding"):
        try:
            return asyncio.run(run())
        finally:
            sentry_sdk.flush()


if __name__ == "__main__":
    sys.exit(main())
