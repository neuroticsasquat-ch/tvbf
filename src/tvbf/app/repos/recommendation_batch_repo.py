"""The weekly batch's two tables (NEU-2562, spec §4).
Repo: pure DB I/O, no business logic, no commits.

`app.recommendation_batch` is one submitted cohort; `app.recommendation_batch_request`
is one user's request inside it. This module owns the three checked
vocabularies: `ck_recommendation_batch_status`,
`ck_recommendation_batch_request_state` and (NEU-3017)
`ck_recommendation_batch_provider` mirror the tuples below, and a value added
here widens the constraint in the model and in a migration too, deliberately
loud, following `connection_request_log_repo`.

"Has files to delete" is defined once, in `_HAS_FILES_TO_DELETE`, because
collect's delete step and `outstanding`'s count have to agree on it exactly:
`outstanding` is true precisely when a collect run has work **on a batch**: one
to read, or files to delete. Since NEU-3017 "files" includes an Anthropic batch,
which has none: what is deleted there is the batch itself, named by
`provider_batch_id`, and `files_deleted_at` is when it went.

"Rescuable" is defined once too, in `_IS_RESCUABLE` (NEU-2563 §3): a request
collect's rescue still owes one real-time call. Rescuable requests are work
collect does when it runs, and **not** a reason to run it, so `outstanding` does
not count them (NEU-2563 §6.1).
"""

from collections.abc import Sequence
from datetime import datetime
from uuid import UUID

from sqlalchemy import ColumnElement, and_, delete, func, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from tvbf.app.models import (
    SET_STATUS_SUCCEEDED,
    RecommendationBatch,
    RecommendationBatchRequest,
    User,
    UserRecommendation,
    UserRecommendationSet,
)
from tvbf.llm import registry

PROVIDERS: tuple[str, ...] = registry.PROVIDERS
"""`app.recommendation_batch.provider`'s vocabulary (NEU-3017 N1): the providers
`RECOMMENDATION_PROVIDER` may name, taken from `llm.registry` so the two cannot
drift. `ck_recommendation_batch_provider` mirrors it."""

SUBMITTING = "submitting"
OPEN = "open"
COLLECTED = "collected"
FAILED = "failed"

BATCH_STATUSES: tuple[str, ...] = (SUBMITTING, OPEN, COLLECTED, FAILED)

OPEN_STATUSES: tuple[str, ...] = (SUBMITTING, OPEN)
"""The statuses `uq_recommendation_batch_one_open` admits one row of."""

PENDING = "pending"
ANSWERED = "answered"
SUPERSEDED = "superseded"
REQUEST_FAILED = "failed"
UNANSWERED = "unanswered"
UNBELIEVABLE = "unbelievable"
RESCUED = "rescued"
"""NEU-2563: a rescue dealt with the request; `set_id` names the set that stands for it."""

REQUEST_STATES: tuple[str, ...] = (
    PENDING,
    ANSWERED,
    SUPERSEDED,
    REQUEST_FAILED,
    UNANSWERED,
    UNBELIEVABLE,
    RESCUED,
)

LEFT_FOR_THE_SYNCHRONOUS_SIDE: tuple[str, ...] = (UNANSWERED, UNBELIEVABLE)
"""The two states NEU-2563's rescue acts on. Their rows keep `compiled_payload`."""

_IS_RESCUABLE: ColumnElement[bool] = and_(
    RecommendationBatchRequest.state.in_(LEFT_FOR_THE_SYNCHRONOUS_SIDE),
    RecommendationBatchRequest.compiled_payload.is_not(None),
)
"""Rescuable: left for the synchronous side and still holding its payload (S7).

The payload is the marker only; a rescue compiles afresh (S1). The next submit
clears it, which is exactly when the request stops being rescuable.
"""

_HAS_FILES_TO_DELETE: ColumnElement[bool] = and_(
    RecommendationBatch.status.in_((COLLECTED, FAILED)),
    or_(
        RecommendationBatch.input_file_id.is_not(None),
        # NEU-3017: an Anthropic batch has no files; the batch is what is deleted.
        # Every DeepInfra row with a batch id has an input file too, so none of
        # them changes sides.
        RecommendationBatch.provider_batch_id.is_not(None),
    ),
    RecommendationBatch.files_deleted_at.is_(None),
)

