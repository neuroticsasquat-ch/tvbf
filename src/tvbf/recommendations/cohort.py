"""The weekly cohort as one batch: submit, collect, and the outstanding read (NEU-2562).

`docs/specs/NEU-2562-submit-and-collect-the-weekly-batch.md` is the design; the
section numbers below are its own.

- **Submit** walks every user through `answer.gate`, as the synchronous pass
  does, writes one request per user who needs a call into one file, creates the
  batch, and records the batch and its requests. It calls no chat model.
- **Collect** reads a finished batch and writes each answer through
  `answer.read_response` and `answer.write_answer`, the functions the
  synchronous pass calls. Then it deletes the provider's input, output and error
  files, and records when. Then it **rescues** (NEU-2563): one real-time call,
  through the pool the pass uses, for every request the batch did not settle.
- **`read_outstanding`** says whether collect has work, and when to look next.

**The advisory lock is the callers'**: the two job modules hold the weekly pass's
`ADVISORY_LOCK_KEY` for the whole of a submit or a collect, and never while a
batch is out (§8). So a waiting batch never blocks a deploy.

**The seam is the batch client.** Submit and collect take a factory that builds
one for a provider and a model, so tests pass a fake with the five operations and
no test reaches the provider (§9). `client_factory` builds the real one. The
rescue's chat client is `synchronous.client`, which tests reach at the wire with
`respx`.

## Two providers (NEU-3017)

`docs/specs/NEU-3017-anthropic-recommendation-clients.md` §5 and §7.

- **A batch row records its provider** (N1). Submit uses
  `RECOMMENDATION_PROVIDER`; collect and the delete retry build each batch's
  client from its own row, so a batch open across a switch is collected, and
  deleted, where it lives.
- **One protocol for both** (N2): stage, create, state, download, delete. At
  DeepInfra, `stage` uploads the input file; at Anthropic it sends nothing, and
  `delete` deletes the batch itself rather than files.
- **The sweep for unrecorded batches** (§7), on only when
  `ANTHROPIC_BATCH_SWEEP` is true: a batch at Anthropic that no row records is
  cancelled, deleted and adopted as a `failed` row.

## The rescue (NEU-2563)

`docs/specs/NEU-2563-run-the-synchronous-side-through-the-bounded-pool.md` is its
design, and the S-numbers below are its decisions.

- **Rescuable** is `unanswered` or `unbelievable` with the payload still kept
  (S7). Step 4 is driven by that state, not by which batch this run read, so any
  later collect run finishes a rescue that stopped early (S4). Nothing schedules
  that run, and `outstanding` does not count rescuable requests.
- **It compiles afresh**, with today's model and `PROMPT_VERSION` (S1). The
  stored payload is the marker, never what is sent.
- **One call a request** (S2): the batch request was the first of the two a user
  may cost. With nothing stored, the answer is not judged for believability;
  with a stored first answer, the better of the two is kept (§5.2) and a retry
  whose call fails keeps the first, uncounted (S9).
- **The files are deleted first** (S3).
- **Collect exits 1 while any request is still rescuable** (S8).

**What this module logs at INFO or above** (NEU-2545): statuses, provider error
codes, batch and file ids, counts, user ids. Never a payload, a request line, a
whole answer, or a provider's error message text. An `LLMError`'s own message is
the adapter's, and the adapter writes only statuses, codes and ids into it. The
one exception is inherited, not added: `answer.py`'s lines name the titles a
model wrote that resolved to nothing or were dropped, exactly as the synchronous
pass has always logged them, because collect runs the same path unchanged (B15).
"""

import json
import logging
import uuid
from collections import Counter
from collections.abc import Callable, Iterable, Sequence
from contextlib import AbstractAsyncContextManager
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Protocol
from uuid import UUID

import sentry_sdk
from sqlalchemy.ext.asyncio import AsyncSession

from tvbf.app.models import (
    SET_STATUS_FAILED,
    SET_STATUS_INSUFFICIENT_HISTORY,
    RecommendationBatch,
    RecommendationBatchRequest,
    UserRecommendationSet,
)
from tvbf.app.repos import recommendation_batch_repo as batches
from tvbf.app.repos import recommendation_repo, user_repo
from tvbf.config import Settings
from tvbf.db import SessionLocal
from tvbf.llm.anthropic_batch import AnthropicBatchClient
from tvbf.llm.batch import BATCH_FILE_EXPIRY_SECONDS, OpenAICompatBatchClient
from tvbf.llm.registry import ANTHROPIC, DEEPINFRA
from tvbf.llm.types import (
    BatchRequest,
    BatchState,
    BatchStillEnding,
    ChatClient,
    LLMError,
    LLMModelNotFound,
    LLMRequestFailed,
    LLMResponse,
    LLMResponseInvalid,
    StagedBatch,
)
from tvbf.recommendations import anchors, answer, exclusion, synchronous
from tvbf.recommendations.payload import PROMPT_VERSION, TastePayload, build_payload
from tvbf.recommendations.prompt import OUTPUT_SCHEMA, build_prompt
from tvbf.telemetry import record_handled_exception

log = logging.getLogger(__name__)

GIVE_UP_AFTER = timedelta(seconds=BATCH_FILE_EXPIRY_SECONDS)
"""Collect gives up on a batch this long after submit (B7): the adapter's file expiry.

From then on the provider's files may be gone, so a batch that is not terminal,
cannot be read or cannot be downloaded has nothing more to give.
"""


class BatchOperations(Protocol):
    """The five operations a batch client offers (NEU-3017 §5, N2).

    `OpenAICompatBatchClient` and `AnthropicBatchClient` both satisfy it. `stage`
    returns a handle: DeepInfra's holds the uploaded file's id, Anthropic's the
    requests themselves. `delete` takes the batch id and the file ids the row
    recorded; each provider uses the half it needs.
    """

    async def stage(self, requests: Sequence[BatchRequest]) -> StagedBatch: ...

    async def create(self, staged: StagedBatch) -> BatchState: ...

    async def state(self, batch_id: str) -> BatchState: ...

    async def download(self, state: BatchState) -> dict[str, LLMResponse | LLMError]: ...

    async def delete(self, batch_id: str | None, file_ids: Iterable[str]) -> None: ...


