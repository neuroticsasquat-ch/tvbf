"""Provider-neutral LLM types: what a request is, what a call returns, and how a
call fails.

**Ported from `upcoming-movies-backend/src/upmovies/llm/types.py`** (NEU-1098),
trimmed hard. What survives is the idea that a prompt is described by what it
requires rather than by how a vendor provides it. What does not: the
byte-identical-prefix caching contract, `prefill`, `Usage`'s four disjoint
counts, `CallResult`/`CallLog` telemetry and the `Completer`/`StageGateway`
protocols. All of those are earned by upmovies' four stages across three
providers; here there is one stage, one provider and one call a week.

Deliberately free of DB, SQLAlchemy, `httpx` and vendor imports — this is the
vocabulary the job talks in, and anything wire-shaped belongs in `client.py`.
"""

from dataclasses import dataclass
from enum import StrEnum
from typing import Any


@dataclass(frozen=True)
class Prompt:
    """One request: the instruction that does not vary, the payload that does.

    `system` and `user` are named for what they carry rather than for a vendor's
    field, the way upmovies' `stable_prefix`/`user` pair is — but without its
    caching promise. That contract (stable content first, byte-identical across
    calls, so a provider's automatic prefix cache can engage) is deliberately
    not ported: one call per changed user per week shares no prefix with
    anything, so there is nothing for a cache to hit and a promise nobody can
    keep is worse than no promise.

    **The instruction must contain the literal word "json".** Measured by
    upmovies against the live endpoint and recorded in its `llm/types.py`:
    DeepSeek answers `400` when `response_format` is set and the word appears
    nowhere in the prompt. Every call this module makes sets `response_format`
    (see `client.complete_json`), so the constraint is unconditional here and
    `client._to_wire` enforces it rather than trusting a comment — nobody
    "cleaning up" the wording later can get past it.

    **NEU-1100 re-measured it and it did not reproduce** (2026-08-15,
    `scripts/probe_deepinfra.py`): on both `DeepSeek-V4-Pro-0813` and
    `DeepSeek-V4-Flash`, `response_format` with no "json" anywhere answered 200
    with a decodable object, as did uppercase-only and user-message-only. The
    requirement stays enforced anyway — see the comment in `client._to_wire`,
    which is where the reasoning lives.

    `max_tokens` needs headroom beyond the visible answer: DeepSeek is a
    reasoning model and its reasoning tokens count against this ceiling while
    being absent from the text that comes back.

    **8192 by measurement** (NEU-2542). At 4096 a model writing about 3,800
    output tokens an answer reached the ceiling exactly twice in 34 calls. A
    reply cut off there does not decode, so the job would spend its one retry on
    a truncation and record the user `failed` if the second answer ran as long.
    The ceiling costs nothing until an answer needs it.
    """

    system: str
    user: str
    max_tokens: int = 8192


@dataclass(frozen=True)
class LLMResponse:
    """One completed call: what it said, and what it cost.

    `parsed` is a **JSON object**, never an array or a scalar. That is not a
    convenience: `response_format: {"type": "json_object"}` makes the provider
    force a top-level object, and the output contract (project spec §7) is one.
    A body that decodes to anything else is `LLMResponseInvalid`, which the job
    retries once, rather than a shape the caller has to re-check.

    `text` is kept beside it because the job stores the raw response verbatim —
    an unresolvable title is only diagnosable from what the model actually said.

    `input_tokens` / `output_tokens` are `prompt_tokens` / `completion_tokens`
    as the provider reported them, stored by M4 directly and never derived
    later. Note the deliberate divergence from upmovies, which subtracts cached
    prompt tokens out of `input_tokens` to keep its four counts disjoint so
    `price()` cannot charge them twice. `pricing.py` is not ported, so there is
    nothing to double-charge, and subtracting would leave a number that
    understates the prompt actually sent.
    """

    parsed: dict[str, Any]
    text: str
    input_tokens: int
    output_tokens: int


class LLMError(Exception):
    """Base for every way a call can fail. One base, deliberately: the job
    dispatches on the two subclasses below, and on `LLMModelNotFound` — the one
    request failure that is the deployment's rather than a user's."""