ADOPTED = "unknown"
"""`model` and `prompt_version` of a row the sweep adopts (NEU-3017 §7): nobody
knows what an unrecorded batch was built with."""


async def find_with_status(db: AsyncSession, status: str) -> RecommendationBatch | None:
    """The one batch in `status`, for an open status; at most one exists."""
    return (
        await db.execute(select(RecommendationBatch).where(RecommendationBatch.status == status))
    ).scalar_one_or_none()


async def record_batch(
    db: AsyncSession,
    *,
    provider: str,
    model: str,
    prompt_version: str,
    requests: Sequence[RecommendationBatchRequest],
) -> RecommendationBatch:
    """Insert a `submitting` batch and its `pending` requests. Flushed; caller commits.

    The request rows come in built, with their ids set, because each id is the
    `custom_id` the caller is about to write into the file. `provider` is
    required (NEU-3017 N1): collect builds the batch's client from it.
    """
    batch = RecommendationBatch(
        status=SUBMITTING,
        provider=provider,
        model=model,
        prompt_version=prompt_version,
        request_count=len(requests),
    )
    db.add(batch)
    await db.flush()
    for request in requests:
        request.batch_id = batch.id
        request.state = PENDING
    db.add_all(requests)
    await db.flush()
    await db.refresh(batch)
    return batch


async def clear_left_over_payloads(db: AsyncSession, *, except_batch_id: UUID) -> int:
    """Clear the payload of every earlier batch's request left for the synchronous side.

    Spec §4.2's backstop for B3: it holds whether or not NEU-2563 has settled
    those rows, because the walk the new batch came from covered their users.
    """
    result = await db.execute(
        update(RecommendationBatchRequest)
        .where(
            RecommendationBatchRequest.batch_id != except_batch_id,
            _IS_RESCUABLE,
        )
        .values(compiled_payload=None)
    )
    return result.rowcount  # type: ignore[attr-defined]


async def delete_requests(db: AsyncSession, *, batch_id: UUID) -> None:
    """Delete every request of a batch that never reached the model."""
    await db.execute(
        delete(RecommendationBatchRequest).where(RecommendationBatchRequest.batch_id == batch_id)
    )


async def pending_request_ids(db: AsyncSession, *, batch_id: UUID) -> list[UUID]:
    """The batch's `pending` requests, oldest account first."""
    return list(
        (
            await db.execute(
                select(RecommendationBatchRequest.id)
                .join(User, User.id == RecommendationBatchRequest.user_id)
                .where(
                    RecommendationBatchRequest.batch_id == batch_id,
                    RecommendationBatchRequest.state == PENDING,
                )
                .order_by(User.created_at, User.id)
            )
        )
        .scalars()
        .all()
    )


async def rescuable_requests(db: AsyncSession) -> list[tuple[UUID, UUID]]:
    """Every rescuable request, of any batch, as `(request id, user id)`, oldest account first."""
    rows = await db.execute(
        select(RecommendationBatchRequest.id, RecommendationBatchRequest.user_id)
        .join(User, User.id == RecommendationBatchRequest.user_id)
        .where(_IS_RESCUABLE)
        .order_by(User.created_at, User.id)
    )
    return [(request_id, user_id) for request_id, user_id in rows]


async def count_rescuable(db: AsyncSession) -> int:
    """How many requests are still rescuable: collect's exit code reads it (S8)."""
    return (
        await db.execute(
            select(func.count()).select_from(RecommendationBatchRequest).where(_IS_RESCUABLE)
        )
    ).scalar_one()


async def rescuable_batch_id(db: AsyncSession) -> UUID | None:
    """The batch whose requests are rescuable, if any: the cohort a rescue would finish.

    At most one batch has any, because recording a new batch clears the payloads
    of every earlier batch's left-over rows (`clear_left_over_payloads`).
    """
    return (
        await db.execute(select(RecommendationBatchRequest.batch_id).where(_IS_RESCUABLE).limit(1))
    ).scalar_one_or_none()


