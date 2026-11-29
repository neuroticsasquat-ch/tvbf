"""The batch wait (NEU-2564, project spec §4.14 item 5).

DeepInfra sends no event when a batch ends, so something must poll, but only while a
batch is outstanding. One flow, `tvbf-batch-wait`, does it with one algorithm whatever
started the run:

1. Ask `python -m tvbf.jobs.recommendations_outstanding`. A failed ask ends the run
   `Failed` and does nothing more: no collect, no successor.
2. Nothing outstanding: end `Completed`, "Nothing outstanding".
3. Otherwise run collect, then ask again, whatever collect's exit was.
4. If work is still outstanding, schedule this deployment's next run at the time the
   app named, `next_poll_at`.

What starts a run: the deployment's daily schedule (the daily look), the weekly flow
when its submit command has ended (`start_batch_wait`), step 4 of an earlier run, and
*Run* in the Prefect UI. Two runs in one slot leave one successor, because the
successor's idempotency key is its scheduled time, and the app's poll grid is aligned
to the clock. The flow never computes a poll time and never reads the app's tables.

Ported from ss.fm's `orchestration/flows/batch_wait.py` (NEU-2520), without its
`blocked_by` branch (a collect that finds the lock held exits 0 and the chain goes
on), its up pings (the run's state is collect's, and collect pings the deadman up
when it finishes the cohort, NEU-2565), its
down ping on a bad answer, and its hourly look (the look here is daily, so the chain
schedules every successor itself). The missed-run rule is not applied: a run that
starts hours late still runs. No retries: Prefect's delayed retry would sleep
in-process and hold a worker slot, which is why the wait is a chain of runs.

**Rejected:** polling in a loop inside one run, which holds a worker process for up
to a day. **Rejected:** a fixed hourly schedule and no chain, about 168 runs a week
for a batch open part of one day. **Rejected:** the chain with no daily look: a run
that dies before step 4 would leave a batch unwatched and its files on the provider.
"""

import json
import os
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime

from prefect import flow
from prefect.client.schemas.objects import FlowRun, State
from prefect.deployments import run_deployment
from prefect.states import Completed, Failed

from flows.command import argv_for, run_command, run_command_capturing, run_logger
from flows.deployments import BY_FLOW, OUTSTANDING_MODULE

ROW = BY_FLOW["tvbf-batch-wait"]
# `outstanding` reads a few counts from the app database: seconds, not minutes.
OUTSTANDING_TIMEOUT_SECONDS = 300
# The name `outstanding` gives itself, for a deadman message from the command contract.
OUTSTANDING_JOB = OUTSTANDING_MODULE.rsplit(".", 1)[-1]


class AnswerError(ValueError):
    """`outstanding` exited 0 but its last line is not the answer it promises."""


@dataclass(frozen=True)
class Answer:
    """`outstanding`'s answer (NEU-2562 §7.1, NEU-2563 §6.1).

    The flow acts on `outstanding` and `next_poll_at` only; the two counts are logged.
    """

    outstanding: bool
    next_poll_at: datetime | None
    open_batches: object = None
    undeleted_batches: object = None


def parse_answer(output: str) -> Answer:
    """Read the JSON object on the last non-empty line of `outstanding`'s stdout.

    Logs may come before it on stdout, so only the last non-empty line is read.
    """
    lines = output.strip().splitlines()
    if not lines:
        raise AnswerError("it printed nothing")
    try:
        data = json.loads(lines[-1])
    except json.JSONDecodeError as exc:
        raise AnswerError(f"its last line is not JSON: {exc}") from exc
    if not isinstance(data, dict):
        raise AnswerError(f"its last line is not a JSON object: {lines[-1][:80]!r}")
    outstanding = data.get("outstanding")
    if not isinstance(outstanding, bool):
        raise AnswerError(f"outstanding is not true or false: {outstanding!r}")
    return Answer(
        outstanding=outstanding,
        next_poll_at=_instant(data.get("next_poll_at")),
        open_batches=data.get("open_batches"),
        undeleted_batches=data.get("undeleted_batches"),
    )


def _instant(value: object) -> datetime | None:
    if value is None:
        return None
    if not isinstance(value, str):
        raise AnswerError(f"next_poll_at is not a time: {value!r}")
    try:
        instant = datetime.fromisoformat(value)
    except ValueError as exc:
        raise AnswerError(f"next_poll_at is not a time: {value!r}") from exc
    if instant.tzinfo is None:
        # A naive time would be read in the worker's zone: refuse to guess.
        raise AnswerError(f"next_poll_at has no offset: {value!r}")
    return instant