ClientFactory = Callable[[str, str], AbstractAsyncContextManager[BatchOperations]]
"""Builds a batch client for one provider and one model. Submit asks for the
setting's provider; collect asks for the batch row's provider and model."""


class BatchSweeper(Protocol):
    """What the sweep needs (§7): one page of the workspace's batches, and the delete."""

    async def list_batches(self) -> list[BatchState]: ...

    async def delete(self, batch_id: str | None, file_ids: Iterable[str]) -> None: ...


SweeperFactory = Callable[[], AbstractAsyncContextManager[BatchSweeper]]

SWEEP_LIMIT = 3
"""More unrecorded batches than this and the sweep touches none (§7, step 3).

A guard against a key from a workspace tvbf does not have to itself, in the
manner of the tombstone floor: a submit leaves at most one unrecorded batch a
week, so four at once says the batches are someone else's.
"""


def client_factory(settings: Settings) -> ClientFactory:
    """The real factory: a batch client for `provider`, on that provider's budget row.

    Built as `synchronous.client` builds the chat client, with the same two rate
    settings, so both clients of a provider hold one `get_rate_limiter` entry.
    A provider with no key (a batch row from before a switch, with the old key
    removed) raises `LLMRequestFailed`, which collect handles as an unreadable
    batch or a failed delete (§3).
    """

    def build(provider: str, model: str) -> AnthropicBatchClient | OpenAICompatBatchClient:
        if provider == ANTHROPIC:
            if not settings.anthropic_api_key:
                raise LLMRequestFailed("ANTHROPIC_API_KEY is not set: this batch cannot be reached")
            return AnthropicBatchClient(
                api_key=settings.anthropic_api_key,
                model=model,
                output_schema=OUTPUT_SCHEMA,
                effort=synchronous.CLAUDE_EFFORT,
                rate_calls=settings.anthropic_rate_limit_requests,
                rate_window=settings.anthropic_rate_limit_window_seconds,
            )
        if provider == DEEPINFRA:
            if not settings.deepinfra_api_key:
                raise LLMRequestFailed("DEEPINFRA_API_KEY is not set: this batch cannot be reached")
            return OpenAICompatBatchClient(
                provider=DEEPINFRA,
                api_key=settings.deepinfra_api_key,
                model=model,
                rate_calls=settings.deepinfra_rate_limit_requests,
                rate_window=settings.deepinfra_rate_limit_window_seconds,
            )
        raise LLMRequestFailed(f"no batch client for the provider {provider!r}")

    return build


def sweeper_factory(settings: Settings) -> SweeperFactory | None:
    """The real sweeper, or `None` when `ANTHROPIC_BATCH_SWEEP` is off (§7).

    On whatever the current provider is, so it still runs after a switch back.
    The model only names what a client would ask, and a sweeper asks nothing.
    """
    if not settings.anthropic_batch_sweep:
        return None

    def build() -> AnthropicBatchClient:
        return AnthropicBatchClient(
            api_key=settings.anthropic_api_key,
            model=batches.ADOPTED,
            output_schema=OUTPUT_SCHEMA,
            effort=synchronous.CLAUDE_EFFORT,
            rate_calls=settings.anthropic_rate_limit_requests,
            rate_window=settings.anthropic_rate_limit_window_seconds,
        )

    return build


def _describe(exc: BaseException) -> str:
    """An exception as it may be logged: its type, plus our own message when it is ours.

    An `LLMError`, or a plain `ValueError` (the adapter's limits on a file), carries
    only what the adapter wrote. Anything else might quote a statement's
    parameters or a body, so only its type is named: a `ValueError` subclass such
    as pydantic's `ValidationError` quotes its input.
    """
    if isinstance(exc, LLMError) or type(exc) is ValueError:
        return f"{type(exc).__name__}: {exc}"
    return type(exc).__name__


def _now() -> datetime:
    return datetime.now(UTC)


# --- Cleaning a submit that did not finish (§5.3, §5.4) ---------------------


async def _abandon(make_client: ClientFactory, batch: RecommendationBatch) -> bool:
    """Close a submit that produced no batch: §5.3's steps 1 to 3. True if a delete failed.

    What reached the provider is deleted: the input file if one was uploaded, and
    the batch if a create answered (NEU-3017 §5) before the commit that would have
    recorded it failed. If that delete fails, the row keeps both ids and no
    `files_deleted_at`, so it has something to delete, and collect retries it
    (§6.5).
    """
    deleted_at: datetime | None = None
    delete_failed = False
    if batch.input_file_id is not None or batch.provider_batch_id is not None:
        file_ids = [batch.input_file_id] if batch.input_file_id is not None else []
        try:
            async with make_client(batch.provider, batch.model) as client:
                await client.delete(batch.provider_batch_id, file_ids)
            deleted_at = _now()
        except BatchStillEnding:
            _log_still_ending(batch.id, batch.provider_batch_id)
        except Exception as exc:
            log.error(
                "batch %s: what it left at the provider (batch %s, file %s) could not be "
                "deleted (%s); collect will retry",
                batch.id,
                batch.provider_batch_id,
                batch.input_file_id,
                _describe(exc),
            )
            record_handled_exception(exc)
            delete_failed = True
    async with SessionLocal() as db:
        await batches.delete_requests(db, batch_id=batch.id)
        row = await db.get(RecommendationBatch, batch.id)
        if row is not None:
            row.status = batches.FAILED
            row.closed_at = _now()
            row.input_file_id = batch.input_file_id
            row.provider_batch_id = batch.provider_batch_id
            row.files_deleted_at = deleted_at
        await db.commit()
    return delete_failed


