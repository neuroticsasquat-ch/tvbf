"""Anthropic's Message Batches: the weekly cohort, answered later at the batch price (NEU-3017).

`docs/specs/NEU-3017-anthropic-recommendation-clients.md` §6 is the design.

**A batch has no files.** The requests go in the create call, the results are
read by the batch's id, and the batch itself is what is deleted, once it has
ended. So `stage` sends nothing and returns a handle holding the requests, and
`delete` takes the batch id and ignores the file ids. Otherwise this is
`cohort.BatchOperations`, as `OpenAICompatBatchClient` is, and the four rules of
`llm/batch.py` hold here unchanged:

- **A batch's state is data, never an exception.** `ended` is `COMPLETED`, and a
  status this module does not know is treated as still open.
- **Retries are split by safety.** A create is retried only when it provably did
  not land (`anthropic.classify_unlanded`), since a second create could start a
  second batch. Everything else uses the chat client's rule.
- **A line's failure is a value, not a raise.** `download` returns an
  `LLMResponse` or an `LLMError` per `custom_id`.
- **Statuses, error types, ids and counts are what may be raised or logged at
  INFO or above.** Never the provider's message, which can quote a request.

What the probe measured (2026-12-13, nine requests on Claude Opus 5.5): every
answer `succeeded` with `end_turn` and parsed, so structured output holds in a
batch; a batch naming a model the provider does not serve is **created**, and
each of its lines then `errored` with `not_found_error`; a deleted batch and its
results both answer 404, and the deleted id is no longer listed.
"""

import json
import logging
from collections.abc import Awaitable, Callable, Iterable, Sequence
from typing import Any

import anthropic
import httpx2
from anthropic.types.messages import MessageBatch

from tvbf.llm.anthropic import (
    NOT_FOUND_ERROR,
    build_sdk,
    classify,
    classify_unlanded,
    limiter_for,
    read_message,
    request_failed,
    require_model,
    to_params,
)
from tvbf.llm.batch import CONTROL_TIMEOUT, TRANSFER_TIMEOUT
from tvbf.llm.retry import DEFAULT_RETRY_POLICY, Classifier, RetryPolicy, call_with_retry
from tvbf.llm.types import (
    BatchRequest,
    BatchState,
    BatchStatus,
    BatchStillEnding,
    LLMError,
    LLMModelNotFound,
    LLMRequestFailed,
    LLMResponse,
    LLMResponseInvalid,
    StagedBatch,
)
from tvbf.rate_budget import Limiter

log = logging.getLogger(__name__)

MAX_BATCH_REQUESTS = 100_000
"""Anthropic's documented ceiling on requests per batch (read 2026-12-12)."""

MAX_BATCH_BYTES = 256 * 1024 * 1024
"""Anthropic's documented ceiling on a batch's size, 256 MB (read 2026-12-12)."""

LIST_LIMIT = 100
"""One page of the workspace's batches, newest first: what the sweep reads (§6.6)."""

_STATUSES: dict[str, BatchStatus] = {
    "in_progress": BatchStatus.IN_PROGRESS,
    "canceling": BatchStatus.CANCELLING,
    "ended": BatchStatus.COMPLETED,
}


def _state_from(batch: object, step: str) -> BatchState:
    """A batch the SDK returned, as a `BatchState`; `LLMRequestFailed` when it cannot be read.

    The SDK builds a response without validating it, and a 2xx whose body is not
    JSON comes back as a bare `str`. Either is a control call's unreadable answer,
    which is `LLMRequestFailed` (NEU-2560 A11): a `create` whose answer could not
    be read may still have started a batch.
    """
    batch_id = getattr(batch, "id", None)
    raw_status = getattr(batch, "processing_status", None)
    if (
        not isinstance(batch, MessageBatch)
        or not isinstance(batch_id, str)
        or not isinstance(raw_status, str)
    ):
        raise LLMRequestFailed(f"the provider's answer to {step} was not readable")
    status = _STATUSES.get(raw_status)
    if status is None:
        # NEU-2560 A4: still open, not an error. The 24-hour window ends it.
        log.warning(
            "batch %s reported a status this adapter does not know: %r; treated as open",
            batch_id,
            raw_status,
        )
    counts = getattr(batch, "request_counts", None)

    def count(name: str) -> int:
        value = getattr(counts, name, None)
        return value if isinstance(value, int) else 0

    return BatchState(
        id=batch_id,
        status=status,
        raw_status=raw_status,
        input_file_id=None,
        output_file_id=None,
        error_file_id=None,
        total=sum(
            count(name) for name in ("processing", "succeeded", "errored", "canceled", "expired")
        ),
        completed=count("succeeded"),
        failed=count("errored") + count("expired") + count("canceled"),
    )


