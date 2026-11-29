"""The weekly recommendations pass, and its `--dry-run` path.

    python -m tvbf.jobs.weekly_recommendations [--user <uuid>]
    python -m tvbf.jobs.weekly_recommendations --dry-run --user <uuid>

The bare invocation is the pass (NEU-1109). The Prefect worker runs it as
`tvbf-weekly-recommendations/scheduled` (NEU-2561), Mondays at 12:15 UTC; that row
of `orchestration/flows/deployments.py` is where its schedule is written, and the
spec and older comments that say Sundays are wrong. The row's *Runs after* names
the catalog delta, so a run waits while a delta Prefect started is still in
flight, for at most 45 minutes. `--dry-run` (NEU-1105) compiles one user's payload,
writes it to stdout, and exits **without calling a provider**.

Follows NEU-1008 like every other scheduled job here: **the process is the run
and the exit code is the result**, `configure_logging()` in `main()`, and its own
`HEALTHCHECK_RECOMMENDATIONS_URL` deadman for the case the scheduler cannot see,
which is the job never firing at all (NEU-1111). Its own, never a check shared with
the nightly jobs: any one feeding a shared check keeps it alive while another
quietly stops. **The pings ride `run()` rather than
`jobs/scheduled.run_scheduled_delta`**, because that helper's shape is built
around a run row this job deliberately does not have — what is shared is
`ping_up` / `ping_down` themselves (and `report_down` for a crash, which is
also one error-tracker event, NEU-1622) and, more importantly, the rules the helper
encodes: `status=up` on success, `status=down` on every exit-1 path once
settings have loaded, and *nothing at all* when the guard finds another pass
already running. Once settings have loaded, because a crash before that has no
URL to ping with; the monitor simply hears nothing and its interval does the
work (NEU-1581).

## There is no run table, and the guard is an advisory lock

`user_recommendation_set` already *is* a per-user run record carrying status,
timing, tokens and the raw response (project spec §10), so a second home for run
rows would mean a second stale-run cleanup, a second liveness guard and a second
status route for a job that finishes in seconds. Dropping the run table drops
`_reject_if_in_flight` with it, and that guard was doing real work: a manual
trigger during the cron would have both processes read the same stale hash, both
find the user dirty, and both spend a call.

`pg_try_advisory_lock` replaces it — one statement, no table, no staleness
heuristic, and it **releases when the connection dies**, which is exactly the
failure mode `INGEST_STALE_RUN_MINUTES` exists to paper over for the long-running
ingests. A second process finding it held logs and exits **0**: a concurrent pass
is not an error, and failing would have the scheduler report a benign condition —
the same call `jobs/scheduled.run_scheduled_delta` makes for its in-flight guard.

## What each per-user outcome means

- **skipped** — the payload hashes identically to the one behind the user's
  current set, so nothing about their taste changed and the model would answer
  the same thing (§9.1). Costs a query, not a call.
- **`insufficient_history`** — below the weighted generation floor. A row with
  the hash and no recommendations. Note that such a user gets a **fresh row every
  week**, not one: NEU-1108 settled the gate on the newest *succeeded* set, so
  the hash it compares against is not this row's. That is deliberate there — a
  gate reading the newest set of any status would skip an unchanged user forever
  after one provider outage — and the cost of it here is ~52 rows a user a year
  and no calls at all, which is the half §5.4 actually cares about.
- **`failed`** — the call did not produce a usable answer. Isolated: logged,
  recorded, and the pass moves to the next user.
- **`no_matches`** — the model answered and *no row survived*. Deliberately not
  `succeeded`: reads take the newest succeeded set, so this leaves last week's
  recommendations standing rather than silently emptying the section, and makes
  a systematic break visible instead of looking like a quiet week. **The status
  does not say which break**, because three different losses reach it — nothing
  resolved, everything was already the user's, everything collapsed onto one
  show — so the log spells the breakdown out. Both of the first two have now
  happened in production a day apart.
- **`succeeded`** — at least one title resolved. Resolution failures are not run
  failures (§10.1); 25 titles returning 19 rows is a success with 19 rows, on
  exactly the terms NEU-1043 treats unmatched shows as expected output.

## Exit codes: 1 = abandoned, or more than a fifth of the calls failed

**1 when the pass was abandoned, or when more than a fifth of the users it
called for failed** (`TOLERATED_FAILURE_FRACTION`, NEU-2546). "Called for" is
every user who was neither skipped as unchanged nor below the floor, because
those two cost no call and a week where nothing changed must not dilute one
where everything broke. The rule used to be 1 on *any* failure, written for 3-5
accounts where one failure was 20-33% of the user base; at 100 users a call that
fails one time in a hundred would fail the pass in about 63% of weeks
(`1 - 0.99^100`), and an alert that fires most weeks is one nobody reads. A
failed user is not lost by tolerating it: their `failed` set is not a succeeded
one, so the hash gate does not skip them and next week tries again.
`insufficient_history` and `no_matches` are not failures — they are the pass
working.

`CONSECUTIVE_FAILURE_LIMIT` abandons the rest of the pass, on the ingest's
consecutive-failure precedent: a provider that has failed three users running is
not going to serve the fourth, and the calls are what cost money. "Running" is
**completion order**, since turns overlap — three turns finishing `failed` with
no other outcome between them stop any new turn from starting, and the turns
already in flight finish, so an abandoned pass writes at most
`CONSECUTIVE_FAILURE_LIMIT + RECOMMENDATION_CONCURRENCY - 1` failed sets.

**One provider answer ends the pass at once, and is nobody's failure**
(NEU-2542): `LLMModelNotFound`, the provider saying it no longer serves
`RECOMMENDATION_MODEL`. No `failed` set is written, because the cause is the
deployment's. No new turn starts and the turns in flight are cancelled, because
each would get the same 404. It leaves `run_pass` as an exception, a new one
that carries no frame of the user's turn, so `run()` reports it like
any crash outside a user's turn: one error-tracker event and one `status=down`
whose message names it.

## Several users at once, within a bound

`RECOMMENDATION_CONCURRENCY` users' turns run at once (default 5), under an
`asyncio.Semaphore`, still started oldest account first (NEU-2546). This was
sequential until a full-size call took ~23 s: at that rate 100 regenerating
users were ~38 minutes and 200 were ~76, one process exposed to every deploy for
over an hour. The fix this docstring had written down for that day — a bounded
semaphore around the call, never a second process, which the advisory lock
refuses by design — is what this is.

**Isolation is unchanged.** Each turn still has its own session, its own commit
and, when it fails, its own `failed` set on a fresh session, so concurrency
changes when a turn runs and nothing about what it can cost the others.

**The bound is capped at `MAX_CONCURRENCY`, and a larger setting refuses to
start.** Each turn holds one pooled connection through its call, the lock holds
one more, and the database limiter takes at most one at a time on top (its
acquisitions are serialised in-process). The engine's pool is SQLAlchemy's
default 5 with 10 overflow, so 10 turns is 12 connections of 15; past it a turn
would wait for a connection while holding a model call's worth of time. Raising
the cap means raising the pool first.

The shared DeepInfra budget (NEU-1099) still paces every request: at
`DEEPINFRA_RATE_LIMIT_REQUESTS` = 5/s against calls that take tens of seconds,
it binds nothing at this bound, and it is what keeps a larger one from becoming
a burst.
"""