class LLMRequestFailed(LLMError):
    """The call did not come back with a usable HTTP response — transport error,
    timeout, or a status the client gave up on.

    **The job must not retry this.** The client has already retried whatever was
    worth retrying (`retry.py`), so a failure that reaches the caller has
    survived the backoff curve; asking again immediately buys the same failure
    and spends a user's turn in the weekly pass on it.

    **In a batch** (NEU-2560) it is also what a result line carrying an error is,
    returned as a value by `OpenAICompatBatchClient.download`: that request went
    unanswered. And it is what a control call raises when its 2xx answer could not
    be read. That case keeps this class's rule for a reason: a `create` whose
    answer was unreadable may still have started a batch, so it must not be sent
    again.
    """


class LLMModelNotFound(LLMRequestFailed):
    """The provider answered that it does not serve the configured model.

    **A failure of the deployment, not of the user whose turn found it**
    (NEU-2542). A provider withdraws models, and when it withdrew the one
    production ran, every call answered 404 `model_not_found`. Read as an
    ordinary request failure, that became three `failed` sets against the three
    oldest accounts on every run, and a deadman message saying only that three
    users had failed.

    A subclass of `LLMRequestFailed` so that every handler written against it
    still catches this. The weekly pass is the one caller that asks for it by
    name: it stops the pass at the first one, because the next user would get
    the same answer.
    """


class LLMResponseInvalid(LLMError):
    """A response arrived and could not be believed — the body did not decode as
    JSON, or decoded to something other than an object.

    **The job retries this exactly once**, against the same payload. Malformed
    model JSON is frequently a one-off and a second call costs a fraction of a
    cent; a second failure is recorded as a failed run for that user.

    **In a batch** (NEU-2560) it arrives as a value in
    `OpenAICompatBatchClient.download`'s result, never raised: one line whose
    answer cannot be believed must not cost the other lines theirs. No batch
    control call raises it.
    """


class UnsupportedPromptError(ValueError):
    """A `Prompt` asks for something this provider cannot serve.

    A `ValueError` and deliberately outside `LLMError`: nothing was sent, so
    there is no call outcome to classify, and the taxonomy above is what the
    job's failure semantics are written against. Same reasoning as the class of
    this name in upmovies, which raises rather than degrading the request —
    a silently dropped field returns a well-formed answer to a question nobody
    asked.
    """


@dataclass(frozen=True)
class BatchRequest:
    """One line of a batch's input file: one user's question (NEU-2560).

    `custom_id` is opaque here. It is how a result line is matched back to its
    request, and what it holds is the caller's decision (NEU-2562). One user per
    request, as in a synchronous call: a batch changes when and at what price the
    model answers, never what it is asked.
    """

    custom_id: str
    prompt: Prompt


class BatchStatus(StrEnum):
    """The eight statuses DeepInfra documents for a batch (read 2026-11-28)."""

    VALIDATING = "validating"
    IN_PROGRESS = "in_progress"
    FINALIZING = "finalizing"
    COMPLETED = "completed"
    FAILED = "failed"
    EXPIRED = "expired"
    CANCELLING = "cancelling"
    CANCELLED = "cancelled"


TERMINAL_BATCH_STATUSES = frozenset(
    {BatchStatus.COMPLETED, BatchStatus.FAILED, BatchStatus.EXPIRED, BatchStatus.CANCELLED}
)
"""The statuses after which a batch writes nothing more, so its files can be read
and deleted."""


@dataclass(frozen=True)
class BatchState:
    """A batch as the provider last reported it (NEU-2560).

    **Data, never an exception.** `failed`, `expired` and `cancelled` are states
    the caller reads like `completed`: collect still has an expired batch's
    answers to read and every batch's files to delete.

    `status` is `None` for a status this module does not know, with
    `raw_status` saying what it was. Such a batch is treated as still open, since
    the 24-hour window ends it either way.

    `error_codes` holds the provider's codes for a batch whose input failed
    validation, never its messages, which could quote a request line.
    """

    id: str
    status: BatchStatus | None
    raw_status: str
    input_file_id: str | None
    output_file_id: str | None
    error_file_id: str | None
    total: int = 0
    completed: int = 0
    failed: int = 0
    error_codes: tuple[str, ...] = ()

    @property
    def terminal(self) -> bool:
        return self.status in TERMINAL_BATCH_STATUSES

    @property
    def file_ids(self) -> tuple[str, ...]:
        """Every provider file this batch holds, input first. What `delete_files`
        takes once the batch is terminal."""
        return tuple(
            file_id
            for file_id in (self.input_file_id, self.output_file_id, self.error_file_id)
            if file_id
        )