def _classify_line(result: object) -> LLMResponse | LLMError:
    """One result line's outcome, as the synchronous call would have reported it (§6.4)."""
    kind = getattr(result, "type", None)
    if kind == "succeeded":
        try:
            return read_message(getattr(result, "message", None))
        except LLMResponseInvalid as exc:
            return exc
    if kind == "errored":
        error = getattr(getattr(result, "error", None), "error", None)
        error_type = getattr(error, "type", None)
        if error_type == NOT_FOUND_ERROR:
            return LLMModelNotFound("the provider does not serve the batch's model")
        return LLMRequestFailed(f"the request was not answered (error type {error_type or 'none'})")
    return LLMRequestFailed(f"the request was not answered ({kind or 'no result type'})")


class AnthropicBatchClient:
    """Async context manager over the Message Batches API, for one model (§6).

    Built with the same arguments as `AnthropicClient`, and on the same limiter:
    `anthropic.limiter_for` is the one `get_rate_limiter` entry both take, so both
    clients share the `anthropic` budget row. Every SDK call takes one token, a
    retry included.
    """

    def __init__(
        self,
        *,
        api_key: str | None,
        model: str | None,
        output_schema: dict[str, Any],
        effort: str,
        rate_calls: int,
        rate_window: float,
        limiter: Limiter | None = None,
        policy: RetryPolicy = DEFAULT_RETRY_POLICY,
        http_client: httpx2.AsyncClient | None = None,
    ):
        self._model = require_model(model)
        self._output_schema = output_schema
        self._effort = effort
        self._limiter = limiter if limiter is not None else limiter_for(rate_calls, rate_window)
        self._policy = policy
        self._client = build_sdk(api_key, CONTROL_TIMEOUT, http_client)

    async def __aenter__(self) -> "AnthropicBatchClient":
        return self

    async def __aexit__(self, *exc: object) -> None:
        await self.aclose()

    async def aclose(self) -> None:
        await self._client.close()

    async def _call[T](
        self,
        operation: Callable[[], Awaitable[T]],
        step: str,
        *,
        classify: Classifier = classify,
        missing_ok: bool = False,
    ) -> T | None:
        """One SDK call, paced and retried, every failure translated into the taxonomy.

        With `missing_ok`, a 404 answers `None`: the batch is gone, which is what a
        delete wants to hear.
        """

        async def paced() -> T:
            try:
                await self._limiter.acquire()
            except Exception as exc:
                raise LLMRequestFailed(f"the request budget could not be reached: {exc}") from exc
            return await operation()

        try:
            return await call_with_retry(paced, policy=self._policy, classify=classify)
        except anthropic.NotFoundError as exc:
            if missing_ok:
                return None
            raise request_failed(exc, step) from None
        except anthropic.APIError as exc:
            raise request_failed(exc, step) from None
        except anthropic.AnthropicError as exc:
            # Not an `APIError`: the SDK refusing an answer it got, such as an
            # ended batch with no `results_url` (§6.7). Its text is the SDK's.
            raise LLMRequestFailed(
                f"the provider's answer to {step} was not readable ({type(exc).__name__})"
            ) from None

    async def _required[T](
        self, operation: Callable[[], Awaitable[T]], step: str, **kwargs: Any
    ) -> T:
        result = await self._call(operation, step, **kwargs)
        assert result is not None  # `missing_ok` is off, so a 404 raised
        return result

    def _request(self, request: BatchRequest) -> dict[str, Any]:
        return {
            "custom_id": request.custom_id,
            "params": to_params(self._model, request.prompt, self._output_schema, self._effort),
        }

    async def stage(self, requests: Sequence[BatchRequest]) -> StagedBatch:
        """Check `requests` and hold them for `create` (§6.1). No request is made.

        Raises `ValueError`, as DeepInfra's upload does, for an empty list, a
        repeated `custom_id`, or a batch past Anthropic's request or size limit.
        """
        if not requests:
            raise ValueError("a batch needs at least one request")
        if len(requests) > MAX_BATCH_REQUESTS:
            raise ValueError(
                f"{len(requests)} requests is more than the {MAX_BATCH_REQUESTS} a batch may hold"
            )
        if len({request.custom_id for request in requests}) != len(requests):
            # The id itself is not named: what it holds is the caller's business.
            raise ValueError("every request in a batch needs its own custom_id")
        size = len(
            json.dumps(
                {"requests": [self._request(request) for request in requests]}, ensure_ascii=False
            ).encode("utf-8")
        )
        if size > MAX_BATCH_BYTES:
            raise ValueError(
                f"the batch is {size} bytes, more than the {MAX_BATCH_BYTES} a batch may be"
            )
        return StagedBatch(input_file_id=None, requests=tuple(requests))

    async def create(self, staged: StagedBatch) -> BatchState:
        """Start a batch of the staged requests and return its first state (§6.2).

        Retried only when the create provably did not land. A read timeout or a
        5xx is raised, not retried: the batch may exist, and the sweep (§7) is
        what finds it.
        """
        if not staged.requests:
            raise ValueError("an Anthropic batch is created from staged requests; stage them first")
        body = [self._request(request) for request in staged.requests]
        batch = await self._required(
            lambda: self._client.messages.batches.create(
                requests=body,  # type: ignore[arg-type]  # `to_params` builds the TypedDict's keys
                timeout=TRANSFER_TIMEOUT,
            ),
            "the create",
            classify=classify_unlanded,
        )
        return _state_from(batch, "the create")

    async def _retrieve(self, batch_id: str, *, missing_ok: bool = False) -> BatchState | None:
        batch = await self._call(
            lambda: self._client.messages.batches.retrieve(batch_id, timeout=CONTROL_TIMEOUT),
            "the state read",
            missing_ok=missing_ok,
        )
        return None if batch is None else _state_from(batch, "the state read")

    async def state(self, batch_id: str) -> BatchState:
        """Read a batch's state once (§6.3). A 404 is `LLMRequestFailed`."""
        state = await self._retrieve(batch_id)
        assert state is not None
        return state

    async def download(self, state: BatchState) -> dict[str, LLMResponse | LLMError]:
        """Every result an ended batch recorded, by `custom_id` (§6.4).

        Values are returned, never raised: an `LLMResponse`, the
        `LLMResponseInvalid` the read-back reached, `LLMModelNotFound` for a line
        that `errored` with `not_found_error`, `LLMRequestFailed` for any other
        error, an expired or a canceled line. **A `custom_id` with no line is
        absent.** Raises `LLMRequestFailed`, without a request, for a batch that
        has not ended: the provider has no results until then.
        """
        if not state.terminal:
            raise LLMRequestFailed(
                f"batch {state.id} is {state.raw_status}, not ended: there is nothing to read"
            )

        async def read_all() -> list[object]:
            # Read whole inside one attempt, so a retry starts the stream over.
            return [
                entry
                async for entry in await self._client.messages.batches.results(
                    state.id, timeout=TRANSFER_TIMEOUT
                )
            ]

        entries = await self._required(read_all, "the results read")
        results: dict[str, LLMResponse | LLMError] = {}
        skipped = duplicates = 0
        for entry in entries:
            custom_id = getattr(entry, "custom_id", None)
            if not isinstance(custom_id, str):
                skipped += 1
                continue
            result = _classify_line(getattr(entry, "result", None))
            if custom_id not in results:
                results[custom_id] = result
            elif isinstance(result, LLMResponse) and not isinstance(
                results[custom_id], LLMResponse
            ):
                results[custom_id] = result  # an answer outranks an error for the same request
            else:
                duplicates += 1
        if skipped:
            log.warning(
                "batch %s: %d result line(s) could not be attributed to a request and were skipped",
                state.id,
                skipped,
            )
        if duplicates:
            log.warning(
                "batch %s: %d result line(s) repeated a request already read; the first was kept",
                state.id,
                duplicates,
            )
        return results

    async def delete(self, batch_id: str | None, file_ids: Iterable[str]) -> None:
        """Make the batch gone, or on its way (§6.5, N11). `file_ids` is ignored.

        A 404 is success: an earlier attempt deleted it. An ended batch is
        deleted. An in-progress one is cancelled, and this raises
        `BatchStillEnding`, as it does for one still canceling: the provider
        deletes only an ended batch, and the caller tries again later (collect's
        delete retry runs every 30 minutes). Waiting here for the batch to end
        was rejected: it would hold the lock for as long as the cancel takes,
        which is unbounded (NEU-3032).
        """
        if batch_id is None:
            return
        state = await self._retrieve(batch_id, missing_ok=True)
        if state is None:
            return
        if state.raw_status == "ended":
            await self._call(
                lambda: self._client.messages.batches.delete(batch_id, timeout=CONTROL_TIMEOUT),
                "the delete",
                missing_ok=True,
            )
            return
        if state.raw_status == "in_progress":
            await self._required(
                lambda: self._client.messages.batches.cancel(batch_id, timeout=CONTROL_TIMEOUT),
                "the cancel",
            )
            raise BatchStillEnding(f"batch {batch_id} was in progress: cancelled, and still ending")
        if state.raw_status == "canceling":
            raise BatchStillEnding(f"batch {batch_id} is canceling: still ending")
        # A status this module does not know stays a failed delete, so it is seen.
        raise LLMRequestFailed(f"batch {batch_id} is {state.raw_status}: not deleted")

    async def list_batches(self) -> list[BatchState]:
        """One page of the workspace's batches, newest first (§6.6). For the sweep only."""
        page = await self._required(
            lambda: self._client.messages.batches.list(limit=LIST_LIMIT, timeout=CONTROL_TIMEOUT),
            "the list",
        )
        return [_state_from(batch, "the list") for batch in getattr(page, "data", None) or []]