import argparse
import asyncio
import json
import logging
import sys
import time
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from fractions import Fraction
from uuid import UUID

import sentry_sdk
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from tvbf.app.models import (
    SET_STATUS_INSUFFICIENT_HISTORY,
    SET_STATUS_NO_MATCHES,
    SET_STATUS_SUCCEEDED,
)
from tvbf.app.repos import user_repo
from tvbf.config import Settings, get_settings
from tvbf.db import SessionLocal, engine
from tvbf.jobs.scheduled import (
    elapsed_ms,
    failure_message,
    job_span,
    ping_down,
    ping_up,
    refuse_on_revision_mismatch,
    report_down,
)
from tvbf.llm.client import OpenAICompatClient
from tvbf.llm.registry import DEEPINFRA
from tvbf.llm.types import (
    LLMError,
    LLMModelNotFound,
    LLMResponseInvalid,
    Prompt,
    UnsupportedPromptError,
)
from tvbf.logging_config import configure_logging
from tvbf.recommendations import answer
from tvbf.recommendations.payload import (
    GENERATION_FLOOR,
    INTERESTED_CAP,
    LIKED_WEIGHT,
    PROMPT_VERSION,
    TastePayload,
    build_payload,
)
from tvbf.recommendations.prompt import RECOMMENDATION_COUNT, build_prompt
from tvbf.telemetry import init_sentry, record_handled_exception