async def _clean_dead_submit(make_client: ClientFactory) -> tuple[bool, bool]:
    """Clean a `submitting` row left by a submit that died (B17). (cleaned, delete_failed).

    Only ever called with the lock held, and submit holds it from before it
    records a row until it exits, so a `submitting` row seen here has no live
    submit behind it.
    """
    async with SessionLocal() as db:
        dead = await batches.find_with_status(db, batches.SUBMITTING)
    if dead is None:
        return False, False
    log.warning("batch %s was left submitting by a submit that died; cleaning it", dead.id)
    return True, await _abandon(make_client, dead)


async def _delete_files(make_client: ClientFactory) -> bool:
    """Retry the delete for every row with files to delete (§6.5). True if any failed."""
    async with SessionLocal() as db:
        rows = await batches.with_files_to_delete(db)
    failed = False
    for row in rows:
        file_ids = [
            file_id
            for file_id in (row.input_file_id, row.output_file_id, row.error_file_id)
            if file_id
        ]
        try:
            # The row's provider, not the setting's (N1): a batch outlives a switch.
            async with make_client(row.provider, row.model) as client:
                await client.delete(row.provider_batch_id, file_ids)
        except BatchStillEnding:
            # Not a failure (NEU-3032): `files_deleted_at` stays null, so
            # `outstanding` keeps the batch wait polling and the next collect deletes it.
            _log_still_ending(row.id, row.provider_batch_id)
            continue
        except Exception as exc:
            log.error(
                "batch %s: what it holds at the provider could not all be deleted (%s); "
                "the next collect tries again",
                row.id,
                _describe(exc),
            )
            record_handled_exception(exc)
            failed = True
            continue
        async with SessionLocal() as db:
            fresh = await db.get(RecommendationBatch, row.id)
            if fresh is not None:
                fresh.files_deleted_at = _now()
            await db.commit()
        log.info(
            "batch %s: deleted at the provider (batch %s, %d file(s))",
            row.id,
            row.provider_batch_id,
            len(file_ids),
        )
    return failed


def _log_still_ending(batch_id: UUID, provider_batch_id: str | None) -> None:
    """A delete found the batch cancelled and not yet ended: INFO, not an error (NEU-3032)."""
    log.info(
        "batch %s: cancelled at the provider (batch %s), still ending; the next collect deletes it",
        batch_id,
        provider_batch_id,
    )


# --- The sweep for unrecorded batches (NEU-3017 §7) --------------------------


async def sweep(make_sweeper: SweeperFactory | None) -> bool:
    """Cancel, delete and adopt every batch at the provider that no row records. True if it failed.

    **The caller holds the advisory lock**, so no submit is between its create and
    its commit: a batch that is out and unrecorded here really is lost. With
    `make_sweeper` `None` (`ANTHROPIC_BATCH_SWEEP` off) this makes no call.

    More than `SWEEP_LIMIT` unrecorded touches nothing and fails the run. Each
    adopted batch is deleted once (`delete` cancels one still in progress and
    raises `BatchStillEnding`); the row it gets keeps `files_deleted_at` null until a delete
    succeeds, which makes `outstanding` true, so collect's delete retry finishes
    it. A failure here holds back no ping and stops nothing else in the run.
    """
    if make_sweeper is None:
        return False
    try:
        async with make_sweeper() as sweeper:
            listed = await sweeper.list_batches()
            async with SessionLocal() as db:
                recorded = await batches.recorded_provider_batch_ids(db)
            unrecorded = [state for state in listed if state.id not in recorded]
            if not unrecorded:
                return False
            if len(unrecorded) > SWEEP_LIMIT:
                guard = UnrecordedBatches(
                    f"{len(unrecorded)} unrecorded batches at the provider, more than the "
                    f"{SWEEP_LIMIT} the sweep acts on: none was touched. Is ANTHROPIC_API_KEY "
                    f"from a workspace only tvbf uses?"
                )
                log.error("%s", guard)
                record_handled_exception(guard)
                sentry_sdk.capture_exception(guard)
                return True
            for state in unrecorded:
                await _adopt(sweeper, state)
    except Exception as exc:
        log.error("the sweep for unrecorded batches failed (%s)", _describe(exc))
        record_handled_exception(exc)
        return True
    return False


class UnrecordedBatches(Exception):
    """The sweep found more unrecorded batches than it acts on (§7, step 3)."""


async def _adopt(sweeper: BatchSweeper, state: BatchState) -> None:
    """Delete one unrecorded batch once, then record it as a `failed` row."""
    deleted_at: datetime | None = None
    try:
        await sweeper.delete(state.id, [])
        deleted_at = _now()
    except BatchStillEnding:
        # An in-progress batch is cancelled and raises: the row below has the
        # delete still to do, and collect's retry does it. Not an error (NEU-3032).
        log.info(
            "unrecorded batch %s: cancelled, still ending; the next collect deletes it", state.id
        )
    except Exception as exc:
        log.warning("unrecorded batch %s is not deleted yet (%s)", state.id, _describe(exc))
        record_handled_exception(exc)
    async with SessionLocal() as db:
        row = await batches.adopt_unrecorded(
            db,
            provider=ANTHROPIC,
            provider_batch_id=state.id,
            provider_status=state.raw_status,
            request_count=state.total,
            deleted_at=deleted_at,
        )
        await db.commit()
    log.warning(
        "unrecorded batch %s (%s, %d request(s)) adopted as batch %s, %s",
        state.id,
        state.raw_status,
        state.total,
        row.id,
        "deleted" if deleted_at is not None else "its delete left for collect",
    )


# --- Submit (§5) --------------------------------------------------------------


