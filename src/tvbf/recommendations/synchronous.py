"""The synchronous side: the chat client, the call, its one retry, and the bounded pool.

Two callers (NEU-2563, `docs/specs/NEU-2563-run-the-synchronous-side-through-the-bounded-pool.md`
§7): the weekly pass (`jobs/weekly_recommendations.py`), which also serves `--user`
and the admin trigger, and collect's **rescue** (`recommendations/cohort.py`), the
one real-time call a request gets when its batch did not settle it. Moved here
from the job module with no change of behaviour, so the pass's own tests pin this
too; `cohort.py` must not import the job module's private names (NEU-2562's B15).

What the pool owns, so both callers get it the same way:

- the semaphore, and starting turns in the work list's order;
- the `aborted` and `ending` flags, checked by a turn that waited for a slot;
- the consecutive-failure count, in completion order;
- re-raising `UnsupportedPromptError`, and raising a **new** `LLMModelNotFound`
  `from None`;
- unwrapping the task group's exception group to the first error;
- the "user … failed" log line and `record_handled_exception`.

What differs between the two callers is passed in: what one item's turn does,
whether a finished turn means the model answered, and how a failure is recorded.

**The bound is capped at `MAX_CONCURRENCY`, and a larger setting refuses to
start.** Each turn holds one pooled connection through its call, the lock holds
one more, and the database limiter takes at most one at a time on top (its
acquisitions are serialised in-process). The engine's pool is SQLAlchemy's
default 5 with 10 overflow, so 10 turns is 12 connections of 15; past it a turn
would wait for a connection while holding a model call's worth of time. Raising
the cap means raising the pool first. The rescue runs under collect's lock with
the same budget, so the one cap covers both.
"""

import asyncio
import logging
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from tvbf.config import Settings
from tvbf.llm.anthropic import AnthropicClient
from tvbf.llm.client import OpenAICompatClient
from tvbf.llm.registry import ANTHROPIC, DEEPINFRA, PROVIDERS
from tvbf.llm.types import (
    ChatClient,
    LLMError,
    LLMModelNotFound,
    LLMResponseInvalid,
    Prompt,
    UnsupportedPromptError,
)
from tvbf.recommendations import answer
from tvbf.recommendations.payload import TastePayload
from tvbf.recommendations.prompt import OUTPUT_SCHEMA, build_prompt
from tvbf.telemetry import record_handled_exception

log = logging.getLogger(__name__)

CONSECUTIVE_FAILURE_LIMIT = 3
"""How many turns may finish `failed` in a row before the pool gives up on the rest.

"In a row" is completion order, not start order, since NEU-2546 overlapped the
turns: it is what the pool has *heard* that says the provider is down, and
three answers in a row saying so is the signal whichever user they were for.
Only a turn the model answered — `succeeded` or `no_matches` — breaks the run. A
user skipped as unchanged or below the floor never reached the provider, so it
says nothing about whether the provider is up; with turns overlapping, those
fast turns would otherwise finish between two failures and reset the count.

Hardcoded rather than a setting, and that is the decision: a setting implies a
tuning need that has not materialized, and every setting is a thing to get
wrong. Same shape as `INGEST_CONSECUTIVE_FAILURE_THRESHOLD`, one level smaller
because the unit here is a user rather than a show.
"""

MAX_CONCURRENCY = 10
"""The most users' turns `RECOMMENDATION_CONCURRENCY` may run at once.

Set by the connection pool, not by the provider: 10 turns, the lock and the
limiter are 12 of the engine's 15 (see the module docstring). A setting above it
refuses to start rather than being clamped, because a clamp would run a pass at a
bound nobody configured and say so only in a log line.
"""


def concurrency_refusal(settings: Settings) -> str | None:
    """Why `RECOMMENDATION_CONCURRENCY` cannot be run, or `None` when it can."""
    bound = settings.recommendation_concurrency
    if 1 <= bound <= MAX_CONCURRENCY:
        return None
    return (
        f"RECOMMENDATION_CONCURRENCY is {bound}; it must be between 1 and the cap "
        f"of {MAX_CONCURRENCY}"
    )


CLAUDE_EFFORT = "medium"
"""The effort every Claude request carries (NEU-3017 N8): NEU-3016's measurement.

A constant, not a setting: changing it is a new benchmark, not an edit.
"""


