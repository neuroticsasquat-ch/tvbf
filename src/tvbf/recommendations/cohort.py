"""The weekly cohort as one batch: submit, collect, and the outstanding read (NEU-2562).

`docs/specs/NEU-2562-submit-and-collect-the-weekly-batch.md` is the design; the
section numbers below are its own.

- **Submit** walks every user through `answer.gate`, as the synchronous pass
  does, writes one request per user who needs a call into one file, creates the
  batch, and records the batch and its requests. It calls no chat model.
- **Collect** reads a finished batch and writes each answer through
  `answer.read_response` and `answer.write_answer`, the functions the
  synchronous pass calls. Then it deletes the provider's input, output and error
  files, and records when.
- **`read_outstanding`** says whether collect has work, and when to look next.

**The advisory lock is the callers'**: the two job modules hold the weekly pass's
`ADVISORY_LOCK_KEY` for the whole of a submit or a collect, and never while a
batch is out (§8). So a waiting batch never blocks a deploy.

**The seam is the batch client.** Submit and collect take a factory that builds
one for a model, so tests pass a fake with the five operations and no test
reaches the provider (§9). `client_factory` builds the real one.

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

from sqlalchemy.ext.asyncio import AsyncSession

from tvbf.app.models import (
    SET_STATUS_FAILED,
    SET_STATUS_INSUFFICIENT_HISTORY,
    RecommendationBatch,
    RecommendationBatchRequest,
)
from tvbf.app.repos import recommendation_batch_repo as batches
from tvbf.app.repos import recommendation_repo, user_repo
from tvbf.config import Settings
from tvbf.db import SessionLocal
from tvbf.llm.batch import BATCH_FILE_EXPIRY_SECONDS, OpenAICompatBatchClient
from tvbf.llm.registry import DEEPINFRA
from tvbf.llm.types import (
    BatchRequest,
    BatchState,
    LLMError,
    LLMModelNotFound,
    LLMResponse,
    LLMResponseInvalid,
)
from tvbf.recommendations import answer, exclusion
from tvbf.recommendations.payload import PROMPT_VERSION, TastePayload
from tvbf.recommendations.prompt import build_prompt
from tvbf.telemetry import record_handled_exception

log = logging.getLogger(__name__)

GIVE_UP_AFTER = timedelta(seconds=BATCH_FILE_EXPIRY_SECONDS)
"""Collect gives up on a batch this long after submit (B7): the adapter's file expiry.

From then on the provider's files may be gone, so a batch that is not terminal,
cannot be read or cannot be downloaded has nothing more to give.
"""


class BatchOperations(Protocol):
    """The five operations of `llm.batch.OpenAICompatBatchClient` this module uses."""

    async def upload(self, requests: Sequence[BatchRequest]) -> str: ...

    async def create(self, input_file_id: str) -> BatchState: ...

    async def state(self, batch_id: str) -> BatchState: ...

    async def download(self, state: BatchState) -> dict[str, LLMResponse | LLMError]: ...

    async def delete_files(self, file_ids: Iterable[str]) -> None: ...


ClientFactory = Callable[[str], AbstractAsyncContextManager[BatchOperations]]
"""Builds a batch client for one model. The model matters only to `upload`, whose
request lines name it; collect builds its client with the batch row's model."""