@dataclass
class SubmitResult:
    """What one submit did. `ok` is its exit code."""

    walked: int = 0
    unchanged: int = 0
    insufficient: int = 0
    compile_failed: int = 0
    sent: int = 0
    already_open: bool = False
    submit_failed: bool = False
    cleaned_dead: bool = False
    delete_failed: bool = False
    sweep_failed: bool = False
    """The sweep for unrecorded batches failed, or found more than it acts on (NEU-3017 §7)."""

    @property
    def ok(self) -> bool:
        """False when the submit failed, a delete at the provider failed, or the sweep did."""
        return not (self.submit_failed or self.delete_failed or self.sweep_failed)

    @property
    def nobody_sent(self) -> bool:
        """The walk sent nobody, so this week's cohort is empty and finished at submit.

        Not when a batch was already open, which that batch's collect speaks for,
        nor when the submit failed. NEU-2565: no collect will finish an empty
        cohort, so the deadman hears about it from submit or not at all.
        """
        return not (self.already_open or self.submit_failed) and self.sent == 0


async def submit(
    *,
    provider: str,
    model: str,
    make_client: ClientFactory,
    make_sweeper: SweeperFactory | None = None,
) -> SubmitResult:
    """Send this week's cohort as one batch (§5). The caller holds the advisory lock.

    `provider` is `RECOMMENDATION_PROVIDER`, and the row records it (NEU-3017 N1).
    """
    result = SubmitResult()
    result.cleaned_dead, result.delete_failed = await _clean_dead_submit(make_client)
    result.sweep_failed = await sweep(make_sweeper)

    async with SessionLocal() as db:
        open_batch = await batches.find_with_status(db, batches.OPEN)
        if open_batch is not None:
            # B5: one batch at a time. A second hand-run is not an alarm.
            log.info("batch %s is still open; nothing is submitted", open_batch.id)
            result.already_open = True
            return result
        user_ids = await user_repo.list_ids(db)

    cohort: list[tuple[UUID, TastePayload]] = []
    for user_id in user_ids:
        result.walked += 1
        verdict = await _walk_one(user_id, model)
        if isinstance(verdict, TastePayload):
            cohort.append((user_id, verdict))
        elif verdict == answer.UNCHANGED:
            result.unchanged += 1
        elif verdict == SET_STATUS_INSUFFICIENT_HISTORY:
            result.insufficient += 1
        else:
            result.compile_failed += 1

    if not cohort:
        log.info(
            "nobody needs a call: %d walked, %d unchanged, %d below the floor, %d failed",
            result.walked,
            result.unchanged,
            result.insufficient,
            result.compile_failed,
        )
        return result

    requests = [
        RecommendationBatchRequest(
            id=uuid.uuid4(),
            user_id=user_id,
            payload_hash=payload.hash,
            compiled_payload=json.loads(payload.json),
        )
        for user_id, payload in cohort
    ]
    # The prompt is built from the canonical bytes held in memory since the walk,
    # never from the JSONB column, which does not keep them.
    lines = [
        BatchRequest(custom_id=str(request.id), prompt=build_prompt(payload.json))
        for request, (_, payload) in zip(requests, cohort, strict=True)
    ]
    async with SessionLocal() as db:
        batch = await batches.record_batch(
            db, provider=provider, model=model, prompt_version=PROMPT_VERSION, requests=requests
        )
        cleared = await batches.clear_left_over_payloads(db, except_batch_id=batch.id)
        await db.commit()
    if cleared:
        log.info("cleared the payloads of %d request(s) left by earlier batches", cleared)

    try:
        async with make_client(provider, model) as client:
            staged = await client.stage(lines)
            if staged.input_file_id is not None:
                # On the in-memory row first, so a commit that fails below still
                # leaves `_abandon` the id of the file it has to delete.
                batch.input_file_id = staged.input_file_id
                async with SessionLocal() as db:
                    row = await db.get_one(RecommendationBatch, batch.id)
                    row.input_file_id = staged.input_file_id
                    await db.commit()
            state = await client.create(staged)
            # The same, for the batch (NEU-3017 §5): `_abandon` must know it if the
            # commit below fails, since at Anthropic the batch is what holds the
            # payloads.
            batch.provider_batch_id = state.id
            # Inside the `try`: a row that cannot be recorded `open` is a failed
            # submit (§5.3), not one left `submitting` for the next run to clean.
            async with SessionLocal() as db:
                row = await db.get_one(RecommendationBatch, batch.id)
                row.provider_batch_id = state.id
                row.provider_status = state.raw_status
                row.submitted_at = _now()
                row.status = batches.OPEN
                await db.commit()
    except Exception as exc:
        # B6: no set is written for anyone. Last week's sets stand, and the hash
        # gate sends every one of these users at the next submit.
        log.error(
            "batch %s could not be submitted (%s); its %d request(s) are dropped",
            batch.id,
            _describe(exc),
            len(requests),
        )
        record_handled_exception(exc)
        result.submit_failed = True
        result.delete_failed = await _abandon(make_client, batch) or result.delete_failed
        # A create whose answer was lost may have started a batch nothing records.
        result.sweep_failed = await sweep(make_sweeper) or result.sweep_failed
        return result

    result.sent = len(requests)
    log.info(
        "batch %s submitted as provider batch %s (%s): %d sent, %d unchanged, "
        "%d below the floor, %d failed of %d walked",
        batch.id,
        state.id,
        state.raw_status,
        result.sent,
        result.unchanged,
        result.insufficient,
        result.compile_failed,
        result.walked,
    )
    return result


async def _walk_one(user_id: UUID, model: str) -> TastePayload | str:
    """One user's step of the walk: their payload if they need a call, else a verdict.

    §5.1: the users submit does not send are treated as the pass treats them. A
    compile that raises is isolated, as a turn's is, with a best-effort `failed`
    set, and does not change submit's exit code.
    """
    try:
        async with SessionLocal() as db:
            payload, verdict = await answer.gate(db, user_id=user_id, model=model)
            await db.commit()
    except Exception as exc:
        log.exception("user %s failed while their payload was compiled", user_id)
        record_handled_exception(exc)
        try:
            await answer.record_failure(user_id, model)
        except Exception as record_exc:
            log.exception("could not record the failed set for user %s", user_id)
            record_handled_exception(record_exc)
        return SET_STATUS_FAILED
    return payload if verdict is None else verdict