log = logging.getLogger(__name__)

BYTES_PER_TOKEN = 2.64
"""Measured bytes per input token for this payload against DeepSeek (NEU-1100).

17,825 bytes of payload answered as 6,748 input tokens *including* the
instruction. See `--dry-run`'s notes below for why an estimate at all and why
this one is deliberately the high side.
"""

ADVISORY_LOCK_KEY = 0x7476_6266_7265_6301
"""The fixed `int64` this pass takes `pg_try_advisory_lock` on.

Arbitrary but **constant forever**: the bytes spell `tvbfrec` with a version
byte, which is only a mnemonic — what matters is that every process running this
job asks for the same number, so a value derived from anything (a hash of a
name, a config value) is a way for two deployments to disagree silently. Postgres
advisory locks share one keyspace per database, so a second job wanting one picks
a different constant here rather than reusing this one.
"""

CONSECUTIVE_FAILURE_LIMIT = 3
"""How many turns may finish `failed` in a row before the pass gives up on the rest.

"In a row" is completion order, not start order, since NEU-2546 overlapped the
turns: it is what the pass has *heard* that says the provider is down, and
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

TOLERATED_FAILURE_FRACTION = Fraction(1, 5)
"""Up to this share of the users a pass called for may fail and it still exits 0.

A fraction rather than a float so "exactly a fifth" is exactly a fifth: 3 of 15
is tolerated and 4 of 15 is not, with no rounding deciding the edge.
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


def estimate_tokens(canonical_json: str) -> int:
    """About how many input tokens the payload will cost. Never exact."""
    return round(len(canonical_json.encode("utf-8")) / BYTES_PER_TOKEN)


@dataclass(frozen=True, slots=True)
class UserOutcome:
    """How one user's turn ended, as `run_pass` needs to hear it.

    `status` is the `user_recommendation_set` status that was written, or `None`
    when the regeneration gate skipped the user and no row was written at all.
    A failure is not represented here — it arrives as an exception, because a
    turn that raised has no outcome to report and `run_pass` is what decides
    whether the pass survives it.
    """

    status: str | None
    unresolved: int = 0


@dataclass
class PassResult:
    """What one run of the pass did, per outcome. Its `ok` is the exit code.

    Counted rather than derived from the database afterwards: a set written by
    *this* run and a set that happened to be newest are different claims, and
    only the first says whether the process succeeded.
    """

    skipped: int = 0
    insufficient: int = 0
    succeeded: int = 0
    no_matches: int = 0
    failed: int = 0
    unresolved: int = 0
    aborted: bool = False

    @property
    def called(self) -> int:
        """The users this pass called the model for, or tried to.

        Every turn that ended in neither of the two outcomes that cost no call:
        skipped as unchanged, or below the floor. A failed turn counts whether or
        not its request was sent — one that failed compiling its payload was
        still a user the pass meant to call for.
        """
        return self.succeeded + self.no_matches + self.failed

    @property
    def ok(self) -> bool:
        """Whether the process should exit 0.

        False when the pass was abandoned, or when more than
        `TOLERATED_FAILURE_FRACTION` of the users it called for failed.
        `insufficient_history` and `no_matches` are not failures — they are the
        pass working.
        """
        return not self.aborted and self.failed <= TOLERATED_FAILURE_FRACTION * self.called

    def record(self, outcome: UserOutcome) -> None:
        """Tally one completed turn.

        Deliberately exhaustive rather than falling through to a default: a
        status this does not recognise — `failed` most of all, which reaches
        `run_pass` as an exception and never as an outcome — would otherwise be
        counted as something it is not, and the counts are what the summary line
        and the exit code are read off.
        """
        self.unresolved += outcome.unresolved
        if outcome.status is None:
            self.skipped += 1
        elif outcome.status == SET_STATUS_SUCCEEDED:
            self.succeeded += 1
        elif outcome.status == SET_STATUS_NO_MATCHES:
            self.no_matches += 1
        elif outcome.status == SET_STATUS_INSUFFICIENT_HISTORY:
            self.insufficient += 1
        else:
            raise ValueError(f"a user's turn cannot end as {outcome.status!r}")