def client_factory(settings: Settings) -> ClientFactory:
    """The real factory: DeepInfra, on the shared `deepinfra` budget row.

    Built as the pass's `_client` builds the chat client, with the same two rate
    settings, so both clients hold one `get_rate_limiter` entry and one lease.
    """

    def build(model: str) -> OpenAICompatBatchClient:
        return OpenAICompatBatchClient(
            provider=DEEPINFRA,
            api_key=settings.deepinfra_api_key,
            model=model,
            rate_calls=settings.deepinfra_rate_limit_requests,
            rate_window=settings.deepinfra_rate_limit_window_seconds,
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

    The input file is deleted if one was uploaded. If that delete fails, the row
    is left with files to delete, and collect retries it (§6.5).
    """
    deleted_at: datetime | None = None
    delete_failed = False
    if batch.input_file_id is not None:
        try:
            async with make_client(batch.model) as client:
                await client.delete_files([batch.input_file_id])
            deleted_at = _now()
        except Exception as exc:
            log.error(
                "batch %s: its input file %s could not be deleted (%s); collect will retry",
                batch.id,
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
            async with make_client(row.model) as client:
                await client.delete_files(file_ids)
        except Exception as exc:
            log.error(
                "batch %s: its provider files could not all be deleted (%s); "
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
        log.info("batch %s: %d provider file(s) deleted", row.id, len(file_ids))
    return failed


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

    @property
    def ok(self) -> bool:
        """False when the submit failed, or a delete of a provider file failed."""
        return not (self.submit_failed or self.delete_failed)


async def submit(*, model: str, make_client: ClientFactory) -> SubmitResult:
    """Send this week's cohort as one batch (§5). The caller holds the advisory lock."""
    result = SubmitResult()
    result.cleaned_dead, result.delete_failed = await _clean_dead_submit(make_client)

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
            db, model=model, prompt_version=PROMPT_VERSION, requests=requests
        )
        cleared = await batches.clear_left_over_payloads(db, except_batch_id=batch.id)
        await db.commit()
    if cleared:
        log.info("cleared the payloads of %d request(s) left by earlier batches", cleared)

    try:
        async with make_client(model) as client:
            input_file_id = await client.upload(lines)
            # On the in-memory row first, so a commit that fails below still
            # leaves `_abandon` the id of the file it has to delete.
            batch.input_file_id = input_file_id
            async with SessionLocal() as db:
                row = await db.get_one(RecommendationBatch, batch.id)
                row.input_file_id = input_file_id
                await db.commit()
            state = await client.create(input_file_id)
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
    model_not_found: bool = False
    left_pending: bool = False
    """A request whose reading and whose `failed` set both raised: tried again next run."""
    states: Counter[str] = field(default_factory=Counter)

    @property
    def ok(self) -> bool:
        """False when a failure left work undone (§6.6)."""
        return not (
            self.read_failed or self.delete_failed or self.model_not_found or self.left_pending
        )


async def collect(*, make_client: ClientFactory) -> CollectResult:
    """Read a finished batch, write its sets, delete its files (§6). The caller holds the lock.

    With nothing open and nothing to delete, this makes no provider call and
    writes nothing, which is what makes a second run on a collected batch a no-op.
    """
    result = CollectResult()
    result.cleaned_dead, dead_delete_failed = await _clean_dead_submit(make_client)

    async with SessionLocal() as db:
        open_batch = await batches.find_with_status(db, batches.OPEN)
    if open_batch is not None:
        await _collect_batch(open_batch, make_client, result)

    files_failed = await _delete_files(make_client)
    result.delete_failed = dead_delete_failed or files_failed

    if result.model_not_found:
        # Reported once, as the pass reports it (NEU-2542), with a new exception:
        # none of the line's own frames reach the error tracker.
        report = LLMModelNotFound(
            f"the provider no longer serves the batch's model {open_batch.model!r}"
            if open_batch is not None
            else "the provider no longer serves the batch's model"
        )
        log.error("%s; its requests are left unanswered", report)
        record_handled_exception(report)
    return result


async def _collect_batch(
    batch: RecommendationBatch, make_client: ClientFactory, result: CollectResult
) -> None:
    """§6.1 to §6.4 for the one open batch."""
    expired = _now() - batch.created_at >= GIVE_UP_AFTER
    assert batch.provider_batch_id is not None  # set in the commit that opened it

    async with make_client(batch.model) as client:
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
    try:
        attempt = await answer.read_response(db, line, excluded_show_ids=excluded)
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
        # B4: written and marked; the one retry is NEU-2563's, which writes a
        # newer set only if it has more rows.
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


# --- Outstanding (§7) ---------------------------------------------------------


@dataclass(frozen=True)
class Outstanding:
    """The one line the wait reads (§7.1). Counts and a time; never an id."""

    open_batches: int
    undeleted_batches: int
    next_poll_at: datetime | None

    @property
    def outstanding(self) -> bool:
        """True exactly when a collect run would have work."""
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
