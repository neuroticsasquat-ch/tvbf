"""DeepInfra's batch API: the same question, asked later, at the batch price.

**Built here, not ported** (NEU-2560, project spec D6 as amended 2026-11-28). Its
starting point is `scripts/probe_deepinfra_batch.py` (NEU-2558), which ran every
operation below against the production model. What this takes from the probe:
the request-line shape, the upload's multipart fields, the create body, the
file-id fields a batch reports, and the rule that a provider's error is reported
by its **code, never its text**. The probe stays as the record of that run and is
not rewritten onto this module.

Five operations, one HTTP call each (retries aside): `stage` (the upload),
`create`, `state`, `download`, `delete`. They are `cohort.BatchOperations`, the
protocol the Anthropic batch client (NEU-3017) satisfies too, which is why the
upload is called `stage` and the delete takes a batch id it ignores here. Nothing
here submits a cohort, waits, or decides what a `custom_id` holds; those are
NEU-2562's and NEU-2564's. There is no cancel: no caller needs one, and a batch
ends by itself inside its 24-hour window.

Four rules carry the design (`docs/specs/NEU-2560-deepinfra-batch-adapter.md`).

- **A batch's state is data, never an exception.** `failed`, `expired` and
  `cancelled` come back from `state` like `completed` does, because collect still
  has an expired batch's answers to read and every batch's files to delete.
- **Retries are split by safety.** A read, a download and a delete use the chat
  client's rule. An upload and a create are retried only when the request
  provably did not land (`retry.retry_if_unlanded`), since a
  second attempt after one that did land leaves an orphan file or starts a second
  batch. The 48-hour expiry is what covers an orphan.
- **A line's failure is a value, not a raise.** `download` returns an
  `LLMResponse` or an `LLMError` per `custom_id`, so one bad line never costs the
  others theirs.
- **Statuses, codes, ids and counts are what may be raised or logged at INFO or
  above.** Never a provider's error message, a request line, a response body or
  an answer: those reach the error tracker (NEU-2545), and a 4xx on upload can
  quote a request line, which is a user's watch history. The one exception is
  the chat client's own: a provider's error body, truncated, at DEBUG.
"""

import json
import logging
from collections.abc import Iterable, Sequence
from typing import Any
from urllib.parse import quote

import httpx
from pydantic import BaseModel, ValidationError

from tvbf.llm.api_payloads import Batch, BatchLine, ErrorEnvelope, FileDeletion, FileObject
from tvbf.llm.client import (
    MODEL_NOT_FOUND,
    SOURCE,
    _budget,
    _classify,
    _model_is_not_served,
    _to_wire,
    read_completion,
)
from tvbf.llm.registry import base_url_for
from tvbf.llm.retry import (
    DEFAULT_RETRY_POLICY,
    Classifier,
    Retry,
    RetryPolicy,
    call_with_retry,
    retry_if_unlanded,
)
from tvbf.llm.types import (
    BatchRequest,
    BatchState,
    BatchStatus,
    LLMError,
    LLMModelNotFound,
    LLMRequestFailed,
    LLMResponse,
    LLMResponseInvalid,
    StagedBatch,
)
from tvbf.rate_budget import Limiter, get_rate_limiter

log = logging.getLogger(__name__)

CHAT_ENDPOINT = "/v1/chat/completions"
"""The endpoint every request line names, and the batch is created for."""

COMPLETION_WINDOW = "24h"

BATCH_FILE_EXPIRY_SECONDS = 172_800
"""48 hours: the 24-hour window plus a day for collect to be late (NEU-2560, A8).

Used for both the upload's `expires_after` and the batch's
`output_expires_after`, as a second line behind deletion. DeepInfra accepts
3,600 to 2,592,000 and defaults to 30 days. If collect is more than a day late on
a batch that finished at the last minute, its output is gone and those users go
to the synchronous side: that costs money, not correctness.
"""

MAX_BATCH_REQUESTS = 50_000
"""DeepInfra's documented ceiling on requests per batch file (read 2026-11-28)."""

MAX_BATCH_FILE_BYTES = 200 * 1024 * 1024
"""DeepInfra's documented ceiling on a batch file's size, 200 MB (read 2026-11-28)."""

UPLOAD_FILENAME = "requests.jsonl"
"""Fixed and non-identifying: the provider keeps a file's name, and nothing about
who is in the batch belongs in it."""

CONTROL_TIMEOUT = 60.0
"""Seconds for `create`, `state` and one `DELETE`. `RetryPolicy.timeout` was
measured for a chat call that reasons before it answers and does not apply to a
control call; these are the probe's own figures."""

TRANSFER_TIMEOUT = 120.0
"""Seconds for an upload and for one file download."""