@asynccontextmanager
async def advisory_lock() -> AsyncIterator[bool]:
    """Hold `ADVISORY_LOCK_KEY` for the block, or report that somebody else does.

    On its own connection, checked out for the whole pass. A session-level
    advisory lock belongs to a *connection*, so taking it on a pooled session
    that later commits would hand the lock's lifetime to the pool rather than to
    this job. The explicit unlock is belt-and-braces — closing the connection
    releases it, which is the property that makes this guard need no staleness
    heuristic in the first place.
    """
    async with engine.connect() as conn:
        held = bool(
            (await conn.execute(select(func.pg_try_advisory_lock(ADVISORY_LOCK_KEY)))).scalar_one()
        )
        try:
            yield held
        finally:
            if held:
                await conn.execute(select(func.pg_advisory_unlock(ADVISORY_LOCK_KEY)))


def _client(settings: Settings, model: str) -> OpenAICompatClient:
    """The provider client this pass calls, on the shared DeepInfra budget.

    Constructed once for the whole pass rather than per user, and shared by
    every turn in flight: one `httpx` connection pool and one limiter across the
    run is what keeps overlapping turns on one budget.
    """
    return OpenAICompatClient(
        provider=DEEPINFRA,
        api_key=settings.deepinfra_api_key,
        model=model,
        rate_calls=settings.deepinfra_rate_limit_requests,
        rate_window=settings.deepinfra_rate_limit_window_seconds,
    )


async def _ask(
    client: OpenAICompatClient, db: AsyncSession, payload: TastePayload
) -> answer.Attempt:
    """One user's call **and the reading of its answer**, retried at most once.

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
        first = await _attempt(client, db, prompt, payload)
    except LLMResponseInvalid as exc:
        log.warning("the model's answer could not be believed (%s); asking once more", exc)
        record_handled_exception(exc)
        return await _attempt(client, db, prompt, payload)

    if first.believable:
        return first

    log.warning("%s; asking once more", first.complaint)
    try:
        second = await _attempt(client, db, prompt, payload)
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


async def _attempt(
    client: OpenAICompatClient,
    db: AsyncSession,
    prompt: Prompt,
    payload: TastePayload,
) -> answer.Attempt:
    """One call, read through `answer.read_response`: §7's parser, then resolution."""
    response = await client.complete_json(prompt)
    return await answer.read_response(db, response, excluded_show_ids=payload.excluded_show_ids)


async def _generate_for_user(
    db: AsyncSession,
    *,
    client: OpenAICompatClient,
    user_id: UUID,
    model: str,
) -> UserOutcome:
    """One user's whole turn, from compiling their payload to writing their set.

    The gate and the write are `recommendations/answer.py`'s, shared with the
    batch's submit and collect (NEU-2562); what is this pass's own is the call
    and its one retry, `_ask`.

    Raises whatever the call or the database raised; `run_pass` is what isolates
    a failure to this user. Nothing here commits — the caller does, so that a set
    and its rows land together or not at all.
    """
    payload, verdict = await answer.gate(db, user_id=user_id, model=model)
    if verdict == answer.UNCHANGED:
        return UserOutcome(status=None)
    if verdict is not None:
        return UserOutcome(status=verdict)

    log.info(
        "asking for %d recommendations for user %s (~%d input tokens)",
        RECOMMENDATION_COUNT,
        user_id,
        estimate_tokens(payload.json),
    )
    attempt = await _ask(client, db, payload)
    written = await answer.write_answer(
        db,
        user_id=user_id,
        attempt=attempt,
        payload_hash=payload.hash,
        compiled_payload=json.loads(payload.json),
        prompt_version=PROMPT_VERSION,
        model=model,
    )
    return UserOutcome(status=written.status, unresolved=len(attempt.unresolved))