# --- Collect (§6) -------------------------------------------------------------


@dataclass
class CollectResult:
    """What one collect did. `ok` is its exit code (B14)."""

    cleaned_dead: bool = False
    still_running: bool = False
    collected: bool = False
    gave_up: bool = False
    read_failed: bool = False
    delete_failed: bool = False
    sweep_failed: bool = False
    """The sweep for unrecorded batches failed, or found more than it acts on (NEU-3017 §7)."""
    model_not_found: bool = False
    left_pending: bool = False
    """A request whose reading and whose `failed` set both raised: tried again next run."""
    states: Counter[str] = field(default_factory=Counter)
    """The read batch's requests by state, from the table after the rescue."""
    rescue_called: int = 0
    """Rescue turns that made, or tried to make, a call (NEU-2563 §6.3)."""
    rescue_failed: int = 0
    """Rescue turns that ended with a `failed` set, or tried to (§5.4)."""
    rescue_aborted: bool = False
    """Three rescue failures in a row stopped the rescue."""
    left_rescuable: int = 0
    """Requests still rescuable as collect ends: any makes the exit code 1 (S8)."""
    cohort_finished: bool = False
    """This run finished a cohort (NEU-2565): what the deadman's up ping hangs off.

    A cohort is finished when its batch is closed, so no request is `pending`, and
    none of its requests is rescuable (NEU-2563 §10). Only the run that takes it
    there sets this: one that found nothing open and nothing rescuable finished
    nothing, so a collect run again on a finished cohort pings nothing.
    """
    cohort_requests: int = 0
    """How many requests the finished cohort held: every user its batch called for.

    Superseded requests included, since each was sent. A payload that failed to
    compile at submit is not here: submit's count is not stored (NEU-2565).
    """
    cohort_failed: int = 0
    """How many of them ended `failed`, in the batch or in the rescue."""

    @property
    def too_many_failed(self) -> bool:
        """A finished cohort in which more than `TOLERATED_FAILURE_FRACTION` failed.

        The pass's rule (NEU-2546), counted over the cohort rather than over one
        run: the requests the rescue settles in a later run count with the rest.
        """
        return (
            self.cohort_finished
            and self.cohort_failed > answer.TOLERATED_FAILURE_FRACTION * self.cohort_requests
        )

    @property
    def ok(self) -> bool:
        """False when a failure left work undone (§6.6), a request is still rescuable (S8),
        or the cohort this run finished failed for more than a fifth of its users (NEU-2565)."""
        return not (
            self.read_failed
            or self.delete_failed
            or self.sweep_failed
            or self.model_not_found
            or self.left_pending
            or self.left_rescuable
            or self.too_many_failed
        )


async def collect(
    *,
    make_client: ClientFactory,
    settings: Settings,
    make_sweeper: SweeperFactory | None = None,
) -> CollectResult:
    """Read a finished batch, write its sets, delete its files, then rescue. The caller locks.

    With nothing open, nothing to delete and nothing rescuable, this makes no
    provider call and writes nothing, which is what makes a second run on a
    collected batch a no-op. With the sweep on it makes one: the list (§7).
    """
    model = settings.recommendation_model
    if not model:
        raise ValueError("RECOMMENDATION_MODEL is not set — there is no model to rescue with")
    result = CollectResult()
    result.cleaned_dead, dead_delete_failed = await _clean_dead_submit(make_client)
    result.sweep_failed = await sweep(make_sweeper)

    async with SessionLocal() as db:
        open_batch = await batches.find_with_status(db, batches.OPEN)
        # The cohort this run can finish: the open batch, or else the one a
        # rescue left unfinished. None when there is neither, and then this run
        # finishes nothing, whatever it deletes.
        cohort_id = (
            open_batch.id if open_batch is not None else await batches.rescuable_batch_id(db)
        )
    if open_batch is not None:
        await _collect_batch(open_batch, make_client, result)

    # S3: the files leave the provider's disk before any rescue call.
    files_failed = await _delete_files(make_client)
    result.delete_failed = dead_delete_failed or files_failed

    withdrawn: str | None = None
    if result.model_not_found and open_batch is not None:
        withdrawn = open_batch.model
    if withdrawn == model:
        # S10: every rescue call would hear the same 404.
        log.warning("the batch's model %r is withdrawn; nothing is rescued this run", model)
    else:
        try:
            await _rescue(settings, model, result)
        except LLMModelNotFound:
            # Already a new exception, raised by the pool; reported below, once.
            result.model_not_found = True
            withdrawn = model

    async with SessionLocal() as db:
        result.left_rescuable = await batches.count_rescuable(db)
        if open_batch is not None and (result.collected or result.states):
            result.states = Counter(await batches.count_states(db, batch_id=open_batch.id))
        if cohort_id is not None and not result.left_rescuable:
            # Every rescuable request belongs to one batch, so none left means
            # none left in this cohort. A batch still `open` is not finished:
            # still running, unreadable, or holding a `pending` request.
            row = await db.get_one(RecommendationBatch, cohort_id)
            if row.status == batches.COLLECTED:
                counts = await batches.count_states(db, batch_id=cohort_id)
                result.cohort_finished = True
                result.cohort_requests = sum(counts.values())
                result.cohort_failed = counts.get(batches.REQUEST_FAILED, 0)

    if result.model_not_found:
        # Reported once, as the pass reports it (NEU-2542), whichever side heard
        # it, with a new exception: none of a line's or a turn's frames reach
        # the error tracker.
        report = LLMModelNotFound(
            f"the provider no longer serves the model {withdrawn!r}"
            if withdrawn is not None
            else "the provider no longer serves the model"
        )
        log.error("%s; its requests are left for a later collect", report)
        record_handled_exception(report)
    return result