def is_rescuable(request: RecommendationBatchRequest) -> bool:
    """`_IS_RESCUABLE` for a row already loaded, as a rescue turn re-reads it."""
    return request.state in LEFT_FOR_THE_SYNCHRONOUS_SIDE and request.compiled_payload is not None


async def give_up_pending(db: AsyncSession, *, batch_id: UUID) -> int:
    """Mark every `pending` request of a batch `unanswered`. Payloads are kept."""
    result = await db.execute(
        update(RecommendationBatchRequest)
        .where(
            RecommendationBatchRequest.batch_id == batch_id,
            RecommendationBatchRequest.state == PENDING,
        )
        .values(state=UNANSWERED, read_at=func.now())
    )
    return result.rowcount  # type: ignore[attr-defined]


async def count_states(db: AsyncSession, *, batch_id: UUID) -> dict[str, int]:
    """How many of the batch's requests are in each state."""
    rows = await db.execute(
        select(RecommendationBatchRequest.state, func.count())
        .where(RecommendationBatchRequest.batch_id == batch_id)
        .group_by(RecommendationBatchRequest.state)
    )
    return {state: count for state, count in rows}


async def has_succeeded_set_since(db: AsyncSession, *, user_id: UUID, since: datetime) -> bool:
    """Whether the user got a succeeded set after `since`: B10's `superseded` test."""
    return (
        await db.execute(
            select(UserRecommendationSet.id)
            .where(
                UserRecommendationSet.user_id == user_id,
                UserRecommendationSet.status == SET_STATUS_SUCCEEDED,
                UserRecommendationSet.generated_at > since,
            )
            .limit(1)
        )
    ).scalar_one_or_none() is not None


async def recommendation_count(db: AsyncSession, *, set_id: UUID) -> int:
    """How many rows a set holds: the stored first answer a retry must beat (§5.2)."""
    return (
        await db.execute(
            select(func.count())
            .select_from(UserRecommendation)
            .where(UserRecommendation.set_id == set_id)
        )
    ).scalar_one()


async def with_files_to_delete(db: AsyncSession) -> list[RecommendationBatch]:
    """Every closed batch whose provider files have not all been deleted, oldest first."""
    return list(
        (
            await db.execute(
                select(RecommendationBatch)
                .where(_HAS_FILES_TO_DELETE)
                .order_by(RecommendationBatch.created_at)
            )
        )
        .scalars()
        .all()
    )


async def outstanding(db: AsyncSession) -> tuple[int, datetime | None, int]:
    """What `outstanding` reports: open batches, the open one's `created_at`, undeleted rows."""
    open_count, open_created_at = (
        await db.execute(
            select(func.count(), func.min(RecommendationBatch.created_at)).where(
                RecommendationBatch.status.in_(OPEN_STATUSES)
            )
        )
    ).one()
    undeleted = (
        await db.execute(
            select(func.count()).select_from(RecommendationBatch).where(_HAS_FILES_TO_DELETE)
        )
    ).scalar_one()
    return open_count, open_created_at, undeleted


async def recorded_provider_batch_ids(db: AsyncSession) -> set[str]:
    """Every provider batch id some row records, whatever its status (NEU-3017 §7)."""
    rows = await db.execute(
        select(RecommendationBatch.provider_batch_id).where(
            RecommendationBatch.provider_batch_id.is_not(None)
        )
    )
    return {batch_id for batch_id in rows.scalars() if batch_id is not None}


async def adopt_unrecorded(
    db: AsyncSession,
    *,
    provider: str,
    provider_batch_id: str,
    provider_status: str,
    request_count: int,
    deleted_at: datetime | None,
) -> RecommendationBatch:
    """Record a batch the sweep found and no row named, as `failed` (NEU-3017 §7).

    Closed at once, with no requests. `files_deleted_at` is set only when the
    sweep's delete succeeded; otherwise the row has something to delete, so
    `outstanding` turns true and collect's delete retry finishes it.
    """
    batch = RecommendationBatch(
        status=FAILED,
        provider=provider,
        model=ADOPTED,
        prompt_version=ADOPTED,
        request_count=request_count,
        provider_batch_id=provider_batch_id,
        provider_status=provider_status,
        closed_at=func.now(),
        files_deleted_at=deleted_at,
    )
    db.add(batch)
    await db.flush()
    return batch