async def run_pass(settings: Settings, *, user_id: UUID | None = None) -> PassResult:
    """The weekly pass over every user, or over one.

    `user_id` narrows the work list to a single account — a debugging affordance,
    and what `POST /admin/recommendations` (NEU-1110) passes through; the
    schedule always calls it with nothing.

    Up to `RECOMMENDATION_CONCURRENCY` turns run at once (NEU-2546). One task per
    user, each waiting on the semaphore, so they start in the work list's order,
    oldest account first, as the sequential loop did.

    The advisory lock is **not** taken here. `run_pass_if_free` wraps this and is
    what both triggers call, so a caller that already holds the lock — a test
    holding it deliberately, or a future in-process caller — is not deadlocked by
    its own guard.
    """
    model = settings.recommendation_model
    if not model:
        raise ValueError("RECOMMENDATION_MODEL is not set — there is no model to call")
    refusal = concurrency_refusal(settings)
    if refusal is not None:
        raise ValueError(refusal)
    bound = settings.recommendation_concurrency

    async with SessionLocal() as db:
        user_ids = [user_id] if user_id is not None else await user_repo.list_ids(db)

    result = PassResult()
    consecutive_failures = 0
    # Set by a turn that is about to end the pass by raising. The task group
    # cancels every other turn once it hears, but only after the raising turn has
    # left the semaphore and woken a waiter — which would start a turn the pass
    # has already decided not to run.
    ending = False
    gate = asyncio.Semaphore(bound)
    log.info(
        "weekly recommendations pass over %d user(s), model %s, %d at a time",
        len(user_ids),
        model,
        bound,
    )

    async def turn(client: OpenAICompatClient, candidate: UUID) -> None:
        """One user's turn, isolated: anything but the two pass-ending errors is theirs."""
        nonlocal consecutive_failures, ending
        async with gate:
            if result.aborted or ending:
                # The pass gave up, or is ending, while this turn waited for a
                # slot. Turns already past this line finish; this one never
                # starts.
                return
            try:
                async with SessionLocal() as db:
                    outcome = await _generate_for_user(
                        db, client=client, user_id=candidate, model=model
                    )
                    await db.commit()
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
                # group cancels every other turn, and `run()` reports it once,
                # by name, on both channels.
                #
                # **A new exception, not the one that arrived.** `run()` hands
                # whatever leaves here to the error tracker, which records the
                # local variables of every frame in the traceback. The original's
                # traceback runs through this user's turn, so it carries their
                # payload and the request body built from it: a watch history,
                # copied into the tracker. This one starts here, and `from None`
                # keeps the tracker from walking back to the original.
                ending = True
                raise LLMModelNotFound(str(exc)) from None
            except Exception as exc:
                # Deliberately every exception, not only `LLMError`. Per-user
                # isolation is about the *user*, not about which layer failed:
                # a `SQLAlchemyError` while resolving one account must not cost
                # the other four their week (§10.1). `CancelledError` is not an
                # `Exception`, so a turn the task group cancels writes nothing.
                log.exception("user %s failed: %s", candidate, exc)
                record_handled_exception(exc)
                # Counted before the `failed` set is written, not after: the
                # write awaits, and a turn waiting for a slot must see the pass
                # has given up before it starts rather than after.
                result.failed += 1
                consecutive_failures += 1
                if consecutive_failures >= CONSECUTIVE_FAILURE_LIMIT and not result.aborted:
                    log.error(
                        "%d users failed in a row; abandoning the rest of the pass",
                        consecutive_failures,
                    )
                    result.aborted = True
                try:
                    await answer.record_failure(candidate, model)
                except Exception as record_exc:
                    log.exception("could not record the failed set for user %s", candidate)
                    record_handled_exception(record_exc)
                return
            result.record(outcome)
            if outcome.status in (SET_STATUS_SUCCEEDED, SET_STATUS_NO_MATCHES):
                # The model answered, so the provider is up: see
                # `CONSECUTIVE_FAILURE_LIMIT` for why a skip does not count.
                consecutive_failures = 0

    async with _client(settings, model) as client:
        try:
            async with asyncio.TaskGroup() as group:
                for candidate in user_ids:
                    group.create_task(turn(client, candidate))
        except BaseExceptionGroup as raised:
            # Only the two pass-ending errors leave a turn, and the group has
            # already cancelled every other turn by the time it gets here. Two
            # turns in flight can both hear the 404 before that, so the group may
            # hold one each; they say the same thing and the first is enough.
            # Unwrapped so callers see the error itself, as they did before the
            # turns overlapped — `run()`'s message and the tests name it.
            raise raised.exceptions[0] from None

    log.info(
        "pass finished: %d generated, %d skipped as unchanged, %d below the floor, "
        "%d resolved nothing, %d failed of %d called for; %d titles resolved to "
        "nothing in total%s",
        result.succeeded,
        result.skipped,
        result.insufficient,
        result.no_matches,
        result.failed,
        result.called,
        result.unresolved,
        " (aborted)" if result.aborted else "",
    )
    return result