def _ask(environ: Mapping[str, str]) -> tuple[State, Answer | None]:
    """Run `outstanding`: its state, and its answer when it exited 0 with one.

    A failed ask pings nothing from here. The command contract pings down only for a
    timeout, a signal or the flow being stopped. Nothing else does (NEU-2565): the
    monitor asks whether the week's sets were written, and a batch left unwatched says
    so by its silence, since only the collect that finishes it pings up.
    """
    state, output = run_command_capturing(
        argv_for(OUTSTANDING_MODULE),
        job=OUTSTANDING_JOB,
        timeout_seconds=OUTSTANDING_TIMEOUT_SECONDS,
        deadman_env=ROW.deadman_env,
        environ=environ,
    )
    if not state.is_completed():
        return state, None
    try:
        answer = parse_answer(output)
    except AnswerError as exc:
        message = f"{ROW.flow}: could not read outstanding's answer: {exc}"
        run_logger().error(message)
        return Failed(name="Bad answer", message=message), None
    run_logger().info(
        "outstanding: %s, open batches %s, undeleted batches %s, next poll %s",
        answer.outstanding,
        answer.open_batches,
        answer.undeleted_batches,
        answer.next_poll_at.isoformat() if answer.next_poll_at else None,
    )
    return state, answer


def _start_run(
    *, scheduled_time: datetime | None = None, idempotency_key: str | None = None
) -> FlowRun:
    """Create a run of this deployment and return at once, not as a subflow.

    `timeout=0` returns as soon as the run exists, so this run never waits on it;
    `as_subflow=False` keeps it out of this run's tree, so it outlives it.
    """
    run = run_deployment(
        ROW.name,
        scheduled_time=scheduled_time,
        timeout=0,
        as_subflow=False,
        idempotency_key=idempotency_key,
    )
    # Prefect types the result as a run or a coroutine; called from a sync flow it is
    # the run.
    if not isinstance(run, FlowRun):
        raise TypeError(f"run_deployment returned {type(run).__name__}, not a run")
    return run


def _schedule_next(answer: Answer) -> None:
    """Schedule this deployment's next run at the app's `next_poll_at`.

    A run that cannot be scheduled is logged and does not change this run's state:
    the daily look is behind it, as it is behind the weekly flow's start.
    """
    logger = run_logger()
    next_poll_at = answer.next_poll_at
    if next_poll_at is None:
        # The app's contract says this cannot happen; the flow keeps no clock of its own.
        logger.warning("outstanding work but no next poll: left to the daily look")
        return
    try:
        run = _start_run(
            scheduled_time=next_poll_at,
            # Two runs in one slot name the same instant, so leave one successor.
            idempotency_key=f"{ROW.flow} {next_poll_at.isoformat()}",
        )
    except Exception:
        logger.exception(
            "could not schedule the next poll %s: the daily look will poll instead",
            next_poll_at.isoformat(),
        )
        return
    logger.info("next poll %s: flow run %s", next_poll_at.isoformat(), run.id)


def wait_for_batches(*, environ: Mapping[str, str] | None = None) -> State:
    """The flow's body: one poll of the batch wait."""
    environ = os.environ if environ is None else environ
    asked, answer = _ask(environ)
    if answer is None:
        return asked
    if not answer.outstanding:
        return Completed(name="Nothing outstanding", message="nothing outstanding")
    collected = run_command(
        argv_for(ROW.module),
        job=ROW.job,
        timeout_seconds=ROW.timeout_seconds,
        deadman_env=ROW.deadman_env,
        environ=environ,
    )
    asked, answer = _ask(environ)
    if answer is not None and answer.outstanding:
        _schedule_next(answer)
    # Collect's own state comes first. A collect that went well, followed by an ask
    # that did not, is not a run that went well.
    if not collected.is_completed():
        return collected
    if answer is None:
        return asked
    if answer.outstanding and answer.next_poll_at is None:
        # Nothing was scheduled, so "Waiting" would claim a successor that does not
        # exist: the state is collect's.
        return collected
    if answer.outstanding:
        return Completed(name="Waiting", message="a batch is still outstanding")
    return Completed(name="Collected", message="nothing left outstanding")


@flow(name="tvbf-batch-wait", retries=0)
def tvbf_batch_wait() -> State:
    """Collect while a batch is outstanding, and schedule the next look."""
    return wait_for_batches()


def start_batch_wait() -> None:
    """Start a batch-wait run now: the weekly flow calls it once its command has ended.

    A failure is logged and never raised: the weekly run's state is its command's,
    and the daily look is behind this start.
    """
    try:
        run = _start_run()
    except Exception:
        run_logger().exception("could not start %s: the daily look will poll instead", ROW.name)
        return
    run_logger().info("started %s: flow run %s", ROW.name, run.id)