def _classify_unlanded(exc: BaseException) -> Retry | None:
    """`retry.retry_if_unlanded`'s rule for `stage` (the upload) and `create`, read
    off `httpx`'s exceptions."""
    status = headers = None
    if isinstance(exc, httpx.HTTPStatusError):
        status, headers = exc.response.status_code, exc.response.headers
    verdict = retry_if_unlanded(
        status=status,
        headers=headers,
        never_connected=isinstance(exc, httpx.ConnectError | httpx.ConnectTimeout),
    )
    if verdict is not None:
        log.warning(
            "retrying the model provider after %s (retry_after=%s)",
            type(exc).__name__,
            verdict.retry_after,
        )
    return verdict


def _provider_code(response: httpx.Response) -> str:
    """The provider's error code for a failed response, or a note that it sent none.

    The code says which failure it was; the message beside it is never read,
    because it can quote a request line or name the model.
    """
    try:
        envelope = ErrorEnvelope.model_validate_json(response.content)
    except ValidationError:
        return "no error envelope"
    code = envelope.error.code if envelope.error is not None else None
    return code or "no error code"


def _read[M: BaseModel](shape: type[M], response: httpx.Response, step: str) -> M:
    """A control call's 2xx answer, or `LLMRequestFailed` when it cannot be read.

    `LLMRequestFailed` rather than `LLMResponseInvalid` (A11): the second carries
    "retry once", and a `create` whose answer could not be read may already have
    started a batch.
    """
    try:
        return shape.model_validate_json(response.content)
    except ValidationError as exc:
        raise LLMRequestFailed(
            f"the provider's answer to {step} was not readable "
            f"({exc.error_count()} validation error(s))"
        ) from None  # pydantic's own message quotes the input, and the tracker sends a cause


def _state_from(batch: Batch) -> BatchState:
    try:
        status: BatchStatus | None = BatchStatus(batch.status)
    except ValueError:
        # A4: still open, not an error. Raising would fail every poll until a fix
        # shipped, with a healthy batch left uncollected; the window ends the
        # batch either way.
        log.warning(
            "batch %s reported a status this adapter does not know: %r; treated as open",
            batch.id,
            batch.status,
        )
        status = None
    counts = batch.request_counts
    errors = batch.errors.data if batch.errors is not None else []
    return BatchState(
        id=batch.id,
        status=status,
        raw_status=batch.status,
        input_file_id=batch.input_file_id,
        output_file_id=batch.output_file_id,
        error_file_id=batch.error_file_id,
        total=counts.total if counts is not None else 0,
        completed=counts.completed if counts is not None else 0,
        failed=counts.failed if counts is not None else 0,
        error_codes=tuple(error.code for error in errors if error.code),
    )


def _line_error_code(line: BatchLine) -> str | None:
    """A failed line's error code: the line's own `error` first, then the code in
    the error envelope its response body may hold."""
    if line.error is not None and line.error.code:
        return line.error.code
    if line.response is None:
        return None
    try:
        envelope = ErrorEnvelope.model_validate(line.response.body)
    except ValidationError:
        return None
    return envelope.error.code if envelope.error is not None else None


def _classify_line(line: BatchLine) -> LLMResponse | LLMError:
    """One result line's outcome, as the synchronous call would have reported it."""
    response = line.response
    if line.error is not None or response is None or response.status_code != httpx.codes.OK:
        status = response.status_code if response is not None else None
        code = _line_error_code(line)
        if code == MODEL_NOT_FOUND:
            return LLMModelNotFound(
                f"the provider does not serve the batch's model (line status {status})"
            )
        return LLMRequestFailed(
            f"the request was not answered (status {status}, code {code or 'none'})"
        )
    try:
        return read_completion(response.body)
    except LLMResponseInvalid as exc:
        return exc