async def run_pass_if_free(settings: Settings, *, user_id: UUID | None = None) -> PassResult | None:
    """Run the pass under `ADVISORY_LOCK_KEY`, or report that somebody else holds it.

    `None` means another pass is already running and this caller did nothing —
    which is not an error at either call site. The schedule exits 0 on it, and
    `POST /admin/recommendations` (NEU-1110) has already answered 202 by the time
    this runs, so the log line is all there is to say.

    Both triggers go through this rather than through `run_pass` directly, and
    that is the whole point of the guard: a manual trigger fired minutes before
    the cron would otherwise have both processes read the same stale payload
    hash, both find the user dirty, and both spend a call.
    """
    async with advisory_lock() as held:
        if not held:
            # Somebody triggered the pass by hand minutes before the schedule
            # fired, or the last one has not finished. Benign: failing here would
            # have the scheduler report a condition the guard exists to produce —
            # the same call `jobs/scheduled` makes for its own in-flight guard.
            log.info("another weekly recommendations pass holds the lock; nothing to do")
            return None
        return await run_pass(settings, user_id=user_id)


def _report(user_id: UUID, model: str, payload: TastePayload) -> None:
    """What the payload holds, on stderr, for a person reading a terminal."""
    document = json.loads(payload.json)
    weighted = LIKED_WEIGHT * payload.liked_count + payload.interested_count

    log.info("user %s, model %s, prompt version %s", user_id, model, PROMPT_VERSION)
    log.info("payload hash %s", payload.hash)
    log.info(
        "%d bytes, ~%d tokens",
        len(payload.json.encode("utf-8")),
        estimate_tokens(payload.json),
    )
    log.info(
        # `not_liked` is read off the document rather than through an accessor
        # because nothing but this report wants it: it is exclusion signal and
        # contributes nothing to the floor (spec §5.4).
        #
        # INTERESTED reports what the cap dropped, because the rows cannot say:
        # exactly 50 reads the same whether the user bookmarked 50 shows or 300,
        # and the cap is one of the rules this run exists to check.
        # The two exclusion numbers are both here on purpose: the total is what
        # §8's filter enforces, and the `exclude` group is the part the model can
        # actually see. They were the same number only after PROMPT_VERSION 3 gave
        # the payload that group — before it, the difference was the model being
        # asked to avoid rows it was never shown.
        "%d liked, %d not liked, %d interested (of %d before the %d-row cap); "
        "%d shows excluded from recommendations, %d of them named in `exclude`",
        payload.liked_count,
        len(document["not_liked"]),
        payload.interested_count,
        payload.interested_before_cap,
        INTERESTED_CAP,
        len(payload.excluded_show_ids),
        payload.excluded_row_count,
    )
    verdict = "meets" if payload.meets_floor else "below"
    log.info(
        "%s the generation floor: (%d x %d) + %d = %d, floor %d",
        verdict,
        LIKED_WEIGHT,
        payload.liked_count,
        payload.interested_count,
        weighted,
        GENERATION_FLOOR,
    )