async def _collect_batch(
    batch: RecommendationBatch, make_client: ClientFactory, result: CollectResult
) -> None:
    """§6.1 to §6.4 for the one open batch."""
    expired = _now() - batch.created_at >= GIVE_UP_AFTER
    assert batch.provider_batch_id is not None  # set in the commit that opened it

    try:
        # The row's provider and model (NEU-3017 N1). Built inside the `try`: a
        # provider whose key is gone raises here, and that is an unreadable batch.
        opened = make_client(batch.provider, batch.model)
    except Exception as exc:
        log.error("batch %s: no client could reach it (%s)", batch.id, _describe(exc))
        record_handled_exception(exc)
        if expired:
            await _give_up(batch, result)
        else:
            result.read_failed = True
        return

    async with opened as client:
        try:
            state = await client.state(batch.provider_batch_id)
        except Exception as exc:
            log.error("batch %s: its state could not be read (%s)", batch.id, _describe(exc))
            record_handled_exception(exc)
            if expired:
                await _give_up(batch, result)
            else:
                result.read_failed = True
            return

        async with SessionLocal() as db:
            row = await db.get_one(RecommendationBatch, batch.id)
            row.provider_status = state.raw_status
            if state.terminal:
                # Recorded before any download, so the delete knows every file
                # even if the download then fails.
                row.output_file_id = state.output_file_id
                row.error_file_id = state.error_file_id
            await db.commit()

        if not state.terminal:
            if expired:
                await _give_up(batch, result)
                return
            log.info(
                "batch %s is still %s: %d of %d completed, %d failed",
                batch.id,
                state.raw_status,
                state.completed,
                state.total,
                state.failed,
            )
            result.still_running = True
            return

        try:
            lines = await client.download(state)
        except Exception as exc:
            log.error("batch %s: its results could not be read (%s)", batch.id, _describe(exc))
            record_handled_exception(exc)
            if expired:
                await _give_up(batch, result)
            else:
                result.read_failed = True
            return

    if state.error_codes:
        log.warning(
            "batch %s ended %s with error codes %s",
            batch.id,
            state.raw_status,
            ", ".join(state.error_codes),
        )

    async with SessionLocal() as db:
        pending = await batches.pending_request_ids(db, batch_id=batch.id)
    unknown = set(lines) - {str(request_id) for request_id in pending}
    if unknown:
        # An account deleted while the batch was out, or a request an earlier,
        # interrupted collect already read.
        log.info("batch %s: %d result line(s) match no pending request", batch.id, len(unknown))

    unresolved = 0
    for request_id in pending:
        line = lines.get(str(request_id))
        if isinstance(line, LLMModelNotFound):
            result.model_not_found = True
        unresolved += await _read_request(request_id, line, batch)

    async with SessionLocal() as db:
        counts = await batches.count_states(db, batch_id=batch.id)
        result.left_pending = counts.get(batches.PENDING, 0) > 0
        if not result.left_pending:
            row = await db.get_one(RecommendationBatch, batch.id)
            row.status = batches.COLLECTED
            row.closed_at = _now()
            result.collected = True
        await db.commit()
    result.states.update(counts)
    log.info(
        "batch %s %s: %s; %d titles resolved to nothing in total",
        batch.id,
        "collected" if result.collected else "read, with requests still pending",
        ", ".join(f"{count} {state}" for state, count in sorted(counts.items())) or "no requests",
        unresolved,
    )


async def _give_up(batch: RecommendationBatch, result: CollectResult) -> None:
    """B7: at 48 hours, every `pending` request becomes `unanswered` and the batch closes."""
    async with SessionLocal() as db:
        given_up = await batches.give_up_pending(db, batch_id=batch.id)
        row = await db.get_one(RecommendationBatch, batch.id)
        row.status = batches.COLLECTED
        row.closed_at = _now()
        await db.commit()
    result.gave_up = True
    result.collected = True
    result.states[batches.UNANSWERED] += given_up
    log.warning(
        "batch %s is %s old; given up, with %d request(s) left unanswered",
        batch.id,
        _now() - batch.created_at,
        given_up,
    )


async def _read_request(
    request_id: UUID, line: LLMResponse | LLMError | None, batch: RecommendationBatch
) -> int:
    """§6.4 for one request, on its own session and commit. Returns titles left unresolved.

    The request's state, `set_id`, `read_at` and cleared payload commit with its
    set, in one transaction, so a crash between two requests leaves the first
    read and the second `pending`.
    """
    try:
        async with SessionLocal() as db:
            request = await db.get(RecommendationBatchRequest, request_id)
            if request is None or request.state != batches.PENDING:
                return 0  # deleted with its account, or read by a run that overlapped
            unresolved = await _settle(db, request, line, batch)
            request.read_at = _now()
            await db.commit()
            return unresolved
    except Exception as exc:
        # B13: isolated, as a turn's is in the pass, with a `failed` set on a
        # fresh session. If that raises too, the request stays `pending`; the
        # next collect tries it again, and the 48-hour rule ends it.
        log.exception("batch %s: request %s could not be read", batch.id, request_id)
        record_handled_exception(exc)
        try:
            await _record_failed_request(request_id, batch)
        except Exception as record_exc:
            log.exception("could not record the failure of request %s", request_id)
            record_handled_exception(record_exc)
        return 0