def provider_refusal(settings: Settings) -> str | None:
    """Why the recommendations jobs cannot call a provider, or `None` when they can.

    Beside `concurrency_refusal`, and called where `DEEPINFRA_API_KEY` alone used
    to be checked: the weekly pass, submit, collect and the admin trigger's 503
    (NEU-3017 §3). Each keeps its exit code, ping and status. With the provider
    unset the message is the one those four have always given.
    """
    provider = settings.recommendation_provider
    if provider not in PROVIDERS:
        return f"RECOMMENDATION_PROVIDER is {provider!r}; it must be one of {', '.join(PROVIDERS)}"
    key = settings.anthropic_api_key if provider == ANTHROPIC else settings.deepinfra_api_key
    if not settings.recommendation_model or not key:
        return f"RECOMMENDATION_MODEL and {provider.upper()}_API_KEY must both be set"
    if settings.anthropic_batch_sweep and not settings.anthropic_api_key:
        return "ANTHROPIC_BATCH_SWEEP is on and ANTHROPIC_API_KEY is not set"
    return None


def client(settings: Settings, model: str) -> ChatClient:
    """The chat client the synchronous side calls, for `RECOMMENDATION_PROVIDER`.

    Constructed once for a whole pass or rescue rather than per user, and shared
    by every turn in flight: one connection pool and one limiter across the run
    is what keeps overlapping turns on one budget. The provider is checked by
    `provider_refusal` before this is reached.
    """
    if settings.recommendation_provider == ANTHROPIC:
        return AnthropicClient(
            api_key=settings.anthropic_api_key,
            model=model,
            output_schema=OUTPUT_SCHEMA,
            effort=CLAUDE_EFFORT,
            rate_calls=settings.anthropic_rate_limit_requests,
            rate_window=settings.anthropic_rate_limit_window_seconds,
        )
    return OpenAICompatClient(
        provider=DEEPINFRA,
        api_key=settings.deepinfra_api_key,
        model=model,
        rate_calls=settings.deepinfra_rate_limit_requests,
        rate_window=settings.deepinfra_rate_limit_window_seconds,
    )


async def attempt(
    chat: ChatClient,
    db: AsyncSession,
    prompt: Prompt,
    payload: TastePayload,
) -> answer.Attempt:
    """One call, read through `answer.read_response`: §7's parser, then resolution.

    The rescue's whole call (NEU-2563 S2): a batch request was the first, so this
    is the second and last, and its answer is not judged for believability.
    """
    response = await chat.complete_json(prompt)
    return await answer.read_response(
        db,
        response,
        excluded_show_ids=payload.excluded_show_ids,
        anchor_candidates=payload.anchor_candidates,
    )


async def ask(chat: ChatClient, db: AsyncSession, payload: TastePayload) -> answer.Attempt:
    """One user's call **and the reading of its answer**, retried at most once.

    Only the pass calls this. The rescue's batch request already spent the first
    call, so it uses `attempt` alone.

    Two failures share the one retry, because they are the same complaint —
    "a response arrived and could not be believed" — reached at different depths:

    `LLMResponseInvalid`, a body that did not decode, decoded to something that
    is not an object, or decoded to an object that is not the §7 output contract.
    Malformed model JSON is frequently a one-off and a second call costs a
    fraction of a cent.

    **Most of the titles resolving to nothing**, which is that same verdict one
    layer later still — and the reason resolution happens inside an attempt
    rather than after it. `parse_suggestions` already reaches the client's
    verdict for a body missing `recommendations`, and NEU-1109 put the parse
    inside the retried block so the identical failure was not retried-or-not
    depending on which layer noticed it. A response whose titles carry prose is
    the third such layer, and the argument is unchanged.

    **Two calls is the ceiling, whichever verdict spent the second one.** The
    retried attempt is not judged again — a third call would be this job walking
    its own backoff curve on a provider that has already answered twice.

    The two differ in **what a bad second answer costs**, and deliberately:

    - A second unbelievable *body* raises, and the user is recorded `failed`.
      That is NEU-1109's contract and there is nothing to keep.
    - A second answer that resolves no better is **discarded, and the first is
      kept**. Here there *is* something to keep: 5 rows beat a `failed` set, and
      a provider failure on the second call must not cost a user the answer the
      first one already produced. So the better of the two is stored and this
      path can only improve on the status quo.

    `LLMRequestFailed` is deliberately **not** retried on the first attempt: the
    client has already walked its backoff curve, so a failure that reaches here
    has survived it and asking again immediately buys the same failure while
    spending this user's turn on it (`llm/types`).
    """
    prompt = build_prompt(payload.json)
    try:
        first = await attempt(chat, db, prompt, payload)
    except LLMResponseInvalid as exc:
        log.warning("the model's answer could not be believed (%s); asking once more", exc)
        record_handled_exception(exc)
        return await attempt(chat, db, prompt, payload)

    if first.believable:
        return first

    log.warning("%s; asking once more", first.complaint)
    try:
        second = await attempt(chat, db, prompt, payload)
    except LLMError as exc:
        # Every `LLMError`, not just the invalid ones: the first answer is
        # already usable, so nothing the second call does may take it away.
        log.warning("the second answer did not arrive (%s); keeping the first", exc)
        record_handled_exception(exc)
        return first
    if len(second.rows) > len(first.rows):
        return second
    log.info(
        "the second answer resolved no better (%d rows against %d); keeping the first",
        len(second.rows),
        len(first.rows),
    )
    return first