async def run_dry_run(user_id: UUID) -> int:
    """Compile one user's payload, print it, and exit without calling anything.

    NEU-1105. **This is how the classification rules get verified** (project spec
    §10.2): every rule the payload rests on — the tier boundaries, the rating
    override, the 180-day clause, the 50-cap, the weighted floor — was chosen
    from aggregate counts, and running this against the real 522-show account is
    what turns them from plausible into checked.

    **CLI-only, deliberately no admin endpoint.** The payload is a user's
    complete watch history; exposing it over HTTP, even behind the admin token,
    creates a data-egress surface for something whose only consumer is a
    terminal.

    ## stdout carries the payload and nothing else

    The reconciliation harness's rule (`jobs/reconcile.py`) applies for the same
    reason: the artifact has to survive `ssh 'docker exec -i ...'` into a file,
    so the counts go to stderr through the logger and stdout gets the canonical
    bytes. The one byte of difference is the trailing newline, which is the
    terminal's rather than the payload's — the hash is over `payload.json`
    without it.

    ## The token count is an estimate, and it is labelled as one

    There is no offline tokenizer for DeepSeek here: `tiktoken` is not a
    dependency, and it would be OpenAI's tokenizer answering a question about
    somebody else's model. Asking the provider is exactly what this path exists
    not to do. So the count is bytes over a **measured** ratio rather than a
    tokenization, and it is reported as `~`. `BYTES_PER_TOKEN` errs high on the
    payload alone, which is the right direction for a number whose two uses are
    context headroom and cost sizing.

    **Exit codes: 0 = the payload compiled, 1 = it could not.** Below the floor
    is a 0 — the dry run answered the question, and the answer is one of the
    things worth looking at. An unknown user, or an unset `RECOMMENDATION_MODEL`,
    is a 1.
    """
    model = get_settings().recommendation_model
    if not model:
        # Deliberately not defaulted (config.py): the model id is *in* the hash,
        # so a payload compiled against a guessed id is one a real run would not
        # match. Failing here beats printing a hash nothing will ever agree with.
        log.error("RECOMMENDATION_MODEL is unset, and it is part of the payload hash")
        return 1

    async with SessionLocal() as s:
        if await user_repo.get_by_id(s, user_id) is None:
            log.error("no user with id %s", user_id)
            return 1
        payload = await build_payload(s, user_id=user_id, model=model)

    # stdout carries the artifact and nothing else.
    sys.stdout.write(payload.json + "\n")
    _report(user_id, model, payload)
    return 0