async def _settle(
    db: AsyncSession,
    request: RecommendationBatchRequest,
    line: LLMResponse | LLMError | None,
    batch: RecommendationBatch,
) -> int:
    """Decide one request's state by §6.4's table, writing its set where one is due."""
    if await batches.has_succeeded_set_since(db, user_id=request.user_id, since=batch.created_at):
        # B10, checked first whatever the line says: a later synchronous run
        # already gave this user a newer set, and the older answer must not
        # replace it.
        request.state = batches.SUPERSEDED
        request.compiled_payload = None
        return 0
    if isinstance(line, LLMResponseInvalid):
        request.state = batches.UNBELIEVABLE
        return 0
    if not isinstance(line, LLMResponse):
        # An `LLMRequestFailed` (an `LLMModelNotFound` included), or no line at all.
        request.state = batches.UNANSWERED
        return 0

    excluded = await exclusion.load_show_ids_never_to_recommend(db, user_id=request.user_id)
    # Loaded now rather than at submit, on B11's terms: a show unrated since the
    # payload was built must not become an anchor (NEU-3033).
    candidates = await anchors.load_candidates(db, user_id=request.user_id)
    try:
        attempt = await answer.read_response(
            db, line, excluded_show_ids=excluded, anchor_candidates=candidates
        )
    except LLMResponseInvalid:
        # The body is JSON but not the output contract: nothing parsed to write.
        request.state = batches.UNBELIEVABLE
        return 0
    assert request.compiled_payload is not None  # kept until the request settles
    written = await answer.write_answer(
        db,
        user_id=request.user_id,
        attempt=attempt,
        payload_hash=request.payload_hash,
        compiled_payload=request.compiled_payload,
        prompt_version=batch.prompt_version,
        model=batch.model,
    )
    request.set_id = written.id
    if attempt.believable:
        request.state = batches.ANSWERED
        request.compiled_payload = None
    else:
        # B4: written and marked; the one retry is the rescue's (§5.2), which
        # writes a newer set only if it has more rows.
        log.warning("batch %s, user %s: %s", batch.id, request.user_id, attempt.complaint)
        request.state = batches.UNBELIEVABLE
    return len(attempt.unresolved)


async def _record_failed_request(request_id: UUID, batch: RecommendationBatch) -> None:
    """A `failed` set from the request row's own hash and payload, and the `failed` state."""
    async with SessionLocal() as db:
        request = await db.get(RecommendationBatchRequest, request_id)
        if request is None or request.state != batches.PENDING:
            return
        assert request.compiled_payload is not None
        written = await recommendation_repo.write_set(
            db,
            user_id=request.user_id,
            status=SET_STATUS_FAILED,
            payload_hash=request.payload_hash,
            prompt_version=batch.prompt_version,
            model=batch.model,
            compiled_payload=request.compiled_payload,
        )
        request.state = batches.REQUEST_FAILED
        request.set_id = written.id
        request.compiled_payload = None
        request.read_at = _now()
        await db.commit()


# --- The rescue (NEU-2563 §5) ------------------------------------------------

_NO_CALL = "no_call"
"""A turn that settled its request without a call: superseded, or below the floor."""

_ANSWERED = "answered"
"""A turn in which the model answered and the answer parsed: resets three-in-a-row."""

_KEPT = "kept"
"""S9: a retry whose call failed. The stored answer stands; neither a failure nor an answer."""

_SKIPPED = "skipped"
"""A row gone with its account, or no longer rescuable, by the time its turn came."""


async def _rescue(settings: Settings, model: str, result: CollectResult) -> None:
    """Step 4: one real-time call, through the pool, for every rescuable request.

    Raises the pool's two ending errors: a new `LLMModelNotFound`, and
    `UnsupportedPromptError`. With nothing rescuable it builds no chat client.
    """
    async with SessionLocal() as db:
        work = await batches.rescuable_requests(db)
    if not work:
        return
    refusal = synchronous.concurrency_refusal(settings)
    if refusal is not None:
        raise ValueError(refusal)
    bound = settings.recommendation_concurrency
    called: set[UUID] = set()
    settled: Counter[str] = Counter()
    log.info("rescuing %d request(s) with model %s, %d at a time", len(work), model, bound)

    async with synchronous.client(settings, model) as chat:

        async def turn(item: tuple[UUID, UUID]) -> str:
            request_id, _ = item
            async with SessionLocal() as db:
                request = await db.get(RecommendationBatchRequest, request_id)
                if request is None or not batches.is_rescuable(request):
                    return _SKIPPED
                if request.set_id is None:
                    outcome = await _rescue_unstored(db, chat, request, model, called)
                else:
                    outcome = await _retry_stored(db, chat, request, model, called)
                state = request.state
                request.compiled_payload = None
                await db.commit()
            settled[state] += 1
            return outcome

        async def record_failure(item: tuple[UUID, UUID]) -> None:
            called.add(item[0])
            if await _record_failed_rescue(item[0], model):
                settled[batches.REQUEST_FAILED] += 1

        # Passed in rather than returned, so the counts survive a pool that
        # ends by raising a withdrawn model (the job's down ping reads them).
        pooled = synchronous.PoolResult()
        try:
            await synchronous.run_pool(
                work,
                bound=bound,
                user_of=lambda item: item[1],
                turn=turn,
                finished=lambda outcome: outcome == _ANSWERED,
                record_failure=record_failure,
                result=pooled,
            )
        finally:
            result.rescue_failed = pooled.failed
            result.rescue_aborted = pooled.aborted
            result.rescue_called = len(called)
            async with SessionLocal() as db:
                left = await batches.count_rescuable(db)
            log.info(
                "rescue: %d rescuable, %d called, %d rescued, %d superseded, %d failed, %d left%s",
                len(work),
                len(called),
                settled[batches.RESCUED],
                settled[batches.SUPERSEDED],
                settled[batches.REQUEST_FAILED],
                left,
                " (aborted)" if result.rescue_aborted else "",
            )


async def _rescue_unstored(
    db: AsyncSession,
    chat: ChatClient,
    request: RecommendationBatchRequest,
    model: str,
    called: set[UUID],
) -> str:
    """§5.1: no stored first answer. The gate, then the one call, believed or not.

    A call or a reading that raises leaves here, and the pool records the
    failure (§5.4).
    """
    payload, verdict = await answer.gate(db, user_id=request.user_id, model=model)
    if verdict == answer.UNCHANGED:
        # A synchronous run already gave this user a set for these exact bytes.
        request.state = batches.SUPERSEDED
        return _NO_CALL
    if verdict is not None:
        # Below the floor since submit: `gate` wrote the set; `set_id` stays NULL.
        request.state = batches.RESCUED
        return _NO_CALL
    called.add(request.id)
    attempt = await synchronous.attempt(chat, db, build_prompt(payload.json), payload)
    written = await answer.write_answer(
        db,
        user_id=request.user_id,
        attempt=attempt,
        payload_hash=payload.hash,
        compiled_payload=json.loads(payload.json),
        prompt_version=PROMPT_VERSION,
        model=model,
    )
    request.state = batches.RESCUED
    request.set_id = written.id
    return _ANSWERED