class OpenAICompatBatchClient:
    """Async context manager over one provider's batch API, for one model.

    Constructed as `OpenAICompatClient` is, and on the same budget: the limiter
    comes from `client._budget` and `client.SOURCE`, so both clients built with
    the same rate arguments hold the one `get_rate_limiter` entry, and so one
    lease on the `deepinfra` row. Every HTTP attempt acquires it first, a retry
    included, because a retry is a request the provider sees.

    The model is held here because DeepInfra allows one model per file: every
    request line this client writes names it.
    """

    def __init__(
        self,
        *,
        provider: str,
        api_key: str | None,
        model: str | None,
        rate_calls: int,
        rate_window: float,
        limiter: Limiter | None = None,
        policy: RetryPolicy = DEFAULT_RETRY_POLICY,
    ):
        if not api_key:
            raise ValueError("DEEPINFRA_API_KEY is not set — LLM requests cannot be authenticated")
        if not model:
            raise ValueError(
                "RECOMMENDATION_MODEL is not set — there is no model to call. The id "
                "this deployment should run is recorded in .env.example and is "
                "deliberately not defaulted (see OpenAICompatClient)."
            )
        self._model = model
        self._limiter = (
            limiter
            if limiter is not None
            else get_rate_limiter(SOURCE, _budget(rate_calls, rate_window))
        )
        self._policy = policy
        self._client = httpx.AsyncClient(
            base_url=base_url_for(provider),
            headers={"Authorization": f"Bearer {api_key}"},
            timeout=CONTROL_TIMEOUT,
        )

    async def __aenter__(self) -> "OpenAICompatBatchClient":
        return self

    async def __aexit__(self, *exc: object) -> None:
        await self.aclose()

    async def aclose(self) -> None:
        await self._client.aclose()

    async def _attempt(
        self, method: str, url: str, accept: frozenset[int], **kwargs: Any
    ) -> httpx.Response:
        """One paced HTTP attempt. `accept` names failure statuses the caller reads
        itself rather than having raised (a `DELETE`'s 404)."""
        try:
            await self._limiter.acquire()
        except Exception as exc:
            # `DatabaseRateLimiter` fails closed; keep that inside the taxonomy.
            raise LLMRequestFailed(f"the request budget could not be reached: {exc}") from exc
        response = await self._client.request(method, url, **kwargs)
        if response.status_code in accept and not _model_is_not_served(response):
            return response
        response.raise_for_status()
        return response

    async def _send(
        self,
        method: str,
        url: str,
        *,
        classify: Classifier = _classify,
        accept: frozenset[int] = frozenset(),
        **kwargs: Any,
    ) -> httpx.Response:
        """One operation's request, retried by `classify`, with every failure
        translated into the package's taxonomy."""
        try:
            return await call_with_retry(
                lambda: self._attempt(method, url, accept, **kwargs),
                policy=self._policy,
                classify=classify,
            )
        except httpx.HTTPStatusError as exc:
            if _model_is_not_served(exc.response):
                raise LLMModelNotFound(
                    f"the provider does not serve the model {self._model!r}"
                ) from exc
            # Logged rather than quoted, and at DEBUG: the body of a refused upload
            # can quote a request line, and a log line at INFO or above reaches the
            # error tracker (NEU-2545).
            log.debug(
                "model provider http %s body=%s",
                exc.response.status_code,
                exc.response.text[:500],
            )
            raise LLMRequestFailed(
                f"{exc.response.status_code} from the model provider "
                f"({_provider_code(exc.response)})"
            ) from exc
        except httpx.HTTPError as exc:
            raise LLMRequestFailed(
                f"the request to the model provider failed: {type(exc).__name__}"
            ) from exc

    async def stage(self, requests: Sequence[BatchRequest]) -> StagedBatch:
        """Upload `requests` as one batch input file; the handle holds its id.

        Each line's body is `client._to_wire`'s, so JSON mode, `max_tokens` and
        the "json" guard are the synchronous call's own; an
        `UnsupportedPromptError` propagates before anything is sent. So does a
        `ValueError` for an empty list, a repeated `custom_id`, or a file past
        DeepInfra's request or size limit.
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
        jsonl = "".join(
            json.dumps(
                {
                    "custom_id": request.custom_id,
                    "method": "POST",
                    "url": CHAT_ENDPOINT,
                    "body": _to_wire(self._model, request.prompt),
                },
                ensure_ascii=False,
            )
            + "\n"
            for request in requests
        ).encode("utf-8")
        if len(jsonl) > MAX_BATCH_FILE_BYTES:
            raise ValueError(
                f"the batch file is {len(jsonl)} bytes, more than the "
                f"{MAX_BATCH_FILE_BYTES} a batch may be"
            )
        response = await self._send(
            "POST",
            "/files",
            classify=_classify_unlanded,
            files={"file": (UPLOAD_FILENAME, jsonl, "application/jsonl")},
            data={
                "purpose": "batch",
                "expires_after[anchor]": "created_at",
                "expires_after[seconds]": str(BATCH_FILE_EXPIRY_SECONDS),
            },
            timeout=TRANSFER_TIMEOUT,
        )
        return StagedBatch(input_file_id=_read(FileObject, response, "the upload").id)

    async def create(self, staged: StagedBatch) -> BatchState:
        """Start a batch over an uploaded file and return its first state.

        If this fails, the input file is still at the provider, and deleting it
        with `delete(None, [input_file_id])` is the caller's job: the two calls
        stay apart so the caller can record the file id first.
        """
        if staged.input_file_id is None:
            raise ValueError("a DeepInfra batch is created over an uploaded file; stage it first")
        input_file_id = staged.input_file_id
        response = await self._send(
            "POST",
            "/batches",
            classify=_classify_unlanded,
            json={
                "input_file_id": input_file_id,
                "endpoint": CHAT_ENDPOINT,
                "completion_window": COMPLETION_WINDOW,
                "output_expires_after": {
                    "anchor": "created_at",
                    "seconds": BATCH_FILE_EXPIRY_SECONDS,
                },
            },
            timeout=CONTROL_TIMEOUT,
        )
        return _state_from(_read(Batch, response, "the create"))

    async def state(self, batch_id: str) -> BatchState:
        """Read a batch's state once. Raises only when the read itself failed:
        no status the provider reports is an error here."""
        response = await self._send(
            "GET", f"/batches/{quote(batch_id, safe='')}", timeout=CONTROL_TIMEOUT
        )
        return _state_from(_read(Batch, response, "the state read"))

    async def download(self, state: BatchState) -> dict[str, LLMResponse | LLMError]:
        """Every answer and every failure a terminal batch recorded, by `custom_id`.

        Reads the output file and the error file, whichever the batch has. Each
        value is an `LLMResponse` with that line's own token counts, or the
        `LLMError` the synchronous call would have raised: `LLMResponseInvalid`
        for an answer that cannot be believed, `LLMModelNotFound` for a model the
        provider does not serve, `LLMRequestFailed` for any other unanswered
        request. **A `custom_id` in neither file is absent**: the caller knows
        what it sent, and absence is how an expired batch's unfinished requests
        show up, since DeepInfra does not document where they go.

        Raises only when a file could not be fetched, or, as a `ValueError`, when
        the batch is still open.
        """
        if not state.terminal:
            raise ValueError(
                f"batch {state.id} is {state.raw_status}, not finished: there is nothing to read"
            )
        results: dict[str, LLMResponse | LLMError] = {}
        skipped = duplicates = 0
        for file_id in (state.output_file_id, state.error_file_id):
            if not file_id:
                continue
            response = await self._send(
                "GET", f"/files/{quote(file_id, safe='')}/content", timeout=TRANSFER_TIMEOUT
            )
            text = response.content.decode("utf-8", errors="replace")
            # `split("\n")`, never `splitlines()`: JSON allows U+2028, U+2029 and
            # U+0085 unescaped inside a string, and splitting on them would cut an
            # answer in two and read its request as unanswered.
            for raw in text.split("\n"):
                if not raw.strip():
                    continue
                try:
                    decoded = json.loads(raw)
                except ValueError:
                    skipped += 1
                    continue
                if not isinstance(decoded, dict) or not isinstance(decoded.get("custom_id"), str):
                    skipped += 1
                    continue
                custom_id: str = decoded["custom_id"]
                try:
                    result = _classify_line(BatchLine.model_validate(decoded))
                except ValidationError:
                    result = LLMRequestFailed("the provider's result line was not readable")
                if custom_id not in results:
                    results[custom_id] = result
                elif isinstance(result, LLMResponse) and not isinstance(
                    results[custom_id], LLMResponse
                ):
                    # An answer outranks an error recorded for the same request.
                    results[custom_id] = result
                elif isinstance(result, LLMResponse) == isinstance(results[custom_id], LLMResponse):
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
        """Delete each provider file named, and return only when all are gone.

        `batch_id` is ignored: at DeepInfra a batch holds nothing once its files
        are gone, and it is in the signature because Anthropic's batch is the
        thing deleted there (NEU-3017 §5).

        Pass `state.file_ids` once a batch is terminal (the input, output and
        error file), or a bare input file id after a failed `create`. A file is
        gone when the provider answers `deleted: true`, **or 404**, which means an
        earlier attempt removed it or it expired: that is what lets a partly
        failed delete be finished by trying again. Every file is attempted even
        after one fails; then one `LLMRequestFailed` names the ids still in place.
        """
        file_ids = list(file_ids)
        remaining: list[str] = []
        first_failure: LLMError | None = None
        for file_id in file_ids:
            try:
                response = await self._send(
                    "DELETE",
                    f"/files/{quote(file_id, safe='')}",
                    accept=frozenset({httpx.codes.NOT_FOUND}),
                    timeout=CONTROL_TIMEOUT,
                )
                if (
                    response.status_code != httpx.codes.NOT_FOUND
                    and not _read(FileDeletion, response, "a delete").deleted
                ):
                    raise LLMRequestFailed(f"the provider did not confirm {file_id} deleted")
            except LLMError as exc:
                log.warning("provider file %s was not deleted: %s", file_id, exc)
                remaining.append(file_id)
                first_failure = first_failure or exc
        if remaining:
            raise LLMRequestFailed(
                f"{len(remaining)} of {len(file_ids)} provider file(s) could not be deleted "
                f"and are still in place: {', '.join(remaining)}"
            ) from first_failure