async def run(args: argparse.Namespace) -> int:
    """The whole job, minus argument parsing. Returns the process exit code.

    Split out from `main` so tests can await it on their own event loop —
    `main`'s `asyncio.run` would otherwise rebuild the loop under the shared
    engine's pooled connections.
    """
    if args.dry_run:
        return await run_dry_run(args.user)

    settings = get_settings()
    healthcheck = _healthcheck_url(settings, args)
    started = time.monotonic()

    try:
        # First, before the configuration checks and the lock: a pass on an
        # image the database has been migrated past is wrong however it is configured,
        # and "redeploy the worker" is the fix whatever else is (NEU-2548).
        # Inside the handler, because a database that cannot answer is a crash
        # outside a user's turn like any other. `--dry-run` skips it above: it
        # is a hand-run that pings nothing and writes nothing.
        if await refuse_on_revision_mismatch(healthcheck):
            return 1
    except Exception as exc:
        log.exception("weekly recommendations revision check crashed")
        record_handled_exception(exc)
        await report_down(healthcheck, failure_message(exc), exc=exc)
        return 1

    if not settings.recommendation_model or not settings.deepinfra_api_key:
        # Checked before the work list — and, since NEU-1110, before the lock —
        # rather than at the first call: a pass that compiles five payloads and
        # then discovers it cannot authenticate has spent five users' turns
        # learning it, and a lock taken to discover it is one another process
        # waited behind.
        #
        # That ordering is deliberate and it does change one case: an
        # unconfigured process that would also have found the lock held used to
        # exit 0 and now exits 1. "A concurrent pass is not an error" is about a
        # *concurrent pass*; a deployment that cannot authenticate is broken
        # whoever else is running, and 0 there hides a typo'd env var behind
        # whatever happened to be in flight.
        log.error("RECOMMENDATION_MODEL and DEEPINFRA_API_KEY must both be set")
        await ping_down(healthcheck, "RECOMMENDATION_MODEL and DEEPINFRA_API_KEY must both be set")
        return 1
    refusal = concurrency_refusal(settings)
    if refusal is not None:
        # Before the lock for the reason above. `run_pass` refuses too, which is
        # what covers the admin trigger; this is what turns it into a ping.
        log.error(refusal)
        await ping_down(healthcheck, refusal)
        return 1

    try:
        result = await run_pass_if_free(settings, user_id=args.user)
    except Exception as exc:
        # Per-user failures are already isolated inside the pass and leave a
        # `failed` set behind to speak for them, so reaching this means the
        # failure was *outside* one — the lock, the work list, the engine — and
        # nothing in the database records it. Same reasoning as
        # `jobs/scheduled.scheduled_main`'s handler, and the same answer.
        log.exception("weekly recommendations pass crashed")
        record_handled_exception(exc)
        await report_down(healthcheck, failure_message(exc), exc=exc)
        return 1

    if result is None:
        # Another pass holds the lock. Exit 0 — this process did nothing wrong —
        # and deliberately **no ping of any kind**, exactly as
        # `run_scheduled_delta` treats its own in-flight guard: the run that does
        # hold the lock pings nothing itself, so an up ping here would report an
        # outcome we never learn. Staying silent lets the monitor's interval
        # expire, so someone looks.
        return 0

    if not result.ok:
        # Deliberately not an error-tracker event: each failed user already sent
        # one from their turn, and the deadman reports the pass.
        await ping_down(
            healthcheck,
            f"weekly recommendations pass: {result.failed} of {result.called} failed, "
            f"aborted={result.aborted}",
        )
        return 1

    await ping_up(healthcheck, duration_ms=elapsed_ms(started))
    return 0


def _healthcheck_url(settings: Settings, args: argparse.Namespace) -> str | None:
    """The deadman, but only for the invocation the schedule actually makes.

    `--user <uuid>` narrows the pass to one account, which is a hand-run and not
    the weekly pass: letting it feed the check would silence the deadman for the
    week on the strength of one user having been covered — the exact case
    ("the task never ran at all") the check exists for.
    """
    if args.user is not None:
        return None
    return settings.healthcheck_recommendations_url


def _parse_args(argv: list[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(prog="python -m tvbf.jobs.weekly_recommendations")
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="compile one user's payload, print it, and exit without calling a provider",
    )
    parser.add_argument(
        "--user",
        type=UUID,
        help="one user to run (required by --dry-run; the pass covers everybody without it)",
    )
    args = parser.parse_args(argv)
    if args.dry_run and args.user is None:
        parser.error("--dry-run needs --user <uuid>")
    return args


def main(argv: list[str] | None = None) -> int:
    args = _parse_args(argv)
    settings = get_settings()
    configure_logging(settings.log_level)
    init_sentry(job="weekly_recommendations")
    with job_span("weekly_recommendations"):
        try:
            return asyncio.run(run(args))
        finally:
            # As `jobs/scheduled.scheduled_main`: the process exits straight after.
            sentry_sdk.flush()


if __name__ == "__main__":
    sys.exit(main())