async def _retry_stored(
    db: AsyncSession,
    chat: ChatClient,
    request: RecommendationBatchRequest,
    model: str,
    called: set[UUID],
) -> str:
    """§5.2: a stored first answer that could not be believed. The better of the two stands.

    Not through `answer.gate`: the stored answer may be the user's current set,
    written with this payload's hash, so the gate would call the one user this
    retry exists for unchanged.
    """
    assert request.set_id is not None
    stored = await db.get_one(UserRecommendationSet, request.set_id)
    if await batches.has_succeeded_set_since(
        db, user_id=request.user_id, since=stored.generated_at
    ):
        request.state = batches.SUPERSEDED
        return _NO_CALL
    payload = await build_payload(db, user_id=request.user_id, model=model)
    request.state = batches.RESCUED
    if not payload.meets_floor:
        return _NO_CALL
    called.add(request.id)
    try:
        attempt = await synchronous.attempt(chat, db, build_prompt(payload.json), payload)
    except LLMModelNotFound:
        # The one signal the rescue gets that the model is gone: it ends the
        # rescue, unlike the pass's `ask`, which swallows it on a second call.
        raise
    except LLMError as exc:
        # S9: the stored answer stands, and this is not counted as a failure.
        log.warning(
            "user %s: the retry did not produce a usable answer (%s); keeping the stored one",
            request.user_id,
            _describe(exc),
        )
        record_handled_exception(exc)
        return _KEPT
    stored_rows = await batches.recommendation_count(db, set_id=stored.id)
    if len(attempt.rows) > stored_rows:
        written = await answer.write_answer(
            db,
            user_id=request.user_id,
            attempt=attempt,
            payload_hash=payload.hash,
            compiled_payload=json.loads(payload.json),
            prompt_version=PROMPT_VERSION,
            model=model,
        )
        request.set_id = written.id
    else:
        log.info(
            "user %s: the retry resolved no better (%d rows against %d); keeping the stored one",
            request.user_id,
            len(attempt.rows),
            stored_rows,
        )
    return _ANSWERED


async def _record_failed_rescue(request_id: UUID, model: str) -> bool:
    """§5.4: a `failed` set and the `failed` state, in one transaction. True if written.

    The payload is compiled again, as `answer.record_failure` does, because the
    failure may have happened while compiling it. Written here rather than
    through `record_failure` so the set and the request's state share one
    transaction.
    """
    async with SessionLocal() as db:
        request = await db.get(RecommendationBatchRequest, request_id)
        if request is None or not batches.is_rescuable(request):
            return False
        payload = await build_payload(db, user_id=request.user_id, model=model)
        written = await recommendation_repo.write_set(
            db,
            user_id=request.user_id,
            status=SET_STATUS_FAILED,
            payload_hash=payload.hash,
            prompt_version=PROMPT_VERSION,
            model=model,
            compiled_payload=json.loads(payload.json),
        )
        request.state = batches.REQUEST_FAILED
        request.set_id = written.id
        request.compiled_payload = None
        await db.commit()
    return True


# --- Outstanding (§7) ---------------------------------------------------------


@dataclass(frozen=True)
class Outstanding:
    """The one line the wait reads (§7.1). Counts and a time; never an id."""

    open_batches: int
    undeleted_batches: int
    next_poll_at: datetime | None

    @property
    def outstanding(self) -> bool:
        """True exactly when a collect run has work on a batch: one to read, or files to delete.

        Rescuable requests are work collect does when it runs, not a reason to
        run it (NEU-2563 §6.1), so they are not counted here.
        """
        return self.open_batches + self.undeleted_batches > 0

    def line(self) -> str:
        return json.dumps(
            {
                "outstanding": self.outstanding,
                "open_batches": self.open_batches,
                "undeleted_batches": self.undeleted_batches,
                "next_poll_at": (
                    self.next_poll_at.isoformat() if self.next_poll_at is not None else None
                ),
            }
        )


async def read_outstanding(now: datetime | None = None) -> Outstanding:
    """Read the two tables, and nothing else. No lock, no provider call, no write."""
    async with SessionLocal() as db:
        open_count, open_created_at, undeleted = await batches.outstanding(db)
    return Outstanding(
        open_batches=open_count,
        undeleted_batches=undeleted,
        next_poll_at=next_poll(
            now or _now(),
            open_batch_created_at=open_created_at,
            has_undeleted=undeleted > 0,
        ),
    )


_ONE_HOUR = timedelta(hours=1)
_SIX_HOURS = timedelta(hours=6)


def next_poll(
    now: datetime, *, open_batch_created_at: datetime | None, has_undeleted: bool
) -> datetime | None:
    """The first clock-aligned grid point strictly after `now`, in UTC (§7.2, B8).

    Every 5 minutes while an open batch is under an hour old, every 15 until it
    is six hours old, every 30 after that, and every 30 when only a delete is
    left. Aligned to the clock, so two callers in one slot name one instant,
    which is what NEU-2564's idempotency key rests on.
    """
    now = now.astimezone(UTC)
    if open_batch_created_at is not None:
        age = now - open_batch_created_at
        step = 5 if age < _ONE_HOUR else 15 if age <= _SIX_HOURS else 30
    elif has_undeleted:
        step = 30
    else:
        return None
    hour = now.replace(minute=0, second=0, microsecond=0)
    return hour + timedelta(minutes=(now.minute // step + 1) * step)