@dataclass
class PoolResult:
    """What the pool heard: how many turns failed, and whether it gave up on the rest."""

    failed: int = 0
    aborted: bool = False


async def run_pool[T, R](
    items: Sequence[T],
    *,
    bound: int,
    user_of: Callable[[T], UUID],
    turn: Callable[[T], Awaitable[R]],
    finished: Callable[[R], bool],
    record_failure: Callable[[T], Awaitable[None]],
    result: PoolResult | None = None,
) -> PoolResult:
    """Run `turn` for every item, up to `bound` at once, isolating each failure.

    One task per item, each waiting on the semaphore, so they start in the work
    list's order. `turn` does one item's work and commits it; `finished` tallies
    a turn that returned and says whether the model answered, which is what
    resets the consecutive-failure count; `record_failure` writes what a failed
    turn leaves behind, on a fresh session, and is best-effort.

    Raises `UnsupportedPromptError`, and a new `LLMModelNotFound`; both end the
    pool, and the task group cancels every turn in flight. A caller that needs
    the counts even then passes its own `result`, which the pool fills as it goes.
    """
    result = result if result is not None else PoolResult()
    consecutive_failures = 0
    # Set by a turn that is about to end the pool by raising. The task group
    # cancels every other turn once it hears, but only after the raising turn has
    # left the semaphore and woken a waiter — which would start a turn the pool
    # has already decided not to run.
    ending = False
    gate = asyncio.Semaphore(bound)

    async def one(item: T) -> None:
        """One item's turn, isolated: anything but the two ending errors is its user's."""
        nonlocal consecutive_failures, ending
        async with gate:
            if result.aborted or ending:
                # The pool gave up, or is ending, while this turn waited for a
                # slot. Turns already past this line finish; this one never
                # starts.
                return
            try:
                outcome = await turn(item)
            except UnsupportedPromptError:
                # Not a call outcome and not this user's fault: the instruction
                # itself is unusable, so every remaining user would fail the same
                # way. Raising beats writing `CONSECUTIVE_FAILURE_LIMIT` rows
                # blaming users for a programming error.
                ending = True
                raise
            except LLMModelNotFound as exc:
                # The same argument one layer out (NEU-2542): the provider has
                # withdrawn the model, so the next user gets the same 404. Left
                # to the handler below, this wrote three `failed` rows a run and
                # a deadman message that only counted them. Raised, the task
                # group cancels every other turn, and the caller reports it once,
                # by name.
                #
                # **A new exception, not the one that arrived.** The error
                # tracker records the local variables of every frame in the
                # traceback. The original's traceback runs through this user's
                # turn, so it carries their payload and the request body built
                # from it: a watch history, copied into the tracker. This one
                # starts here, and `from None` keeps the tracker from walking
                # back to the original.
                ending = True
                raise LLMModelNotFound(str(exc)) from None
            except Exception as exc:
                # Deliberately every exception, not only `LLMError`. Per-user
                # isolation is about the *user*, not about which layer failed:
                # a `SQLAlchemyError` while resolving one account must not cost
                # the other four their week (§10.1). `CancelledError` is not an
                # `Exception`, so a turn the task group cancels writes nothing.
                log.exception("user %s failed: %s", user_of(item), exc)
                record_handled_exception(exc)
                # Counted before the failure is written, not after: the write
                # awaits, and a turn waiting for a slot must see the pool has
                # given up before it starts rather than after.
                result.failed += 1
                consecutive_failures += 1
                if consecutive_failures >= CONSECUTIVE_FAILURE_LIMIT and not result.aborted:
                    log.error(
                        "%d users failed in a row; abandoning the rest",
                        consecutive_failures,
                    )
                    result.aborted = True
                try:
                    await record_failure(item)
                except Exception as record_exc:
                    log.exception("could not record the failure of user %s", user_of(item))
                    record_handled_exception(record_exc)
                return
            if finished(outcome):
                # The model answered, so the provider is up: see
                # `CONSECUTIVE_FAILURE_LIMIT` for why a skip does not count.
                consecutive_failures = 0

    try:
        async with asyncio.TaskGroup() as group:
            for item in items:
                group.create_task(one(item))
    except BaseExceptionGroup as raised:
        # Only the two ending errors leave a turn, and the group has already
        # cancelled every other turn by the time it gets here. Two turns in
        # flight can both hear the 404 before that, so the group may hold one
        # each; they say the same thing and the first is enough. Unwrapped so
        # callers see the error itself, as they did before the turns overlapped.
        raise raised.exceptions[0] from None
    return result
